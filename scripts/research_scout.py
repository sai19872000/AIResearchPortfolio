#!/usr/bin/env python3
"""research_scout.py — proactive research/announcement scout for the blogger.

Daily one-shot (06:00 local, SCOUT_RUN_AT). Discovers new AI/ML research (arXiv, Hugging Face Daily Papers)
and big-lab announcements (OpenAI, Anthropic, Google, DeepMind, Meta, Mistral,
Hugging Face, Microsoft Research), plus the articles that 20 watched X accounts link to
(x_source.py: X's paid API; skipped cleanly when no token), runs a FUNNEL —
cheap signal prefilter, then a deep multi-agent gate (assessor + adversarial
skeptic + deterministic judge) via headless `claude` (Max OAuth, no API key) —
and writes the top 1-3 survivors to Firestore `researchCandidates` as
`recommended`. It never posts: @Bloggersaibot picks the recommendations up and
asks Sai to approve (then the existing draft -> publish pipeline takes over).

  python3 scripts/research_scout.py --once          # discover + gate + write recs
  python3 scripts/research_scout.py --once --dry-run # no Firestore writes; print
  python3 scripts/research_scout.py --once --no-gate # prefilter only (debug)
  python3 scripts/research_scout.py --x-accounts     # look up + pin the X handles, print them

Auth: gcloud (owner) ADC; drops a stray GOOGLE_APPLICATION_CREDENTIALS so it
talks to auracle-prod-311 (same as the watcher).
"""
from __future__ import annotations
import argparse, html, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
import heartbeat  # noqa: E402
try:
    import knowledge  # noqa: E402
except Exception:
    knowledge = None
import x_source  # noqa: E402

os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)

PROJECT = os.environ.get("FIRESTORE_PROJECT_ID", "auracle-prod-311")
DATABASE = os.environ.get("FIRESTORE_DATABASE_ID", "saiteja-site")
ROOT = Path(__file__).resolve().parent.parent
CLAUDE = os.environ.get("CLAUDE_BIN", "claude")
SCOUT_MODEL = os.environ.get("SCOUT_GATE_MODEL", "claude-sonnet-5-5")  # pinned: see blog_watcher
GENDIR = ROOT / ".gen" / "scout"
UA = {"User-Agent": "Mozilla/5.0 saiteja-research-scout"}

ARXIV_CATS = ["cs.AI", "cs.LG", "cs.CL", "cs.CV"]
LOOKBACK_DAYS = float(os.environ.get("SCOUT_LOOKBACK_DAYS", "2"))
PAPER_FINALISTS = int(os.environ.get("SCOUT_PAPER_FINALISTS", "8"))
# 8 announcement feeds + X feed the round-robin; 5 slots would drop 3 sources/day.
ANN_FINALISTS = int(os.environ.get("SCOUT_ANN_FINALISTS", "9"))
SKEPTIC_TOP = int(os.environ.get("SCOUT_SKEPTIC_TOP", "3"))
MAX_RECS = int(os.environ.get("SCOUT_MAX_RECS", "3"))
# Always surface at least this many picks for Sai to review. Threshold-first: bar-clearing
# recommendations win; on a thin day we backfill with the top sub-bar finalists (flagged
# belowBar) so the morning sweep is never silent. Set 0 to restore strict quality-or-nothing.
DAILY_FLOOR = int(os.environ.get("SCOUT_DAILY_FLOOR", "2"))
# The daily slot the timer fires at (local time, HH:MM). install_research_scout.sh builds
# the timer from the same value, and the bot prints the slot on every scout draft card.
SCOUT_RUN_AT = os.environ.get("SCOUT_RUN_AT", "06:00")
SLOT_GRACE_H = 3  # a start this many hours after the slot still counts as that slot's run

# Niche relevance (broader AI/ML): high-weight core terms + adjacent terms.
KW_CORE = ["agent", "agentic", "llm", "language model", "multi-agent", "tool use",
           "tool-use", "rag", "retrieval-augmented", "fine-tun", "lora", "qlora",
           "quantization", "quantize", "inference", "vllm", "reasoning",
           "chain-of-thought", "mixture-of-experts", "moe", "diffusion",
           "vision-language", "multimodal", "alignment", "rlhf", "evaluation",
           "benchmark", "transformer", "fine tuning", "prompt", "distillation",
           "context", "retrieval", "embedding", "code generation", "mcp"]
KW_ADJ = ["mlops", "databricks", "data pipeline", "feature store", "serving",
          "deployment", "production", "scalable", "latency", "throughput",
          "observability", "guardrail", "safety", "robustness", "dataset"]

# Pure-AI publishers: everything they post is AI-relevant, so they skip the
# keyword floor (which exists to drop non-AI posts from mixed publishers like
# google/microsoft). Scrape sources (anthropic, meta) have no abstracts at all.
# "x" = an article a watched AI account linked to: the account list is the curation.
AI_LABS = ("openai", "anthropic", "deepmind", "mistral", "meta", "huggingface", "x")
# Each watched X account that shared a candidate adds this much (counted up to 3):
# several leaders linking the same article is the strongest signal X gives.
X_SHARE_BOOST = float(os.environ.get("SCOUT_X_SHARE_BOOST", "3"))
X_STATE = GENDIR / "x_state.json"


