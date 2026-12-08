"""YouTube logic only: list channel videos, fetch captions, parse, filter. No web or database code."""
import json
import re
import time
from itertools import islice
from pathlib import Path

import yt_dlp

LANGS = ("ko", "en")
CHUNK_SECONDS = 45  # transcript is split into chunks of this length
CONTEXT = 1         # keep this many chunks before/after each matching chunk

# Filter keywords come from keywords.local.txt (one per line, # for comments; kept out of git):
#   Korean -> matched anywhere, since particles attach to words
#   ALL CAPS, "&" or digits -> ticker/acronym: exact case, whole word ("AI" and "AI가" match, "said" doesn't)
#   anything else -> English: any case, must start a word ("bond" matches "bonds")
KO_KEYWORDS, EN_KEYWORDS, ACRONYMS = [], [], []
LOCAL_KEYWORDS = Path(__file__).with_name("keywords.local.txt")
if LOCAL_KEYWORDS.exists():
    for word in LOCAL_KEYWORDS.read_text(encoding="utf-8").splitlines():
        word = word.strip()
        if not word or word.startswith("#"):
            continue
        if re.search("[가-힣]", word):
            KO_KEYWORDS.append(re.escape(word))
        elif word.isupper() or re.search(r"[&\d]", word):
            ACRONYMS.append(re.escape(word))
        else:
            EN_KEYWORDS.append(re.escape(word))

NOT_AFTER_LETTER = r"(?<![A-Za-z])"
HIT_RES = []  # empty keyword lists are skipped: an empty pattern would match everything
if KO_KEYWORDS:
    HIT_RES.append(re.compile("|".join(KO_KEYWORDS)))
if EN_KEYWORDS:
    HIT_RES.append(re.compile(NOT_AFTER_LETTER + "(" + "|".join(EN_KEYWORDS) + ")", re.IGNORECASE))
if ACRONYMS:
    HIT_RES.append(re.compile(NOT_AFTER_LETTER + "(" + "|".join(ACRONYMS) + ")(?![A-Za-z])"))
# numbers with units (3%, 5조, 100달러, $54), 6-digit Korean stock codes
NUMBER_RE = re.compile(r"\d+(\.\d+)?\s*(%|퍼센트|프로|bp|원|달러|조|억|만|배|포인트)|\$\d|\b\d{6}\b")
HIT_RES.append(NUMBER_RE)

VIDEO_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/)([\w-]{11})")

RATE_LIMIT_SIGNS =("429", "Too Many Requests", "not a bot")
GONE_SIGNS = ("Private video", "Video unavailable", "has been removed", "members-only")
NOT_READY_SIGNS = ("live event will begin", "Premieres in")

YDL_OPTS = {"quiet": True, "no_warnings": True, "skip_download": True, "ignore_no_formats_error": True,
            # rough upload dates ("3 days ago") in channel listings, so old videos are skipped unfetched
            "extractor_args": {"youtubetab": {"approximate_date": [""]}}}
SCAN_LIMIT = 30  # with a per-channel limit, look at most this far down each listing


class RateLimited(Exception):
    pass


class NotReady(Exception):
    """A live stream that is upcoming, live, or ended too recently to have captions. Not stored, so retried next run."""


def new_ydl():
    return yt_dlp.YoutubeDL(YDL_OPTS)


URL_RE = re.compile(r"https?://.+?(?=https?://|[\s,;|\"'<>]|$)")  # also splits links pasted with no gap


def parse_urls(text):
    """Any pasted text -> URLs in it, duplicates removed, order kept."""
    urls = [u.rstrip(".)]") for u in URL_RE.findall(text)]
    return list(dict.fromkeys(urls))


def _raise_if_rate_limited(e):
    if any(s in str(e) for s in RATE_LIMIT_SIGNS):
        raise RateLimited(str(e)) from e


CHANNEL_RE = re.compile(r"youtube\.com/((?:@|channel/|c/|user/)[^\s/?#,;|\"'<>]+)")
HANDLE_RE = re.compile(r"(?<![\w/.])@[^\s/?#,;|\"'<>@]+")  # a bare "@handle" typed on its own
TAB_RE = re.compile(r"/(streams)/?(?:[?#]|$)")  # a pasted Live tab link stays a Live tab


def parse_channels(text):
    """Pasted text -> (channel URLs as .../videos, or .../streams if pasted so, rejected links).
    Checks the format only, no request."""
    ok, bad = [], []
    for url in parse_urls(text):
        m = CHANNEL_RE.search(url)
        if m:
            tab = TAB_RE.search(url)
            ok.append(f"https://www.youtube.com/{m.group(1)}/{tab.group(1) if tab else 'videos'}")
        else:
            bad.append(url)
    for handle in HANDLE_RE.findall(URL_RE.sub(" ", text)):
        ok.append(f"https://www.youtube.com/{handle}/videos")
    return list(dict.fromkeys(ok)), bad


def list_video_ids(ydl, url, newest=0, words=(), meta=None, min_date=""):
    """Channel/playlist/video URL -> video IDs (only the first `newest` matches per list if set; listings are
    newest first). words: keep only videos whose title contains one of them. min_date ("YYYYMMDD"): stop at
    older videos (listing dates are rough; undated ones are kept). meta (dict): gets the channel name.
    Only reads the listing, not each video."""
    m = VIDEO_ID_RE.search(url)
    if m and "list=" not in url:  # a single video: ID is in the URL, no request needed
        return [m.group(1)]
    try:
        info = ydl.extract_info(url, download=False, process=False)
    except Exception as e:
        _raise_if_rate_limited(e)
        raise
    if meta is not None:
        meta["name"] = info.get("channel") or info.get("uploader") or ""
    if "entries" not in info:  # a single video
        return [info["id"]]
    ids = []
    for e in islice(info["entries"], SCAN_LIMIT if newest else None):
        if e.get("ie_key") == "Youtube":
            if newest and len(ids) >= newest:
                break
            if min_date and (e.get("upload_date") or "99999999") < min_date:
                break  # newest first, so the rest are older too
            if not words or any(w in (e.get("title") or "") for w in words):
                ids.append(e["id"])
        elif e.get("url"):  # channel tab (Videos / Shorts / Live) -> list it too
            ids += list_video_ids(ydl, e["url"], newest, words, min_date=min_date)
    return list(dict.fromkeys(ids))  # remove duplicates, keep order


