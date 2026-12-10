"""test_scout_digest.py — ONE combined Publish/Reject card per scout run (blog_bot.py).

Sai's rule (decision card 20261210_180953): one card each morning, showing the run's date
and time, with Publish / Reject per draft. What must hold:
  * a scout draft is held (no card of its own) until its run's card goes out
  * the card waits until every pick of the run is drafted; after the wait limit it goes
    with what is ready and a straggler arrives on its own card
  * one message, one Publish + Reject row per draft; tapping one redraws the shared card
  * replying "2 New caption" rewrites draft 2's caption only
  * the card says when X was skipped, shows who shared a pick, and flags secondary sources
  * the card stays under Telegram's 4096-character limit
All offline: Telegram and Firestore are fakes.
Run: python3 scripts/run_tests.py
"""
import html as _html
import re
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _bot():
    if "blog_bot" in sys.modules:
        return sys.modules["blog_bot"]
    fake_run = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="12345", stderr="")  # noqa: E731
    with mock.patch.object(subprocess, "run", fake_run):
        import blog_bot
    return blog_bot


def _get(d: dict, path: str):
    for part in path.split("."):
        if not isinstance(d, dict):
            return None
        d = d.get(part)
    return d


class _Doc:
    def __init__(self, doc_id, store):
        self.id, self._store, self.reference = doc_id, store, self

    @property
    def exists(self):
        return self.id in self._store

    def to_dict(self):
        return dict(self._store[self.id]) if self.id in self._store else None

    def get(self):
        return self

    def update(self, fields):
        self._store[self.id].update(fields)

    def set(self, data):
        self._store[self.id] = dict(data)

    def delete(self):
        self._store.pop(self.id, None)


class _Query:
    def __init__(self, store, preds=(), cap=None):
        self._store, self._preds, self._cap = store, list(preds), cap

    def where(self, *args, filter=None):
        field, op, val = (filter.field_path, filter.op_string, filter.value) if filter is not None else args
        assert op == "=="
        return _Query(self._store, self._preds + [(field, val)], self._cap)

    def limit(self, n):
        return _Query(self._store, self._preds, n)

    def stream(self):
        out = [_Doc(k, self._store) for k, v in list(self._store.items())
               if all(_get(v, f) == val for f, val in self._preds)]
        return out[:self._cap] if self._cap else out

    def document(self, doc_id):
        return _Doc(doc_id, self._store)

    def add(self, data):
        doc_id = f"auto{len(self._store)}"
        self._store[doc_id] = dict(data)
        return None, _Doc(doc_id, self._store)


class _DB:
    def __init__(self):
        self.cols = {}

    def collection(self, name):
        return _Query(self.cols.setdefault(name, {}))


RUN = {"at": "2026-12-11T06:00-05:00", "tz": "EST", "scheduled": True,
       "x": {"status": "skipped", "reason": "X credit is used up"}}
T0 = datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc)  # 06:00 EST


def _world(n=3, ready=(0, 1, 2)):
    db = _DB()
    for i in range(n):
        db.cols.setdefault("researchCandidates", {})[f"c{i}"] = {
            "title": f"Pick {i}", "kind": "announcement", "url": f"https://lab.example/{i}",
            "status": "autodrafted", "notified": True, "genRequestId": f"r{i}", "scoutRun": RUN,
            "createdAt": "2026-12-11T11:20:00.000Z", "verdict": {},
            "signals": {"x": {"handles": ["sama", "OpenAI"], "secondary": i == 1}} if i < 2 else {}}
        db.cols.setdefault("blogGenRequests", {})[f"r{i}"] = {"status": "ready" if i in ready else "generating"}
        if i in ready:
            db.cols.setdefault("blogPosts", {})[f"post-{i}"] = _post(i)
    return db


def _post(i):
    return {"slug": f"post-{i}", "title": f"Draft & {i}", "summary": f"Summary {i}",
            "published": False, "generatedBy": "watcher", "genRequestId": f"r{i}",
            "sourceUrl": f"https://lab.example/{i}?a=1&b=2", "heroImage": "https://img/x.png"}


class _TG:
    def __init__(self):
        self.calls = []

    def __call__(self, method, **kw):
        self.calls.append((method, kw))
        return {"ok": True, "result": {"message_id": 900 + len(self.calls)}}

    def of(self, method):
        return [kw for m, kw in self.calls if m == method]


def _visible(text):
    return _html.unescape(re.sub(r"<[^>]+>", "", text))


def test_scout_drafts_are_held_until_the_run_is_complete():
    bb = _bot()
    db, tg = _world(ready=(0, 1)), _TG()
    with mock.patch.object(bb, "tg", tg), mock.patch.object(bb, "DIGEST", True):
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=40))
        bb.notify_ready_drafts(db, now=T0 + timedelta(minutes=40))
    assert tg.calls == [], tg.calls                      # no card yet, and no per-draft cards
    assert not any(c.get("digestSent") for c in db.cols["researchCandidates"].values())