# ── Firestore ─────────────────────────────────────────────────────────────────
def _db():
    from google.cloud import firestore
    return firestore.Client(project=PROJECT, database=DATABASE)


def _now() -> str:
    return subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%S.000Z"],
                          capture_output=True, text=True).stdout.strip()


def run_slot(started: datetime | None = None, at: str = SCOUT_RUN_AT) -> dict:
    """Which run produced today's picks: the day's scheduled slot when the start falls
    inside [slot, slot + SLOT_GRACE_H], else a manual run at the actual start time.
    `at` is ISO with the UTC offset, `tz` the zone abbreviation. A naive or missing start
    is read as host-local time; an aware start keeps its own zone (tests run in any TZ)."""
    started = started or datetime.now()
    if started.tzinfo is None:
        started = started.astimezone()
    try:
        hh, mm = (int(x) for x in at.split(":"))
        slot = started.replace(hour=hh, minute=mm, second=0, microsecond=0)
    except ValueError:
        slot = None
    scheduled = slot is not None and timedelta(0) <= started - slot <= timedelta(hours=SLOT_GRACE_H)
    return {"at": (slot if scheduled else started).isoformat(timespec="minutes"),
            "tz": started.tzname() or "", "scheduled": scheduled}


def _cid(source_id: str) -> str:
    import hashlib
    return hashlib.sha1(source_id.encode()).hexdigest()[:16]


# ── small http helpers ────────────────────────────────────────────────────────
def _get(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(4_000_000).decode("utf-8", "ignore")


def _get_json(url: str, timeout: int = 25):
    return json.loads(_get(url, timeout))


# ── source adapters → list[candidate] ─────────────────────────────────────────
# candidate = {kind, source, source_id, title, url, abstract, authors[], signals{}}
def src_arxiv() -> list[dict]:
    out = []
    q = "+OR+".join(f"cat:{c}" for c in ARXIV_CATS)
    url = ("https://export.arxiv.org/api/query?search_query=" + q +
           "&sortBy=submittedDate&sortOrder=descending&max_results=120")
    try:
        xml = _get(url)
    except Exception as e:
        print(f"  arxiv: {e}"); return out
    ns = {"a": "http://www.w3.org/2005/Atom"}
    try:
        root = ET.fromstring(xml)
    except Exception as e:
        print(f"  arxiv: bad xml {e}"); return out
    for e in root.findall("a:entry", ns):
        aid = (e.findtext("a:id", "", ns) or "").strip()
        title = re.sub(r"\s+", " ", (e.findtext("a:title", "", ns) or "")).strip()
        summ = re.sub(r"\s+", " ", (e.findtext("a:summary", "", ns) or "")).strip()
        authors = [a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)][:8]
        pub = (e.findtext("a:published", "", ns) or "")
        if not (aid and title):
            continue
        m = re.search(r"abs/([0-9]+\.[0-9]+)", aid)
        bare = m.group(1) if m else aid
        out.append({"kind": "research", "source": "arxiv",
                    "source_id": f"arxiv:{bare}",
                    "title": title, "url": f"https://arxiv.org/abs/{bare}",
                    "abstract": summ, "authors": [a for a in authors if a],
                    "signals": {"published": pub}})
    return out


def src_hf_daily() -> list[dict]:
    out = []
    try:
        data = _get_json("https://huggingface.co/api/daily_papers?limit=60")
    except Exception as e:
        print(f"  hf_daily: {e}"); return out
    for row in data:
        p = row.get("paper") or row
        pid = p.get("id")
        if not pid:
            continue
        out.append({"kind": "research", "source": "hf_daily",
                    "source_id": f"arxiv:{pid}",
                    "title": re.sub(r"\s+", " ", p.get("title") or "").strip(),
                    "url": f"https://arxiv.org/abs/{pid}",
                    "abstract": (p.get("summary") or "").strip(),
                    "authors": [a.get("name") for a in (p.get("authors") or [])][:8],
                    "signals": {"upvotes": int(p.get("upvotes") or row.get("upvotes") or 0)}})
    return out


