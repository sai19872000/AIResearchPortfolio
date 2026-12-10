"""test_gen_art.py — slug validation in gen_art.py (path traversal / overwrite guard)."""
import base64
import contextlib
import datetime
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_art  # noqa: E402


def test_bad_slugs_rejected():
    for bad in ("../../x", "../x", "a/b", "A", "-a", "", "a" * 82, "a b", "a\\b", "x.png"):
        assert gen_art.blog_out_path(bad, "hero") is None, bad


def test_good_slug_inside_art_dir():
    out = gen_art.blog_out_path("my-post-2", "hero")
    assert out is not None and out.name == "my-post-2-hero.png"
    assert out.resolve().is_relative_to(gen_art.ART_DIR.resolve())


def test_cli_exits_2_on_traversal():
    r = subprocess.run([sys.executable, str(Path(gen_art.__file__)), "hero", "../../x", "c"],
                       capture_output=True, text=True)
    assert r.returncode == 2, r.stdout + r.stderr


# --- Nano Banana 3 (API) first, genimage fallback -------------------------------------

PNG = b"\x89PNG\r\n\x1a\nfake-image-bytes"


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _ok_payload(model="gemini-nano-banana-3"):
    return {"candidates": [{"content": {"parts": [
        {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode()}}]}}],
        "modelVersion": model}


