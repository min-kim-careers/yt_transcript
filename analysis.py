"""LLM logic only: summarise a transcript with Gemini (whole video in one call). No web or database code."""
import json
import os
import time
import urllib.error
import urllib.request

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
# Tried in order; the lite model has its own capacity, so it often works when the main one is busy
GEMINI_MODELS = os.environ.get("GEMINI_MODELS", "gemini-flash-latest,gemini-flash-lite-latest").split(",")
BUSY_WAITS = (10, 30)  # seconds to wait before retrying the whole list when every model is busy (HTTP 429/503)
PROMPT_VERSION = 8   # bump after changing the prompt or schema: older summaries count as stale

TAGS = ["us-stocks", "kr-stocks", "rates", "inflation", "fx", "bonds", "commodities", "crypto",
        "real-estate", "semiconductors", "ai", "earnings", "macro", "politics", "technical-analysis"]

# The model must answer with exactly this JSON. The size limits keep answers short.
def items(count, chars=200):
    return {"type": "array", "items": {"type": "string", "maxLength": chars}, "maxItems": count}


SCHEMA = {
    "type": "object",
    "properties": {
        "relevant": {"type": "boolean"},
        "relevance_reason": {"type": "string", "maxLength": 150},
        "core_claim": {"type": "string", "maxLength": 400},
        "key_argument": items(3, chars=250),
        "would_change_view": items(3),
        "data_cited": items(8),
        "tickers_markets": items(10, chars=40),
        "predictions": items(8),
        "speaker_actions": items(8),
        "unsourced_claims": items(3),
        "tags": {"type": "array", "items": {"enum": TAGS}, "maxItems": 5},
    },
    "required": ["relevant", "relevance_reason", "core_claim", "key_argument", "would_change_view", "data_cited", "tickers_markets", "predictions",
                 "speaker_actions", "unsourced_claims", "tags"],
}

RULES = """Rules:
- Only report what the speaker says. No opinions, no advice of your own.
- Copy numbers exactly. Keep Korean numbers in their original units with English in brackets, e.g. 3조원 (3 trillion won).
- Write "unclear" rather than guessing. Use an empty list when there is nothing for a field.
- One item per distinct point. Never repeat an item or list near-identical variants of it.
- Ignore ads, sponsorships, greetings and channel promotion.
- Write in English.

Fields:
- relevant: true only if the video gives views or data on listed shares or ETFs (global, US or Korean), chips and AI, rates and central banks, credit, gold or currencies, or investing evidence (leverage, ETFs, allocation). Crypto and property don't count. Otherwise false.
- relevance_reason: one short line saying why.
- If relevant is false, stop there: leave every other field empty (empty string or empty list).
- core_claim: the speaker's main claim, one or two sentences.
- key_argument: the main reasons the speaker gives for the core claim, up to 3, each one sentence (the causal chain, not the numbers).
- would_change_view: what the speaker says would prove them wrong or change their view (a level, data release, event). Empty list if they don't say.
- data_cited: each number used as evidence, with its source as stated, or "no source". A named paper, study, institution, company report or dataset counts as a source.
- tickers_markets: tickers, indexes, sectors and markets discussed.
- predictions: each specific prediction with its timeframe, or "no timeframe" if none is given. Empty list if the speaker makes no predictions.
- speaker_actions: actions the speaker recommends (buy, sell, wait...), or an empty list.
- unsourced_claims: factual claims the speaker gives no source for (not claims backed by a named source).
- tags: pick from the allowed tags only, and only for topics the video actually discusses. Fewer is better than wrong."""

PROMPT = "You extract facts from a market-commentary video transcript.\n\n" + RULES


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
    for label, key in [("Core claim", "core_claim"), ("Key argument", "key_argument"),
                       ("Would change their view", "would_change_view"), ("Data cited", "data_cited"),
                       ("Tickers/markets", "tickers_markets"), ("Prediction + timeframe", "predictions"),
                       ("Speaker's recommended action", "speaker_actions"), ("Claims with no source", "unsourced_claims"),
                       ("Tags", "tags")]:
        val = s.get(key)
        text = "; ".join(val) if isinstance(val, list) else (val or "")
        if text:
            lines.append(f"{label}: {text}")
    return "\n".join(lines)