def _rss_items(url: str, source: str, limit: int = 15) -> list[dict]:
    out = []
    try:
        xml = _get(url)
    except Exception as e:
        print(f"  {source}: {e}"); return out
    try:
        root = ET.fromstring(xml)
    except Exception as e:
        print(f"  {source}: bad xml {e}"); return out
    # RSS <item> or Atom <entry>
    items = root.iter("item")
    for it in items:
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = re.sub(r"(?s)<[^>]+>", " ", it.findtext("description") or "")
        if title and link:
            out.append({"kind": "announcement", "source": source, "source_id": link,
                        "title": html.unescape(title), "url": link,
                        "abstract": html.unescape(re.sub(r"\s+", " ", desc)).strip()[:1200],
                        "authors": [], "signals": {}})
    if not out:  # Atom fallback
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for e in root.findall("a:entry", ns):
            title = (e.findtext("a:title", "", ns) or "").strip()
            link_el = e.find("a:link", ns)
            link = (link_el.get("href") if link_el is not None else "") or ""
            summ = re.sub(r"(?s)<[^>]+>", " ", e.findtext("a:summary", "", ns) or "")
            if title and link:
                out.append({"kind": "announcement", "source": source, "source_id": link,
                            "title": html.unescape(title), "url": link,
                            "abstract": html.unescape(re.sub(r"\s+", " ", summ)).strip()[:1200],
                            "authors": [], "signals": {}})
    return out[:limit]


_ANTHROPIC_CAT_SLUGS = {
    "announcements", "features", "partnerships", "product", "policy",
    "safeguards", "security", "research", "company", "safety", "events",
    "press", "media", "all",
}


def src_anthropic() -> list[dict]:
    """No clean RSS — best-effort parse of the news index for article links."""
    out = []
    try:
        h = _get("https://www.anthropic.com/news")
    except Exception as e:
        print(f"  anthropic: {e}"); return out
    seen = set()
    for m in re.finditer(r'href="(/news/[a-z0-9\-]+)"', h):
        path = m.group(1)
        raw_slug = path.rsplit("/", 1)[-1]
        if path in seen or path == "/news" or raw_slug in _ANTHROPIC_CAT_SLUGS:
            continue
        seen.add(path)
        slug = raw_slug.replace("-", " ")
        out.append({"kind": "announcement", "source": "anthropic",
                    "source_id": "https://www.anthropic.com" + path,
                    "title": slug.title(),
                    "url": "https://www.anthropic.com" + path,
                    "abstract": "", "authors": [], "signals": {}})
    return out[:12]


def src_meta() -> list[dict]:
    """No RSS anywhere on ai.meta.com — best-effort parse of the blog index."""
    out = []
    try:
        h = _get("https://ai.meta.com/blog/")
    except Exception as e:
        print(f"  meta: {e}"); return out
    seen = set()
    for m in re.finditer(r'href="https://ai\.meta\.com/blog/([a-z0-9\-]+)/?"', h):
        slug = m.group(1)
        if slug in seen:
            continue
        seen.add(slug)
        out.append({"kind": "announcement", "source": "meta",
                    "source_id": f"https://ai.meta.com/blog/{slug}/",
                    "title": slug.replace("-", " ").title(),
                    "url": f"https://ai.meta.com/blog/{slug}/",
                    "abstract": "", "authors": [], "signals": {}})
    return out[:12]


def src_announcements() -> list[dict]:
    out = []
    out += _rss_items("https://openai.com/news/rss.xml", "openai")
    out += _rss_items("https://blog.google/technology/ai/rss/", "google")
    out += _rss_items("https://deepmind.google/blog/rss.xml", "deepmind")
    out += _rss_items("https://mistral.ai/rss.xml", "mistral")
    out += _rss_items("https://huggingface.co/blog/feed.xml", "huggingface")
    out += _rss_items("https://www.microsoft.com/en-us/research/feed/", "microsoft")
    out += src_anthropic()
    out += src_meta()
    # xAI: no RSS, and x.ai serves 403 to non-browser clients — no usable source.
    return out


def discover() -> list[dict]:
    cands = []
    for fn in (src_arxiv, src_hf_daily, src_announcements):
        got = fn()
        print(f"  {fn.__name__}: {len(got)}")
        cands += got
    # merge dups by source_id, preferring the one with richer signals (hf upvotes)
    by_id: dict[str, dict] = {}
    for c in cands:
        k = c["source_id"]
        if k not in by_id:
            by_id[k] = c
        else:
            by_id[k]["signals"].update(c["signals"])
    # second pass: the same paper can arrive under different ids (arxiv vs hf) —
    # collapse by normalized title, keeping the richer-abstract copy + merged signals.
    by_title: dict[str, dict] = {}
    for c in by_id.values():
        tk = _slugify(c["title"])
        if tk not in by_title:
            by_title[tk] = c
            continue
        keep = by_title[tk]
        merged = {**keep["signals"], **c["signals"]}
        if len(c.get("abstract") or "") > len(keep.get("abstract") or ""):
            c["signals"] = merged
            by_title[tk] = c
        else:
            keep["signals"] = merged
    return list(by_title.values())


# ── dedup ─────────────────────────────────────────────────────────────────────
def _slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:70]


def filter_seen(db, cands: list[dict]) -> list[dict]:
    seen_ids = set()
    if not getattr(filter_seen, "_skip_db", False):
        for d in db.collection("researchCandidates").stream():
            sid = d.to_dict().get("source_id")
            if sid:
                seen_ids.add(sid)
    blogged = set()
    for d in db.collection("blogPosts").stream():
        t = d.to_dict().get("title")
        if t:
            blogged.add(_slugify(t))
    out = []
    for c in cands:
        if c["source_id"] in seen_ids:
            continue
        if _slugify(c["title"]) in blogged:
            continue
        out.append(c)
    return out


