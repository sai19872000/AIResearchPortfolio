#!/usr/bin/env python3
"""x_source.py — X (Twitter) as a SIGNAL source for the research scout.

X never becomes the thing we blog about. A watched account's post only matters for
the LINK it carries: the scout follows that link to the original article (lab blog,
paper, changelog, product page) and the ARTICLE becomes the candidate. The blog post is
written from, and cites, that article. The tweet is never cited, quoted or stored.

  * Reads X's own API v2 (pay-as-you-go, billed per post read). No browser, no scraping.
  * Token: X_BEARER_TOKEN from the environment, else that ONE key read from
    ~/.auracle/secrets.env (the scout unit does not load the whole secrets file, and the
    token is never put into os.environ, so the gate's claude sessions never inherit it).
  * No token -> X is skipped silently and the free feeds run as before.
  * Any X failure (token revoked, credit used up, spend cap, outage) -> X is skipped for
    this run with a one-line reason; the free feeds carry on. The next good run catches up,
    never more than LOOKBACK_H hours back.
  * Stored locally (GENDIR/x_state.json): pinned account ids, the last good run time,
    and post ids seen in the last RETAIN_DAYS days. Never post text.
  * Spend guard: at most DAILY_READ_CAP posts read per run; Sai's monthly cap at X is
    the hard stop.

Pure helpers (classify, normalize, select) are module-level so tests run offline.
"""
from __future__ import annotations
import html, ipaddress, json, os, re, socket, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = os.environ.get("X_API_BASE", "https://api.x.com/2")
UA = {"User-Agent": "Mozilla/5.0 saiteja-research-scout"}
SECRETS_FILE = Path(os.environ.get("SCOUT_SECRETS_FILE",
                                   str(Path.home() / ".auracle" / "secrets.env")))
LOOKBACK_H = float(os.environ.get("SCOUT_X_LOOKBACK_H", "48"))
DAILY_READ_CAP = int(os.environ.get("SCOUT_X_DAILY_CAP", "250"))
RETAIN_DAYS = int(os.environ.get("SCOUT_X_RETAIN_DAYS", "30"))
MISSING_RECHECK_DAYS = 7  # a handle X does not know is looked up again only weekly
MAX_LINKS = int(os.environ.get("SCOUT_X_MAX_LINKS", "40"))  # pages fetched per run
# Wall-clock budget for following links, so X can never push the run past its unit timeout.
FOLLOW_BUDGET_S = float(os.environ.get("SCOUT_X_FOLLOW_BUDGET_S", "300"))

# The 20 approved accounts (decision card 20261210_180953): Sai's original 7, then the 13
# additions. LAB accounts often put the link in a reply to their own post, so their
# self-replies are read; people's replies are skipped (they reply a lot; reads are billed).
APPROVED_ACCOUNTS = ["sundarpichai", "demishassabis", "sama", "GoogleDeepMind", "googledevs",
                     "OpenAIDevs", "OpenAI",
                     "koraykv", "OfficialLoganK", "GoogleAIStudio", "gdb", "AnthropicAI",
                     "claudeai", "huggingface", "AIatMeta", "MistralAI", "Alibaba_Qwen",
                     "deepseek_ai", "NVIDIAAI", "simonw"]
PEOPLE_ACCOUNTS = {"sundarpichai", "demishassabis", "sama", "koraykv", "officiallogank",
                   "gdb", "simonw"}


def accounts() -> list[str]:
    """SCOUT_X_ACCOUNTS (comma list) overrides; default = the 20 approved handles."""
    env = os.environ.get("SCOUT_X_ACCOUNTS", "").strip()
    if env:
        return [h.strip().lstrip("@") for h in env.split(",") if h.strip()]
    return list(APPROVED_ACCOUNTS)


def is_lab(handle: str) -> bool:
    """Every watched account that is not a person is a lab/product account."""
    return handle.lower() not in PEOPLE_ACCOUNTS


