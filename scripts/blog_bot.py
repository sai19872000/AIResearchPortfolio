#!/usr/bin/env python3
"""blog_bot.py — @Bloggersaibot, a Telegram front-end to the saiteja.ai blog
pipeline. Long-polls Telegram; shares Firestore (the queue + posts) with the
website /admin and the watcher.

Flow: DM an idea (+ URLs / PDFs) -> a blogGenRequest in the same queue -> the
watcher writes the draft -> the bot DMs you the draft (infographic + caption +
preview link) with Publish / Reject -> Publish marks it published (blog live +
the watcher auto-posts LinkedIn). Approving in the website keeps the bot in sync.

Scout picks are ONE tap: each recommendation is drafted straight away (no
"Draft this" card), so the only card Sai sees is the finished draft with
Publish / Reject. If a draft fails, a card offers Try again / Skip.
SCOUT_AUTO_DRAFT=0 restores the old two-tap flow (Draft this, then Publish).

One card per morning (SCOUT_DIGEST, default on): a scout run's drafts are held until
every pick from that run is drafted, then sent together as ONE card headed by the run's
date and time, with Publish / Reject buttons per draft. A draft that is still not ready
SCOUT_DIGEST_WAIT_MIN minutes after the run is left out and arrives on its own card
later. SCOUT_DIGEST=0 restores one card per draft.

Locked to one chat id. Token + chat id + the preview HMAC secret come from
Secret Manager. Run as a local systemd --user service.
"""
from __future__ import annotations
import hashlib, hmac, html, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
from datetime import datetime
from pathlib import Path

try:
    import knowledge
except Exception:
    knowledge = None

os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
PROJECT = os.environ.get("FIRESTORE_PROJECT_ID", "auracle-prod-311")
DATABASE = os.environ.get("FIRESTORE_DATABASE_ID", "saiteja-site")
ROOT = Path(__file__).resolve().parent.parent
SITE = os.environ.get("SITE_BASE_URL", "https://saiteja.ai")
URL_RE = re.compile(r"https?://[^\s)>\]]+")
# One-tap scout flow: draft every recommendation without asking first.
AUTO_DRAFT = os.environ.get("SCOUT_AUTO_DRAFT", "1").strip() != "0"
# One combined card per scout run (only meaningful in the one-tap flow).
DIGEST = AUTO_DRAFT and os.environ.get("SCOUT_DIGEST", "1").strip() != "0"
DIGEST_WAIT_MIN = float(os.environ.get("SCOUT_DIGEST_WAIT_MIN", "150"))


def _secret(name: str) -> str:
    r = subprocess.run(["gcloud", "secrets", "versions", "access", "latest",
                        f"--secret={name}", f"--project={PROJECT}"],
                       capture_output=True, text=True, timeout=25)
    if r.returncode != 0 or not r.stdout.strip():
        sys.exit(f"missing Secret Manager secret '{name}'")
    return r.stdout.strip()


TOKEN = _secret("bloggersaibot-token")
CHAT_ID = int(_secret("bloggersaibot-chat-id"))
PREVIEW_SECRET = _secret("saiteja-admin-session-secret")
TG = f"https://api.telegram.org/bot{TOKEN}"


def _db():
    from google.cloud import firestore
    return firestore.Client(project=PROJECT, database=DATABASE)


def _where_eq(coll, field: str, value):
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        return coll.where(filter=FieldFilter(field, "==", value))
    except ImportError:
        return coll.where(field, "==", value)


# ---- Telegram API -------------------------------------------------------
def tg(method: str, **params):
    data = json.dumps(params).encode()
    req = urllib.request.Request(f"{TG}/{method}", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=70) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": e.read().decode("utf-8", "ignore")[:200]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def send(text: str, **kw):
    return tg("sendMessage", chat_id=CHAT_ID, text=text, parse_mode="HTML",
              disable_web_page_preview=True, **kw)


def kbd(slug: str):
    k = tgkey(slug)
    return {"inline_keyboard": [[{"text": "✅ Publish", "callback_data": f"p:{k}"},
                                 {"text": "🗑 Reject", "callback_data": f"r:{k}"}]]}


def tgkey(slug: str) -> str:
    return hashlib.sha1(slug.encode()).hexdigest()[:12]