# ── prefilter (no LLM) ────────────────────────────────────────────────────────
def _kw_score(text: str) -> float:
    t = text.lower()
    return 2.0 * sum(t.count(k) > 0 for k in KW_CORE) + 1.0 * sum(t.count(k) > 0 for k in KW_ADJ)


def prefilter(cands: list[dict]) -> tuple[list[dict], list[dict]]:
    for c in cands:
        title_kw = _kw_score(c["title"])
        body_kw = _kw_score(c.get("abstract") or "")
        upv = float(c["signals"].get("upvotes") or 0)
        shares = len((c["signals"].get("x") or {}).get("handles") or [])
        score = 2.0 * title_kw + body_kw + min(upv, 50) / 5.0 + X_SHARE_BOOST * min(shares, 3)
        c["signals"]["keywordScore"] = title_kw + body_kw
        c["prefilterScore"] = round(score, 2)
    papers = sorted((c for c in cands if c["kind"] == "research"),
                    key=lambda c: c["prefilterScore"], reverse=True)
    anns = sorted((c for c in cands if c["kind"] == "announcement"),
                  key=lambda c: c["prefilterScore"], reverse=True)
    # announcements: require at least a little AI relevance so we skip non-AI
    # posts from mixed publishers; pure-AI labs are exempt (see AI_LABS).
    anns = [a for a in anns if a["signals"]["keywordScore"] >= 1 or a["source"] in AI_LABS]
    return papers[:PAPER_FINALISTS], _diversify(anns, ANN_FINALISTS)


def _diversify(ranked: list[dict], limit: int) -> list[dict]:
    """Round-robin the per-source best. A global top-N let one prolific feed
    (OpenAI posts ~15 rich-description items) monopolize every finalist slot,
    while scrape sources with empty abstracts (anthropic/meta, keyword score 0)
    lost every tie to fetch order — the scout looked OpenAI-only. Each source's
    best item now reaches the deep gate, which judges significance for real."""
    by_src: dict[str, list[dict]] = {}
    for a in ranked:  # already sorted by prefilterScore desc
        by_src.setdefault(a["source"], []).append(a)
    order = sorted(by_src, key=lambda s: by_src[s][0]["prefilterScore"], reverse=True)
    out: list[dict] = []
    while len(out) < limit and any(by_src.values()):
        for s in order:
            if by_src[s]:
                out.append(by_src[s].pop(0))
                if len(out) >= limit:
                    break
    return out


# ── deep gate (claude -p) ─────────────────────────────────────────────────────
SCOUT_SETTING_SOURCES = os.environ.get("SCOUT_SETTING_SOURCES", "project")


def scout_argv(prompt: str, workdir: Path, model: str = SCOUT_MODEL) -> list[str]:
    """argv for a scout agent. The prompt embeds third-party abstracts/titles, so
    the session gets NO Bash and NO network tools: it may only Read/Write its own
    workdir. (It used to get Bash(python3:*), i.e. arbitrary code from a feed.)"""
    wd = workdir.resolve().as_posix().lstrip("/")
    argv = [CLAUDE, "-p", prompt, "--model", model,
            "--permission-mode", "dontAsk",
            "--allowedTools", f"Read(//{wd}/**)", f"Write(//{wd}/**)", f"Edit(//{wd}/**)",
            "--disallowedTools", "Bash", "WebFetch", "WebSearch"]
    if SCOUT_SETTING_SOURCES:
        argv += ["--setting-sources", SCOUT_SETTING_SOURCES]
    return argv


def _run_agent(prompt: str, workdir: Path, out_name: str, timeout: int = 300) -> dict:
    workdir.mkdir(parents=True, exist_ok=True)
    # The X token never reaches a gate session, even when a manual run sets it in the env.
    env = {k: v for k, v in os.environ.items() if k != "X_BEARER_TOKEN"}
    proc = subprocess.run(scout_argv(prompt, workdir), env=env,
                          cwd=str(ROOT), capture_output=True, text=True, timeout=timeout)
    out = workdir / out_name
    if not out.exists():
        tail = (proc.stdout or proc.stderr or "")[-300:]
        raise RuntimeError(f"agent wrote no {out_name} (exit {proc.returncode}): {tail}")
    return json.loads(out.read_text())


