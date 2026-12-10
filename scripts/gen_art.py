#!/usr/bin/env python3
"""Generate on-brand (Aura) art for saiteja.ai. Nano Banana 3 through the Gemini API
first (about 0.039 USD per image, 1K, cap 20 a day), the free agy renderer
(Auracle's genimage CLI) as fallback.

Bakes the Aura palette + "quietly forged" restraint into every prompt so art
stays on-brand. Outputs PNGs into public/art/ (bundled with the site, never
hotlinked).

Usage:
  python3 scripts/gen_art.py og
  python3 scripts/gen_art.py hero <slug> "<concept of the post>"
  python3 scripts/gen_art.py infographic <slug> "<what the diagram should show>"

Env (all optional):
  GOOGLE_API_KEY            Gemini API key; else read from SAITEJA_GEMINI_KEY_FILE
  SAITEJA_GEMINI_KEY_FILE   file holding a GOOGLE_API_KEY line (default ~/.auracle/secrets.env)
  SAITEJA_ART_MODEL         default gemini-nano-banana-3
  SAITEJA_ART_SIZE          default 1K
  SAITEJA_ART_DAILY_MAX     API images per local day (default 20)
  SAITEJA_ART_USAGE_FILE    daily counter (default ~/.local/state/saiteja-blog/art-usage.json)
  SAITEJA_GENIMAGE          fallback renderer (default /home/sai/auracle-live/bin/genimage)
"""
from __future__ import annotations
import base64, datetime, json, os, re, subprocess, sys, urllib.error, urllib.request
from pathlib import Path

GENIMAGE = os.environ.get("SAITEJA_GENIMAGE", "/home/sai/auracle-live/bin/genimage")
API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
PUBLIC = Path(__file__).resolve().parent.parent / "public"
ART_DIR = PUBLIC / "art"
GCS_BUCKET = os.environ.get("SAITEJA_ART_BUCKET", "saiteja-blog-art")
GCS_PROJECT = os.environ.get("FIRESTORE_PROJECT_ID", "auracle-prod-311")


SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")


def blog_out_path(slug: str, kind: str) -> Path | None:
    """Validated output path for a post's art, or None if the slug is unsafe."""
    if not SLUG_RE.fullmatch(slug):
        return None
    out = ART_DIR / "blog" / f"{slug}-{kind}.png"
    if not out.resolve().is_relative_to(ART_DIR.resolve()):
        return None
    return out


def upload_to_gcs(local: Path) -> str | None:
    """Upload a rendered PNG to the public art bucket; return its public URL.
    dest path mirrors the file's path under public/ (e.g. art/blog/x.png)."""
    try:
        from google.cloud import storage
    except Exception:
        return None
    try:
        rel = local.relative_to(PUBLIC).as_posix()
    except ValueError:
        rel = f"art/{local.name}"
    try:
        client = storage.Client(project=GCS_PROJECT)
        blob = client.bucket(GCS_BUCKET).blob(rel)
        blob.cache_control = "public, max-age=31536000, immutable"
        blob.upload_from_filename(str(local), content_type="image/png")
        return f"https://storage.googleapis.com/{GCS_BUCKET}/{rel}"
    except Exception as e:
        print(f"  gcs upload failed (non-fatal): {e}")
        return None

# The shared Auracle brand frame injected into every prompt: dark, cinematic,
# dual-energy. Warm amber (Claude/brain) + cool teal (Gemini/body) meeting at a
# luminous seam. Sacred-geometry-meets-precision-instrument.
BRAND = (
    "Auracle design system — dark, cinematic, premium, precise; sacred geometry "
    "fused with a precision instrument. Deep obsidian background (#0B0F14). Two "
    "energies: warm amber-gold (#F2A85B) and cool teal-cyan (#46C8DD), meeting at "
    "a single luminous warm-to-cool seam. Depth-of-field, fine particulate sparks, "
    "thin geometric yantra line-work. One soft glow at the seam, never neon, never "
    "busy. Editorial negative space. Absolutely no purple, no glassmorphism. "
)

PROMPTS = {
    "og": (
        BRAND + "A wide 16:9 landscape social card. Two faint energy currents — one "
        "warm amber, one cool teal — sweeping in from opposite corners to meet at a "
        "single vertical luminous seam left of centre on a deep obsidian field. "
        "Cinematic, calm, premium. Absolutely no text, no words, no letters."
    ),
    "hero": (
        BRAND + "A wide 16:9 landscape cinematic abstract header for an essay about: {concept}. "
        "Evoke the idea through the dual-energy seam, fine line networks, and "
        "particulate sparks flying off the cool side — not literal illustration. "
        "No text, no words, no letters."
    ),
    "infographic": (
        BRAND + "A clean square 1:1 editorial-report conceptual diagram (Pudding visual-essay "
        "grammar on Auracle dark) that shows: {concept}. "
        "Spell every label and title exactly as given, with no invented words. "
        "Strict visual discipline: ONE claim title in crisp sentence-case at the top, ONE "
        "short how-to-read subtitle underneath; draw structural framing and background context "
        "in muted neutral slate-grey (#2A323B / #3A4552), highlight ONLY the single focal "
        "subject or key takeaway in warm amber (#F2A85B), and use cool teal (#46C8DD) only "
        "when contrasting a second distinct entity. Direct, correctly-spelled UPPERCASE mono "
        "labels on a 4px grid, no standalone legend box, no decorative glow, no pie/3D charts, "
        "and a thin muted source/caption footer line. One screen, high contrast, readable on a phone."
    ),
}


