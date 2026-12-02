"""
Web server. Run from this folder:
    uvicorn app:app            -> open http://localhost:8000
"""
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import analysis
import core
import db

DELAY = 2                 # seconds between videos
BACKOFF = [60, 180, 600]  # waits after each consecutive rate limit; then the job stops
OLD_CHANNELS = Path(__file__).with_name("channels.local.txt")  # imported once into the channels table
NEWEST_PER_CHANNEL = 10   # "Fetch my channels" only looks at each channel's newest videos
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")      # fine-grained token: Contents read/write on SUMMARIES_REPO only
SUMMARIES_REPO = os.environ.get("SUMMARIES_REPO", "")  # e.g. me/yt_summaries; each summary run adds one file there

app = FastAPI()
db.init()
if OLD_CHANNELS.exists() and not db.channels():
    for url in core.parse_channels(OLD_CHANNELS.read_text(encoding="utf-8"))[0]:
        db.add_channel(url)
job = {"running": False, "stop": False, "log": []}  # one job at a time, so we never hit YouTube in parallel


def log(msg, level="info"):
    """level: info, ok (green), warn (amber), error (red). The browser shows the time in local time."""
    job["log"].append({"time": time.time(), "msg": msg, "level": level})


def wait(seconds):
    """Sleep, but wake early if Stop was pressed. Returns True if stopped."""
    for _ in range(seconds):
        if job["stop"]:
            break
        time.sleep(1)
    return job["stop"]


def fetch_one(ydl, vid, prefix):
    """Fetch and save one video, waiting on rate limits. Returns False if the job should stop."""
    for pause in BACKOFF + [None]:
        try:
            v = core.fetch_video(ydl, vid)
        except core.RateLimited:
            if pause is None:
                log("Rate limited repeatedly. Stopped. Try again later.", "error")
                return False
            log(f"{prefix} rate limited, waiting {pause}s", "warn")
            if wait(pause):
                return False
            continue  # retry the same video
        except Exception as e:
            log(f"{prefix} {vid} error (will retry next run): {e}", "error")
        else:
            db.save(v)  # saved right away, so an interrupted job keeps what it got
            log(f"{prefix} {v['title']} -> {v['status']}", "ok" if v["status"] == "ok" else "warn")
        return not wait(DELAY)


def run_job(sources, max_new, summarize=False, newest=0):
    """Fetch new videos from each URL, then (if asked) summarise the ones just fetched."""
    try:
        fetched = fetch_all(sources, max_new, newest)
        if summarize and fetched and not job["stop"]:
            log(f"Summarizing {len(fetched)} new video(s)")
            push_summaries(summarize_all(fetched))
    finally:
        report_errors()
        log("Done")
        job["running"] = False


def fetch_all(sources, max_new, newest):
    """sources: (url, title words) pairs. Returns the IDs fetched this run."""
    known = db.known_ids()
    fetched = []
    with core.new_ydl() as ydl:
        # One URL at a time: list it, fetch its new videos, then the next URL
        for url, words in sources:
            if job["stop"]:
                break
            log(f"Listing {url}" + (f" (titles with: {', '.join(words)})" if words else ""))
            meta = {}
            try:
                found = core.list_video_ids(ydl, url, newest, words, meta)
            except Exception as e:
                log(f"  failed: {e}", "error")
                db.update_channel(url, status="failed")  # ignored if not a saved channel
                continue
            db.update_channel(url, name=meta.get("name") or url, status="ok")
            new = [i for i in found if i not in known]
            if len(found) == 1 and not new:  # a single video link we already have
                v = db.get(found[0])
                log(f"  already fetched: {v['channel']} · {v['title']}", "warn")
            else:
                log(f"  {len(found)} videos, {len(new)} new", "info" if new else "warn")
            for n, vid in enumerate(new, 1):
                if max_new and len(fetched) >= max_new:
                    log(f"Reached max {max_new} new videos")
                    return fetched
                ok = fetch_one(ydl, vid, f"[{n}/{len(new)}]")
                known.add(vid)
                fetched.append(vid)
                if not ok:
                    return fetched
    return fetched