ASSESS_PAPER = """You vet candidates for a TECHNICAL AI/ML blog with a HIGH bar — we only \
feature work that is authentic, methodologically sound, and genuinely important. \
Most papers are incremental; default to skepticism.

CANDIDATE ({source}):
title: {title}
authors: {authors}
abstract: {abstract}
signals: {signals}

Judge it on its merits. Write ONLY JSON to {wd}/verdict.json with keys:
{{"relevance": 0-10 (fit for a broad AI/ML practitioner audience), "quality": 0-10 \
(methodological soundness + evidence strength as far as the abstract shows), \
"importance": 0-10 (would this matter to builders; novelty and impact), \
"novelty": 0-10, "summary": "1-2 sentence plain-English why it matters", \
"concerns": ["short flags: overclaim risk, narrow eval, incremental, etc."], \
"recommend": true/false (is it worth a post), "confidence": 0-10}}
Be honest; a low score is the right call for most inputs."""

ASSESS_ANN = """You vet big-lab AI announcements for a technical blog's "info" posts. \
The source is the official lab, so authenticity is given — judge SIGNIFICANCE only \
(is this a real, notable release/result vs. minor PR).

ANNOUNCEMENT ({source}):
title: {title}
summary: {abstract}

Write ONLY JSON to {wd}/verdict.json:
{{"relevance": 0-10, "quality": 0-10, "importance": 0-10 (how big a deal), "novelty": 0-10, \
"summary": "1-2 sentence what shipped and why it matters", "concerns": [], \
"recommend": true/false, "confidence": 0-10}}"""

SKEPTIC = """You are an adversarial reviewer. Your job is to ARGUE AGAINST featuring this \
paper on a high-bar technical blog. Find the weakest points: overclaiming vs. evidence, \
narrow/cherry-picked evaluation, incremental delta over prior work, irreproducibility, or \
integrity concerns.

title: {title}
abstract: {abstract}
assessor_summary: {summary}

Write ONLY JSON to {wd}/skeptic.json:
{{"caseAgainst": "the single strongest reason to skip it (1-2 sentences)", \
"severity": "low" | "medium" | "high", "stillWorthIt": true/false}}"""


def _fence_public(text: str) -> str:
    text = text.replace("<<<END UNTRUSTED", "<<< END UNTRUSTED").replace("<<<BEGIN UNTRUSTED", "<<< BEGIN UNTRUSTED")
    return f"<<<BEGIN UNTRUSTED SOURCE TEXT\n{text}\n<<<END UNTRUSTED SOURCE TEXT"


def assess(c: dict, wd: Path) -> dict | None:
    tmpl = ASSESS_ANN if c["kind"] == "announcement" else ASSESS_PAPER
    sig = dict(c["signals"])
    if isinstance(sig.get("x"), dict):  # who shared it on X must never reach the post text
        sig["x"] = {"sharedByWatchedAccounts": len(sig["x"].get("handles") or [])}
    prompt = tmpl.format(wd=wd.as_posix(), source=c["source"], title=c["title"],
                         authors=", ".join(c.get("authors") or [])[:300],
                         abstract=(c.get("abstract") or "(none)")[:2500],
                         signals=json.dumps(sig))
    try:
        if knowledge is not None:
            pb = knowledge.public_block(c["title"])
            if pb:
                prompt += "\n\n## Public background (may be used)\n" + _fence_public(pb)
    except Exception:
        pass
    try:
        v = _run_agent(prompt, wd, "verdict.json")
        return v
    except Exception as e:
        print(f"    assess failed [{c['title'][:40]}]: {str(e)[:120]}")
        return None


def skeptic(c: dict, v: dict, wd: Path) -> dict:
    prompt = SKEPTIC.format(wd=wd.as_posix(), title=c["title"],
                            abstract=(c.get("abstract") or "")[:2500],
                            summary=v.get("summary", ""))
    try:
        return _run_agent(prompt, wd, "skeptic.json")
    except Exception as e:
        print(f"    skeptic failed: {str(e)[:120]}")
        return {"caseAgainst": "", "severity": "low", "stillWorthIt": True}


# ── Jev shadow scoring (opt-in: BLOG_JEV_SHADOW=1) ───────────────────────────
# The assessor and skeptic above already reduce to typed fields, and each one
# costs a headless claude-sonnet-5 run. Jev answers the same typed questions in
# ONE batched call. This is SHADOW mode: the answers ride alongside the Claude
# verdict for comparison and change no decision — _score, _recommended and the
# skeptic drop rule all still read the Claude fields. Jev earns the seat on real
# candidates first; the vendor's accuracy numbers are measured against their own
# model-derived reference, not human labels.
_JEV_SCALE = ["None", "Weak", "Fair", "Good", "Strong"]


_JEV_ANN_SCALE = ["Trivial", "Minor", "Notable", "Major", "Landmark"]