# ── link classification ───────────────────────────────────────────────────────
# Lab-owned pages: the original source. A blocked fetch here still keeps the pick
# (title from X's link card or the URL slug), like the anthropic/meta scrapers do.
PRIMARY_DOMAINS = (
    "openai.com", "anthropic.com", "claude.com", "claude.ai", "blog.google", "deepmind.google",
    "ai.google.dev", "developers.googleblog.com", "developers.google.com", "cloud.google.com",
    "research.google", "googleblog.com", "ai.meta.com", "llama.com", "about.fb.com",
    "mistral.ai", "huggingface.co", "nvidia.com", "qwenlm.github.io", "qwen.ai",
    "alibabacloud.com", "deepseek.com", "github.com", "arxiv.org", "microsoft.com", "x.ai",
)
# News and commentary: not the original. Look inside for the lab's own page; if there is
# none, the pick is kept but marked "secondary source" on the card.
SECONDARY_DOMAINS = (
    "techcrunch.com", "theverge.com", "venturebeat.com", "reuters.com", "bloomberg.com",
    "cnbc.com", "wired.com", "arstechnica.com", "the-decoder.com", "theinformation.com",
    "ft.com", "wsj.com", "nytimes.com", "axios.com", "businessinsider.com", "zdnet.com",
    "engadget.com", "semafor.com", "fortune.com", "forbes.com", "cnn.com", "bbc.com",
    "bbc.co.uk", "theguardian.com", "techradar.com", "tomshardware.com", "siliconangle.com",
    "marktechpost.com", "simonwillison.net", "substack.com", "medium.com",
)
# Not articles: social posts, video, images. Skipped outright.
SKIP_DOMAINS = (
    "x.com", "twitter.com", "t.co", "youtube.com", "youtu.be", "instagram.com",
    "linkedin.com", "threads.net", "bsky.app", "tiktok.com", "facebook.com", "discord.gg",
    "discord.com", "pic.twitter.com", "lnkd.in",
)
_TRACKING = re.compile(r"^(utm_|ref$|ref_|src$|source$|s$|t$|fbclid$|gclid$|mc_)")
_ARXIV = re.compile(r"(?:arxiv\.org/(?:abs|pdf|html)|huggingface\.co/papers)/(\d{4}\.\d{4,5})")


def host(url: str) -> str:
    h = (urllib.parse.urlsplit(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _in(h: str, domains) -> bool:
    return any(h == d or h.endswith("." + d) for d in domains)


def link_class(url: str) -> str:
    """'skip' | 'arxiv' | 'primary' | 'secondary' | 'other'."""
    h = host(url)
    if not h or _in(h, SKIP_DOMAINS):
        return "skip"
    if _ARXIV.search(url):
        return "arxiv"
    if _in(h, PRIMARY_DOMAINS):
        return "primary"
    if _in(h, SECONDARY_DOMAINS):
        return "secondary"
    return "other"


def arxiv_id(url: str) -> str | None:
    m = _ARXIV.search(url or "")
    return m.group(1) if m else None


def norm_url(url: str) -> str:
    """Canonical key for matching the same article across X and the feeds."""
    aid = arxiv_id(url)
    if aid:
        return f"arxiv:{aid}"
    p = urllib.parse.urlsplit((url or "").strip())
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not _TRACKING.match(k.lower())]
    path = re.sub(r"/+$", "", p.path) or "/"
    return urllib.parse.urlunsplit(("https", host(url), path, urllib.parse.urlencode(q), ""))


def cand_key(c: dict) -> str:
    """The matching key of an existing feed candidate."""
    sid = c.get("source_id") or ""
    if sid.startswith("arxiv:"):
        return sid
    return norm_url(c.get("url") or sid)


# ── token + state ─────────────────────────────────────────────────────────────
def token() -> str:
    t = os.environ.get("X_BEARER_TOKEN", "").strip()
    if t:
        return t
    try:
        for line in SECRETS_FILE.read_text().splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k.strip().removeprefix("export ").strip() == "X_BEARER_TOKEN":
                return v.strip().strip("'\"")
    except OSError:
        pass
    return ""


def load_state(path: Path) -> dict:
    try:
        s = json.loads(path.read_text())
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, path)


def prune_seen(state: dict, now: datetime) -> int:
    """Drop post ids older than RETAIN_DAYS. Returns how many were removed."""
    seen = state.get("seen") or {}
    cut = (now - timedelta(days=RETAIN_DAYS)).isoformat()
    keep = {k: v for k, v in seen.items() if isinstance(v, str) and v >= cut}
    state["seen"] = keep
    return len(seen) - len(keep)