@contextlib.contextmanager
def _env(tmp, key="test-key", **extra):
    """Isolated env: own usage file, no real key file, no real GCS upload."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("SAITEJA_") and k != "GOOGLE_API_KEY"}
    env["SAITEJA_ART_USAGE_FILE"] = str(Path(tmp) / "state" / "usage.json")
    env["SAITEJA_GEMINI_KEY_FILE"] = str(Path(tmp) / "no-such-secrets.env")
    if key:
        env["GOOGLE_API_KEY"] = key
    env.update(extra)
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(gen_art, "upload_to_gcs", return_value=None):
        yield


def _render(out, aspect="16:9", urlopen=None, run=None):
    """Run gen_art.render with urlopen / subprocess.run mocked; return (rc, stdout, urlopen, run)."""
    uo = mock.Mock(side_effect=urlopen) if urlopen else mock.Mock(side_effect=AssertionError("no API call"))
    rn = run or mock.Mock(return_value=mock.Mock(returncode=0))
    buf = io.StringIO()
    with mock.patch.object(gen_art.urllib.request, "urlopen", uo), \
            mock.patch.object(gen_art.subprocess, "run", rn), \
            mock.patch.object(gen_art, "PUBLIC", out.parent), \
            contextlib.redirect_stdout(buf):
        rc = gen_art.render("a prompt", out, aspect)
    return rc, buf.getvalue(), uo, rn


def _genimage_writes(out):
    def run(cmd, **kw):
        Path(cmd[2]).write_bytes(PNG)
        return mock.Mock(returncode=0)
    return mock.Mock(side_effect=run)


def test_api_success_writes_png_and_skips_genimage():
    with tempfile.TemporaryDirectory() as tmp, _env(tmp):
        out = Path(tmp) / "x.png"
        rc, text, uo, rn = _render(out, "16:9", urlopen=lambda *a, **k: _Resp(_ok_payload()))
        assert rc == 0 and out.read_bytes() == PNG
        assert "ART_ENGINE: gemini-nano-banana-3" in text
        assert text.index("ART_ENGINE") < text.index("ART_LOCAL")
        rn.assert_not_called()
        req = uo.call_args[0][0]
        assert "gemini-nano-banana-3:generateContent" in req.full_url
        assert uo.call_args[1]["timeout"] == 180
        body = json.loads(req.data)
        assert body["generationConfig"]["responseModalities"] == ["IMAGE"]
        assert body["generationConfig"]["imageConfig"] == {"aspectRatio": "16:9", "imageSize": "1K"}
        assert body["contents"][0]["parts"][0]["text"] == "a prompt"
        assert "test-key" not in text


def test_aspect_per_kind():
    assert gen_art.ASPECTS == {"og": "16:9", "hero": "16:9", "infographic": "1:1"}
    with tempfile.TemporaryDirectory() as tmp, _env(tmp):
        for kind, want in (("hero", "16:9"), ("infographic", "1:1")):
            _, _, uo, _ = _render(Path(tmp) / f"{kind}.png", gen_art.ASPECTS[kind],
                                  urlopen=lambda *a, **k: _Resp(_ok_payload()))
            body = json.loads(uo.call_args[0][0].data)
            assert body["generationConfig"]["imageConfig"]["aspectRatio"] == want, kind


def test_prompts_have_no_pixel_sizes_and_infographic_spelling_rule():
    for k, p in gen_art.PROMPTS.items():
        assert not re.search(r"\d{3,4}x\d{3,4}", p), k
    assert "Spell every label and title exactly as given, with no invented words." in gen_art.PROMPTS["infographic"]


def test_api_http_error_is_loud_and_falls_back():
    err = urllib.error.HTTPError("u", 429, "Too Many", {}, None)
    with tempfile.TemporaryDirectory() as tmp, _env(tmp):
        out = Path(tmp) / "x.png"
        rc, text, uo, rn = _render(out, urlopen=mock.Mock(side_effect=err), run=_genimage_writes(out))
        assert rc == 0 and out.exists()
        assert "LOUD: Nano Banana 3 render failed (http_429), falling back to the free renderer" in text
        assert "ART_ENGINE: genimage" in text
        rn.assert_called_once()
        assert rn.call_args[0][0][0] == gen_art.GENIMAGE
        assert gen_art._api_count_today() == 0  # a failed call is not counted


def test_no_key_uses_genimage_without_api_call():
    with tempfile.TemporaryDirectory() as tmp, _env(tmp, key=None):
        out = Path(tmp) / "x.png"
        rc, text, uo, rn = _render(out, run=_genimage_writes(out))
        assert rc == 0 and "ART_ENGINE: genimage" in text
        uo.assert_not_called()
        rn.assert_called_once()
        assert "LOUD" not in text


def test_key_file_parsing_reads_only_google_api_key():
    with tempfile.TemporaryDirectory() as tmp, _env(tmp, key=None):
        f = Path(tmp) / "secrets.env"
        f.write_text('# comment\nOTHER_SECRET=zzz\nexport GOOGLE_API_KEY_X=nope\n'
                     'export GOOGLE_API_KEY="abc"\nANTHROPIC_API_KEY=sk-no\n')
        os.environ["SAITEJA_GEMINI_KEY_FILE"] = str(f)
        before = dict(os.environ)
        assert gen_art._api_key() == "abc"
        assert dict(os.environ) == before
        assert "OTHER_SECRET" not in os.environ and "GOOGLE_API_KEY" not in os.environ
        for text, want in (("GOOGLE_API_KEY=plain\n", "plain"), ("export GOOGLE_API_KEY=ex\n", "ex"),
                           ("GOOGLE_API_KEY='sq'\n", "sq"), ("FOO=1\n", None)):
            f.write_text(text)
            assert gen_art._api_key() == want, text
        os.environ["GOOGLE_API_KEY"] = "from-env"
        assert gen_art._api_key() == "from-env"


def test_cap_reached_skips_api_and_resets_on_new_day():
    with tempfile.TemporaryDirectory() as tmp, _env(tmp, SAITEJA_ART_DAILY_MAX="2"):
        out = Path(tmp) / "x.png"
        ok = lambda *a, **k: _Resp(_ok_payload())
        for _ in range(2):
            _render(out, urlopen=ok)
        assert gen_art._api_count_today() == 2
        rc, text, uo, rn = _render(out, run=_genimage_writes(out))
        assert "cap" in text and "ART_ENGINE: genimage" in text
        uo.assert_not_called()
        # yesterday's counter does not count today
        usage = gen_art._usage_path()
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        usage.write_text(json.dumps({"date": yesterday, "count": 99}))
        assert gen_art._api_count_today() == 0
        rc, text, uo, rn = _render(out, urlopen=ok)
        assert "ART_ENGINE: gemini-nano-banana-3" in text
        assert json.loads(usage.read_text()) == {"date": datetime.date.today().isoformat(), "count": 1}
