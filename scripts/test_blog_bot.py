"""test_blog_bot.py — regression tests for blog_bot.py bug fixes:
  - Telegram Publish sets tgSynced=True so sync_published_elsewhere never overwrites it
  - Website-published sync records knowledge.publish_entry
  - Photo-fallback draft notifications record tgIsPhoto=False and _edit_status edits text
  - _edit_status falls back to editMessageText if editMessageCaption fails on legacy drafts
  - _research_card HTML-escapes URLs containing & or quotes
  - every scout card states the scout run's date/time (scheduled vs manual)
All pure / offline. Run: python3 scripts/run_tests.py
"""
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load_blog_bot():
    if "blog_bot" in sys.modules:
        return sys.modules["blog_bot"]
    fake_run = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="12345", stderr="")
    with mock.patch.object(subprocess, "run", fake_run):
        import blog_bot
    return blog_bot


class _FakeDoc:
    def __init__(self, doc_id: str, data: dict, store: dict):
        self.id = doc_id
        self._store = store
        self._data = dict(data)
        self.exists = True
        self.reference = self

    def to_dict(self):
        return dict(self._data)

    def update(self, fields: dict):
        self._data.update(fields)
        self._store[self.id] = dict(self._data)

    def delete(self):
        self._store.pop(self.id, None)
        self.exists = False


class _MissingDoc:
    exists = False

    def to_dict(self):
        return None


class _FakeQuery:
    def __init__(self, store: dict, pred=None, cap=None):
        self._store = store
        self._pred = pred
        self._cap = cap

    def where(self, *args, filter=None):
        if filter is not None:
            field, op, val = filter.field_path, filter.op_string, filter.value
        else:
            field, op, val = args
        assert op == "=="
        prev = self._pred
        def p(d):
            return (prev(d) if prev else True) and d.get(field) == val
        return _FakeQuery(self._store, p, self._cap)

    def limit(self, n: int):
        return _FakeQuery(self._store, self._pred, n)

    def stream(self):
        out = []
        for k, v in list(self._store.items()):
            if self._pred is None or self._pred(v):
                out.append(_FakeDoc(k, v, self._store))
                if self._cap is not None and len(out) >= self._cap:
                    break
        return out


class _FakeCollection(_FakeQuery):
    def document(self, doc_id: str):
        store = self._store
        class _DocRef:
            def get(self_inner):
                if doc_id not in store:
                    return _MissingDoc()
                return _FakeDoc(doc_id, store[doc_id], store)
        return _DocRef()


class _FakeDB:
    def __init__(self, collections: dict):
        self._cols = collections

    def collection(self, name: str):
        return _FakeCollection(self._cols.setdefault(name, {}))


def test_telegram_publish_sets_tgSynced_and_sync_does_not_overwrite():
    bb = _load_blog_bot()
    bb._awaiting_sync.clear()
    bb._initial_sync_done = True
    slug = "demo-post"
    key = bb.tgkey(slug)
    db = _FakeDB({"blogPosts": {
        slug: {
            "slug": slug, "title": "Demo Post", "summary": "S", "tags": ["ai"],
            "sourceUrl": "https://example.com", "published": False,
            "generatedBy": "watcher", "tgNotified": True, "tgMessageId": 42,
            "tgKey": key, "tgIsPhoto": False,
        }
    }})
    bb._awaiting_sync.add(slug)
    calls = []

    def fake_tg(method, **kw):
        calls.append((method, kw))
        return {"ok": True, "result": {"message_id": 42}}

    with mock.patch.object(bb, "tg", fake_tg), \
            mock.patch.object(bb, "_now", lambda: "2026-11-21T14:00:00.000Z"), \
            mock.patch.object(bb, "knowledge", None):
        bb.handle_callback({"id": "cb1", "data": f"p:{key}"}, db)
        assert db._cols["blogPosts"][slug]["tgSynced"] is True
        edits_after_publish = [c for c in calls if c[0] == "editMessageText"]
        assert len(edits_after_publish) == 1
        assert "posting to LinkedIn shortly" in edits_after_publish[0][1]["text"]

        # Running sync_published_elsewhere must NOT overwrite the Telegram publish status.
        bb.sync_published_elsewhere(db)
        edits_after_sync = [c for c in calls if c[0] == "editMessageText"]
        assert len(edits_after_sync) == 1


