"""Regression test: the blog bot's queue, approval cards and website sync."""
import builtins
import contextlib
import importlib
import io
import types
import unittest
from html.parser import HTMLParser
from unittest import mock

# The bot looks up its secrets with an external tool at import time. Hand it a
# mock for the process-launching stdlib module, so that no binary ever runs.
_TOOL = mock.MagicMock()
_TOOL.run.return_value = types.SimpleNamespace(returncode=0, stdout="12345", stderr="")
_real_import = builtins.__import__


def _stubbing_import(name, globals=None, locals=None, fromlist=(), level=0):
    module = _real_import(name, globals, locals, fromlist, level)
    importer = (globals or {}).get("__name__", "")
    if importer.endswith("blog_bot") and hasattr(module, "Popen"):
        return _TOOL
    return module


with mock.patch.object(builtins, "__import__", _stubbing_import):
    bb = importlib.import_module("scripts.blog_bot")

_FILTER_MODULE = "google.cloud.firestore_v1.base_query"


class Doc:
    def __init__(self, store, key):
        self.store, self.id, self.reference = store, key, self

    @property
    def exists(self):
        return self.id in self.store

    def to_dict(self):
        return dict(self.store[self.id]) if self.exists else None

    def get(self):
        return self

    def update(self, fields):
        self.store[self.id].update(fields)

    def delete(self):
        self.store.pop(self.id, None)


class Query:
    def __init__(self, store, tests=(), cap=None):
        self.store, self.tests, self.cap = store, tests, cap

    def where(self, field=None, op=None, value=None, filter=None):
        if filter is not None:
            field, op, value = filter.field_path, filter.op_string, filter.value
        wanted = op == "=="

        def test(d):
            return field in d and (d[field] == value) is wanted

        return Query(self.store, self.tests + (test,), self.cap)

    def limit(self, n):
        return Query(self.store, self.tests, n)

    def stream(self):
        hits = [Doc(self.store, k) for k, v in list(self.store.items())
                if all(t(v) for t in self.tests)]
        return hits[:self.cap]

    def document(self, key):
        return Doc(self.store, key)

    def add(self, data):
        key = "new%d" % len(self.store)
        self.store[key] = dict(data)
        return (None, Doc(self.store, key))


class DB:
    def __init__(self, **collections):
        self.data = {k: dict(v) for k, v in collections.items()}

    def collection(self, name):
        return Query(self.data.setdefault(name, {}))

    def rows(self, name):
        return list(self.data.get(name, {}).values())


def post(slug, **extra):
    d = {"slug": slug, "title": "Title " + slug, "summary": "s", "published": False,
         "generatedBy": "watcher"}
    d.update(extra)
    return d


IMAGE = "https://example.com/a.png"


class BlogBotTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.failing = set()
        self.default_db = DB()
        self.knowledge = mock.MagicMock()
        for patcher in (
            mock.patch.object(bb, "tg", self.fake_tg),
            mock.patch.object(bb, "_db", lambda: self.default_db),
            mock.patch.object(bb, "knowledge", self.knowledge),
            # Default: the client library's filter class is unavailable.
            mock.patch.dict("sys.modules", {_FILTER_MODULE: None}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        if hasattr(bb, "_awaiting_sync"):
            bb._awaiting_sync.clear()
            bb._initial_sync_done = False
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def fake_tg(self, method, **params):
        self.calls.append((method, params))
        if method in self.failing:
            return {"ok": False}
        if method == "getFile":
            return {"ok": True, "result": {"file_path": "x"}}
        return {"ok": True, "result": {"message_id": 100 + len(self.calls)}}

    def methods(self):
        return [m for m, _ in self.calls]

    def texts(self):
        return "\n".join(p.get("text", "") for m, p in self.calls if m == "sendMessage")

    def call(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except TypeError as e:
            self.fail("the injected database is not accepted: %s" % e)

    def test_ideas_and_documents_use_the_given_database(self):
        db = DB()
        self.call(bb.handle_message, {"text": "an idea"}, db=db)
        self.assertEqual([r["topic"] for r in db.rows("blogGenRequests")], ["an idea"])
        reader = mock.MagicMock()
        reader.return_value.__enter__.return_value.read.return_value = b"pdf"
        with mock.patch.object(bb.urllib.request, "urlopen", reader), \
                mock.patch.object(bb, "extract_pdf_text", lambda b: "body"):
            self.call(bb.handle_message,
                      {"document": {"file_name": "a.pdf", "file_id": "f"},
                       "caption": "from a file"}, db=db)
        self.assertIn("from a file", [r["topic"] for r in db.rows("blogGenRequests")])
        self.assertEqual(self.default_db.rows("blogGenRequests"), [])
        bb.create_request("no database given")
        self.assertEqual(len(self.default_db.rows("blogGenRequests")), 1)

    def test_replies_edit_captions_and_other_text_is_an_idea(self):
        db = DB(blogPosts={"a": post("a", tgMessageId=7),
                           "n": post("n", tgMessageId=None)})
        self.call(bb.handle_message,
                  {"text": "new caption", "reply_to_message": {"message_id": 7}}, db=db)
        self.assertIn("new caption", db.data["blogPosts"]["a"].get("linkedinPost", ""))
        self.assertEqual(db.rows("blogGenRequests"), [])
        self.call(bb.handle_message,
                  {"text": "unrelated", "reply_to_message": {"message_id": 999}}, db=db)
        self.assertEqual([r["topic"] for r in db.rows("blogGenRequests")], ["unrelated"])
        self.assertIs(self.call(bb.handle_caption_edit, {}, "x", db=db), False)
        self.assertNotIn("linkedinPost", db.data["blogPosts"]["n"])
        with mock.patch.object(bb, "handle_caption_edit") as edit:
            self.call(bb.handle_message, {"text": "plain"}, db=db)
            self.call(bb.handle_message,
                      {"text": "/queue", "reply_to_message": {"message_id": 7}}, db=db)
        edit.assert_not_called()
        self.assertEqual(len(db.rows("blogGenRequests")), 2)

    def check_queue(self):
        db = DB(blogGenRequests={s: {"topic": "topic-" + s, "status": s}
                                 for s in ("queued", "generating", "done")},
                blogPosts={"d": post("d"), "p": post("p", published=True),
                           "m": post("m", generatedBy="human")})
        self.calls.clear()
        self.call(bb.handle_message, {"text": "/queue"}, db=db)
        out = self.texts()
        for shown in ("topic-queued", "topic-generating", "Title d"):
            self.assertIn(shown, out)
        for hidden in ("topic-done", "Title p", "Title m"):
            self.assertNotIn(hidden, out)
        self.assertEqual(len(db.rows("blogGenRequests")), 3)

    def test_queue_listing_with_plain_filters(self):
        self.check_queue()

    def test_queue_listing_with_filter_objects(self):
        class FieldFilter:
            def __init__(self, field_path, op_string, value):
                self.field_path, self.op_string, self.value = field_path, op_string, value

        fake = types.ModuleType(_FILTER_MODULE)
        fake.FieldFilter = FieldFilter
        with mock.patch.dict("sys.modules", {_FILTER_MODULE: fake}):
            self.check_queue()

    def test_notified_drafts_are_synced_after_website_publish(self):
        db = DB(blogPosts={
            "photo": post("photo", heroImage=IMAGE),
            "text": post("text"),
            "old": post("old", tgNotified=True, tgMessageId=5, tgIsPhoto=False),
            "gone": post("gone", tgNotified=True, tgMessageId=6),
            "manual": post("manual", generatedBy="human"),
            "live": post("live", published=True),
        })
        rows = db.data["blogPosts"]
        bb.sync_published_elsewhere(db)
        bb.notify_ready_drafts(db)
        self.assertEqual(self.methods(), ["sendPhoto", "sendMessage"])
        self.assertIs(rows["photo"].get("tgIsPhoto"), True)
        self.assertIs(rows["text"].get("tgIsPhoto"), False)
        self.calls.clear()
        bb.sync_published_elsewhere(db)
        self.assertEqual(self.calls, [])
        removed = rows.pop("gone")
        for slug in ("photo", "text", "old"):
            rows[slug].update(published=True, publishedAt="when-" + slug)
        bb.sync_published_elsewhere(db)
        self.assertEqual(self.methods().count("editMessageCaption"), 1)
        self.assertEqual(self.methods().count("editMessageText"), 2)
        for slug in ("photo", "text", "old"):
            self.assertIs(rows[slug].get("tgSynced"), True)
        self.assertEqual(
            sorted((c.args[0], c.args[-1]) for c in self.knowledge.publish_entry.call_args_list),
            [(s, "when-" + s) for s in ("old", "photo", "text")])
        self.calls.clear()
        rows["gone"] = dict(removed, published=True)
        bb.sync_published_elsewhere(db)
        self.assertEqual(self.calls, [])

    def test_failed_photo_is_recorded_as_a_text_card(self):
        self.failing = {"sendPhoto"}
        db = DB(blogPosts={"a": post("a", heroImage=IMAGE)})
        bb.notify_ready_drafts(db)
        self.assertIs(db.data["blogPosts"]["a"].get("tgIsPhoto"), False)

    def test_first_sync_catches_up_after_restart(self):
        db = DB(blogPosts={"a": post("a", published=True, tgNotified=True, tgMessageId=3)})
        bb.sync_published_elsewhere(db)
        self.assertIs(db.data["blogPosts"]["a"].get("tgSynced"), True)
        self.assertIn("editMessageText", self.methods())

    def test_publish_and_reject_buttons(self):
        db = DB(blogPosts={
            "a": post("a", tgKey="ka", tgMessageId=1, tgNotified=True),
            "s": post("s", tgKey="ks", tgMessageId=2, privacyFlag=True),
            "r": post("r", tgKey="kr", tgMessageId=3),
        })
        rows = db.data["blogPosts"]
        bb.handle_callback({"id": "1", "data": "p:ka"}, db)
        self.assertIs(rows["a"]["published"], True)
        self.assertIs(rows["a"].get("tgSynced"), True)
        self.assertEqual(self.knowledge.publish_entry.call_args.args[-1], rows["a"]["publishedAt"])
        bb.handle_callback({"id": "2", "data": "p:ks"}, db)
        self.assertEqual(self.knowledge.publish_entry.call_count, 1)
        bb.handle_callback({"id": "3", "data": "r:kr"}, db)
        self.assertNotIn("r", rows)

    def test_status_edit_matches_the_card_type(self):
        bb._edit_status(1, post("a", heroImage=IMAGE, tgIsPhoto=False), "ok")
        self.assertNotIn("editMessageCaption", self.methods())
        self.assertIn("editMessageText", self.methods())
        self.calls.clear()
        bb._edit_status(1, post("a", heroImage=IMAGE), "ok")
        self.assertIn("editMessageCaption", self.methods())
        self.assertNotIn("editMessageText", self.methods())
        self.calls.clear()
        self.failing = {"editMessageCaption"}
        bb._edit_status(1, post("a", heroImage=IMAGE), "ok")
        self.assertIn("editMessageText", self.methods())

    def test_research_card_link_survives_special_characters(self):
        def links(url):
            found = []

            class Links(HTMLParser):
                def handle_starttag(self, tag, attrs):
                    if tag == "a":
                        found.append(dict(attrs).get("href"))

            Links().feed(bb._research_card({"title": "t", "url": url}))
            return found

        url = 'https://example.com/?a=1&copy=2&q="x"'
        self.assertEqual(links(url), [url])
        self.assertEqual(links(None), [""])

    def test_research_cards_and_drafting(self):
        db = DB(researchCandidates={
            "n": {"title": "fresh", "status": "recommended"},
            "o": {"title": "seen", "status": "recommended", "notified": True},
            "k": {"title": "skipped-one", "status": "skipped"},
        })
        bb.notify_research_candidates(db)
        self.assertEqual(self.methods(), ["sendMessage"])
        self.assertIn("fresh", self.texts())
        bb.handle_callback({"id": "1", "data": "rd:n"}, db)
        self.assertEqual([r["title"] for r in db.rows("blogGenRequests")], ["fresh"])
        self.assertEqual(self.default_db.rows("blogGenRequests"), [])


if __name__ == "__main__":
    unittest.main()