def preview_url(slug: str) -> str:
    tok = hmac.new(PREVIEW_SECRET.encode(), slug.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{SITE}/preview/{slug}?t={tok}"


def _now() -> str:
    return subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%S.000Z"], capture_output=True, text=True).stdout.strip()


# ---- intake -------------------------------------------------------------
def create_request(topic: str, urls=None, refs=None, db=None) -> str:
    now = _now()
    ref = (db or _db()).collection("blogGenRequests").add({
        "topic": topic.strip(), "angle": None,
        "referenceUrls": urls or [], "references": refs or [], "options": {},
        "status": "queued", "error": None, "resultSlug": None,
        "createdAt": now, "updatedAt": now, "source": "telegram",
    })
    return ref[1].id


def extract_pdf_text(file_bytes: bytes) -> str:
    try:
        import io, pypdf
        rd = pypdf.PdfReader(io.BytesIO(file_bytes))
        return "\n".join((p.extract_text() or "") for p in rd.pages)[:60000]
    except Exception as e:
        return f"[could not read pdf: {e}]"


def handle_document(msg: dict, db=None):
    doc = msg["document"]
    name = doc.get("file_name", "upload.pdf")
    if not (doc.get("mime_type", "").endswith("pdf") or name.lower().endswith(".pdf")):
        send("I can read PDF references for now. Send a PDF, or just type the idea.")
        return
    fi = tg("getFile", file_id=doc["file_id"])
    path = (fi.get("result") or {}).get("file_path")
    if not path:
        send("Couldn't fetch that file, sorry. Try again?")
        return
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=60) as r:
        data = r.read()
    text = extract_pdf_text(data)
    topic = (msg.get("caption") or f"A post drawing on the attached document: {name}").strip()
    rid = create_request(topic, urls=URL_RE.findall(msg.get("caption", "")),
                         refs=[{"title": name, "url": None, "text": text}], db=db)
    send(f"📥 Queued — writing a draft from <b>{html.escape(name)}</b>. I'll send it for approval when it's ready.")


def handle_message(msg: dict, db=None):
    text = (msg.get("text") or "").strip()
    if msg.get("document"):
        return handle_document(msg, db=db)
    if not text:
        return
    # A reply to a draft/published card = "rewrite this caption", not a new idea.
    reply = msg.get("reply_to_message")
    if reply and not text.startswith("/") and handle_caption_edit(reply, text, db=db):
        return
    if text.startswith("/start"):
        send("👋 This is your blog desk. Send me an <b>idea</b> (a sentence, or with links / a PDF) and "
             "I'll write a draft, then send it back here with a <b>Publish</b> / <b>Reject</b> choice. "
             "Publishing posts it to the blog and LinkedIn.\n\n"
             "To change a caption, <b>reply</b> to a draft (or published) card with the new wording — "
             "before publishing it updates the draft; after, it edits the live LinkedIn post.\n\n"
             "Daily scout picks arrive already drafted — one tap to Publish or Reject.\n\n"
             "Commands: /queue  ·  /help")
        return
    if text.startswith("/help"):
        send("Send an idea (optionally with URLs or a PDF) → I queue a draft → you get it here to "
             "Publish or Reject. Same queue as the website. /queue shows what's in flight.\n"
             "Scout picks are drafted automatically; you only tap Publish or Reject.\n\n"
             "Reply to any draft/published card with new text to rewrite its caption "
             "(edits the live LinkedIn post once it's published).")
        return
    if text.startswith("/queue"):
        return cmd_queue(db=db)
    # a plain idea
    urls = URL_RE.findall(text)
    rid = create_request(text, urls=urls, db=db)
    extra = f" ({len(urls)} link{'s' if len(urls) != 1 else ''} as references)" if urls else ""
    send(f"📥 Queued{extra} — I'll send the draft for approval when it's ready.")


def cmd_queue(db=None):
    db = db or _db()
    pending = ([d.to_dict() for d in _where_eq(db.collection("blogGenRequests"), "status", "queued").stream()]
               + [d.to_dict() for d in _where_eq(db.collection("blogGenRequests"), "status", "generating").stream()])
    drafts = [d.to_dict() for d in _where_eq(db.collection("blogPosts"), "published", False).stream()
              if d.to_dict().get("generatedBy") == "watcher"]
    lines = ["<b>Queue</b>"]
    if pending:
        lines += [f"• {html.escape(r['topic'][:50])} — <i>{r['status']}</i>" for r in pending[:8]]
    else:
        lines.append("• (nothing generating)")
    lines.append(f"\n<b>Drafts awaiting you</b>: {len(drafts)}")
    lines += [f"• {html.escape(d['title'][:55])}" for d in drafts[:8]]
    send("\n".join(lines))