def test_website_publish_sync_updates_card_and_records_knowledge():
    bb = _load_blog_bot()
    bb._awaiting_sync.clear()
    bb._initial_sync_done = True
    slug = "web-pub"
    db = _FakeDB({"blogPosts": {
        slug: {
            "slug": slug, "title": "Web Post", "summary": "Summary", "tags": ["llm"],
            "sourceUrl": "https://example.com/src", "published": True,
            "publishedAt": "2026-11-21T14:05:00.000Z",
            "tgNotified": True, "tgMessageId": 99, "tgIsPhoto": False,
        }
    }})
    bb._awaiting_sync.add(slug)
    calls = []
    pub_calls = []
    fake_k = types.SimpleNamespace(publish_entry=lambda *a: pub_calls.append(a))

    with mock.patch.object(bb, "tg", lambda m, **kw: calls.append((m, kw)) or {"ok": True}), \
            mock.patch.object(bb, "knowledge", fake_k):
        bb.sync_published_elsewhere(db)

    assert db._cols["blogPosts"][slug]["tgSynced"] is True
    assert any(m == "editMessageText" and "Published</b> from the website" in kw["text"] for m, kw in calls)
    assert len(pub_calls) == 1 and pub_calls[0][0] == slug
    assert slug not in bb._awaiting_sync


def test_photo_fallback_records_tgIsPhoto_false_and_edits_text():
    bb = _load_blog_bot()
    bb._awaiting_sync.clear()
    slug = "img-fallback"
    db = _FakeDB({"blogPosts": {
        slug: {
            "slug": slug, "title": "Fallback Post", "summary": "S",
            "heroImage": "https://example.com/broken.png",
            "published": False, "generatedBy": "watcher",
        }
    }})
    calls = []

    def fake_tg(method, **kw):
        calls.append((method, kw))
        if method == "sendPhoto":
            return {"ok": False, "error": "400 failed to get HTTP URL content"}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 77}}
        return {"ok": True}

    with mock.patch.object(bb, "tg", fake_tg):
        bb.notify_ready_drafts(db)
        post = db._cols["blogPosts"][slug]
        assert post["tgNotified"] is True and post["tgMessageId"] == 77
        assert post["tgIsPhoto"] is False

        calls.clear()
        bb._edit_status(77, post, "✅ <b>Published</b>")
        assert [m for m, _ in calls] == ["editMessageText", "editMessageReplyMarkup"]


def test_edit_status_falls_back_from_caption_to_text_on_legacy_draft():
    bb = _load_blog_bot()
    post = {"title": "Legacy", "heroImage": "https://example.com/x.png"}  # no tgIsPhoto key
    calls = []

    def fake_tg(method, **kw):
        calls.append(method)
        if method == "editMessageCaption":
            return {"ok": False, "error": "Bad Request: there is no caption in the message to edit"}
        return {"ok": True}

    with mock.patch.object(bb, "tg", fake_tg):
        bb._edit_status(55, post, "✅ <b>Published</b>")
    assert calls == ["editMessageCaption", "editMessageText", "editMessageReplyMarkup"]


def test_research_card_escapes_url_html_entities():
    bb = _load_blog_bot()
    card = bb._research_card({
        "kind": "announcement",
        "title": "Test",
        "url": 'https://example.com/post?a=1&b=2&c="quoted"',
        "verdict": {"whyItMatters": "Important", "importance": 8, "confidence": 8},
    })
    assert 'href="https://example.com/post?a=1&amp;b=2&amp;c=&quot;quoted&quot;"' in card


# ---- one-tap scout flow ---------------------------------------------------
class _AddCollection(_FakeCollection):
    def add(self, data: dict):
        new_id = f"req{len(self._store) + 1}"
        self._store[new_id] = dict(data)
        return (None, types.SimpleNamespace(id=new_id))


class _AddDB(_FakeDB):
    def collection(self, name: str):
        return _AddCollection(self._cols.setdefault(name, {}))


