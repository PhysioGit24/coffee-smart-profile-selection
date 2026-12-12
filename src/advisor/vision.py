"""Read a coffee bag / screenshot image into form fields, via a vision LLM.

The web server and CLI run standalone on the user's machine, so extraction calls
an external vision API at runtime with the user's own key. Two providers are
supported and chosen by environment:

  GAGGIUINO_VISION_PROVIDER = anthropic | openai
      (default: auto — Anthropic if ANTHROPIC_API_KEY is set, else OpenAI if
       OPENAI_API_KEY is set)
  GAGGIUINO_VISION_MODEL    = override the per-provider default model
  ANTHROPIC_API_KEY / OPENAI_API_KEY = the credential

Only httpx is used (already a dependency) — no vendor SDKs.
"""

import json
import os
import re
from typing import Any

import httpx

from advisor.coffee_input import VALID_ROAST_LEVELS, match_process

_DEFAULT_MODEL = {"anthropic": "claude-haiku-4-5-20251001", "openai": "gpt-4o-mini"}

# The form field keys we want back — same keys the web form posts.
_FIELDS = ["name", "roaster", "area", "altitude", "variety", "process", "roastLevel", "roastDate", "notes"]

_PROMPT = (
    "You are reading a coffee bag label or a screenshot of a coffee product page. "
    "Extract these fields and return ONLY a single JSON object, no prose, no code fences:\n"
    '  name        - the coffee\'s name/description\n'
    '  roaster     - the roaster/brand\n'
    '  area        - origin, e.g. "Yirgacheffe, Ethiopia" or a country/region\n'
    '  altitude    - metres, e.g. "1800" or "1500-1800" (digits only, no "masl")\n'
    '  variety     - e.g. Geisha, Bourbon, Caturra\n'
    '  process     - one of: washed, natural, honey, anaerobic, other\n'
    '  roastLevel  - one of: light, medium-light, medium, medium-dark, dark\n'
    '  roastDate   - if a roast date is printed, as "DD-MM"\n'
    '  notes       - tasting/flavor notes, comma-separated\n'
    "Rules: include a field ONLY if you can actually read or confidently infer it "
    "from the image; omit anything you are unsure about (do not guess roastLevel if "
    "it is not indicated). Text may be in any language — keep names/notes in their "
    "original language. Respond with the JSON object only."
)


def _provider() -> str:
    p = (os.environ.get("GAGGIUINO_VISION_PROVIDER") or "").strip().lower()
    if p in ("anthropic", "openai"):
        return p
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    raise RuntimeError(
        "No vision API key configured. Set ANTHROPIC_API_KEY or OPENAI_API_KEY "
        "(optionally GAGGIUINO_VISION_PROVIDER=anthropic|openai) to scan photos."
    )


def _model(provider: str) -> str:
    return (os.environ.get("GAGGIUINO_VISION_MODEL") or _DEFAULT_MODEL[provider]).strip()


def _extract_json(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of a model reply (tolerates stray prose/fences)."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        return json.loads(m.group(0))
    raise ValueError(f"Vision model did not return JSON: {text[:200]!r}")


def _normalize_extracted(raw: dict[str, Any]) -> dict[str, str]:
    """Keep only known, non-empty fields; canonicalize process and roastLevel."""
    out: dict[str, str] = {}
    for k in _FIELDS:
        v = raw.get(k)
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            v = ", ".join(str(x) for x in v)
        v = str(v).strip()
        if not v or v.lower() in ("null", "none", "n/a", "unknown"):
            continue
        if k == "process":
            v = match_process(v) or ""
            if not v:
                continue
        elif k == "roastLevel":
            v = v.lower()
            if v not in VALID_ROAST_LEVELS:
                continue
        elif k == "altitude":
            # Drop units/words so parse_altitude sees just digits and an optional range.
            v = re.sub(r"[^\d\-–]", "", v).strip("-–")
            if not v:
                continue
        out[k] = v
    return out


def _call_anthropic(model: str, image_b64: str, media_type: str) -> str:
    key = os.environ["ANTHROPIC_API_KEY"]
    resp = httpx.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": model,
            "max_tokens": 700,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": image_b64}},
                        {"type": "text", "text": _PROMPT},
                    ],
                }
            ],
        },
        timeout=60.0,
    )
    resp.raise_for_status()
    data = resp.json()
    parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
    return "".join(parts)


def _call_openai(model: str, image_b64: str, media_type: str) -> str:
    key = os.environ["OPENAI_API_KEY"]
    resp = httpx.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "max_tokens": 700,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _PROMPT},
                        {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{image_b64}"}},
                    ],
                }
            ],
        },
        timeout=60.0,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"] or ""


def extract_coffee_from_image(image_b64: str, media_type: str = "image/jpeg") -> dict[str, str]:
    """Read an image (base64) into normalized coffee form fields.

    Returns a dict of the form-field keys it could read. Raises RuntimeError when
    no key is configured, or a readable error on HTTP/parse failure.
    """
    if not image_b64:
        raise ValueError("No image data provided.")
    provider = _provider()
    model = _model(provider)
    try:
        text = (_call_anthropic if provider == "anthropic" else _call_openai)(model, image_b64, media_type)
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:300] if exc.response is not None else str(exc)
        raise RuntimeError(f"{provider} vision request failed ({exc.response.status_code}): {detail}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Could not reach {provider} vision API: {exc}") from exc
    return _normalize_extracted(_extract_json(text))