# ---- approval notifications + callbacks ---------------------------------
def _draft_image(post: dict) -> str | None:
    featured = post.get("sourceScreenshot") or post.get("leadFigureImage") or post.get("heroImage")
    if featured:
        return featured
    m = re.search(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", post.get("content") or "")
    return m.group(1) if m else None


_PRIVACY_LINE = "⚠️ possible private text - check the draft\n"


def _run_line(c: dict | None) -> str:
    """'🕕 Scout run: Thu 11 Dec 2026, 6:00 AM EST (scheduled)' — the run a pick came
    from, so every card says which morning's sweep it belongs to. Old picks without
    the field get no line."""
    r = (c or {}).get("scoutRun") or {}
    try:
        t = datetime.fromisoformat(r["at"])
    except (KeyError, TypeError, ValueError):
        return ""
    when = f"{t:%a} {t.day} {t:%b %Y}, {t.hour % 12 or 12}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"
    tz = f" {r['tz']}" if r.get("tz") else ""
    kind = "scheduled" if r.get("scheduled") else "manual run"
    return f"🕕 Scout run: {html.escape(when + tz)} ({kind})\n"


def _x_bits(c: dict | None) -> list[str]:
    """'via X: @sama, @OpenAI' (+ 'secondary source' when no lab page was found behind
    a news link). The pick is the linked article; the handles are only who shared it."""
    x = ((c or {}).get("signals") or {}).get("x") or {}
    hs = [h for h in (x.get("handles") or []) if isinstance(h, str)]
    if not hs:
        return []
    shown = ", ".join("@" + h for h in hs[:4]) + (f" +{len(hs) - 4}" if len(hs) > 4 else "")
    bits = [f"via X: {html.escape(shown)}"]
    if x.get("secondary"):
        bits.append("⚠️ secondary source")
    return bits


def _scout_line(c: dict | None, p: dict) -> str:
    """For a draft made from a scout pick: say so, keep the thin-day warning the
    old Draft-this card carried, and link the original source."""
    if not c:
        return ""
    v = c.get("verdict") or {}
    bits = ["📣 scout pick · announcement" if c.get("kind") == "announcement" else "📄 scout pick"]
    if c.get("belowBar") or v.get("belowBar"):
        bits.append("⚠️ below bar (thin day)")
    bits += _x_bits(c)
    line = " · ".join(bits)
    src = p.get("sourceUrl") or c.get("url")
    if src:
        line += f" · <a href=\"{html.escape(src, quote=True)}\">source</a>"
    return line + "\n" + _run_line(c)


def _draft_card(p: dict, scout: dict | None = None) -> str:
    """Approval-card text. Field caps keep the photo-CAPTION form safely under
    Telegram's 1024-char limit *with the trailing <a> tag intact* — slicing a
    long caption mid-tag makes Telegram reject the whole HTML caption (that
    silently dropped a draft once: long post → 1079-char caption → 400)."""
    cap = (p.get("linkedinPost") or p.get("summary") or "").strip()
    warn = _PRIVACY_LINE if p.get("privacyFlag") is True else ""
    return (f"{_scout_line(scout, p)}📝 <b>{html.escape(p['title'][:140])}</b>\n\n"
            f"{html.escape((p.get('summary') or '')[:200])}\n\n{warn}"
            f"<i>LinkedIn caption:</i>\n{html.escape(cap[:360])}\n\n"
            f"📖 <a href=\"{preview_url(p['slug'])}\">read the full draft</a>\n"
            "↩️ reply to this message to rewrite the caption")


_awaiting_sync: set[str] = set()
_initial_sync_done = False


def notify_ready_drafts(db, now: datetime | None = None):
    for d in _where_eq(db.collection("blogPosts"), "published", False).stream():
        p = d.to_dict()
        if p.get("published") or p.get("generatedBy") != "watcher":
            continue
        slug = p["slug"]
        if p.get("tgNotified"):
            if p.get("tgMessageId") and not p.get("tgSynced"):
                _awaiting_sync.add(slug)
            continue
        scout = _scout_for_request(db, p.get("genRequestId"))
        if _digest_held(scout, now):
            continue  # this morning's combined card will carry it
        body = _draft_card(p, scout)
        img = _draft_image(p)
        res = (tg("sendPhoto", chat_id=CHAT_ID, photo=img, caption=body,
                  parse_mode="HTML", reply_markup=kbd(slug)) if img else None)
        mid = (res.get("result") or {}).get("message_id") if res else None
        is_photo = mid is not None
        if mid is None:
            # No image, or the photo send failed (caption/limits, bad image URL).
            # Fall back to a plain-text card — 4096-char limit, no remote fetch.
            res = send(body, reply_markup=kbd(slug))
            mid = (res.get("result") or {}).get("message_id")
        if mid is None:
            # Still undelivered — leave tgNotified UNSET so the next loop retries
            # instead of silently marking it done (the old bug).
            print(f"notify FAILED {slug}: {res}")
            continue
        d.reference.update({"tgNotified": True, "tgMessageId": mid, "tgKey": tgkey(slug), "tgIsPhoto": is_photo})
        _awaiting_sync.add(slug)
        print(f"notified draft: {slug}")


def _find_by_key(db, key: str):
    for d in _where_eq(db.collection("blogPosts"), "tgKey", key).limit(1).stream():
        return d
    return None


def _find_by_message_id(db, mid):
    if mid is None:
        return None
    for d in _where_eq(db.collection("blogPosts"), "tgMessageId", mid).limit(1).stream():
        return d
    return None


def handle_caption_edit(reply: dict, new_text: str, db=None) -> bool:
    """A text reply to a draft/published card means "rewrite this caption".
    If the post is already on LinkedIn, edit the live post; if it's still a
    draft, update the caption the watcher will post. Returns True when the
    reply matched a known post (so it shouldn't be treated as a new idea)."""
    db = db or _db()
    doc = _find_by_message_id(db, reply.get("message_id"))
    if not doc:
        return False
    if doc.to_dict().get("tgDigest"):
        # The morning card carries several drafts: "2 New caption" picks draft 2.
        m = re.match(r"\s*#?(\d{1,2})\s*[.:)\-–—]?\s+(\S.*)", new_text, re.S)
        if not m:
            send("This card has several drafts. Start your reply with the draft number, "
                 "for example: <code>2 New caption text</code>")
            return True
        q = _where_eq(_where_eq(db.collection("blogPosts"), "tgMessageId", reply.get("message_id")),
                      "tgDigestN", int(m.group(1)))
        doc = next(iter(q.limit(1).stream()), None)
        if not doc:
            send(f"There is no draft {int(m.group(1))} on that card (or it was rejected).")
            return True
        new_text = m.group(2).strip()
    p = doc.to_dict()
    slug = p["slug"]
    if p.get("linkedinPostId"):
        r = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "linkedin_pipeline.py"),
             "edit", slug, new_text],
            cwd=str(ROOT), env={**os.environ, "SITE_BASE_URL": SITE},
            capture_output=True, text=True, timeout=120)
        if r.returncode == 0 and "edited:" in r.stdout:
            send(f"✏️ Caption updated on LinkedIn — <b>{html.escape(p['title'])}</b>.")
        else:
            send("⚠️ Couldn't edit the LinkedIn caption.\n"
                 f"<code>{html.escape((r.stderr or r.stdout)[-250:])}</code>")
    else:
        link = f"{SITE}/blog/{slug}"
        capped = new_text if "/blog/" in new_text else f"{new_text}\n\n{link}"
        doc.reference.update({"linkedinPost": capped, "updatedAt": _now()})
        send(f"✏️ Caption updated for <b>{html.escape(p['title'])}</b> — "
             "I'll use it when this is posted to LinkedIn.")
    return True