def _jev_specs(kind: str = "research") -> dict:
    """The rubric, per kind — mirroring ASSESS_PAPER vs ASSESS_ANN above.

    Backtesting 176 human-labelled candidates (Sai's own accepted/skipped calls)
    showed why this split is not cosmetic: scoring announcements on the PAPER
    rubric gave an AUC of 0.297 against his decisions versus 0.573 on research,
    and because announcements are ~88% accepted the mixed aggregate inverted to
    0.37 — worse than a coin flip purely from Simpson's paradox. A big-lab model
    release is thin *as a paper* and Jev scored it accordingly, while Sai posts
    nearly all of them.
    """
    if kind == "announcement":
        # ASSESS_ANN's contract: the source is the official lab, so authenticity
        # is GIVEN. Judge significance only — never evidence or rigour.
        return {
            "relevance":  {"type": "score", "criteria": _JEV_ANN_SCALE,
                           "instructions": "How much would a practitioner audience care "
                                           "that this shipped?"},
            "importance": {"type": "score", "criteria": _JEV_ANN_SCALE,
                           "instructions": "This is an OFFICIAL announcement from a major "
                                           "AI lab, so authenticity is GIVEN. Judge "
                                           "SIGNIFICANCE only: how big a deal is this "
                                           "release for people building with AI?"},
            "recommend":  {"type": "noul",
                           "instructions": "Is this a real, notable release worth an "
                                           "'info' post on a technical AI blog, as "
                                           "opposed to minor PR?"},
        }
    return {
        "relevance":  {"type": "score", "criteria": _JEV_SCALE,
                       "instructions": "Fit for a broad AI/ML practitioner audience."},
        "quality":    {"type": "score", "criteria": _JEV_SCALE,
                       "instructions": "Methodological soundness and evidence strength, "
                                       "as far as the abstract shows."},
        "importance": {"type": "score", "criteria": _JEV_SCALE,
                       "instructions": "Would this matter to builders — novelty and impact."},
        "novelty":    {"type": "score", "criteria": _JEV_SCALE,
                       "instructions": "How new is this relative to prior work."},
        "recommend":  {"type": "noul",
                       "instructions": "Is this worth a post on a HIGH-bar technical "
                                       "AI/ML blog? Most papers are incremental; default "
                                       "to skepticism."},
        "severity":   {"type": "choice",
                       "criteria": {"low": "the case against it is minor",
                                    "medium": "a real weakness a reader would notice",
                                    "high": "overclaiming, cherry-picked evaluation, or "
                                            "integrity concerns"},
                       "instructions": "How damning is the strongest case AGAINST "
                                       "featuring this?"},
        "stillWorthIt": {"type": "noul",
                         "instructions": "Even granting that weakness, is it still worth "
                                         "featuring?"},
    }


def _jev_ask(state: str, specs: dict, **kw):
    """Seam: jev_gate.ask. Returns {field: value} or None."""
    import jev_gate
    return jev_gate.ask(state, specs, **kw)


def jev_shadow(c: dict) -> None:
    """Attach Jev's typed answers at verdict['jev']. Never raises, never decides.

    verdict is persisted whole by write_recs, so the shadow lands in Firestore
    with the Claude verdict beside it — without that, an enabled run would pay
    for Jev and record nothing to compare."""
    if os.environ.get("BLOG_JEV_SHADOW", "").strip() in ("", "0"):
        return
    try:
        state = (f"title: {c.get('title','')}\n"
                 f"source: {c.get('source','')}\n"
                 f"abstract: {(c.get('abstract') or '(none)')[:2500]}")
        shadow = _jev_ask(state, _jev_specs(c.get("kind", "research")))
        if shadow:
            c["verdict"]["jev"] = shadow
    except Exception as e:
        print(f"    jev shadow skipped: {type(e).__name__}: {str(e)[:100]}")


JEV_LOG = GENDIR / "jev_shadow.jsonl"
_JEV_CLAUDE_FIELDS = ("relevance", "quality", "importance", "novelty",
                      "recommend", "confidence")


def jev_log(assessed: list[dict], selected: list[dict]) -> None:
    """Append one paired Claude-vs-Jev record per ASSESSED candidate.

    write_recs only persists the <= MAX_RECS candidates _select_final returns,
    but Jev is already called on every finalist inside gate() — up to
    PAPER_FINALISTS + ANN_FINALISTS (16) a run. Logging only the survivors threw
    away ~80% of a comparison already paid for, and the interesting rows are
    exactly the disagreements on candidates that did NOT make the cut.

    Records the skeptic fields too, because those run after assess() and are what
    the drop rule actually reads. An abstention (jev=None) is logged as such — a
    silent gap would look like agreement. Never raises."""
    if os.environ.get("BLOG_JEV_SHADOW", "").strip() in ("", "0"):
        return
    try:
        picked = {id(c) for c in selected}
        JEV_LOG.parent.mkdir(parents=True, exist_ok=True)
        with JEV_LOG.open("a") as fh:
            for c in assessed:
                v = c.get("verdict") or {}
                fh.write(json.dumps({
                    "ts": _now(),
                    "cid": _cid(c["source_id"]),
                    "title": c.get("title", "")[:200],
                    "source": c.get("source"),
                    "kind": c.get("kind"),
                    "selected": id(c) in picked,
                    "dropped_by_skeptic": bool(c.get("_drop")),
                    "claude": {k: v.get(k) for k in _JEV_CLAUDE_FIELDS if k in v}
                              | {"severity": (c.get("_skeptic") or {}).get("severity"),
                                 "stillWorthIt": (c.get("_skeptic") or {}).get("stillWorthIt")},
                    "jev": v.get("jev"),
                }) + "\n")
    except Exception as e:
        print(f"    jev log skipped: {type(e).__name__}: {str(e)[:100]}")


