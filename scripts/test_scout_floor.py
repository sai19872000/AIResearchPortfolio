"""test_scout_floor.py — the daily-floor selection in research_scout._select_final.

Sai's rule: threshold FIRST; if fewer than DAILY_FLOOR (2) candidates clear the bar, back
fill with the top-scoring sub-bar finalists up to the floor (flagged belowBar) so he always
gets >= 2 to review. _select_final is pure (no Firestore/claude) so this runs offline.

Run: python3 scripts/test_scout_floor.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import research_scout as rs  # noqa: E402


def _c(name, score, recommended, drop=False):
    return {"title": name, "source_id": name, "kind": "research",
            "_score": float(score), "_recommended": recommended, "_drop": drop,
            "verdict": {"importance": score, "confidence": score}}


def _names(res):
    return [c["title"] for c in res]


def test_enough_cleared_returns_top_maxrecs_no_floor():
    a = [_c("A", 9, True), _c("B", 8, True), _c("C", 7, True), _c("D", 6, True)]
    res = rs._select_final(a)
    assert len(res) == rs.MAX_RECS == 3, res            # capped at MAX_RECS
    assert _names(res) == ["A", "B", "C"]               # top scores
    assert all(c["verdict"]["belowBar"] is False for c in res)


def test_two_cleared_returns_both_no_backfill():
    a = [_c("A", 9, True), _c("B", 8, True), _c("Z", 5, False)]
    res = rs._select_final(a)
    assert _names(res) == ["A", "B"]
    assert all(not c["verdict"]["belowBar"] for c in res)  # Z not pulled in


def test_one_cleared_backfills_to_floor_flagged():
    a = [_c("A", 9, True), _c("X", 6, False), _c("Y", 4, False)]
    res = rs._select_final(a)
    assert len(res) == 2                                 # floor reached
    assert _names(res) == ["A", "X"]                     # A (cleared) + top sub-bar X
    flags = {c["title"]: c["verdict"]["belowBar"] for c in res}
    assert flags == {"A": False, "X": True}              # only the backfill is flagged


def test_zero_cleared_returns_top_two_below_bar():
    a = [_c("X", 7, False), _c("Y", 6, False), _c("Z", 3, False)]
    res = rs._select_final(a)
    assert _names(res) == ["X", "Y"]                     # top 2 by score
    assert all(c["verdict"]["belowBar"] for c in res)    # both flagged below bar


def test_thin_input_cannot_reach_floor_no_crash():
    a = [_c("X", 7, False)]
    res = rs._select_final(a)
    assert _names(res) == ["X"] and res[0]["verdict"]["belowBar"] is True


def test_skeptic_dropped_never_surfaced_even_as_floor():
    # A was recommended then skeptic-killed (_drop); must not appear, even though
    # there's nothing else cleared — backfill uses sub-bar B, not the dropped A.
    a = [_c("A", 9, True, drop=True), _c("B", 5, False)]
    res = rs._select_final(a)
    assert "A" not in _names(res)
    assert _names(res) == ["B"] and res[0]["verdict"]["belowBar"] is True


def _a(name, source, score):
    return {"title": name, "source": source, "kind": "announcement",
            "prefilterScore": float(score), "signals": {"keywordScore": score}}


def test_diversify_prolific_source_cannot_monopolize():
    # The OpenAI-only regression: one feed with many rich items outscored every
    # other source under a global top-N. Round-robin must give each source's best
    # item a finalist slot before any source gets a second.
    ranked = ([_a(f"openai{i}", "openai", 10 - i) for i in range(6)] +
              [_a("anthropic0", "anthropic", 0), _a("meta0", "meta", 0),
               _a("deepmind0", "deepmind", 2)])
    ranked.sort(key=lambda a: a["prefilterScore"], reverse=True)
    res = rs._diversify(ranked, 6)
    srcs = [c["source"] for c in res]
    assert set(srcs[:4]) == {"openai", "anthropic", "meta", "deepmind"}, srcs
    assert srcs.count("openai") <= 3, srcs               # extras only after every source seated


def test_diversify_fewer_items_than_limit_no_crash():
    res = rs._diversify([_a("x", "openai", 1)], 8)
    assert [c["title"] for c in res] == ["x"]
    assert rs._diversify([], 8) == []


def test_gate_thin_day_backfills_to_floor_end_to_end():
    # Full gate() path with assess/skeptic stubbed (no LLM): only P1 clears the bar; the
    # gate must still surface 2 (P1 + the top sub-bar pick, flagged belowBar).
    verdicts = {
        "P1": {"importance": 9, "relevance": 8, "recommend": True, "confidence": 8, "summary": "x"},
        "P2": {"importance": 6, "relevance": 5, "recommend": False, "confidence": 4, "summary": "y"},
        "P3": {"importance": 5, "relevance": 4, "recommend": False, "confidence": 3, "summary": "z"},
    }
    rs.assess = lambda c, wd: verdicts.get(c["source_id"])
    rs.skeptic = lambda c, v, wd: {"caseAgainst": "", "severity": "low", "stillWorthIt": True}
    papers = [{"source_id": k, "title": k, "kind": "research", "signals": {}} for k in verdicts]
    res = rs.gate(papers, [])
    assert len(res) == 2, res                            # floor honored
    assert res[0]["source_id"] == "P1"                  # bar-clearer on top
    assert sum(1 for c in res if c["verdict"].get("belowBar")) == 1   # exactly one floor pick


def test_anthropic_skips_category_tabs():
    from unittest import mock
    html_body = (
        '<a href="/news/announcements">Announcements</a>'
        '<a href="/news/features">Features</a>'
        '<a href="/news/partnerships">Partnerships</a>'
        '<a href="/news/product">Product</a>'
        '<a href="/news/distillation-defenses">Distillation Defenses</a>'
    )
    with mock.patch.object(rs, "_get", lambda url: html_body):
        items = rs.src_anthropic()
    assert [i["url"] for i in items] == ["https://www.anthropic.com/news/distillation-defenses"], items


def test_arxiv_bad_xml_returns_empty_without_crash():
    from unittest import mock
    with mock.patch.object(rs, "_get", lambda url: "<html><body>Rate limited</body></html>"):
        assert rs.src_arxiv() == []


def test_prune_scout_keeps_files_and_newest_dirs():
    import os, tempfile
    with tempfile.TemporaryDirectory() as td:
        gen = Path(td)
        logf = gen / "jev_shadow.jsonl"
        logf.write_text("{}\n")
        for i in range(4):
            d = gen / f"cid{i}"
            d.mkdir()
            os.utime(d, (100 + i, 100 + i))
        old_gendir = rs.GENDIR
        rs.GENDIR = gen
        try:
            removed = rs.prune_scout(keep=2)
        finally:
            rs.GENDIR = old_gendir
        assert removed == 2
        assert logf.exists()
        assert sorted(p.name for p in gen.iterdir()) == ["cid2", "cid3", "jev_shadow.jsonl"]



def test_run_slot_inside_the_window_is_the_scheduled_slot():
    from datetime import datetime, timedelta, timezone
    est = timezone(timedelta(hours=-5), "EST")
    r = rs.run_slot(datetime(2026, 12, 11, 6, 0, 4, tzinfo=est), at="06:00")
    assert r == {"at": "2026-12-11T06:00-05:00", "tz": "EST", "scheduled": True}, r
    # a late start (boot catch-up within the grace window) is still that morning's run
    r = rs.run_slot(datetime(2026, 12, 11, 8, 30, tzinfo=est), at="06:00")
    assert r["scheduled"] and r["at"] == "2026-12-11T06:00-05:00"


def test_run_slot_outside_the_window_is_a_manual_run_at_its_start():
    from datetime import datetime, timedelta, timezone
    est = timezone(timedelta(hours=-5), "EST")
    for h, m in ((17, 42), (5, 59), (9, 1)):
        r = rs.run_slot(datetime(2026, 12, 10, h, m, tzinfo=est), at="06:00")
        assert not r["scheduled"] and r["at"] == f"2026-12-10T{h:02d}:{m:02d}-05:00", r
    assert rs.run_slot(datetime(2026, 12, 10, 6, 0, tzinfo=est), at="bad")["scheduled"] is False


def test_write_recs_stamps_the_run_on_every_pick():
    run = {"at": "2026-12-11T06:00-05:00", "tz": "EST", "scheduled": True}
    stored = {}

    class _Doc:
        def __init__(self, k): self.k = k
        def set(self, d): stored[self.k] = d

    class _Col:
        def document(self, k): return _Doc(k)

    class _DB:
        def collection(self, name): return _Col()

    recs = [_c("A", 9, True), _c("B", 8, True)]
    for c in recs:
        c.update(source="openai", url="https://x/" + c["title"], signals={})
    rs.write_recs(_DB(), recs, dry=False, run=run)
    assert len(stored) == 2 and all(d["scoutRun"] == run for d in stored.values()), stored


if __name__ == "__main__":
    for name in ["test_enough_cleared_returns_top_maxrecs_no_floor",
                 "test_two_cleared_returns_both_no_backfill",
                 "test_one_cleared_backfills_to_floor_flagged",
                 "test_zero_cleared_returns_top_two_below_bar",
                 "test_thin_input_cannot_reach_floor_no_crash",
                 "test_skeptic_dropped_never_surfaced_even_as_floor",
                 "test_diversify_prolific_source_cannot_monopolize",
                 "test_diversify_fewer_items_than_limit_no_crash",
                 "test_gate_thin_day_backfills_to_floor_end_to_end",
                 "test_anthropic_skips_category_tabs",
                 "test_arxiv_bad_xml_returns_empty_without_crash",
                 "test_prune_scout_keeps_files_and_newest_dirs",
                 "test_run_slot_inside_the_window_is_the_scheduled_slot",
                 "test_run_slot_outside_the_window_is_a_manual_run_at_its_start",
                 "test_write_recs_stamps_the_run_on_every_pick"]:
        globals()[name]()
        print(f"ok  {name}")
    print("PASS test_scout_floor")