ASPECTS = {"og": "16:9", "hero": "16:9", "infographic": "1:1"}

_last_api_error = ""


def _api_key() -> str | None:
    """GOOGLE_API_KEY from the env, else ONLY that line of the key file. Nothing else
    from the file is read into the environment, and the key is never printed."""
    key = os.environ.get("GOOGLE_API_KEY", "").strip()
    if key:
        return key
    path = Path(os.environ.get("SAITEJA_GEMINI_KEY_FILE", "~/.auracle/secrets.env")).expanduser()
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        name, sep, val = line.partition("=")
        if not sep or name.strip() != "GOOGLE_API_KEY":
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] in "\"'" and val[0] in val[1:]:
            val = val[1:val.index(val[0], 1)]
        else:
            val = val.split(" #", 1)[0].strip()
        if val:
            return val
    return None


def _usage_path() -> Path:
    return Path(os.environ.get(
        "SAITEJA_ART_USAGE_FILE", "~/.local/state/saiteja-blog/art-usage.json")).expanduser()


def _daily_max() -> int:
    try:
        return int(os.environ.get("SAITEJA_ART_DAILY_MAX", "20"))
    except ValueError:
        return 20


def _api_count_today() -> int:
    try:
        data = json.loads(_usage_path().read_text())
        if data.get("date") == datetime.date.today().isoformat():
            return int(data.get("count", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return 0


def _api_count_bump() -> None:
    path = _usage_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"date": datetime.date.today().isoformat(),
                                    "count": _api_count_today() + 1}))
    except OSError as e:
        print(f"  could not record art usage (non-fatal): {e}")


def render_api(prompt: str, out: Path, aspect: str) -> str | None:
    """Render with Nano Banana 3 via the Gemini API. Returns the served model id
    (modelVersion) or None on any failure (reason in _last_api_error)."""
    global _last_api_error
    _last_api_error = "unknown"
    key = _api_key()
    if not key:
        _last_api_error = "no_key"
        return None
    model = os.environ.get("SAITEJA_ART_MODEL", "gemini-nano-banana-3")
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
            "imageConfig": {"aspectRatio": aspect,
                            "imageSize": os.environ.get("SAITEJA_ART_SIZE", "1K")},
        },
    }
    req = urllib.request.Request(
        f"{API_BASE}/{model}:generateContent",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            payload = json.loads(resp.read())
        data = None
        for part in payload["candidates"][0]["content"]["parts"]:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                data = base64.b64decode(inline["data"])
                break
        if not data:
            _last_api_error = "no_image"
            return None
        out.write_bytes(data)
        return str(payload.get("modelVersion") or model)
    except urllib.error.HTTPError as e:
        _last_api_error = f"http_{e.code}"
    except (urllib.error.URLError, TimeoutError, OSError):
        _last_api_error = "network"
    except (ValueError, KeyError, IndexError, TypeError):
        _last_api_error = "bad_response"
    return None


def render(prompt: str, out: Path, aspect: str = "16:9") -> int:
    out.parent.mkdir(parents=True, exist_ok=True)
    print(f"→ rendering {out.name}")
    engine = None
    returncode = 1
    if _api_key():
        if _api_count_today() >= _daily_max():
            print(f"  daily cap of {_daily_max()} Nano Banana 3 images hit, using the free renderer")
        else:
            engine = render_api(prompt, out, aspect)
            if engine:
                _api_count_bump()
                returncode = 0
            else:
                print(f"LOUD: Nano Banana 3 render failed ({_last_api_error}), "
                      "falling back to the free renderer")
    if engine is None:
        r = subprocess.run([GENIMAGE, prompt, str(out)], stdin=subprocess.DEVNULL)
        returncode = r.returncode
        if returncode == 0 and out.exists():
            engine = "genimage"
    if engine and out.exists():
        print(f"ART_ENGINE: {engine}")
        url = upload_to_gcs(out)
        # Machine-readable line the skill / watcher captures:
        print(f"ART_URL: {url}" if url else f"ART_LOCAL: /{out.relative_to(PUBLIC).as_posix()}")
    else:
        print("  FAILED")
    return returncode


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    kind = sys.argv[1]
    if kind == "og":
        return render(PROMPTS["og"], ART_DIR / "og.png", ASPECTS["og"])
    if kind in ("hero", "infographic"):
        if len(sys.argv) < 4:
            print(f"usage: gen_art.py {kind} <slug> \"<concept>\"")
            return 2
        slug, concept = sys.argv[2], sys.argv[3]
        out = blog_out_path(slug, kind)
        if out is None:
            print(f"invalid slug: {slug!r} (must match {SLUG_RE.pattern})")
            return 2
        return render(PROMPTS[kind].format(concept=concept), out, ASPECTS[kind])
    print(f"unknown kind: {kind}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