_TWEPOCH_MS = 1288834974657


def id_time(tid) -> datetime | None:
    """When a post id was minted (X ids carry their creation time)."""
    try:
        return datetime.fromtimestamp(((int(tid) >> 22) + _TWEPOCH_MS) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _when(s) -> datetime | None:
    try:
        t = datetime.fromisoformat(s)
        return t if t.tzinfo else None
    except (TypeError, ValueError):
        return None


# ── X API ─────────────────────────────────────────────────────────────────────
class XError(Exception):
    """A failure that ends X for this run. `reason` is what the card shows Sai."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def reason_for(code: int, body: str) -> str:
    b = (body or "").lower()
    if code == 402 or "credit" in b:
        return "X credit is used up"
    if "usagecap" in b or "usage cap" in b or "spend" in b:
        return "the monthly X spending limit was reached"
    if code == 401:
        return "the X token was rejected (revoked or mistyped)"
    if code == 403:
        return "X refused access for this app"
    if code == 429:
        return "X rate limit reached"
    if code >= 500:
        return f"X was down (HTTP {code})"
    return f"X returned HTTP {code}"


def _x_get(path: str, params: dict, tok: str, timeout: int = 25) -> dict:
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={**UA, "Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        raise XError(reason_for(e.code, e.read(2000).decode("utf-8", "ignore"))) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise XError(f"X could not be reached ({type(e).__name__})") from None
    except ValueError:
        raise XError("X sent an unreadable reply") from None


def lookup_accounts(handles: list[str], tok: str, get=_x_get) -> tuple[dict, list[str]]:
    """Resolve handles to permanent ids. Returns ({handle_lower: {...}}, missing)."""
    found, missing = {}, []
    for i in range(0, len(handles), 100):
        chunk = handles[i:i + 100]
        r = get("/users/by", {"usernames": ",".join(chunk),
                              "user.fields": "name,verified,verified_type,protected"}, tok)
        got = {u["username"].lower(): u for u in (r.get("data") or []) if u.get("username")}
        for h in chunk:
            u = got.get(h.lower())
            if not u:
                missing.append(h)
                continue
            found[h.lower()] = {"id": str(u["id"]), "handle": u["username"],
                                "name": u.get("name") or "",
                                "verified": bool(u.get("verified")) or bool(u.get("verified_type")
                                                                             not in (None, "none")),
                                "protected": bool(u.get("protected"))}
    return found, missing


def post_links(t: dict, quoted: dict) -> list[str]:
    """External links of one post; a post that quotes another uses the quoted post's
    links when it has none of its own. Post text is never read."""
    def ext(tw):
        out = []
        for u in ((tw or {}).get("entities") or {}).get("urls") or []:
            url = u.get("unwound_url") or u.get("expanded_url") or ""
            if url and link_class(url) != "skip" and url not in out:
                out.append(url)
        return out
    links = ext(t)
    if not links:
        for ref in t.get("referenced_tweets") or []:
            if ref.get("type") == "quoted":
                links = ext(quoted.get(str(ref.get("id"))))
                if links:
                    break
    return links[:2]


def link_meta(t: dict, quoted: dict) -> dict:
    """X's own link-card title/description for each link (page metadata, not post text)."""
    meta = {}
    for tw in [t] + [quoted.get(str(r.get("id"))) for r in t.get("referenced_tweets") or []]:
        for u in ((tw or {}).get("entities") or {}).get("urls") or []:
            url = u.get("unwound_url") or u.get("expanded_url") or ""
            if url and (u.get("title") or u.get("description")):
                meta[url] = {"title": u.get("title") or "", "description": u.get("description") or ""}
    return meta


def keep_post(t: dict, lab: bool) -> bool:
    """Reposts never; replies only when a lab account replies to itself."""
    if any(r.get("type") == "retweeted" for r in t.get("referenced_tweets") or []):
        return False
    to = t.get("in_reply_to_user_id")
    if to and (not lab or str(to) != str(t.get("author_id"))):
        return False
    return True


def collect(state: dict, tok: str, now: datetime | None = None, get=_x_get,
            handles: list[str] | None = None) -> tuple[dict, dict]:
    """Read new posts from the watched accounts. Returns (links, status).

    links: {url: {"handles": [..], "meta": {title, description}}}.
    status: {"status": "ok"|"partial", "reads": n, ...}; raises XError (with .status) when
    X fails before anything was read.

    Each account keeps its own cursor (the newest post id read), sent to X as since_id, so
    nothing already bought is bought again. Accounts read longest ago go first, so a run cut
    short by the read cap is finished by the next one. With no fresh cursor the window starts
    at the account's last full read, never more than LOOKBACK_H back (status gap_h names an
    older gap that was skipped). Mutates `state`."""
    now = now or datetime.now(timezone.utc)
    handles = handles or accounts()
    prune_seen(state, now)
    pinned = state.setdefault("accounts", {})
    missing_at = state.setdefault("missing_at", {})
    status: dict = {"status": "ok", "reads": 0, "lookups": 0, "posts": 0, "accounts": len(handles)}
    recheck = (now - timedelta(days=MISSING_RECHECK_DAYS)).isoformat()
    todo = [h for h in handles
            if h.lower() not in pinned and (missing_at.get(h.lower()) or "") < recheck]
    if todo:  # first run (or a new handle): pin by permanent id, show Sai the list once
        try:
            found, missing = lookup_accounts(todo, tok, get)
        except XError as e:
            e.status = status
            raise
        status["lookups"] = len(todo)
        pinned.update(found)
        for h in found:
            missing_at.pop(h, None)
        for h in missing:
            missing_at[h.lower()] = now.isoformat()
        status["checked"] = [{"h": v["handle"], "name": v["name"], "verified": v["verified"]}
                             for v in found.values()]
        if missing:
            status["missing"] = missing
    cursors = state.setdefault("cursor", {})
    read_at = state.setdefault("read_at", {})
    floor = now - timedelta(hours=LOOKBACK_H)
    seen = state.setdefault("seen", {})
    links: dict[str, dict] = {}
    accts = [pinned[h.lower()] for h in handles if h.lower() in pinned]
    accts.sort(key=lambda a: read_at.get(a["id"]) or "")  # never read / read longest ago first
    gap_h = 0.0
    stop = False
    for acct in accts:
        if status["reads"] >= DAILY_READ_CAP:
            status["status"] = "partial"
            status["reason"] = f"daily read cap ({DAILY_READ_CAP}) reached"
            break
        lab = is_lab(acct["handle"])
        params = {"max_results": 100,
                  "exclude": "retweets" if lab else "retweets,replies",
                  "tweet.fields": "created_at,entities,referenced_tweets,in_reply_to_user_id,author_id",
                  "expansions": "referenced_tweets.id"}
        cur, last = cursors.get(acct["id"]), _when(read_at.get(acct["id"]))
        if cur and (id_time(cur) or floor) > floor:
            params["since_id"] = cur
        else:
            if last and last < floor:
                gap_h = max(gap_h, (floor - last).total_seconds() / 3600)
            params["start_time"] = max(last or floor, floor).strftime("%Y-%m-%dT%H:%M:%SZ")
        newest, complete, token_next = None, False, None
        while True:
            if token_next:
                params["pagination_token"] = token_next
            try:
                r = get(f"/users/{acct['id']}/tweets", params, tok)
            except XError as e:
                if status["reads"] == 0 and not links:
                    e.status = status
                    raise
                status["status"] = "partial"
                status["reason"] = e.reason
                stop = True
                break
            meta = r.get("meta") or {}
            newest = newest or meta.get("newest_id")  # pages run newest first
            data = r.get("data") or []
            quoted = {str(q["id"]): q for q in (r.get("includes") or {}).get("tweets") or []}
            status["reads"] += len(data) + len(quoted)
            for t in data:
                tid = str(t.get("id"))
                if tid in seen:
                    continue
                seen[tid] = now.isoformat()
                if not keep_post(t, lab):
                    continue
                status["posts"] += 1
                lmeta = link_meta(t, quoted)
                for url in post_links(t, quoted):
                    e = links.setdefault(url, {"handles": [], "meta": lmeta.get(url) or {}})
                    if acct["handle"] not in e["handles"]:
                        e["handles"].append(acct["handle"])
            token_next = meta.get("next_token")
            if not token_next:
                complete = True
                break
            if status["reads"] >= DAILY_READ_CAP:
                break
        if complete:  # only a fully read account moves its cursor
            if newest:
                cursors[acct["id"]] = str(newest)
            read_at[acct["id"]] = now.isoformat()
        if stop:
            break
    if status["status"] == "ok":
        state["last_ok"] = now.isoformat()
    if gap_h >= 1:
        status["gap_h"] = round(gap_h)
    status["links"] = len(links)
    return links, status


# ── follow the link to the original article ───────────────────────────────────
_CHALLENGE = ("just a moment...", "cf-chl", "verifying you are human", "enable javascript and cookies")
_LOGIN = re.compile(r"/(login|signin|sign-in|sign_in|auth|session|subscribe)(/|$)", re.I)


def public_url(url: str, resolver=socket.getaddrinfo) -> bool:
    """Only http(s) to public internet addresses. Links come from posts and from pages,
    and the scout runs on the home server: never let one reach localhost, the LAN or a
    cloud metadata address (checked again on every redirect)."""
    p = urllib.parse.urlsplit(url or "")
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        infos = resolver(p.hostname, p.port or (443 if p.scheme == "https" else 80),
                         proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError, ValueError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            return False
    return bool(infos)


class _PublicOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(newurl):
            raise urllib.error.URLError("redirect to a non-public address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_PublicOnly)


BLOCKED = "blocked"


def fetch_page(url: str, timeout: int = 20):
    """(final_url, html); BLOCKED for a bot wall (HTTP 403/429/503 or a challenge page);
    None when the page cannot be opened as an article (dead link, DNS or connection
    failure, a redirect to a login page, not HTML)."""
    if not public_url(url):
        return None
    try:
        req = urllib.request.Request(url, headers={**UA, "Accept": "text/html,*/*"})
        with _OPENER.open(req, timeout=timeout) as r:
            final = r.geturl()
            ctype = r.headers.get("Content-Type", "")
            body = r.read(1_500_000).decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return BLOCKED if e.code in (403, 429, 503) else None
    except Exception:
        return None
    if _LOGIN.search(urllib.parse.urlsplit(final).path):
        return None
    if any(m in body[:20000].lower() for m in _CHALLENGE):
        return BLOCKED
    if "html" not in ctype.lower() and not body.lstrip().startswith("<"):
        return None
    return final, body


# Page parsing is linear: every pattern is bounded and only the head of the page is read
# for metadata, so a hostile or huge page cannot stall the morning run.
_HEAD = 262_144
_TAG = {t: re.compile(rf"<{t}\b[^>]{{0,2000}}>", re.I) for t in ("meta", "link")}
_ATTR = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]{0,60})\s*=\s*(?:"([^"]{0,2000})"|'([^']{0,2000})')""")
_TITLE = re.compile(r"<title\b[^>]{0,500}>([^<]{0,1000})</title", re.I)


