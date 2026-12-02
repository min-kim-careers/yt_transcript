"""
Web server. Run from this folder:
    uvicorn app:app            -> open http://localhost:8000
"""
import threading
import time
import urllib.error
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

app = FastAPI()
db.init()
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


def run_job(urls, max_new):
    try:
        known = db.known_ids()
        done = 0
        with core.new_ydl() as ydl:
            # One URL at a time: list it, fetch its new videos, then the next URL
            for url in urls:
                if job["stop"]:
                    return
                log(f"Listing {url}")
                try:
                    found = core.list_video_ids(ydl, url)
                except Exception as e:
                    log(f"  failed: {e}", "error")
                    continue
                new = [i for i in found if i not in known]
                if len(found) == 1 and not new:  # a single video link we already have
                    v = db.get(found[0])
                    log(f"  already fetched: {v['channel']} · {v['title']}", "warn")
                else:
                    log(f"  {len(found)} videos, {len(new)} new", "info" if new else "warn")
                for n, vid in enumerate(new, 1):
                    if max_new and done >= max_new:
                        log(f"Reached max {max_new} new videos")
                        return
                    if not fetch_one(ydl, vid, f"[{n}/{len(new)}]"):
                        return
                    known.add(vid)
                    done += 1
    finally:
        log("Done")
        job["running"] = False


def run_summaries(ids):
    """Summarise each video with Gemini, skipping ones already done with this prompt."""
    try:
        if not analysis.GEMINI_API_KEY:
            log("GEMINI_API_KEY not set (add it to .env)", "error")
            return
        for n, vid in enumerate(ids, 1):
            if job["stop"]:
                return
            v, prefix = db.get(vid), f"[{n}/{len(ids)}]"
            if not v or v["status"] != "ok":
                continue
            old = db.get_summary(vid)
            if old and old["prompt_version"] == analysis.PROMPT_VERSION:
                log(f"{prefix} {v['title']} -> already summarized", "warn")
                continue
            if not v["filtered_text"]:
                log(f"{prefix} {v['title']} -> nothing market-related to summarize", "warn")
                continue
            log(f"{prefix} {v['channel']} · {v['title']}")
            try:
                summary, model = analysis.summarize(v["filtered_text"], lambda msg: log(f"{prefix}   {msg}"))
            except (analysis.Busy, urllib.error.URLError) as e:  # next videos would fail the same way
                log(f"Stopped: {getattr(e, 'reason', e)}", "error")
                return
            except Exception as e:
                log(f"{prefix} error: {e}", "error")
                continue
            db.save_summary(vid, summary, model, analysis.PROMPT_VERSION)  # saved right away
            log(f"{prefix} summarized", "ok")
    finally:
        log("Done")
        job["running"] = False


def start(target, *args):
    """Run target(*args) as the one background job."""
    if job["running"]:
        raise HTTPException(409, "A job is already running")
    job.update(running=True, stop=False, log=[])
    threading.Thread(target=target, args=args, daemon=True).start()
    return {"ok": True}


class FetchRequest(BaseModel):
    text: str         # any text containing URLs
    max_new: int = 0  # 0 = no limit


@app.post("/api/fetch")
def start_fetch(req: FetchRequest):
    urls = core.parse_urls(req.text)
    if not urls:
        raise HTTPException(400, "No URLs found")
    return start(run_job, urls, req.max_new)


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