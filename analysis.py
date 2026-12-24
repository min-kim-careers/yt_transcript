"""LLM logic only: summarise a transcript with Gemini (whole video in one call). No web or database code."""
import json
import os
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
# Tried in order; the lite model has its own capacity, so it often works when the main one is busy
GEMINI_MODELS = os.environ.get("GEMINI_MODELS", "gemini-flash-latest,gemini-flash-lite-latest").split(",")
BUSY_WAITS = (10, 30)  # seconds to wait before retrying the whole list when every model is busy (HTTP 429/503)

# What to extract is set in topic.toml, or your own topic.local.toml (kept out of git)
HERE = Path(__file__).parent
LOCAL_TOPIC = HERE / "topic.local.toml"
TOPIC = tomllib.loads((LOCAL_TOPIC if LOCAL_TOPIC.exists() else HERE / "topic.toml").read_text(encoding="utf-8"))
FIELDS = TOPIC["fields"]
PROMPT_VERSION = TOPIC["version"]  # summaries made with another version count as stale


def field_schema(field):
    """A field with max is a list of texts, otherwise one text. The size limits keep answers short."""
    text = {"type": "string", "maxLength": field["chars"]}
    return {"type": "array", "items": text, "maxItems": field["max"]} if "max" in field else text


# The model must answer with exactly this JSON
PROPERTIES = {
    "relevant": {"type": "boolean"},
    "relevance_reason": {"type": "string", "maxLength": 150},
    **{name: field_schema(field) for name, field in FIELDS.items()},
}
SCHEMA = {"type": "object", "properties": PROPERTIES, "required": list(PROPERTIES)}

PROMPT = f"""{TOPIC["intro"]}

The video's date, channel and title come before the transcript.

Rules:
- Only report what is said. No opinions or advice of your own.
- Convert relative dates ("next year", "by spring") to calendar dates using the video date. If the video date is "not given", keep the speaker's words.
- Keep names in their original script, e.g. 성상현. Name who makes each claim. Don't credit a guest's or quoted source's view to the host.
- Copy numbers exactly. Keep Korean numbers in their original units with English in brackets, e.g. 3조원 (3 trillion won).
- Inside an item, write "not given" for a missing detail. Never guess or fill in. If a whole field has nothing, leave it empty.
- Include evidence on both sides, not just the alarming side.
- One item per point. Ignore ads, sponsorships, greetings and channel promotion. Write in English.

Fields:
- relevant: {TOPIC["relevant"]}
- relevance_reason: one short line saying why.
""" + "\n".join(f"- {name}: {field['ask']}" for name, field in FIELDS.items())


class Busy(Exception):
    """Rate-limited or overloaded: worth retrying later."""


def ask(text, model):
    """Whole transcript in one Gemini request -> (parsed JSON answer, model name)."""
    body = {
        "model": model,
        "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": text}],
        "temperature": 0.2,
        "max_tokens": 8000,         # room for its (low) thinking plus the answer
        "reasoning_effort": "low",  # newer Gemini models can't turn thinking off
        "response_format": {"type": "json_schema", "json_schema": {"name": "notes", "schema": SCHEMA}},
    }
    req = urllib.request.Request(GEMINI_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {GEMINI_API_KEY}"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            reply = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (429, 503):  # keep Google's reason, e.g. quota used up vs overloaded
            raise Busy(f"{model} {e.code}: {' '.join(e.read().decode(errors='replace').split())[:200]}") from e
        raise RuntimeError(f"{model} {e.code}: {e.read().decode(errors='replace')[:300]}") from e
    choice = reply["choices"][0]
    if choice.get("finish_reason") == "length":
        raise RuntimeError("answer cut off at max_tokens (model probably looped)")
    return json.loads(choice["message"]["content"]), reply.get("model", model)


def summarize(text, progress=print):
    """Transcript text -> (summary dict, model name). One try per model; only if all are busy, wait and
    retry the whole list. Raises Busy if all stay busy, URLError if Google can't be reached."""
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY not set")
    for wait in (0, *BUSY_WAITS):
        if wait:
            progress(f"All Gemini models busy, retrying in {wait} s…", "warn")
            time.sleep(wait)
        for model in GEMINI_MODELS:
            try:
                progress(f"Summarising with {model}…")
                return ask(text, model)
            except Busy as e:
                progress(f"Gemini is busy: {e}", "warn")
    raise Busy("all Gemini models busy")


def to_text(v, s):
    """Video row + summary dict -> the copy-paste template. Empty fields are left out;
    an irrelevant video shows only its reason, even if the model filled in more."""
    lines = [f"{v['channel']} | {v['upload_date']} | {v['title']}",
             f"Relevant: {'no' if s.get('relevant') is False else 'yes'} – {s.get('relevance_reason') or 'unclear'}"]
    if s.get("relevant") is False:
        return "\n".join(lines)
    # This topic's fields in order, then any others stored by an older topic
    for key in dict.fromkeys([*FIELDS, *s]):
        if key in ("relevant", "relevance_reason"):
            continue
        val = s.get(key)
        text = "; ".join(val) if isinstance(val, list) else (val or "")
        if text:
            lines.append(f"{key.replace('_', ' ').capitalize()}: {text}")
    return "\n".join(lines)