def _attrs(tag: str) -> dict:
    return {m.group(1).lower(): m.group(2) if m.group(2) is not None else m.group(3)
            for m in _ATTR.finditer(tag)}


def _meta(body: str, *names: str) -> str:
    found = {}
    for m in _TAG["meta"].finditer(body[:_HEAD]):
        a = _attrs(m.group(0))
        key = (a.get("property") or a.get("name") or "").lower()
        if key and key not in found and (a.get("content") or "").strip():
            found[key] = a["content"]
    for n in names:
        if found.get(n):
            return html.unescape(found[n]).strip()
    return ""


def _canonical(body: str) -> str:
    for m in _TAG["link"].finditer(body[:_HEAD]):
        a = _attrs(m.group(0))
        if "canonical" in (a.get("rel") or "").lower().split() and a.get("href"):
            return a["href"]
    return ""


def page_info(final: str, body: str) -> dict:
    title = _meta(body, "og:title", "twitter:title")
    if not title:
        m = _TITLE.search(body[:_HEAD])
        title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
    desc = _meta(body, "og:description", "description", "twitter:description")
    canon = _canonical(body) or _meta(body, "og:url")
    url = canon if canon.startswith("http") and host(canon) == host(final) else final
    return {"url": url, "title": title[:300], "abstract": desc[:1200]}