def test_a_card_that_keeps_failing_never_hides_a_draft():
    bb = _bot()
    db = _world()
    calls = []
    def tg_down_for_text(method, **kw):     # the combined card is refused every time
        calls.append(method)
        if method == "sendMessage":
            return {"ok": False, "error": "400"}
        return {"ok": True, "result": {"message_id": 777}}
    with mock.patch.object(bb, "tg", tg_down_for_text), mock.patch.object(bb, "DIGEST", True), \
            mock.patch.object(bb, "DIGEST_WAIT_MIN", 150):
        for minutes in (20, 60, 150):
            bb.notify_scout_digests(db, now=T0 + timedelta(minutes=minutes))
            bb.notify_ready_drafts(db, now=T0 + timedelta(minutes=minutes))
        assert "sendPhoto" not in calls                   # still held inside the window
        bb.notify_ready_drafts(db, now=T0 + timedelta(minutes=20 + 150 + 31))
    assert calls.count("sendPhoto") == 3                  # then each goes out on its own card


def test_one_card_with_run_time_and_a_row_per_draft():
    bb = _bot()
    db, tg = _world(), _TG()
    with mock.patch.object(bb, "tg", tg), mock.patch.object(bb, "DIGEST", True):
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=40))
        bb.notify_ready_drafts(db)
    sends = tg.of("sendMessage")
    assert len(sends) == 1 and len(tg.calls) == 1, tg.calls     # ONE message, nothing else
    card = sends[0]["text"]
    assert card.startswith("🕕 Scout run: Fri 11 Dec 2026, 6:00 AM EST (scheduled)")
    assert "Morning picks: 3 drafts" in card
    assert "X skipped this run: X credit is used up" in card
    assert "via X: @sama, @OpenAI" in card and card.count("secondary source") == 1
    assert "Draft &amp; 0" in card and 'href="https://lab.example/0?a=1&amp;b=2"' in card
    assert card.count("read the full draft") == 3
    rows = sends[0]["reply_markup"]["inline_keyboard"]
    assert [[b["text"] for b in r] for r in rows] == [["✅ Publish 1", "🗑 Reject 1"],
                                                     ["✅ Publish 2", "🗑 Reject 2"],
                                                     ["✅ Publish 3", "🗑 Reject 3"]]
    assert rows[1][0]["callback_data"] == "p:" + bb.tgkey("post-1")
    mid = 901
    for i in range(3):
        p = db.cols["blogPosts"][f"post-{i}"]
        assert p["tgNotified"] and p["tgMessageId"] == mid and p["tgDigestN"] == i + 1 and p["tgDigest"]
    assert all(c["digestSent"] for c in db.cols["researchCandidates"].values())
    # a second pass sends nothing more
    with mock.patch.object(bb, "tg", tg), mock.patch.object(bb, "DIGEST", True):
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=41))
        bb.notify_ready_drafts(db)
    assert len(tg.calls) == 1


def test_tapping_publish_or_reject_redraws_the_shared_card():
    bb = _bot()
    db, tg = _world(), _TG()
    with mock.patch.object(bb, "tg", tg), mock.patch.object(bb, "DIGEST", True), \
            mock.patch.object(bb, "knowledge", None):
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=40))
        bb.handle_callback({"id": "q1", "data": "p:" + bb.tgkey("post-1")}, db)
        edit = tg.of("editMessageText")[-1]
        assert edit["message_id"] == 901
        assert "Published" in edit["text"] and "Pick" not in edit["text"].split("Published")[0][-5:]
        assert [[b["text"] for b in r] for r in edit["reply_markup"]["inline_keyboard"]] == \
            [["✅ Publish 1", "🗑 Reject 1"], ["✅ Publish 3", "🗑 Reject 3"]]
        assert db.cols["blogPosts"]["post-1"]["published"] is True
        assert db.cols["researchCandidates"]["c1"]["scoutDecision"] == "published"
        bb.handle_callback({"id": "q2", "data": "r:" + bb.tgkey("post-0")}, db)
        edit = tg.of("editMessageText")[-1]
        assert "Rejected" in edit["text"] and "post-0" not in db.cols["blogPosts"]
        assert [[b["text"] for b in r] for r in edit["reply_markup"]["inline_keyboard"]] == \
            [["✅ Publish 3", "🗑 Reject 3"]]
        bb.handle_callback({"id": "q3", "data": "p:" + bb.tgkey("post-2")}, db)
        edit = tg.of("editMessageText")[-1]
        assert edit["reply_markup"] == {"inline_keyboard": []}
        assert "Tap Publish or Reject" not in edit["text"]
    # the shared card is never replaced by a single draft's status
    assert tg.of("editMessageCaption") == [] and tg.of("editMessageReplyMarkup") == []


def test_after_the_wait_the_card_goes_with_what_is_ready_and_a_straggler_gets_its_own():
    bb = _bot()
    db, tg = _world(ready=(0, 2)), _TG()
    with mock.patch.object(bb, "tg", tg), mock.patch.object(bb, "DIGEST", True), \
            mock.patch.object(bb, "DIGEST_WAIT_MIN", 150):
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=100))
        assert tg.calls == []
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=200))
        assert len(tg.of("sendMessage")) == 1
        assert "Morning picks: 2 drafts" in tg.of("sendMessage")[0]["text"]
        # the late draft lands, and goes out on its own card
        db.cols["blogGenRequests"]["r1"]["status"] = "ready"
        db.cols["blogPosts"]["post-1"] = _post(1)
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=230))
        bb.notify_ready_drafts(db)
    assert len(tg.of("sendMessage")) + len(tg.of("sendPhoto")) == 2
    assert db.cols["blogPosts"]["post-1"]["tgNotified"] and not db.cols["blogPosts"]["post-1"].get("tgDigest")