def _record_knowledge_publish(p: dict, published_at: str) -> None:
    if p.get("privacyFlag") is not True and knowledge is not None:
        try:
            knowledge.publish_entry(p["slug"], p["title"], p.get("summary"),
                                    p.get("tags") or [], p.get("sourceUrl") or "", published_at)
        except Exception:
            pass


def handle_callback(cb: dict, db):
    data = cb.get("data", "")
    cid = cb["id"]
    action, _, key = data.partition(":")
    if action in ("rd", "rs"):  # research-scout recommendation
        return handle_research_callback(db, action, key, cid)
    doc = _find_by_key(db, key)
    if not doc:
        tg("answerCallbackQuery", callback_query_id=cid, text="post not found")
        return
    p = doc.to_dict()
    mid = p.get("tgMessageId")
    if action == "p":
        if p.get("published"):
            tg("answerCallbackQuery", callback_query_id=cid, text="already published")
        else:
            now = _now()
            doc.reference.update({"published": True, "publishedAt": now, "updatedAt": now, "tgSynced": True})
            _awaiting_sync.discard(p["slug"])
            tg("answerCallbackQuery", callback_query_id=cid, text="published ✓")
            _card_status(db, mid, p, "✅ <b>Published</b> — posting to LinkedIn shortly.")
            _record_knowledge_publish(p, now)
            _record_scout_decision(db, p, "published")
    elif action == "r":
        _record_scout_decision(db, p, "rejected")
        doc.reference.delete()
        _awaiting_sync.discard(p["slug"])
        tg("answerCallbackQuery", callback_query_id=cid, text="rejected")
        _card_status(db, mid, p, "🗑 <b>Rejected</b> — draft discarded.")


def _card_status(db, mid, post, status_html: str):
    """Show a decision on the draft's card. A draft on the morning card shares that
    message with the others, so the whole card is redrawn instead."""
    if post.get("tgDigest") and db is not None:
        _refresh_digest(db, post["tgDigest"])
        return
    _edit_status(mid, post, status_html)


def _edit_status(mid, post, status_html: str):
    if not mid:
        return
    # photo messages: edit the caption; text messages: edit text (with fallback when
    # a photo send fell back to text before tgIsPhoto was recorded).
    is_photo = post["tgIsPhoto"] if "tgIsPhoto" in post else bool(_draft_image(post))
    base = f"📝 <b>{html.escape(post['title'])}</b>\n\n{status_html}"
    if is_photo:
        res = tg("editMessageCaption", chat_id=CHAT_ID, message_id=mid, caption=base, parse_mode="HTML")
        if not (isinstance(res, dict) and res.get("ok")):
            tg("editMessageText", chat_id=CHAT_ID, message_id=mid, text=base, parse_mode="HTML")
    else:
        tg("editMessageText", chat_id=CHAT_ID, message_id=mid, text=base, parse_mode="HTML")
    tg("editMessageReplyMarkup", chat_id=CHAT_ID, message_id=mid, reply_markup={"inline_keyboard": []})


def _sync_one_published(d, db=None) -> None:
    p = d.to_dict()
    if p.get("tgNotified") and p.get("tgMessageId") and p.get("published") and not p.get("tgSynced"):
        _card_status(db, p["tgMessageId"], p, "✅ <b>Published</b> from the website.")
        d.reference.update({"tgSynced": True})
        _record_knowledge_publish(p, p.get("publishedAt") or _now())
        if db is not None:
            _record_scout_decision(db, p, "published")


def sync_published_elsewhere(db):
    """If a notified draft was published/deleted via the website, reflect it."""
    global _initial_sync_done
    if not _initial_sync_done:
        for d in _where_eq(db.collection("blogPosts"), "published", True).stream():
            _sync_one_published(d, db)
        _initial_sync_done = True
    for slug in list(_awaiting_sync):
        snap = db.collection("blogPosts").document(slug).get()
        if not snap.exists:
            _awaiting_sync.discard(slug)
            continue
        p = snap.to_dict()
        if p.get("published") or p.get("tgSynced"):
            _sync_one_published(snap, db)
            _awaiting_sync.discard(slug)