_PROFILE_HOSTS = ("github.com", "huggingface.co")
_GENERIC = re.compile(r"^/?(|index\.html?|about|careers|jobs|news|blog|research|login|signup|pricing|"
                      r"privacy|terms|legal|contact|company|products?)/?$", re.I)


def original_link(body: str, page_host: str) -> str | None:
    """In a news/commentary page, the first link (document order) into a lab's own page
    or a paper; navigation and home links are ignored. Reads the <article> when the page
    has one, so header/footer links do not win."""
    low = body.lower()
    i = low.find("<article")
    j = low.find("</article>", i) if i >= 0 else -1
    scope = body[i:j] if 0 <= i < j else body
    for m in re.finditer(r'href=["\'](https?://[^"\'#\s]{1,2000})', scope):
        u = html.unescape(m.group(1))
        h = host(u)
        if not h or h == page_host:
            continue
        cls = link_class(u)
        if cls == "arxiv":
            return u
        path = urllib.parse.urlsplit(u).path
        if cls != "primary" or _GENERIC.match(path):
            continue
        if _in(h, _PROFILE_HOSTS) and len([p for p in path.split("/") if p]) < 2:
            continue  # github.com/<user>, huggingface.co/<org>: a profile, not an article
        return u
    return None


def _slug_title(url: str) -> str:
    seg = [s for s in urllib.parse.urlsplit(url).path.split("/") if s]
    return (seg[-1] if seg else host(url)).replace("-", " ").replace("_", " ").title()[:200]