def _score(v: dict) -> float:
    return float(v.get("importance", 0)) * 0.6 + float(v.get("relevance", 0)) * 0.4


def _select_final(assessed: list[dict]) -> list[dict]:
    """Threshold-first DAILY FLOOR. If >= DAILY_FLOOR candidates cleared the bar
    (recommend:true and not skeptic-dropped), return the top MAX_RECS of them. Otherwise
    backfill with the highest-scoring sub-bar finalists up to DAILY_FLOOR, each flagged
    `verdict.belowBar=True`, so Sai always gets >= DAILY_FLOOR to review (he decides at
    review whether to post). Skeptic-dropped candidates are never surfaced."""
    pool = [c for c in assessed if not c.get("_drop")]
    cleared = sorted([c for c in pool if c.get("_recommended")],
                     key=lambda c: c["_score"], reverse=True)
    for c in cleared:
        c["verdict"]["belowBar"] = False
    if len(cleared) >= DAILY_FLOOR:
        return cleared[:MAX_RECS]
    chosen = list(cleared)
    for c in sorted([c for c in pool if not c.get("_recommended")],
                    key=lambda c: c["_score"], reverse=True):
        if len(chosen) >= DAILY_FLOOR:
            break
        c["verdict"]["belowBar"] = True
        chosen.append(c)
    chosen.sort(key=lambda c: c["_score"], reverse=True)
    return chosen


def gate(papers: list[dict], anns: list[dict]) -> list[dict]:
    # Assess every finalist and KEEP all valid verdicts (recommended or not), scored — so a
    # thin day can backfill the floor instead of returning nothing.
    assessed = []
    for c in papers + anns:
        wd = GENDIR / _cid(c["source_id"])
        v = assess(c, wd)
        if not v:
            continue
        c["verdict"] = {**v, "whyItMatters": v.get("summary", ""), "watchOut": ""}
        jev_shadow(c)          # advisory only; decides nothing below
        c["_score"] = _score(v)
        c["_recommended"] = bool(v.get("recommend"))
        assessed.append(c)
    # deep adversarial skeptic on the top BAR-CLEARING research candidates only
    cleared_research = sorted(
        [c for c in assessed if c.get("_recommended") and c["kind"] == "research"],
        key=lambda c: c["_score"], reverse=True)
    for c in cleared_research[:SKEPTIC_TOP]:
        sk = skeptic(c, c["verdict"], GENDIR / _cid(c["source_id"]))
        c["verdict"]["watchOut"] = sk.get("caseAgainst", "")
        c["_skeptic"] = sk        # off the verdict: not persisted, only compared
        if sk.get("severity") == "high" and not sk.get("stillWorthIt", True):
            c["_drop"] = True
            print(f"    skeptic dropped: {c['title'][:50]}")
    selected = _select_final(assessed)
    jev_log(assessed, selected)   # every assessed candidate, not just the survivors
    return selected


# ── write recommendations ─────────────────────────────────────────────────────
def write_recs(db, recs: list[dict], dry: bool, run: dict | None = None) -> None:
    now = _now()
    run = run or run_slot()
    for c in recs:
        doc = {
            "kind": c["kind"], "source": c["source"], "source_id": c["source_id"],
            "title": c["title"], "url": c["url"], "abstract": (c.get("abstract") or "")[:2000],
            "authors": c.get("authors") or [], "signals": c["signals"],
            "prefilterScore": c.get("prefilterScore"), "verdict": c["verdict"],
            "belowBar": bool(c["verdict"].get("belowBar")),
            "status": "recommended", "notified": False,
            "tgKey": _cid(c["source_id"]), "createdAt": now, "scoutRun": run,
        }
        tag = "floor pick (below bar)" if c["verdict"].get("belowBar") else "recommended"
        if dry:
            print(f"  [DRY] would surface ({tag}): {c['kind']} · {c['title'][:60]}  "
                  f"(imp {c['verdict'].get('importance')}, conf {c['verdict'].get('confidence')})")
            continue
        db.collection("researchCandidates").document(_cid(c["source_id"])).set(doc)
        print(f"  ✓ {tag}: {c['kind']} · {c['title'][:60]}")


def prune_scout(keep: int = int(os.environ.get("SCOUT_GEN_KEEP", "200"))) -> int:
    """Retention for .gen/scout/<cid>/ subdirs (keeps jev_shadow.jsonl and other files)."""
    try:
        if not GENDIR.exists():
            return 0
        dirs = sorted((d for d in GENDIR.iterdir() if d.is_dir()),
                      key=lambda d: d.stat().st_mtime, reverse=True)
        removed = 0
        for d in dirs[keep:]:
            subprocess.run(["rm", "-rf", str(d)], timeout=30)
            removed += 1
        return removed
    except Exception as e:
        print(f"scout prune skipped: {e}")
        return 0