def pick_track(info):
    """Captions in the video's own language first (manual, then auto), then the other of ko/en.
    YouTube labels many auto-translations "-orig" too, so the video's language decides, not the label."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    own = (info.get("language") or "").split("-")[0]  # "en-US" -> "en"
    langs = sorted(LANGS, key=lambda lang: lang != own)  # video's language first
    candidates = []
    for lang in langs:
        candidates += [(manual, k) for k in manual if k == lang or k.startswith(lang + "-")]
        candidates += [(auto, k) for k in (f"{lang}-orig", lang) if k in auto]
    for source, key in candidates:
        formats = {f.get("ext"): f["url"] for f in source[key]}
        for ext in ("json3", "vtt"):
            if ext in formats:
                return key, ext, formats[ext]
    return None


def parse_json3(raw):
    """YouTube json3 captions -> [(start_seconds, text)]"""
    lines = []
    for ev in json.loads(raw).get("events", []):
        text = "".join(s.get("utf8", "") for s in ev.get("segs") or []).strip()
        if text:
            lines.append((ev.get("tStartMs", 0) / 1000, text))
    return lines


def parse_vtt(raw):
    """VTT captions -> [(start_seconds, text)]"""
    lines, t = [], 0.0
    for line in raw.splitlines():
        line = line.strip()
        if "-->" in line:
            parts = [float(p) for p in line.split("-->")[0].strip().replace(",", ".").split(":")]
            t = sum(p * 60 ** i for i, p in enumerate(reversed(parts)))
        elif line and not line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) and not line.isdigit():
            line = re.sub(r"<[^>]+>", "", line).strip()  # remove inline tags
            if line and (not lines or lines[-1][1] != line):
                lines.append((t, line))
    return lines


def to_chunks(lines):
    """[(seconds, text)] -> [(chunk_start_seconds, chunk_text)] of CHUNK_SECONDS each."""
    chunks, current, start, last = [], [], None, None
    for t, text in lines:
        text = re.sub(r"\s+", " ", text).strip()
        if not text or text == last:  # skip blanks and repeated caption lines
            continue
        last = text
        if start is None:
            start = t
        if t - start >= CHUNK_SECONDS and current:
            chunks.append((start, " ".join(current)))
            current, start = [], t
        current.append(text)
    if current:
        chunks.append((start, " ".join(current)))
    return chunks


def filter_chunks(chunks):
    """Keep chunks with keywords/numbers/tickers plus CONTEXT neighbours. Cut parts marked [...]"""
    hits = {i for i, (_, c) in enumerate(chunks) if any(r.search(c) for r in HIT_RES)}
    keep = sorted({j for i in hits for j in range(i - CONTEXT, i + CONTEXT + 1) if 0 <= j < len(chunks)})
    parts, prev = [], None
    for i in keep:
        if prev is not None and i != prev + 1:
            parts.append("[...]")
        m, s = divmod(int(chunks[i][0]), 60)
        parts.append(f"[{m}:{s:02d}] {chunks[i][1]}")
        prev = i
    return "\n".join(parts)


def fetch_video(ydl, vid, min_date=""):
    """Video ID -> dict ready to store. Raises RateLimited if YouTube blocks us.
    min_date ("YYYYMMDD"): an older video is stored as "old" without captions."""
    url = f"https://www.youtube.com/watch?v={vid}"
    v = {"id": vid, "url": url, "title": vid, "channel": "", "upload_date": "",
         "lang": "", "status": "", "full_text": "", "filtered_text": ""}
    try:
        info = ydl.extract_info(url, download=False)
        d = info.get("upload_date") or ""  # "20261115" -> "2026-11-15"
        v.update(title=info.get("title", vid), channel=info.get("channel", ""),
                 upload_date=f"{d[:4]}-{d[4:6]}-{d[6:]}" if d else "")
        if min_date and d and d < min_date:
            v["status"] = "old"
            return v
        live = info.get("live_status")
        if live in ("is_upcoming", "is_live", "post_live"):
            raise NotReady(live)
        track = pick_track(info)
        if not track:
            # captions for a finished stream can take hours to appear
            ended = (info.get("release_timestamp") or info.get("timestamp") or 0) + (info.get("duration") or 0)
            if live == "was_live" and time.time() - ended < 86400:
                raise NotReady("stream ended under 24h ago, no captions yet")
            v["status"] = "no_captions"
            return v
        lang, ext, sub_url = track
        raw = ydl.urlopen(sub_url).read().decode("utf-8", errors="replace")
    except NotReady:
        raise
    except Exception as e:
        _raise_if_rate_limited(e)
        if any(s in str(e) for s in NOT_READY_SIGNS):
            raise NotReady(str(e)) from e
        if any(s in str(e) for s in GONE_SIGNS):
            v["status"] = "unavailable"
            return v
        raise  # other errors: not stored, so retried next run
    chunks = to_chunks(parse_json3(raw) if ext == "json3" else parse_vtt(raw))
    v.update(lang=lang, status="ok",
             full_text=" ".join(c for _, c in chunks), filtered_text=filter_chunks(chunks))
    return v