def resolve(url: str, meta: dict | None = None, fetch=fetch_page, arxiv=None,
            _depth: int = 0) -> dict | None:
    """Follow one X link to the article it points at. Returns a candidate stub
    {kind, source_id, url, title, abstract, authors, secondary} or None (dropped).
    At most one hop from a news page to the lab page inside it."""
    meta = meta or {}
    aid = arxiv_id(url)
    if aid:
        return _arxiv_stub(aid, arxiv)
    got = fetch(url)
    if not isinstance(got, tuple):
        # A lab's own page behind a bot wall (openai.com answers scripts with a challenge)
        # still names a real article: keep it, titled from X's link card or the URL. A dead
        # link, a login wall or anything else that cannot be opened is dropped.
        if got == BLOCKED and link_class(url) == "primary" and (meta.get("title") or _slug_title(url)):
            return {"kind": "announcement", "source_id": norm_url(url), "url": url,
                    "title": meta.get("title") or _slug_title(url),
                    "abstract": (meta.get("description") or "")[:1200], "authors": [],
                    "secondary": False}
        return None
    final, body = got
    aid = arxiv_id(final)
    if aid:
        return _arxiv_stub(aid, arxiv)
    cls = link_class(final)
    if cls == "skip":
        return None
    secondary = cls == "secondary"
    if secondary and _depth == 0:  # a news story or commentary: find the lab's own page inside it
        orig = original_link(body, host(final))
        inner = resolve(orig, None, fetch, arxiv, _depth=1) if orig else None
        if inner:
            return inner
    info = page_info(final, body)
    if not info["title"]:
        if secondary:
            return None
        info["title"] = meta.get("title") or _slug_title(final)
    if not info["abstract"]:
        info["abstract"] = (meta.get("description") or "")[:1200]
    return {"kind": "announcement", "source_id": norm_url(info["url"]), **info,
            "authors": [], "secondary": secondary}


def _arxiv_stub(aid: str, arxiv=None) -> dict | None:
    info = (arxiv or arxiv_lookup)(aid)
    if not info:
        return None
    return {"kind": "research", "source_id": f"arxiv:{aid}", "url": f"https://arxiv.org/abs/{aid}",
            "title": info["title"], "abstract": info["abstract"], "authors": info["authors"],
            "secondary": False}


def arxiv_lookup(aid: str) -> dict | None:
    from xml.etree import ElementTree as ET
    try:
        req = urllib.request.Request(f"https://export.arxiv.org/api/query?id_list={aid}", headers=UA)
        with urllib.request.urlopen(req, timeout=25) as r:
            root = ET.fromstring(r.read())
    except Exception:
        return None
    ns = {"a": "http://www.w3.org/2005/Atom"}
    e = root.find("a:entry", ns)
    if e is None:
        return None
    title = re.sub(r"\s+", " ", e.findtext("a:title", "", ns) or "").strip()
    if not title or title.lower() == "error":
        return None
    return {"title": title,
            "abstract": re.sub(r"\s+", " ", e.findtext("a:summary", "", ns) or "").strip(),
            "authors": [a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)][:8]}