def run_summaries(ids):
    try:
        push_summaries(summarize_all(ids))
    finally:
        report_errors()
        log("Done")
        job["running"] = False


def summarize_all(ids):
    """Summarise each video with Gemini, skipping ones already done with this prompt. Returns the IDs summarised."""
    done = []
    if not analysis.GEMINI_API_KEY:
        log("GEMINI_API_KEY not set (add it to .env)", "error")
        return done
    for n, vid in enumerate(ids, 1):
        if job["stop"]:
            return done
        v, prefix = db.get(vid), f"[{n}/{len(ids)}]"
        if not v or v["status"] != "ok":
            continue
        old = db.get_summary(vid)
        if old and old["prompt_version"] == analysis.PROMPT_VERSION:
            log(f"{prefix} {v['title']} -> already summarized", "warn")
            continue
        if not v["full_text"]:
            log(f"{prefix} {v['title']} -> no transcript to summarize", "warn")
            continue
        log(f"{prefix} {v['channel']} · {v['title']}")
        try:
            summary, model = analysis.summarize(v["full_text"], lambda msg: log(f"{prefix}   {msg}"))
        except (analysis.Busy, urllib.error.URLError) as e:  # next videos would fail the same way
            log(f"Stopped: {getattr(e, 'reason', e)}", "error")
            return done
        except Exception as e:
            log(f"{prefix} error: {e}", "error")
            continue
        db.save_summary(vid, summary, model, analysis.PROMPT_VERSION)  # saved right away
        log(f"{prefix} summarized", "ok")
        done.append(vid)
    return done


def upload(suffix, text, message):
    """Add one new file to SUMMARIES_REPO, named by UTC time (never overwritten). Returns its path."""
    path = time.strftime("%Y-%m-%d_%H%M%S", time.gmtime()) + suffix
    body = {"message": message, "content": base64.b64encode(text.encode()).decode()}
    req = urllib.request.Request(f"https://api.github.com/repos/{SUMMARIES_REPO}/contents/{path}",
                                 data=json.dumps(body).encode(), method="PUT", headers={
                                     "Authorization": f"Bearer {GITHUB_TOKEN}", "User-Agent": "yt_transcript",
                                     "Accept": "application/vnd.github+json"})
    urllib.request.urlopen(req, timeout=30).close()
    return path


def push_summaries(ids):
    """Upload this run's summaries to SUMMARIES_REPO as one new file. Skipped if not configured."""
    if not ids:
        return
    if not (GITHUB_TOKEN and SUMMARIES_REPO):
        log("Upload skipped: GITHUB_TOKEN or SUMMARIES_REPO not set", "warn")
        return
    text = "\n\n".join(f"{analysis.to_text(v, db.get_summary(i)['summary'])}\n{v['url']}"
                        for i in ids if (v := db.get(i)))
    try:
        path = upload(".txt", text, f"{len(ids)} summaries")
        log(f"Uploaded {len(ids)} summaries to {SUMMARIES_REPO}/{path}", "ok")
    except Exception as e:  # summaries are already saved locally; only the upload failed
        log(f"Upload to GitHub failed: {e}", "error")


def report_errors():
    """If this job logged any errors, upload its whole log so they show up in the review."""
    if not (GITHUB_TOKEN and SUMMARIES_REPO) or not any(l["level"] == "error" for l in job["log"]):
        return
    text = "\n".join(time.strftime("%H:%M:%S UTC  ", time.gmtime(l["time"])) + l["msg"] for l in job["log"])
    try:
        path = upload("_errors.txt", text, "job errors")
        log(f"Errors reported to {SUMMARIES_REPO}/{path}", "warn")
    except Exception as e:
        log(f"Couldn't report errors to GitHub: {e}", "error")


def start(target, *args):
    """Run target(*args) as the one background job."""
    if job["running"]:
        raise HTTPException(409, "A job is already running")
    job.update(running=True, stop=False, log=[])
    threading.Thread(target=target, args=args, daemon=True).start()
    return {"ok": True}