# ---- research scout recommendations -------------------------------------
def _research_card(c: dict) -> str:
    v = c.get("verdict") or {}
    badge = "📣 announcement" if c.get("kind") == "announcement" else "📄 research"
    why = (v.get("whyItMatters") or v.get("summary") or "").strip()
    watch = (v.get("watchOut") or "").strip()
    sub = " · ⚠️ <i>below bar (thin day — top pick)</i>" if (c.get("belowBar") or v.get("belowBar")) else ""
    sub += "".join(" · " + b for b in _x_bits(c))
    run = _run_line(c).rstrip("\n")
    lines = [f"{badge} · <i>scout pick</i>{sub}", *([run] if run else []),
             f"<b>{html.escape((c.get('title') or '')[:160])}</b>", ""]
    if why:
        lines += [html.escape(why[:460]), ""]
    if watch:
        lines += [f"⚠️ {html.escape(watch[:220])}", ""]
    meta = []
    if v.get("importance") is not None:
        meta.append(f"importance {v['importance']}/10")
    if v.get("confidence") is not None:
        meta.append(f"confidence {v['confidence']}/10")
    if meta:
        lines.append(" · ".join(meta))
    lines.append(f"🔗 <a href=\"{html.escape(c.get('url') or '', quote=True)}\">original source</a>")
    return "\n".join(lines)


def _research_kbd(key: str):
    return {"inline_keyboard": [[{"text": "✍️ Draft this", "callback_data": f"rd:{key}"},
                                 {"text": "✕ Skip", "callback_data": f"rs:{key}"}]]}


def notify_research_candidates(db):
    """Handle each recommended-but-unnotified scout pick.
    One-tap mode (default): queue the draft at once and send nothing — the
    draft card (Publish / Reject) is the only gate, and nothing goes public
    without that tap. SCOUT_AUTO_DRAFT=0: the old Draft this / Skip card."""
    for d in _where_eq(db.collection("researchCandidates"), "status", "recommended").stream():
        c = d.to_dict()
        if c.get("status") != "recommended" or c.get("notified"):
            continue
        if AUTO_DRAFT:
            rid = create_research_request(c, db=db)
            # "autodrafted", not "accepted": "accepted" means Sai chose it. His
            # real call is recorded later as scoutDecision (published/rejected).
            d.reference.update({"status": "autodrafted", "notified": True, "genRequestId": rid})
            print(f"auto-drafting: {(c.get('title') or '')[:50]}")
            continue
        res = send(_research_card(c), reply_markup=_research_kbd(d.id))
        mid = (res.get("result") or {}).get("message_id")
        if mid is None:
            print(f"research notify FAILED {d.id}: {res}")
            continue  # leave unnotified → retry next loop
        d.reference.update({"notified": True, "tgMessageId": mid})
        print(f"recommended: {(c.get('title') or '')[:50]}")


def create_research_request(c: dict, db=None) -> str:
    """Turn an approved recommendation into a blogGenRequest (existing pipeline).
    Carries kind + sourceUrl so the post + LinkedIn caption link the original."""
    now = _now()
    kind = c.get("kind") or "research"
    lead = "An informational post about this announcement" if kind == "announcement" \
        else "A post about this paper"
    return (db or _db()).collection("blogGenRequests").add({
        "topic": f"{lead}: {c.get('title')}",
        "title": c.get("title"),   # the watcher slugs from THIS, not the boilerplate lead
        "angle": (c.get("verdict") or {}).get("whyItMatters"),
        "referenceUrls": [c["url"]] if c.get("url") else [], "references": [], "options": {},
        "kind": kind, "sourceUrl": c.get("url"),
        "status": "queued", "error": None, "resultSlug": None,
        "createdAt": now, "updatedAt": now, "source": "scout",
    })[1].id


def _scout_for_request(db, rid):
    """The scout candidate behind a gen request, or None (DM ideas have none)."""
    if not rid:
        return None
    try:
        for d in _where_eq(db.collection("researchCandidates"), "genRequestId", rid).limit(1).stream():
            return d.to_dict()
    except Exception as e:  # a lookup miss must never block a draft card
        print(f"scout lookup skipped: {e}")
    return None


def _record_scout_decision(db, post: dict, decision: str) -> None:
    """Write Sai's Publish/Reject onto the scout candidate — the human label the
    old Draft this / Skip tap used to give."""
    rid = post.get("genRequestId")
    if not rid:
        return
    try:
        for d in _where_eq(db.collection("researchCandidates"), "genRequestId", rid).limit(1).stream():
            d.reference.update({"scoutDecision": decision})
    except Exception as e:
        print(f"scout decision skipped: {e}")


def _failed_kbd(key: str):
    return {"inline_keyboard": [[{"text": "🔁 Try again", "callback_data": f"rd:{key}"},
                                 {"text": "✕ Skip", "callback_data": f"rs:{key}"}]]}