# ── merge into the scout's candidate list ─────────────────────────────────────
def _title_key(title) -> str:
    """Same article under two URLs: match on the title (long titles only, so a generic
    'Blog' or 'News' page title never merges two different picks)."""
    k = re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")[:70]
    return k if len(k) >= 16 else ""

def merge(cands: list[dict], links: dict, resolve_fn=resolve, max_links: int = MAX_LINKS,
          budget_s: float | None = None, clock=time.monotonic) -> dict:
    """Attach X signal to matching feed candidates; add new candidates for articles the
    feeds did not have. signals.x = {"handles": [...], "secondary": bool}. Mutates
    `cands`. Returns counts."""
    by_key = {cand_key(c): c for c in cands}
    by_title = {_title_key(c.get("title")): c for c in cands if _title_key(c.get("title"))}
    stats = {"matched": 0, "added": 0, "dropped": 0, "fetched": 0}

    def attach(c, handles, secondary=False):
        x = c["signals"].setdefault("x", {"handles": [], "secondary": False})
        for h in handles:
            if h not in x["handles"]:
                x["handles"].append(h)
        x["secondary"] = bool(x.get("secondary") or secondary)

    # most-shared links first, so the fetch budget goes to the strongest signal
    ordered = sorted(links.items(), key=lambda kv: len(kv[1]["handles"]), reverse=True)
    deadline = clock() + (FOLLOW_BUDGET_S if budget_s is None else budget_s)
    for url, info in ordered:
        hit = by_key.get(norm_url(url))
        if hit:
            attach(hit, info["handles"])
            stats["matched"] += 1
            continue
        if stats["fetched"] >= max_links or clock() >= deadline:
            stats["dropped"] += 1
            continue
        stats["fetched"] += 1
        stub = resolve_fn(url, info.get("meta"))
        if not stub:
            stats["dropped"] += 1
            continue
        key = stub["source_id"] if stub["source_id"].startswith("arxiv:") else norm_url(stub["url"])
        hit = by_key.get(key) or by_title.get(_title_key(stub.get("title")))
        if hit:
            attach(hit, info["handles"], stub.get("secondary"))
            stats["matched"] += 1
            continue
        c = {"kind": stub["kind"], "source": "x", "source_id": stub["source_id"],
             "title": stub["title"], "url": stub["url"], "abstract": stub.get("abstract") or "",
             "authors": stub.get("authors") or [], "signals": {}}
        attach(c, info["handles"], stub.get("secondary"))
        cands.append(c)
        by_key[key] = c
        if _title_key(c["title"]):
            by_title[_title_key(c["title"])] = c
        stats["added"] += 1
    return stats


def run(cands: list[dict], state_path: Path, now: datetime | None = None, get=_x_get,
        resolve_fn=resolve, persist: bool = True) -> dict:
    """The scout's single entry point. Never raises. Returns the run's X status, which
    rides on every pick (scoutRun.x) so the morning card can say if X was skipped.
    persist=False (a dry run) reads X for real but records nothing, so the next real
    run still sees the same posts."""
    save = save_state if persist else (lambda *a, **k: None)
    tok = token()
    if not tok:
        return {"status": "off"}
    state = load_state(state_path)
    try:
        links, status = collect(state, tok, now, get)
    except XError as e:
        save(state_path, state)  # keep pinned ids / pruned seen ids
        first = {k: v for k, v in (getattr(e, "status", None) or {}).items()
                 if k in ("checked", "missing")}  # the first run's account list still shows
        return {"status": "skipped", "reason": e.reason, **first}
    except Exception as e:  # never let X take the free feeds down
        return {"status": "skipped", "reason": f"X reader error ({type(e).__name__})"}
    try:
        status.update(merge(cands, links, resolve_fn))
    except Exception as e:
        status.update({"status": "partial", "reason": f"link follow error ({type(e).__name__})"})
    save(state_path, state)
    return status