class FetchRequest(BaseModel):
    text: str = ""           # any text containing URLs
    max_new: int = 0         # 0 = no limit
    summarize: bool = False  # summarise the new videos afterwards


@app.post("/api/fetch")
def start_fetch(req: FetchRequest):
    urls = core.parse_urls(req.text)
    if not urls:
        raise HTTPException(400, "No URLs found")
    return start(run_job, [(u, ()) for u in urls], req.max_new, req.summarize)


@app.post("/api/fetch-channels")
def start_fetch_channels(req: FetchRequest):
    """Like /api/fetch, but for the enabled channels in the channels table (newest videos only)."""
    sources = [(c["url"], [w.strip() for w in c["title_filter"].split(",") if w.strip()])
               for c in db.channels() if c["enabled"]]
    if not sources:
        raise HTTPException(400, "No channels enabled")
    return start(run_job, sources, req.max_new, req.summarize, NEWEST_PER_CHANNEL)


@app.get("/api/channels")
def list_channels():
    return db.channels()


class ChannelsRequest(BaseModel):
    text: str  # one or many channel links / @handles, any format


@app.post("/api/channels")
def add_channels(req: ChannelsRequest):
    urls, rejected = core.parse_channels(req.text)
    added = sum(db.add_channel(u) for u in urls)
    return {"added": added, "existing": len(urls) - added, "rejected": rejected}


class ChannelUpdate(BaseModel):
    url: str
    title_filter: str | None = None
    enabled: bool | None = None


@app.patch("/api/channels")
def update_channel(req: ChannelUpdate):
    db.update_channel(req.url, **req.model_dump(exclude={"url"}, exclude_none=True))
    return {"ok": True}


@app.delete("/api/channels")
def delete_channel(url: str):
    db.delete_channel(url)
    return {"ok": True}


class SummarizeRequest(BaseModel):
    ids: list[str]


@app.post("/api/summarize")
def start_summarize(req: SummarizeRequest):
    if not req.ids:
        raise HTTPException(400, "No videos selected")
    return start(run_summaries, req.ids)


@app.post("/api/stop")
def stop():
    """Stop the running job after the current video (saved videos/summaries are kept)."""
    if job["running"] and not job["stop"]:
        job["stop"] = True
        log("Stopping after the current video...", "warn")
    return {"ok": True}


@app.get("/api/status")
def status():
    return job


@app.get("/api/videos")
def videos(q: str = ""):
    return db.search(q)


@app.delete("/api/videos")
def delete_videos(ids: str):
    """ids=a,b,c"""
    db.delete(ids.split(","))
    return {"ok": True}


@app.get("/api/videos/{vid}")
def video(vid: str):
    v = db.get(vid)
    if not v:
        raise HTTPException(404, "Not found")
    s = db.get_summary(vid)
    return v | {"summary": analysis.to_text(v, s["summary"]) if s else ""}


@app.get("/api/export", response_class=PlainTextResponse)
def export(q: str = "", ids: str = "", full: bool = False, summaries: bool = False, download: bool = False):
    """Matching (or chosen, ids=a,b,c) transcripts, or their summaries, as one copy-paste friendly text."""
    wanted = set(ids.split(",")) if ids else None
    parts = []
    for v in db.with_text("" if wanted else q):
        if wanted and v["id"] not in wanted:
            continue
        if summaries:  # videos without a summary are left out
            s = db.get_summary(v["id"])
            if s:
                parts.append(analysis.to_text(v, s["summary"]))
            continue
        text = v["full_text"] if full else v["filtered_text"]
        if text:
            parts.append(f"===== {v['title']} ({v['upload_date']} | {v['channel']}) =====\n{v['url']}\n{text}")
    headers = {"Content-Disposition": "attachment; filename=transcripts.txt"} if download else {}
    return PlainTextResponse("\n\n".join(parts), headers=headers)


# Serve the built Svelte app (web/dist) at "/". Must come after the API routes.
DIST = Path(__file__).with_name("web") / "dist"
if DIST.exists():
    app.mount("/", StaticFiles(directory=DIST, html=True), name="web")