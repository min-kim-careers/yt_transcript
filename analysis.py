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
PROMPT_VERSION = 10   # bump after changing the prompt or schema: older summaries count as stale

# The model must answer with exactly this JSON. The size limits keep answers short.
def items(count, chars=200):
    return {"type": "array", "items": {"type": "string", "maxLength": chars}, "maxItems": count}


SCHEMA = {
    "type": "object",
    "properties": {
        "relevant": {"type": "boolean"},
        "relevance_reason": {"type": "string", "maxLength": 150},
        "speakers": items(4, chars=80),
        "core_claim": {"type": "string", "maxLength": 300},
        "sector_calls": items(5, chars=350),
        "crash_evidence": items(5, chars=300),
        "market_calls": items(3, chars=250),
        "investing_evidence": items(2, chars=250),
        "changed_view": {"type": "string", "maxLength": 250},
        "would_change_view": items(3),
    },
    "required": ["relevant", "relevance_reason", "speakers", "core_claim", "sector_calls", "crash_evidence",
                 "market_calls", "investing_evidence", "changed_view", "would_change_view"],
}

PROMPT = """You extract evidence from a market video for a long-term ETF investor who needs to decide:
1) which sectors to keep or add to
2) whether crash risk is rising, which affects how fast to invest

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
- relevant: true only if the video has evidence for either decision, or on leverage, ETFs or investing pace. Crypto and property count only if tied to credit or bank stress. If false, leave all fields except relevance_reason empty.
- relevance_reason: one short line saying why.
- speakers: each name, and host or guest.
- core_claim: the main claim, one sentence.
- sector_calls: shares and gold only (views on bonds or loans go in crash_evidence). Up to 5, each as: sector | better or worse | reason | by when | evidence and source. Sectors: US tech, chips/memory, Korea, global value, Australia, gold, other (name it).
- crash_evidence: only items with a stated number. Up to 5, each as: type | improving or worsening | figure | figure's date | data source. Give the date and source only if stated; never use the video date or the speaker's name for them. Types: credit (spreads, defaults, corporate bond and loan yields), rates (central banks, government bond yields), jobs, earnings, AI spending, forced selling, valuation (share prices against earnings).
- market_calls: up to 3 forecasts for an index, central bank or yield, each as: what | level, range or direction | by when | who.
- investing_evidence: up to 2 studies or data points on leverage, ETFs or investing gradually.
- changed_view: what the speaker says they changed their mind on, and why. Empty if none.
- would_change_view: up to 3, each a specific level, data release or event. Empty if none."""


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
    for label, key in [("Speakers", "speakers"), ("Core claim", "core_claim"), ("Sector calls", "sector_calls"),
                       ("Crash evidence", "crash_evidence"), ("Market calls", "market_calls"),
                       ("Investing evidence", "investing_evidence"),
                       ("Changed view", "changed_view"), ("Would change their view", "would_change_view"),
                       # only in summaries made before PROMPT_VERSION 9
                       ("Key argument", "key_argument"), ("Data cited", "data_cited"),
                       ("Prediction + timeframe", "predictions"), ("Speaker's recommended action", "speaker_actions")]:
        val = s.get(key)
        text = "; ".join(val) if isinstance(val, list) else (val or "")
        if text:
            lines.append(f"{label}: {text}")
    return "\n".join(lines)
