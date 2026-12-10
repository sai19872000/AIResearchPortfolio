"""test_scout_x.py — the X (Twitter) signal source for the research scout (x_source.py).

What must hold (decision card 20261210_180953):
  * no token -> X is skipped silently and the free feeds are untouched
  * an X failure -> skipped with a plain reason; nothing raised into the scout
  * reposts never count; people's replies never count; a lab's reply to itself does
  * a post that quotes another uses the quoted post's link
  * the candidate is the linked ARTICLE (news -> the lab page inside it, else flagged
    secondary), never the post; nothing of the post's text is stored
  * same article from a feed and from X -> one candidate carrying the X handles
  * seen post ids expire after 30 days; catch-up never reaches past 48 hours (and says so)
  * a per-account cursor: nothing bought twice, and a run cut short by the read cap is
    finished by the next run (critic round 1, blocker 1)
  * a dead or login-walled lab link is dropped; only a bot wall keeps a lab page (blocker 2)
  * a dry run reads but records nothing
  * hostile pages cannot stall the run; the token never reaches a gate session
All offline: the X API, page fetches and arXiv are injected fakes.
Run: python3 scripts/run_tests.py
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import x_source as xs  # noqa: E402

NOW = datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc)
USERS = {"sama": "1", "OpenAI": "2", "AnthropicAI": "3", "simonw": "4"}


def _user(h):
    return {"id": USERS[h], "username": h, "name": h.upper(), "verified": True}


def _fake_x(timelines: dict, calls: list | None = None, fail: dict | None = None):
    """timelines: {user_id: {"data": [...], "includes": {...}}}; fail: {path_prefix: XError}."""
    def get(path, params, tok):
        if calls is not None:
            calls.append((path, dict(params)))
        for pre, err in (fail or {}).items():
            if path.startswith(pre):
                raise err
        if path == "/users/by":
            names = params["usernames"].split(",")
            return {"data": [_user(h) for h in names if h in USERS]}
        uid = path.split("/")[2]
        return timelines.get(uid, {"data": []})
    return get


def _sid(dt):
    """A realistic X post id minted at `dt` (ids carry their creation time)."""
    return str((int(dt.timestamp() * 1000) - 1288834974657) << 22)


def _tw(tid, author, urls=(), reply_to=None, refs=()):
    t = {"id": tid, "author_id": author, "text": "SECRET TWEET TEXT should never be stored",
         "entities": {"urls": [{"expanded_url": u} for u in urls]}}
    if reply_to:
        t["in_reply_to_user_id"] = reply_to
    if refs:
        t["referenced_tweets"] = [{"type": k, "id": i} for k, i in refs]
    return t


def test_link_classes_and_keys():
    assert xs.link_class("https://x.com/sama/status/1") == "skip"
    assert xs.link_class("https://youtu.be/abc") == "skip"
    assert xs.link_class("https://arxiv.org/abs/2612.01234v2") == "arxiv"
    assert xs.link_class("https://huggingface.co/papers/2612.01234") == "arxiv"
    assert xs.link_class("https://openai.com/index/gpt-9/") == "primary"
    assert xs.link_class("https://www.theverge.com/ai/1") == "secondary"
    assert xs.link_class("https://someco.dev/launch") == "other"
    assert xs.norm_url("https://arxiv.org/pdf/2612.01234v3") == "arxiv:2612.01234"
    assert (xs.norm_url("https://WWW.OpenAI.com/index/gpt-9/?utm_source=x&id=7#top")
            == "https://openai.com/index/gpt-9?id=7")
    assert xs.cand_key({"source_id": "arxiv:2612.01234", "url": "https://arxiv.org/abs/2612.01234"}) \
        == "arxiv:2612.01234"


def test_twenty_approved_accounts_and_lab_split():
    with mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": ""}):
        acc = xs.accounts()
    assert len(acc) == 20 and len({a.lower() for a in acc}) == 20
    for h in ("sundarpichai", "demishassabis", "sama", "GoogleDeepMind", "googledevs", "OpenAIDevs",
              "OpenAI", "koraykv", "OfficialLoganK", "GoogleAIStudio", "gdb", "AnthropicAI",
              "claudeai", "huggingface", "AIatMeta", "MistralAI", "Alibaba_Qwen", "deepseek_ai",
              "NVIDIAAI", "simonw"):
        assert h in acc, h
    assert xs.is_lab("OpenAI") and xs.is_lab("claudeai")
    assert not xs.is_lab("sama") and not xs.is_lab("simonw")


def test_token_from_env_or_one_key_of_secrets_file():
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "secrets.env"
        with mock.patch.object(xs, "SECRETS_FILE", f), mock.patch.dict(os.environ, {"X_BEARER_TOKEN": ""}):
            assert xs.token() == ""                           # no file: no token
            f.write_text("OTHER=1\nexport X_BEARER_TOKEN='abc123'\n")
            assert xs.token() == "abc123"
            assert "X_BEARER_TOKEN" not in os.environ or os.environ["X_BEARER_TOKEN"] == ""
        with mock.patch.dict(os.environ, {"X_BEARER_TOKEN": "envtok"}):
            assert xs.token() == "envtok"


def test_no_token_skips_x_and_leaves_feeds_untouched():
    cands = [{"kind": "announcement", "source": "openai", "source_id": "u", "url": "https://openai.com/a",
              "title": "A", "signals": {}}]
    before = json.dumps(cands)
    with tempfile.TemporaryDirectory() as d, mock.patch.object(xs, "token", lambda: ""):
        def boom(*a, **k):
            raise AssertionError("X must not be called without a token")
        st = xs.run(cands, Path(d) / "s.json", NOW, get=boom, resolve_fn=boom)
        assert st == {"status": "off"}
        assert not (Path(d) / "s.json").exists()
    assert json.dumps(cands) == before


def test_x_failure_is_a_clean_skip_with_a_reason():
    for code, body, want in [(402, "", "credit"), (401, "", "token"), (429, "UsageCapExceeded", "spending limit"),
                             (503, "", "down")]:
        assert want in xs.reason_for(code, body), (code, xs.reason_for(code, body))
    with tempfile.TemporaryDirectory() as d, mock.patch.object(xs, "token", lambda: "t"):
        get = _fake_x({}, fail={"/users/by": xs.XError("X credit is used up")})
        cands = []
        st = xs.run(cands, Path(d) / "s.json", NOW, get=get)
        assert st == {"status": "skipped", "reason": "X credit is used up"}
        assert cands == []
        # any other bug in the reader is also contained
        st = xs.run([], Path(d) / "s.json", NOW, get=lambda *a: 1 / 0)
        assert st["status"] == "skipped" and "ZeroDivisionError" in st["reason"]


def test_collect_rules_reposts_replies_quotes_and_shared_links():
    tl = {
        "1": {"data": [  # sama: a person
            _tw("10", "1", ["https://openai.com/index/gpt-9/"]),
            _tw("11", "1", ["https://openai.com/index/rt/"], refs=[("retweeted", "99")]),  # repost
            _tw("12", "1", ["https://someco.dev/x"], reply_to="777"),                      # reply to someone
        ]},
        "2": {"data": [  # OpenAI: a lab
            _tw("20", "2", ["https://openai.com/index/gpt-9/?utm_source=x"]),
            _tw("21", "2", ["https://openai.com/index/self-reply/"], reply_to="2"),        # lab self-reply: kept
            _tw("22", "2", ["https://openai.com/index/other-reply/"], reply_to="555"),     # lab reply to other
        ]},
        "3": {"data": [_tw("30", "3", [], refs=[("quoted", "31")])],                         # quote, no own link
              "includes": {"tweets": [_tw("31", "9", ["https://www.anthropic.com/news/claude-9"])]}},
        "4": {"data": [_tw("40", "4", ["https://x.com/sama/status/1", "https://youtu.be/z"])]},  # no article
    }
    calls = []
    state = {}
    with mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": "sama,OpenAI,AnthropicAI,simonw"}):
        links, st = xs.collect(state, "tok", NOW, _fake_x(tl, calls))
    assert st["status"] == "ok" and st["lookups"] == 4
    assert [c["h"] for c in st["checked"]] == ["sama", "OpenAI", "AnthropicAI", "simonw"]
    assert "https://openai.com/index/rt/" not in links
    assert "https://someco.dev/x" not in links
    assert "https://openai.com/index/other-reply/" not in links
    assert links["https://openai.com/index/self-reply/"]["handles"] == ["OpenAI"]
    assert links["https://www.anthropic.com/news/claude-9"]["handles"] == ["AnthropicAI"]
    assert links["https://openai.com/index/gpt-9/"]["handles"] == ["sama"]
    assert len(links) == 4
    # people exclude replies at the API (fewer billed reads); labs keep them
    params = {p.split("/")[2]: q for p, q in calls if p.endswith("/tweets")}
    assert params["1"]["exclude"] == "retweets,replies" and params["2"]["exclude"] == "retweets"
    assert params["1"]["start_time"] == (NOW - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # state: ids pinned, posts seen, last good run; never the post text
    assert state["accounts"]["sama"]["id"] == "1" and state["last_ok"] == NOW.isoformat()
    assert "10" in state["seen"]
    assert "SECRET" not in json.dumps(state)
    # second run: the same posts are not counted twice, no new lookups
    calls.clear()
    with mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": "sama,OpenAI,AnthropicAI,simonw"}):
        links2, st2 = xs.collect(state, "tok", NOW + timedelta(hours=24), _fake_x(tl, calls))
    assert links2 == {} and st2["lookups"] == 0
    assert not any(p == "/users/by" for p, _ in calls)


def test_read_cap_and_mid_run_failure_are_partial_and_do_not_advance_last_ok():
    many = {"1": {"data": [_tw(str(100 + i), "1", [f"https://someco.dev/{i}"]) for i in range(30)]},
            "2": {"data": [_tw("200", "2", ["https://openai.com/index/a"])]}}
    state = {}
    with mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": "sama,OpenAI"}), \
            mock.patch.object(xs, "DAILY_READ_CAP", 10):
        links, st = xs.collect(state, "t", NOW, _fake_x(many))
    assert st["status"] == "partial" and "cap" in st["reason"]
    assert "last_ok" not in state
    state = {}
    with mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": "sama,OpenAI"}):
        links, st = xs.collect(state, "t", NOW, _fake_x(many, fail={"/users/2/": xs.XError("X was down (HTTP 503)")}))
    assert st["status"] == "partial" and st["reason"] == "X was down (HTTP 503)"
    assert len(links) == 30 and "last_ok" not in state


def test_seen_ids_expire_after_30_days_and_catch_up_is_capped_at_48h():
    state = {"seen": {"old": (NOW - timedelta(days=31)).isoformat(), "new": (NOW - timedelta(days=2)).isoformat()}}
    assert xs.prune_seen(state, NOW) == 1 and list(state["seen"]) == ["new"]
    assert abs((xs.id_time(_sid(NOW)) - NOW).total_seconds()) < 1
    acc = {"sama": {"id": "1", "handle": "sama", "name": "S", "verified": True}}
    fmt = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    cases = [  # (state extras, expected params, gap named)
        ({"read_at": {"1": (NOW - timedelta(days=5)).isoformat()}},
         {"start_time": fmt(NOW - timedelta(hours=48))}, 72),
        ({"read_at": {"1": (NOW - timedelta(hours=20)).isoformat()}},
         {"start_time": fmt(NOW - timedelta(hours=20))}, None),
        ({"cursor": {"1": _sid(NOW - timedelta(hours=30))}, "read_at": {"1": (NOW - timedelta(hours=24)).isoformat()}},
         {"since_id": _sid(NOW - timedelta(hours=30))}, None),
        ({"cursor": {"1": _sid(NOW - timedelta(hours=60))}, "read_at": {"1": (NOW - timedelta(hours=24)).isoformat()}},
         {"start_time": fmt(NOW - timedelta(hours=24))}, None),   # stale cursor: window from last read
    ]
    for extra, want, gap in cases:
        calls = []
        state = {"accounts": dict(acc), **{k: dict(v) for k, v in extra.items()}}
        with mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": "sama"}):
            _, st = xs.collect(state, "t", NOW, _fake_x({}, calls))
        p = calls[0][1]
        for k, v in want.items():
            assert p.get(k) == v, (extra, p)
        assert ("since_id" in p) != ("start_time" in p), p
        assert st.get("gap_h") == gap, (extra, st)


def test_cursor_means_nothing_is_bought_twice_and_a_capped_run_is_finished_next_time():
    # five accounts, cap 100 posts a run, each account has 40 new posts: run 1 reads 3
    def page(uid, n, t0):
        return {"data": [_tw(_sid(t0 - timedelta(minutes=i + 1)), uid, [f"https://someco.dev/{uid}/{i}"]) for i in range(n)],
                "meta": {"newest_id": _sid(t0 - timedelta(minutes=1)), "result_count": n}}
    users = {"a": "1", "b": "2", "c": "3", "d": "4", "e": "5"}
    def lookup(path, params, tok):
        return {"data": [{"id": users[h], "username": h, "name": h} for h in params["usernames"].split(",")]}
    state, reads_by_run = {}, []
    for day in range(3):
        now = NOW + timedelta(days=day)
        calls = []
        def get(path, params, tok, now=now, calls=calls):
            if path == "/users/by":
                return lookup(path, params, tok)
            uid = path.split("/")[2]
            calls.append((uid, dict(params)))
            if "since_id" in params and day > 0 and uid in {"1", "2", "3"} and day == 1:
                return {"data": [], "meta": {"result_count": 0}}   # nothing new since the cursor
            return page(uid, 40, now)
        with mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": "a,b,c,d,e"}), \
                mock.patch.object(xs, "DAILY_READ_CAP", 100):
            links, st = xs.collect(state, "t", now, get)
        reads_by_run.append([u for u, _ in calls])
        if day == 0:
            assert [u for u, _ in calls] == ["1", "2", "3"] and st["status"] == "partial"
            assert set(state["cursor"]) == {"1", "2", "3"}
        if day == 1:
            # the two accounts run 1 never reached are read FIRST, and the three it did read
            # are asked only for posts newer than their cursor
            assert [u for u, _ in calls][:2] == ["4", "5"], calls
            for u, p in calls:
                if u in {"1", "2", "3"}:
                    assert "since_id" in p and "start_time" not in p, p
            assert set(state["cursor"]) == {"1", "2", "3", "4", "5"}
    assert all(u in sum(reads_by_run, []) for u in users.values())


def test_missing_handles_are_rechecked_weekly_and_the_first_list_survives_an_x_failure():
    looked = []
    def get(path, params, tok):
        if path == "/users/by":
            looked.append(params["usernames"])
            return {"data": [_user("sama")]}
        raise xs.XError("X was down (HTTP 503)")
    with tempfile.TemporaryDirectory() as d, mock.patch.object(xs, "token", lambda: "t"), \
            mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": "sama,ghost_handle"}):
        st = xs.run([], Path(d) / "s.json", NOW, get=get)
        assert st["status"] == "skipped" and st["reason"] == "X was down (HTTP 503)"
        assert [c["h"] for c in st["checked"]] == ["sama"] and st["missing"] == ["ghost_handle"]
        xs.run([], Path(d) / "s.json", NOW + timedelta(days=1), get=get)
        xs.run([], Path(d) / "s.json", NOW + timedelta(days=8), get=get)
    assert looked == ["sama,ghost_handle", "ghost_handle"], looked


def _page(title, desc="", body_links=(), canonical=None, article=True):
    links = "".join(f'<a href="{u}">x</a>' for u in body_links)
    canon = f'<link rel="canonical" href="{canonical}">' if canonical else ""
    main = f"<article>{links}</article>" if article else links
    return (f'<html><head><title>{title}</title><meta property="og:description" content="{desc}">'
            f'{canon}</head><body><nav><a href="https://github.com/">gh</a></nav>{main}</body></html>')


def test_resolve_follows_news_to_the_lab_page_or_flags_secondary():
    pages = {
        "https://www.theverge.com/ai/1": ("https://www.theverge.com/ai/1",
                                          _page("Verge story", body_links=["https://openai.com/about",
                                                                           "https://openai.com/index/gpt-9/"])),
        "https://openai.com/index/gpt-9/": ("https://openai.com/index/gpt-9/",
                                            _page("Introducing GPT-9", "what shipped")),
        "https://techcrunch.com/2/": ("https://techcrunch.com/2/", _page("TC story only", "d")),
        "https://someco.dev/launch": ("https://someco.dev/launch",
                                      _page("SomeCo launch", "d", canonical="https://someco.dev/launch/")),
    }
    fetch = lambda u: pages.get(u)  # noqa: E731
    r = xs.resolve("https://www.theverge.com/ai/1", fetch=fetch)
    assert r["url"] == "https://openai.com/index/gpt-9/" and r["title"] == "Introducing GPT-9"
    assert r["secondary"] is False and r["abstract"] == "what shipped"
    r = xs.resolve("https://techcrunch.com/2/", fetch=fetch)
    assert r["secondary"] is True and r["title"] == "TC story only"
    r = xs.resolve("https://someco.dev/launch", fetch=fetch)
    assert r["url"] == "https://someco.dev/launch/" and r["source_id"] == "https://someco.dev/launch"
    # a lab page behind a bot wall keeps the pick, titled from X's link card or the slug
    r = xs.resolve("https://openai.com/index/new-model/", {"title": "New model"}, fetch=lambda u: xs.BLOCKED)
    assert r["title"] == "New model"
    r = xs.resolve("https://openai.com/index/new-model/", None, fetch=lambda u: xs.BLOCKED)
    assert r["title"] == "New Model"
    # a dead or login-walled lab link is dropped, and so is anything else that cannot be opened
    assert xs.resolve("https://github.com/someorg/gone-repo", {"title": "Gone"}, fetch=lambda u: None) is None
    assert xs.resolve("https://paywalled.example/story", fetch=lambda u: None) is None
    assert xs.resolve("https://paywalled.example/story", fetch=lambda u: xs.BLOCKED) is None
    # arXiv links become the paper (title/abstract from arXiv), never the post
    r = xs.resolve("https://arxiv.org/abs/2612.01234v2",
                   arxiv=lambda aid: {"title": "Paper T", "abstract": "Abs", "authors": ["A"]})
    assert r["kind"] == "research" and r["source_id"] == "arxiv:2612.01234"
    assert r["url"] == "https://arxiv.org/abs/2612.01234"


def test_links_never_reach_internal_addresses_and_news_hops_once():
    pub = lambda host, port, proto=None: [(2, 1, 6, "", ("93.184.215.14", port))]  # noqa: E731
    for u, want in [("https://openai.com/x", True), ("http://openai.com/x", True),
                    ("file:///etc/passwd", False), ("ftp://openai.com/x", False), ("https:///nohost", False)]:
        assert xs.public_url(u, resolver=pub) is want, u
    for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1", "fd00::1", "0.0.0.0"):
        res = lambda host, port, proto=None, ip=ip: [(2, 1, 6, "", (ip, port))]  # noqa: E731
        assert xs.public_url("http://looks-public.example/", resolver=res) is False, ip
    def dns_fail(*a, **k):
        raise OSError("no such host")
    assert xs.public_url("https://nope.example/", resolver=dns_fail) is False
    with mock.patch.object(xs, "public_url", lambda u: False):
        assert xs.fetch_page("http://127.0.0.1:8080/admin") is None
    # a redirect into the LAN is refused mid-flight
    with mock.patch.object(xs, "public_url", lambda u: "192.168" not in u):
        try:
            xs._PublicOnly().redirect_request(None, None, 302, "Found", {}, "http://192.168.1.1/")
            raise AssertionError("redirect to a LAN address was allowed")
        except xs.urllib.error.URLError:
            pass
    # news -> lab link that redirects back to news -> ... stops after one hop
    seen = []
    def fetch(u):
        seen.append(u)
        return (f"https://techcrunch.com/story-{len(seen)}",
                _page("Story", body_links=[f"https://openai.com/index/loop-{len(seen)}"]))
    r = xs.resolve("https://techcrunch.com/a", fetch=fetch)
    assert seen == ["https://techcrunch.com/a", "https://openai.com/index/loop-1"], seen
    assert r["secondary"] is True


def test_fetch_page_tells_a_bot_wall_from_a_dead_or_login_walled_page():
    import io
    import urllib.error

    class _Resp(io.BytesIO):
        def __init__(self, final, body, ctype="text/html"):
            super().__init__(body.encode())
            self._final, self.headers = final, {"Content-Type": ctype}

        def geturl(self):
            return self._final

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(result):
        def open_(req, timeout=None):
            if isinstance(result, Exception):
                raise result
            return result
        return types.SimpleNamespace(open=open_)

    import types
    url = "https://github.com/someorg/repo"
    err = lambda code: urllib.error.HTTPError(url, code, "x", {}, None)  # noqa: E731
    cases = [(err(404), None), (err(410), None), (err(403), xs.BLOCKED), (err(429), xs.BLOCKED),
             (err(503), xs.BLOCKED), (urllib.error.URLError("dns"), None),
             (_Resp("https://github.com/login?return_to=x", "<html>sign in</html>"), None),
             (_Resp(url, "<html><title>Just a moment...</title></html>"), xs.BLOCKED),
             (_Resp(url, "%PDF-1.7", "application/pdf"), None)]
    with mock.patch.object(xs, "public_url", lambda u: True):
        for result, want in cases:
            with mock.patch.object(xs, "_OPENER", opener(result)):
                assert xs.fetch_page(url) == want, (result, want)
        with mock.patch.object(xs, "_OPENER", opener(_Resp(url, "<html><title>Repo</title></html>"))):
            assert xs.fetch_page(url)[0] == url


def test_hostile_pages_parse_fast_and_link_following_has_a_time_budget():
    import time
    for body in ("<meta " * 250000, "<article " * 170000, "<title>" + "a" * 1_500_000,
                 '<link rel="canonical" ' * 200000, "<a href=\"https://openai.com/" + "x" * 1_500_000):
        t = time.monotonic()
        xs.page_info("https://e.example/a", body)
        xs.original_link(body, "e.example")
        assert time.monotonic() - t < 3, body[:20]
    good = ('<meta content="D &amp; more" name="description"><meta property="og:title" content="OG">'
            '<link href="https://e.example/canon" rel="canonical"><title>T</title>')
    assert xs.page_info("https://e.example/a", good) == {"url": "https://e.example/canon", "title": "OG",
                                                        "abstract": "D & more"}
    import itertools
    ticks = itertools.count(0, 100)       # every clock read is 100 s later; budget ends at 300
    links = {f"https://n{i}.example/a": {"handles": ["gdb"], "meta": {}} for i in range(10)}
    stub = lambda u, m: {"kind": "announcement", "source_id": u, "url": u, "title": "A distinct long title " + u}  # noqa: E731
    st = xs.merge([], links, stub, budget_s=300, clock=lambda: next(ticks))
    assert st["fetched"] == 2 and st["dropped"] == 8, st


def test_the_token_never_reaches_a_gate_session_and_handles_never_reach_the_prompt():
    import research_scout as rs
    seen = {}
    def fake_run(argv, **kw):
        seen["env"] = kw.get("env")
        seen["prompt"] = argv[2]
        wd = Path(argv[argv.index("--allowedTools") + 2][7:-3])
        (wd / "verdict.json").write_text('{"recommend": true, "importance": 7, "relevance": 7}')
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    import types
    c = {"kind": "research", "source": "x", "source_id": "arxiv:2612.00001", "title": "T", "abstract": "A",
         "authors": [], "signals": {"x": {"handles": ["sama", "gdb"], "secondary": False}}}
    with tempfile.TemporaryDirectory() as d, mock.patch.object(rs.subprocess, "run", fake_run), \
            mock.patch.dict(os.environ, {"X_BEARER_TOKEN": "tok-should-not-leak"}), \
            mock.patch.object(rs, "knowledge", None):
        v = rs.assess(c, Path(d))
    assert v and v["recommend"] is True
    assert seen["env"] is not None and "X_BEARER_TOKEN" not in seen["env"]
    assert "tok-should-not-leak" not in json.dumps(seen["env"])
    assert "sama" not in seen["prompt"] and "gdb" not in seen["prompt"]
    assert '"sharedByWatchedAccounts": 2' in seen["prompt"]
    assert c["signals"]["x"]["handles"] == ["sama", "gdb"]    # the pick itself keeps them for the card


def test_merge_matches_feed_items_adds_new_articles_and_drops_dead_links():
    cands = [{"kind": "announcement", "source": "openai", "source_id": "https://openai.com/index/gpt-9/",
              "url": "https://openai.com/index/gpt-9/", "title": "GPT-9", "signals": {}},
             {"kind": "research", "source": "arxiv", "source_id": "arxiv:2612.01234",
              "url": "https://arxiv.org/abs/2612.01234", "title": "P", "signals": {}}]
    links = {"https://openai.com/index/gpt-9?utm_source=x": {"handles": ["sama", "OpenAI"], "meta": {}},
             "https://arxiv.org/pdf/2612.01234v1": {"handles": ["simonw"], "meta": {}},
             "https://bit.ly/abc": {"handles": ["gdb"], "meta": {}},
             "https://dead.example/x": {"handles": ["gdb"], "meta": {}},
             "https://new.example/launch": {"handles": ["OfficialLoganK"], "meta": {}}}
    stubs = {"https://bit.ly/abc": {"kind": "announcement", "source_id": "https://openai.com/index/gpt-9",
                                    "url": "https://openai.com/index/gpt-9/", "title": "GPT-9", "abstract": ""},
             "https://new.example/launch": {"kind": "announcement", "source_id": "https://new.example/launch",
                                            "url": "https://new.example/launch", "title": "New thing",
                                            "abstract": "d", "secondary": True}}
    resolved = []
    st = xs.merge(cands, links, lambda u, m: resolved.append(u) or stubs.get(u))
    assert st == {"matched": 3, "added": 1, "dropped": 1, "fetched": 3}
    assert cands[0]["signals"]["x"]["handles"] == ["sama", "OpenAI", "gdb"]
    assert cands[1]["signals"]["x"]["handles"] == ["simonw"]
    new = cands[2]
    assert new["source"] == "x" and new["url"] == "https://new.example/launch"
    assert new["signals"]["x"] == {"handles": ["OfficialLoganK"], "secondary": True}
    # matched links are never fetched: only unknown ones cost a page load
    assert "https://openai.com/index/gpt-9?utm_source=x" not in resolved
    # the same article under another URL (a mirror) merges by its title; a short generic
    # title never merges two different pages
    cands[0]["title"] = "Introducing GPT-9 to everyone"
    xs.merge(cands, {"https://mirror.example/gpt9": {"handles": ["koraykv"], "meta": {}}},
             lambda u, m: {"kind": "announcement", "source_id": u, "url": u,
                           "title": "Introducing GPT-9 to everyone!", "abstract": ""})
    assert len(cands) == 3 and cands[0]["signals"]["x"]["handles"][-1] == "koraykv"
    xs.merge(cands, {"https://other.example/x": {"handles": ["gdb"], "meta": {}}},
             lambda u, m: {"kind": "announcement", "source_id": u, "url": u, "title": "New thing"})
    assert len(cands) == 4 and cands[3]["signals"]["x"]["handles"] == ["gdb"]


def test_dry_run_reads_but_records_nothing():
    tl = {"1": {"data": [_tw("10", "1", ["https://someco.dev/a"])]}}
    with tempfile.TemporaryDirectory() as d, mock.patch.object(xs, "token", lambda: "t"), \
            mock.patch.dict(os.environ, {"SCOUT_X_ACCOUNTS": "sama"}):
        stub = lambda u, m: {"kind": "announcement", "source_id": u, "url": u, "title": "A"}  # noqa: E731
        cands = []
        st = xs.run(cands, Path(d) / "s.json", NOW, get=_fake_x(tl), resolve_fn=stub, persist=False)
        assert st["status"] == "ok" and st["added"] == 1 and len(cands) == 1
        assert not (Path(d) / "s.json").exists()
        st = xs.run([], Path(d) / "s.json", NOW, get=_fake_x(tl), resolve_fn=stub)
        saved = json.loads((Path(d) / "s.json").read_text())
        assert set(saved) == {"accounts", "missing_at", "seen", "last_ok", "cursor", "read_at"}
        assert "SECRET" not in json.dumps(saved)


def test_scout_x_boost_status_and_free_feeds_when_off():
    import research_scout as rs
    with mock.patch.object(rs.x_source, "token", lambda: ""):
        assert rs.add_x([]) == {"status": "off"}
    assert rs.add_x([], skip=True) == {"status": "off"}
    with mock.patch.dict(os.environ, {"SCOUT_X": "0"}):
        assert rs.add_x([]) == {"status": "off"}
    with mock.patch.object(rs.x_source, "run", lambda *a, **k: {"status": "skipped", "reason": "r",
                                                                 "junk": 1}):
        assert rs.add_x([]) == {"status": "skipped", "reason": "r"}
    assert "skipped: r" in rs.x_summary({"status": "skipped", "reason": "r"})
    base = {"kind": "announcement", "abstract": "", "authors": []}
    a = {**base, "source": "x", "source_id": "a", "title": "Plain launch", "signals": {"x": {"handles": ["sama", "gdb"]}}}
    b = {**base, "source": "x", "source_id": "b", "title": "Plain launch two", "signals": {"x": {"handles": ["sama"]}}}
    _, anns = rs.prefilter([b, a])
    assert [c["source_id"] for c in anns] == ["a", "b"]           # more sharers rank first
    assert anns[0]["prefilterScore"] - anns[1]["prefilterScore"] == rs.X_SHARE_BOOST
    assert "x" in rs.AI_LABS                                       # X picks skip the keyword floor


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
