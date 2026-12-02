"""LLM logic only: summarise a transcript with Gemini (whole video in one call) if GEMINI_API_KEY is set,
otherwise (or if Gemini fails) split it into pieces, summarise each through llama-server, merge. No web or database code."""
import json
import os
import time
import urllib.error
import urllib.request

LLM_URL = os.environ.get("LLM_URL", "http://localhost:8080")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
# Tried in order; the lite model has its own capacity, so it often works when the main one is busy
GEMINI_MODELS = os.environ.get("GEMINI_MODELS", "gemini-flash-latest,gemini-flash-lite-latest").split(",")
BUSY_WAITS = (10, 30)  # seconds to wait before retrying a busy model (HTTP 429/503)
# Per piece, estimated. The estimate runs high (~7.8k real for English), so a piece plus the
# prompt (~0.5k) and the answer (max 2k) still fits a 16k context. Fewer pieces = fewer, faster calls.
CHUNK_TOKENS = 10000
PROMPT_VERSION = 2   # bump after changing the prompt or schema: older summaries count as stale

TAGS = ["us-stocks", "kr-stocks", "rates", "inflation", "fx", "bonds", "commodities", "crypto",
        "real-estate", "semiconductors", "ai", "earnings", "macro", "politics", "technical-analysis"]

# The model must answer with exactly this JSON (llama-server enforces it).
# The size limits stop small models looping, and keep answers short: writing is the slow part.
def items(count, chars=200):
    return {"type": "array", "items": {"type": "string", "maxLength": chars}, "maxItems": count}


SCHEMA = {
    "type": "object",
    "properties": {
        "core_claim": {"type": "string", "maxLength": 400},
        "data_cited": items(8),
        "tickers_markets": items(10, chars=40),
        "predictions": items(8),
        "speaker_actions": items(8),
        "unsourced_claims": items(3),
        "tags": {"type": "array", "items": {"enum": TAGS}, "maxItems": 5},
    },
    "required": ["core_claim", "data_cited", "tickers_markets", "predictions",
                 "speaker_actions", "unsourced_claims", "tags"],
}

RULES = """Rules:
- Only report what the speaker says. No opinions, no advice of your own.
- Copy numbers exactly. Keep Korean numbers in their original units with English in brackets, e.g. 3조원 (3 trillion won).
- Write "unclear" rather than guessing. Use an empty list when there is nothing for a field.
- One item per distinct point. Never repeat an item or list near-identical variants of it.
- Write in English.

Fields:
- core_claim: the speaker's main claim, one or two sentences.
- data_cited: each number used as evidence, with its source as stated, or "no source".
- tickers_markets: tickers, indexes, sectors and markets discussed.
- predictions: each prediction with its timeframe, or "no timeframe".
- speaker_actions: actions the speaker recommends (buy, sell, wait...), or an empty list.
- unsourced_claims: factual claims the speaker gives no source for.
- tags: pick from the allowed tags only."""

PIECE_PROMPT = "You extract facts from part of a market-commentary video transcript.\n\n" + RULES
WHOLE_PROMPT = "You extract facts from a market-commentary video transcript.\n\n" + RULES
MERGE_PROMPT = ("You are given notes taken from consecutive parts of one video. Combine them into one "
                "set of notes for the whole video: remove duplicates, keep every distinct number, "
                "and make core_claim the main claim of the whole video.\n\n" + RULES)


def estimate_tokens(text):
    # Rough and on the safe side: ~1 token per Korean character, ~1 per 3 English characters
    return len(text.encode()) // 3


def split(text):
    """Split at line breaks (each line is one 45-second chunk) into pieces of about CHUNK_TOKENS."""
    pieces, current, size = [], [], 0
    for line in text.splitlines():
        n = estimate_tokens(line)
        if current and size + n > CHUNK_TOKENS:
            pieces.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += n
    if current:
        pieces.append("\n".join(current))
    return pieces


class Busy(Exception):
    """Rate-limited or overloaded: worth retrying later."""


def post(url, body, headers, name):
    """POST JSON to an OpenAI-compatible chat endpoint -> (parsed JSON answer, model name)."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"} | headers)
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            reply = json.load(r)
    except urllib.error.HTTPError as e:  # the server answered with an error, e.g. prompt too long
        if e.code in (429, 503):
            raise Busy(f"{name} {e.code}") from e
        raise RuntimeError(f"{name} {e.code}: {e.read().decode(errors='replace')[:300]}") from e
    choice = reply["choices"][0]
    if choice.get("finish_reason") == "length":
        raise RuntimeError("answer cut off at max_tokens (model probably looped)")
    return json.loads(choice["message"]["content"]), reply.get("model", "")


def response_format():
    return {"type": "json_schema", "json_schema": {"name": "notes", "schema": SCHEMA}}


def ask(system, user):
    """One llama-server request -> (parsed JSON answer, model name). Raises URLError if the server is down."""
    body = {
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.2,
        "max_tokens": 2000,
        "response_format": response_format(),
        "chat_template_kwargs": {"enable_thinking": False},  # thinking would use up the context
    }
    return post(f"{LLM_URL}/v1/chat/completions", body, {}, "llama-server")


def ask_gemini(text, model):
    """Whole transcript in one Gemini request (1M-token context, so no splitting or merging)."""
    body = {
        "model": model,
        "messages": [{"role": "system", "content": WHOLE_PROMPT}, {"role": "user", "content": text}],
        "temperature": 0.2,
        "max_tokens": 8000,         # room for its (low) thinking plus the answer
        "reasoning_effort": "low",  # newer Gemini models can't turn thinking off
        "response_format": response_format(),
    }
    return post(GEMINI_URL, body, {"Authorization": f"Bearer {GEMINI_API_KEY}"}, model)


def summarize_gemini(text, progress):
    """Each Gemini model in turn; a busy model is retried after a wait before moving on."""
    for model in GEMINI_MODELS:
        for wait in (0, *BUSY_WAITS):
            if wait:
                progress(f"{model} busy, retrying in {wait}s")
                time.sleep(wait)
            try:
                progress(model)
                return ask_gemini(text, model)
            except Busy:
                pass
    raise RuntimeError("all Gemini models busy")


def summarize(text, progress=print):
    """Transcript text -> (summary dict, model name). progress(msg) reports each step."""
    if GEMINI_API_KEY:
        try:
            return summarize_gemini(text, progress)
        except Exception as e:  # all busy, outage, bad answer...: fall back to llama-server
            progress(f"Gemini failed ({str(e)[:150]}), using llama-server")
    pieces = split(text)
    if not pieces:
        raise RuntimeError("empty transcript")
    notes = []
    for i, piece in enumerate(pieces, 1):
        progress(f"part {i}/{len(pieces)}")
        note, model = ask(PIECE_PROMPT, piece)
        notes.append(note)
    if len(notes) == 1:
        return notes[0], model
    progress(f"merging {len(notes)} parts")
    return ask(MERGE_PROMPT, json.dumps(notes, ensure_ascii=False))


def to_text(v, s):
    """Video row + summary dict -> the copy-paste template."""
    items = lambda key: "; ".join(s.get(key) or []) or "none"
    return "\n".join([
        f"{v['channel']} | {v['upload_date']} | {v['title']}",
        f"Core claim: {s.get('core_claim') or 'unclear'}",
        f"Data cited: {items('data_cited')}",
        f"Tickers/markets: {items('tickers_markets')}",
        f"Prediction + timeframe: {items('predictions')}",
        f"Speaker's recommended action: {items('speaker_actions')}",
        f"Claims with no source: {items('unsourced_claims')}",
        f"Tags: {items('tags')}",
    ])