def test_failed_pick_is_named_on_the_card_and_old_runs_without_a_time_are_unchanged():
    bb = _bot()
    db, tg = _world(ready=(0, 1)), _TG()
    db.cols["blogGenRequests"]["r2"]["status"] = "failed"
    legacy = _post(9)
    db.cols["blogPosts"]["post-9"] = legacy
    db.cols["researchCandidates"]["c9"] = {"title": "Old", "status": "autodrafted", "genRequestId": "r9"}
    with mock.patch.object(bb, "tg", tg), mock.patch.object(bb, "DIGEST", True):
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=10))
        bb.notify_ready_drafts(db)
    texts = [kw.get("text") or kw.get("caption") for _, kw in tg.calls]
    digest = [t for t in texts if "Morning picks" in t]
    assert len(digest) == 1 and "1 pick could not be drafted" in digest[0]
    assert "Morning picks: 2 drafts" in digest[0]
    assert db.cols["blogPosts"]["post-9"]["tgNotified"] and not db.cols["blogPosts"]["post-9"].get("tgDigest")


def test_digest_off_restores_one_card_per_draft():
    bb = _bot()
    db, tg = _world(), _TG()
    with mock.patch.object(bb, "tg", tg), mock.patch.object(bb, "DIGEST", False):
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=40))
        bb.notify_ready_drafts(db)
    assert len(tg.calls) == 3 and all(m == "sendPhoto" for m, _ in tg.calls)
    assert "via X: @sama, @OpenAI" in tg.calls[0][1]["caption"]


def test_reply_with_a_number_rewrites_that_drafts_caption():
    bb = _bot()
    db, tg = _world(), _TG()
    with mock.patch.object(bb, "tg", tg), mock.patch.object(bb, "DIGEST", True):
        bb.notify_scout_digests(db, now=T0 + timedelta(minutes=40))
        assert bb.handle_caption_edit({"message_id": 901}, "2 A sharper caption", db=db) is True
        assert db.cols["blogPosts"]["post-1"]["linkedinPost"].startswith("A sharper caption")
        assert "linkedinPost" not in db.cols["blogPosts"]["post-0"]
        n = len(tg.calls)
        assert bb.handle_caption_edit({"message_id": 901}, "no number here", db=db) is True
        assert "draft number" in tg.calls[n][1]["text"]
        assert bb.handle_caption_edit({"message_id": 901}, "7 nope", db=db) is True
        assert "no draft 7" in tg.calls[-1][1]["text"]
        assert "linkedinPost" not in db.cols["blogPosts"]["post-0"]


def test_card_fits_telegram_and_lists_x_accounts_on_the_first_run():
    bb = _bot()
    checked = [{"h": f"handle{i:02d}", "name": "N" * 40, "verified": i % 2 == 0} for i in range(20)]
    run = {**RUN, "x": {"status": "ok", "checked": checked, "missing": ["ghost"], "gap_h": 30}}
    dg = {"run": run, "failed": 0, "items": [
        {"n": i + 1, "slug": "s" * 60 + str(i), "key": "k", "title": "T&" * 200, "summary": "S" * 900,
         "src": "https://e.example/" + "p" * 300, "kind": "research",
         "bits": ["⚠️ below bar (thin day)", "via X: @a, @b, @c, @d +3", "⚠️ secondary source"]}
        for i in range(5)]}
    text = bb._digest_text(dg)
    assert bb._tg_len(text) <= 4096, bb._tg_len(text)
    assert len(_visible(text)) <= 4096
    assert "X accounts checked" in text and "Not found on X: @ghost" in text
    assert "not been read for about 78 hours; posts older than 48 hours were skipped" in text
    assert "X skipped" not in text
    for i in range(1, 6):
        assert f"<b>{i}.</b>" in text
    assert text.count("<b>") == text.count("</b>") and text.count("<a ") == text.count("</a>")
    short = bb._digest_text({**dg, "items": dg["items"][:2], "run": {**RUN, "x": {"status": "off"}}})
    assert "X skipped" not in short and "X accounts" not in short
    assert "S" * 100 in short                             # summaries shown when there is room
    one = bb._digest_text({**dg, "items": dg["items"][:1]})
    assert "N" * 40 in one                                # names shown when there is room


if __name__ == "__main__":
    bad = 0
    for k, f in sorted(globals().items()):
        if k.startswith("test_") and callable(f):
            try:
                f()
                print("ok  " + k)
            except Exception:
                import traceback
                bad += 1
                print("FAIL " + k)
                traceback.print_exc()
    print(f"{'all passed' if not bad else str(bad) + ' failed'}")
    sys.exit(1 if bad else 0)