def notify_failed_scout_drafts(db):
    """An auto-draft that failed would otherwise vanish (Sai never saw the pick).
    Tell him once, with Try again / Skip."""
    for d in _where_eq(db.collection("researchCandidates"), "status", "autodrafted").stream():
        c = d.to_dict()
        rid = c.get("genRequestId")
        if not rid:
            continue
        snap = db.collection("blogGenRequests").document(rid).get()
        r = snap.to_dict() if snap.exists else None
        if r is not None and r.get("status") != "failed":
            continue  # still queued / generating / ready
        title = html.escape((c.get("title") or "")[:160])
        err = html.escape(((r or {}).get("error") or "request missing")[:160])
        src = html.escape(c.get("url") or "", quote=True)
        res = send(f"⚠️ <b>Couldn't draft</b> — {title}\n<i>{err}</i>\n{_run_line(c)}"
                   f"🔗 <a href=\"{src}\">original source</a>", reply_markup=_failed_kbd(d.id))
        mid = (res.get("result") or {}).get("message_id")
        if mid is None:
            print(f"draft-failed notify FAILED {d.id}: {res}")
            continue  # stay autodrafted → retry next loop
        d.reference.update({"status": "draftFailed", "tgMessageId": mid})
        print(f"draft failed, asked: {(c.get('title') or '')[:50]}")


def _edit_research_status(mid, status_html: str):
    if not mid:
        return
    tg("editMessageText", chat_id=CHAT_ID, message_id=mid, text=status_html,
       parse_mode="HTML", disable_web_page_preview=True)
    tg("editMessageReplyMarkup", chat_id=CHAT_ID, message_id=mid, reply_markup={"inline_keyboard": []})


def handle_research_callback(db, action, key, cid):
    snap = db.collection("researchCandidates").document(key).get()
    if not snap.exists:
        tg("answerCallbackQuery", callback_query_id=cid, text="recommendation not found")
        return
    c = snap.to_dict()
    mid = c.get("tgMessageId")
    title = html.escape((c.get("title") or "")[:160])
    if action == "rd":
        if c.get("status") in ("accepted", "autodrafted"):
            tg("answerCallbackQuery", callback_query_id=cid, text="already queued")
            return
        rid = c.get("genRequestId")
        req = db.collection("blogGenRequests").document(rid).get() if rid else None
        rstatus = (req.to_dict() or {}).get("status") if req is not None and req.exists else None
        if rstatus is not None and rstatus != "failed":
            # The watcher already retried it on its own; don't queue a duplicate.
            snap.reference.update({"status": "autodrafted"})
            done = rstatus == "ready"
            tg("answerCallbackQuery", callback_query_id=cid,
               text="draft already sent" if done else "already drafting")
            _edit_research_status(mid, f"✍️ <b>Drafted</b> — {title}\nThe draft card is in this chat." if done
                                  else f"✍️ <b>Drafting</b> — {title}\nI'll send the draft to approve.")
            return
        if req is not None and req.exists:
            # Retry the same request, so a late watcher retry can't make a twin.
            req.reference.update({"status": "queued", "error": None, "updatedAt": _now()})
            snap.reference.update({"status": "autodrafted"})
        else:
            new_rid = create_research_request(c, db=db)
            snap.reference.update({"status": "accepted", "genRequestId": new_rid})
        tg("answerCallbackQuery", callback_query_id=cid, text="queued ✍️")
        _edit_research_status(mid, f"✍️ <b>Drafting</b> — {title}\nI'll send the draft to approve.")
    elif action == "rs":
        snap.reference.update({"status": "skipped"})
        tg("answerCallbackQuery", callback_query_id=cid, text="skipped")
        _edit_research_status(mid, f"✕ <b>Skipped</b> — {title}")


# ---- one combined card per scout run --------------------------------------
def _run_key(c: dict | None) -> str | None:
    at = ((c or {}).get("scoutRun") or {}).get("at")
    return at if isinstance(at, str) and at else None


def _digest_held(c: dict | None, now: datetime | None = None) -> bool:
    """A scout draft waits for its run's combined card (instead of its own card) -- but
    never for ever: 30 minutes past the card's own wait limit it goes out alone, so a card
    that keeps failing cannot hide a draft."""
    if not (DIGEST and c and _run_key(c) and not c.get("digestSent")):
        return False
    t = _iso(c.get("createdAt"))
    if t is None:
        return True
    now = now or datetime.now().astimezone()
    return (now - t).total_seconds() / 60 < DIGEST_WAIT_MIN + 30


def _iso(s) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.astimezone()
    except (TypeError, ValueError):
        return None


def _post_for_request(db, rid):
    if not rid:
        return None
    for d in _where_eq(db.collection("blogPosts"), "genRequestId", rid).limit(1).stream():
        return d
    return None