def _rec(**kw):
    c = {"title": "A paper", "url": "https://arxiv.org/abs/1", "kind": "research",
         "status": "recommended", "notified": False, "verdict": {"whyItMatters": "w"}}
    c.update(kw)
    return c


def test_auto_draft_queues_request_and_sends_no_card():
    bb = _load_blog_bot()
    db = _AddDB({"researchCandidates": {"c1": _rec()}})
    sent = []
    with mock.patch.object(bb, "AUTO_DRAFT", True), \
            mock.patch.object(bb, "tg", lambda m, **kw: sent.append(m) or {"ok": True}), \
            mock.patch.object(bb, "_now", lambda: "2026-11-30T08:00:00.000Z"):
        bb.notify_research_candidates(db)
        bb.notify_research_candidates(db)  # second loop must not queue a twin
    c = db._cols["researchCandidates"]["c1"]
    reqs = db._cols["blogGenRequests"]
    assert sent == []
    assert len(reqs) == 1 and c["genRequestId"] in reqs
    assert c["status"] == "autodrafted" and c["notified"] is True
    assert reqs[c["genRequestId"]]["status"] == "queued"
    assert reqs[c["genRequestId"]]["sourceUrl"] == "https://arxiv.org/abs/1"


def test_auto_draft_off_keeps_two_tap_card():
    bb = _load_blog_bot()
    db = _AddDB({"researchCandidates": {"c1": _rec()}})
    sent = []

    def fake_tg(m, **kw):
        sent.append((m, kw))
        return {"ok": True, "result": {"message_id": 9}}

    with mock.patch.object(bb, "AUTO_DRAFT", False), mock.patch.object(bb, "tg", fake_tg):
        bb.notify_research_candidates(db)
    assert "blogGenRequests" not in db._cols or not db._cols["blogGenRequests"]
    assert sent[0][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "rd:c1"
    assert db._cols["researchCandidates"]["c1"]["status"] == "recommended"


def test_failed_auto_draft_is_reported_once_and_try_again_requeues_same_request():
    bb = _load_blog_bot()
    db = _AddDB({
        "researchCandidates": {"c1": _rec(status="autodrafted", notified=True, genRequestId="r1")},
        "blogGenRequests": {"r1": {"status": "failed", "error": "boom"}},
    })
    sent = []

    def fake_tg(m, **kw):
        sent.append((m, kw))
        return {"ok": True, "result": {"message_id": 77}}

    with mock.patch.object(bb, "tg", fake_tg), \
            mock.patch.object(bb, "_now", lambda: "2026-11-30T09:00:00.000Z"):
        bb.notify_failed_scout_drafts(db)
        bb.notify_failed_scout_drafts(db)
        msgs = [kw for m, kw in sent if m == "sendMessage"]
        assert len(msgs) == 1 and "Couldn't draft" in msgs[0]["text"]
        assert db._cols["researchCandidates"]["c1"]["status"] == "draftFailed"
        bb.handle_research_callback(db, "rd", "c1", "cb")
    assert db._cols["blogGenRequests"]["r1"]["status"] == "queued"
    assert len(db._cols["blogGenRequests"]) == 1  # retried, not duplicated
    assert db._cols["researchCandidates"]["c1"]["status"] == "autodrafted"


def test_try_again_after_watcher_already_retried_makes_no_twin():
    bb = _load_blog_bot()
    db = _AddDB({
        "researchCandidates": {"c1": _rec(status="draftFailed", notified=True, genRequestId="r1", tgMessageId=5)},
        "blogGenRequests": {"r1": {"status": "ready"}},
    })
    answers = []

    def fake_tg(m, **kw):
        if m == "answerCallbackQuery":
            answers.append(kw["text"])
        return {"ok": True}

    with mock.patch.object(bb, "tg", fake_tg):
        bb.handle_research_callback(db, "rd", "c1", "cb")
    assert answers == ["draft already sent"]
    assert db._cols["blogGenRequests"] == {"r1": {"status": "ready"}}


def test_publish_and_reject_record_scout_decision():
    bb = _load_blog_bot()
    bb._awaiting_sync.clear()
    for action, want in (("p", "published"), ("r", "rejected")):
        slug = f"post-{action}"
        db = _AddDB({
            "researchCandidates": {"c1": _rec(status="autodrafted", genRequestId="r1")},
            "blogPosts": {slug: {"slug": slug, "title": "T", "published": False,
                                 "generatedBy": "watcher", "tgKey": bb.tgkey(slug),
                                 "tgMessageId": 3, "tgIsPhoto": False, "genRequestId": "r1"}},
        })
        with mock.patch.object(bb, "tg", lambda m, **kw: {"ok": True}), \
                mock.patch.object(bb, "_now", lambda: "2026-11-30T10:00:00.000Z"), \
                mock.patch.object(bb, "knowledge", None):
            bb.handle_callback({"id": "cb", "data": f"{action}:{bb.tgkey(slug)}"}, db)
        assert db._cols["researchCandidates"]["c1"]["scoutDecision"] == want


def test_scout_draft_card_shows_pick_bar_and_source_and_fits_caption():
    import html as _html
    import re as _re
    bb = _load_blog_bot()
    p = {"title": "T" * 300, "summary": "S" * 500, "linkedinPost": "L&" * 600,
         "privacyFlag": True, "slug": "s" * 70, "sourceUrl": "https://example.com/x?a=1&b=2"}
    scout = _rec(kind="announcement", belowBar=True)
    card = bb._draft_card(p, scout)
    assert "scout pick" in card and "below bar" in card
    assert 'href="https://example.com/x?a=1&amp;b=2"' in card
    visible = _html.unescape(_re.sub(r"<[^>]+>", "", card))
    assert len(visible) <= 1024, len(visible)
    assert bb._draft_card(p).startswith("📝")  # DM ideas: unchanged card


_RUN = {"at": "2026-12-11T06:00-05:00", "tz": "EST", "scheduled": True}


def test_scout_card_states_the_scheduled_run_date_time_and_still_fits():
    import html as _html
    import re as _re
    bb = _load_blog_bot()
    want = "🕕 Scout run: Fri 11 Dec 2026, 6:00 AM EST (scheduled)"
    # worst-case caption (every field at its cap, privacy line, below-bar) + the run line
    p = {"title": "T" * 300, "summary": "S" * 500, "linkedinPost": "L&" * 600,
         "privacyFlag": True, "slug": "s" * 70, "sourceUrl": "https://example.com/x?a=1&b=2"}
    card = bb._draft_card(p, _rec(kind="announcement", belowBar=True, scoutRun=_RUN))
    assert want in card, card[:300]
    visible = _html.unescape(_re.sub(r"<[^>]+>", "", card))
    assert len(visible) <= 1024, len(visible)
    # the two-tap card (SCOUT_AUTO_DRAFT=0) carries it too
    assert want in bb._research_card(_rec(scoutRun=_RUN))
    # a manual run says so, with its real start time
    manual = {"at": "2026-12-10T17:42-05:00", "tz": "EST", "scheduled": False}
    assert "Scout run: Thu 10 Dec 2026, 5:42 PM EST (manual run)" in bb._run_line({"scoutRun": manual})
    # picks from before this change (no field) or a garbled one: no line, no crash
    assert bb._run_line(_rec()) == "" and bb._run_line({"scoutRun": {"at": "x"}}) == ""
    assert bb._run_line(None) == ""


def test_failed_draft_card_states_the_run_date_time():
    bb = _load_blog_bot()
    db = _AddDB({
        "researchCandidates": {"c1": _rec(status="autodrafted", notified=True,
                                           genRequestId="r1", scoutRun=_RUN)},
        "blogGenRequests": {"r1": {"status": "failed", "error": "boom"}},
    })
    sent = []

    def fake_tg(m, **kw):
        sent.append((m, kw))
        return {"ok": True, "result": {"message_id": 78}}

    with mock.patch.object(bb, "tg", fake_tg):
        bb.notify_failed_scout_drafts(db)
    assert "Scout run: Fri 11 Dec 2026, 6:00 AM EST (scheduled)" in sent[0][1]["text"]