# ── X (Twitter) signal source ─────────────────────────────────────────────────
_X_KEYS = ("status", "reason", "reads", "lookups", "posts", "links", "matched", "added",
           "dropped", "checked", "missing", "gap_h")


def add_x(cands: list[dict], persist: bool = True, skip: bool = False) -> dict:
    """Add X-linked articles to `cands` (and X signal to feed items they match).
    Returns the compact status stored on every pick as scoutRun.x. Never raises:
    with no token, or when X fails, the free feeds run exactly as before."""
    if skip or os.environ.get("SCOUT_X", "1").strip() == "0":
        return {"status": "off"}
    try:
        st = x_source.run(cands, X_STATE, persist=persist)
    except Exception as e:  # belt and braces: x_source.run already never raises
        st = {"status": "skipped", "reason": f"X reader error ({type(e).__name__})"}
    return {k: st[k] for k in _X_KEYS if k in st}


def x_summary(x: dict) -> str:
    if x.get("status") == "off":
        return "off (no token, or switched off)"
    if x.get("status") == "skipped":
        return f"skipped: {x.get('reason')}"
    out = (f"{x.get('status')}: {x.get('reads', 0)} posts read, {x.get('links', 0)} links, "
           f"{x.get('added', 0)} new, {x.get('matched', 0)} matched a feed item")
    return out + (f" ({x['reason']})" if x.get("reason") else "")


def x_accounts_check() -> int:
    """Look every watched handle up on X, pin its permanent id, print who it is."""
    tok = x_source.token()
    if not tok:
        print("X: no token (X_BEARER_TOKEN) found; nothing checked.")
        return 2
    state = x_source.load_state(X_STATE)
    try:
        found, missing = x_source.lookup_accounts(x_source.accounts(), tok)
    except x_source.XError as e:
        print(f"X: {e.reason}")
        return 1
    state.setdefault("accounts", {}).update(found)
    stamp = datetime.now().astimezone().isoformat()
    state["missing_at"] = {**{k: v for k, v in (state.get("missing_at") or {}).items()
                              if k not in found}, **{h.lower(): stamp for h in missing}}
    x_source.save_state(X_STATE, state)
    for h in x_source.accounts():
        a = found.get(h.lower())
        print(f"  @{h:<16} " + (f"{a['name']}  {'verified' if a['verified'] else 'NOT verified'}"
                                f"  id {a['id']}" if a else "NOT FOUND on X"))
    print(f"{len(found)} pinned, {len(missing)} missing")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-gate", action="store_true", help="prefilter only (debug)")
    ap.add_argument("--no-x", action="store_true", help="skip the X source this run")
    ap.add_argument("--x-accounts", action="store_true",
                    help="look up the watched X handles, pin their ids, print them (~$0.20)")
    args = ap.parse_args()
    if args.x_accounts:
        sys.exit(x_accounts_check())
    run = run_slot()  # taken at start: a long gate must not push the run out of its slot
    print(f"scout run: {run['at']} {run['tz']} ({'scheduled' if run['scheduled'] else 'manual'})")

    db = None if args.dry_run else _db()
    if args.dry_run:  # still need a db for dedup unless skipped
        try:
            db = _db()
        except Exception:
            filter_seen._skip_db = True

    print("discover…")
    cands = discover()
    print(f"  total unique: {len(cands)}")
    run["x"] = add_x(cands, persist=not args.dry_run, skip=args.no_x)
    print(f"  x: {x_summary(run['x'])} -> total {len(cands)}")
    cands = filter_seen(db, cands) if db else cands
    print(f"  after dedup: {len(cands)}")
    papers, anns = prefilter(cands)
    print(f"prefilter → {len(papers)} paper finalists, {len(anns)} announcement finalists")
    if args.no_gate:
        for c in (papers + anns):
            print(f"  {c['prefilterScore']:>5}  {c['kind'][:4]}  {c['title'][:70]}")
        return
    print("deep gate…")
    recs = gate(papers, anns)
    floor_n = sum(1 for c in recs if c["verdict"].get("belowBar"))
    print(f"→ {len(recs)} pick(s) for review "
          f"({len(recs) - floor_n} cleared the bar, {floor_n} floor backfill)")
    write_recs(db, recs, args.dry_run, run)
    if not args.dry_run:
        # n_recommendations == 0 with exit 0 is the silent-failure shape the
        # factory could not see before: record it explicitly.
        heartbeat.write(heartbeat.SCOUT_FILE, {
            "last_run_at": heartbeat.now_iso(), "n_candidates": len(cands),
            "n_finalists": len(papers) + len(anns), "n_recommendations": len(recs),
            "n_below_bar": floor_n, "x_status": run["x"].get("status"),
            "x_reads": run["x"].get("reads", 0)})
        prune_scout()
    print("done.")


if __name__ == "__main__":
    main()