def _x_notice(x: dict | None) -> list[str]:
    """What the card says about X this run: nothing when it ran fine or is not set up."""
    x = x or {}
    out = []
    if x.get("status") == "skipped":
        out.append(f"⚠️ X skipped this run: {html.escape(str(x.get('reason') or 'unknown error'))}. "
                   "The other sources ran as usual.")
    elif x.get("status") == "partial" and x.get("reason"):
        out.append(f"⚠️ X only partly read: {html.escape(str(x['reason']))}.")
    if x.get("gap_h"):
        out.append(f"⚠️ X had not been read for about {int(x['gap_h']) + 48} hours; "
                   "posts older than 48 hours were skipped.")
    checked = x.get("checked") or []
    if checked:
        rows = [f"@{html.escape(str(a.get('h')))}"
                + (f" = {html.escape(str(a['name']))}" if a.get("name") else "")
                + (" ✓" if a.get("verified") else "") for a in checked[:25]]
        out.append("🔎 X accounts checked (first run): " + "; ".join(rows) + ". "
                   "✓ = verified by X.")
    if x.get("checked_n"):
        out.append(f"🔎 {x['checked_n']} X accounts checked and pinned (first run).")
    if x.get("missing"):
        out.append("⚠️ Not found on X: " + ", ".join("@" + html.escape(str(h)) for h in x["missing"][:10]))
    return out


def _tg_len(text: str) -> int:
    """Length as Telegram counts it: visible text after HTML parsing, in UTF-16 units."""
    vis = html.unescape(re.sub(r"<[^>]+>", "", text))
    return len(vis.encode("utf-16-le")) // 2


def _digest_text(dg: dict, states: dict | None = None, compact: int = 0) -> str:
    """The combined card. states: {slug: 'published'|'rejected'} for decided drafts.
    Telegram's text limit is 4096: an over-long card is redrawn more compactly (level 1:
    no summaries, account handles only; level 2: account count only) rather than cut,
    since a cut can split an HTML tag."""
    states = states or {}
    head = _run_line({"scoutRun": dg.get("run") or {}}).rstrip("\n")
    n = len(dg.get("items") or [])
    lines = [head] if head else []
    lines.append(f"<b>Morning picks: {n} draft{'s' if n != 1 else ''}</b>")
    x = dict((dg.get("run") or {}).get("x") or {})
    if compact and x.get("checked"):
        x["checked"] = [{"h": a.get("h"), "verified": a.get("verified")}
                        for a in x["checked"]]
    if compact >= 2 and x.get("checked"):
        x["checked_n"], x["checked"] = len(x["checked"]), []
    lines += _x_notice(x)
    if dg.get("failed"):
        lines.append(f"⚠️ {dg['failed']} pick{'s' if dg['failed'] != 1 else ''} could not be drafted; "
                     "a separate card offers Try again.")
    for it in dg.get("items") or []:
        badge = "📣" if it.get("kind") == "announcement" else "📄"
        bits = list(it.get("bits") or [])
        st = states.get(it["slug"])
        status = {"published": "✅ <b>Published</b> — posting to LinkedIn shortly.",
                  "rejected": "🗑 <b>Rejected</b> — draft discarded."}.get(st, "")
        block = [f"\n<b>{it['n']}.</b> {badge} <b>{html.escape((it.get('title') or '')[:140])}</b>"]
        if not st and not compact and it.get("summary"):
            block.append(html.escape(it["summary"][:180]))
        if bits:
            block.append(" · ".join(bits))
        links = []
        if it.get("src"):
            links.append(f"🔗 <a href=\"{html.escape(it['src'], quote=True)}\">source</a>")
        if not st:
            links.append(f"📖 <a href=\"{preview_url(it['slug'])}\">read the full draft</a>")
        block.append(" · ".join(links))
        if status:
            block.append(status)
        lines.append("\n".join(b for b in block if b))
    if any(it["slug"] not in states for it in dg.get("items") or []):
        lines.append("\nTap Publish or Reject for each draft. To rewrite a caption, reply to this "
                     "card with the draft number and the new text, e.g. <code>2 New caption</code>.")
    text = "\n".join(lines)
    if _tg_len(text) > 3900 and compact < 2:
        return _digest_text(dg, states, compact=compact + 1)
    return text


def _digest_kbd(dg: dict, states: dict | None = None) -> dict:
    states = states or {}
    rows = []
    for it in dg.get("items") or []:
        if it["slug"] in states:
            continue
        k = it["key"]
        rows.append([{"text": f"✅ Publish {it['n']}", "callback_data": f"p:{k}"},
                     {"text": f"🗑 Reject {it['n']}", "callback_data": f"r:{k}"}])
    return {"inline_keyboard": rows}


def _digest_states(db, dg: dict) -> dict:
    out = {}
    for it in dg.get("items") or []:
        snap = db.collection("blogPosts").document(it["slug"]).get()
        if not snap.exists:
            out[it["slug"]] = "rejected"
        elif (snap.to_dict() or {}).get("published"):
            out[it["slug"]] = "published"
    return out


def _refresh_digest(db, dkey: str) -> None:
    snap = db.collection("scoutDigests").document(dkey).get()
    if not snap.exists:
        return
    dg = snap.to_dict() or {}
    mid = dg.get("messageId")
    if not mid:
        return
    states = _digest_states(db, dg)
    tg("editMessageText", chat_id=CHAT_ID, message_id=mid, text=_digest_text(dg, states),
       parse_mode="HTML", disable_web_page_preview=True, reply_markup=_digest_kbd(dg, states))


def notify_scout_digests(db, now: datetime | None = None) -> None:
    """Send each finished scout run's drafts as ONE card. A run is finished when every
    pick is drafted or has failed; after DIGEST_WAIT_MIN minutes the card goes with
    what is ready, and stragglers fall back to their own card."""
    if not DIGEST:
        return
    keys = set()
    for status in ("autodrafted", "accepted"):
        for d in _where_eq(db.collection("researchCandidates"), "status", status).stream():
            c = d.to_dict()
            if _run_key(c) and not c.get("digestSent"):
                keys.add(_run_key(c))
    for key in sorted(keys):
        try:
            _maybe_send_digest(db, key, now or datetime.now().astimezone())
        except Exception as e:  # one bad run must not block the others or the loop
            print(f"digest {key} skipped: {e}")


def _maybe_send_digest(db, key: str, now: datetime) -> None:
    members = [d for d in _where_eq(db.collection("researchCandidates"), "scoutRun.at", key).stream()
               if not d.to_dict().get("digestSent")]
    items, pending, settling, failed, oldest = [], 0, 0, 0, None
    for d in members:
        c = d.to_dict()
        t = _iso(c.get("createdAt"))
        oldest = t if oldest is None or (t and t < oldest) else oldest
        if c.get("status") == "skipped":
            continue  # Sai already dismissed it
        if not c.get("genRequestId"):
            pending += 1  # not queued yet
            continue
        post = _post_for_request(db, c.get("genRequestId"))
        if post is not None:
            p = post.to_dict()
            if not p.get("tgNotified") and not p.get("published") and p.get("generatedBy") == "watcher":
                items.append((c, post, p))
            continue
        rid = c.get("genRequestId")
        req = db.collection("blogGenRequests").document(rid).get() if rid else None
        rstatus = (req.to_dict() or {}).get("status") if req is not None and req.exists else None
        if rstatus in ("queued", "generating"):
            pending += 1
        elif rstatus == "ready":
            settling += 1  # the draft is being written to the blog right now (or was deleted)
        elif c.get("status") == "draftFailed" or rstatus == "failed" or rstatus is None:
            failed += 1
    waited = (now - oldest).total_seconds() / 60 if oldest else DIGEST_WAIT_MIN
    if pending and (waited < DIGEST_WAIT_MIN or not items):
        return  # still drafting: wait for the whole morning (or at least one draft)
    if settling and waited < DIGEST_WAIT_MIN:
        return
    dkey = tgkey("digest:" + key)
    if items:
        first = items[0][0]
        dg = {"key": key, "run": first.get("scoutRun") or {}, "failed": failed,
              "createdAt": _now(), "items": []}
        for n, (c, _post, p) in enumerate(items, 1):
            bits = []
            if c.get("belowBar") or (c.get("verdict") or {}).get("belowBar"):
                bits.append("⚠️ below bar (thin day)")
            bits += _x_bits(c)
            dg["items"].append({"n": n, "slug": p["slug"], "key": tgkey(p["slug"]),
                                "title": p.get("title") or c.get("title") or "",
                                "summary": (p.get("summary") or "").strip(),
                                "src": p.get("sourceUrl") or c.get("url") or "",
                                "kind": c.get("kind") or "research", "bits": bits})
        res = send(_digest_text(dg), reply_markup=_digest_kbd(dg))
        mid = (res.get("result") or {}).get("message_id")
        if mid is None:
            print(f"digest notify FAILED {key}: {res}")
            return  # nothing marked: the next loop retries
        dg["messageId"] = mid
        db.collection("scoutDigests").document(dkey).set(dg)
        for n, (c, post, p) in enumerate(items, 1):
            post.reference.update({"tgNotified": True, "tgMessageId": mid, "tgKey": tgkey(p["slug"]),
                                   "tgIsPhoto": False, "tgDigest": dkey, "tgDigestN": n})
            _awaiting_sync.add(p["slug"])
        print(f"digest sent: {key} ({len(items)} drafts)")
    for d in members:
        d.reference.update({"digestSent": True, "digestKey": dkey})


# ---- offset persistence + main loop -------------------------------------
def _offset_doc(db):
    return db.collection("_botState").document("bloggersaibot")


def main():
    db = _db()
    od = _offset_doc(db)
    snap = od.get()
    offset = (snap.to_dict() or {}).get("offset", 0) if snap.exists else 0
    print(f"@Bloggersaibot up. chat={CHAT_ID}, offset={offset}")
    while True:
        try:
            r = tg("getUpdates", offset=offset, timeout=50, allowed_updates=["message", "callback_query"])
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    cq = upd["callback_query"]
                    if cq.get("from", {}).get("id") == CHAT_ID:
                        handle_callback(cq, db)
                    else:
                        tg("answerCallbackQuery", callback_query_id=cq["id"], text="not authorized")
                    continue
                msg = upd.get("message") or {}
                if msg.get("chat", {}).get("id") != CHAT_ID:
                    continue  # locked to one chat
                handle_message(msg, db=db)
            od.set({"offset": offset})
            notify_research_candidates(db)
            notify_failed_scout_drafts(db)
            notify_scout_digests(db)
            notify_ready_drafts(db)
            sync_published_elsewhere(db)
        except Exception as e:
            print(f"loop error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
