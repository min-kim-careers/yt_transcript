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
NEWEST_PER_CHANNEL = 3    # "Fetch my channels" only takes each channel's newest matching videos
MAX_AGE_DAYS = 7          # ...uploaded in the last this many days
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")      # fine-grained token: Contents read/write on SUMMARIES_REPO only
SUMMARIES_REPO = os.environ.get("SUMMARIES_REPO", "")  # e.g. me/yt_summaries; each summary run adds one file there

app = FastAPI()
db.init()
if OLD_CHANNELS.exists() and not db.channels():
    for url in core.parse_channels(OLD_CHANNELS.read_text(encoding="utf-8"))[0]:
        db.add_channel(url)
# One job at a time, so we never hit YouTube in parallel. counts feed the "Finished" line.
job = {"running": False, "stop": False, "log": [], "id": 0, "started": 0, "counts": {}}


def log(msg, level="info"):
    """level: job (divider), info, ok (green), warn (amber), error (red). Saved to the logs table too."""
    line = {"time": time.time(), "msg": msg, "level": level}
    job["log"].append(line)
    db.add_log(job["id"], line["time"], level, msg)
    if level == "error":
        job["counts"]["errors"] = job["counts"].get("errors", 0) + 1


def count(key):
    job["counts"][key] = job["counts"].get(key, 0) + 1


def duration(seconds):
    m, s = divmod(round(seconds), 60)
    return f"{m} min {s} s" if m else f"{s} s"


def finish():
    """Last steps of every job: report errors, then a one-line summary."""
    report_errors()
    c = job["counts"]
    log(f"Finished: {c.get('new', 0)} new videos, {c.get('summarised', 0)} summarised, "
        f"{c.get('errors', 0)} errors ({duration(time.time() - job['started'])})",
        "error" if c.get("errors") else "ok")
    job["running"] = False


def channel_label(url):
    """Saved channel name, or the @handle from the URL."""
    names = {c["url"]: c["name"] for c in db.channels()}
    return names.get(url) or (url.split("/")[3] if url.count("/") >= 3 else url)


def http_reason(e):
    """Plain-English reason for a failed GitHub request, with the technical detail in brackets."""
    reasons = {401: "token rejected, check GITHUB_TOKEN", 403: "token lacks permission for the repo",
               404: "repo not found, check SUMMARIES_REPO"}
    if isinstance(e, urllib.error.HTTPError):
        return f"{reasons.get(e.code, 'GitHub error')} ({e.code})"
    if isinstance(e, urllib.error.URLError):
        return f"no network ({e.reason})"
    return str(e)


def wait(seconds):
    """Sleep, but wake early if Stop was pressed. Returns True if stopped."""
    for _ in range(seconds):
        if job["stop"]:
            break
        time.sleep(1)
    return job["stop"]


def fetch_one(ydl, vid, prefix, min_date=""):
    """Fetch and save one video, waiting on rate limits. Returns False if the job should stop."""
    for pause in BACKOFF + [None]:
        try:
            v = core.fetch_video(ydl, vid, min_date)
        except core.RateLimited:
            if pause is None:
                log("YouTube blocked us repeatedly. Stopped. Try again in an hour.", "error")
                return False
            log(f"YouTube is limiting us, waiting {duration(pause)}…", "warn")
            if wait(pause):
                return False
            continue  # retry the same video
        except core.NotReady as e:
            log(f"Not ready yet ({e}), will retry next run: {vid} {prefix}", "warn")
        except Exception as e:
            log(f"Couldn't get video {vid}, will retry next run ({e}) {prefix}", "error")
        else:
            db.save(v)  # saved right away, so an interrupted job keeps what it got
            count("new")
            if v["status"] == "ok":
                log(f"Got transcript: {v['title']} {prefix}", "ok")
            elif v["status"] == "old":
                log(f"Older than {MAX_AGE_DAYS} days, skipped: {v['title']} {prefix}", "warn")
            else:
                log(f"{'No captions' if v['status'] == 'no_captions' else 'Unavailable'}: {v['title']} {prefix}", "warn")
        return not wait(DELAY)


def run_job(sources, max_new, summarize=False, push=True, newest=0):
    """Fetch new videos from each URL, then (if asked) summarise them plus recent ones a past run missed."""
    try:
        fetched = fetch_all(sources, max_new, newest)
        if summarize and not job["stop"]:
            # also videos a past run missed (e.g. Gemini quota ran out), top channels first
            since = time.strftime("%Y-%m-%d", time.localtime(time.time() - MAX_AGE_DAYS * 86400))
            ids = list(dict.fromkeys(db.unsummarised(since) + fetched))
            if ids:
                log(f"Summarising {len(ids)} video(s)")
                push_summaries(summarize_all(ids), push)
    finally:
        finish()


def fetch_all(sources, max_new, newest):
    """sources: (url, title words) pairs. Returns the IDs fetched this run."""
    known = db.known_ids(include_old=bool(newest))  # pasted links fetch videos a channel run skipped as old
    fetched = []
    # channel runs (newest set) skip videos older than MAX_AGE_DAYS; pasted links don't
    min_date = time.strftime("%Y%m%d", time.localtime(time.time() - MAX_AGE_DAYS * 86400)) if newest else ""
    with core.new_ydl() as ydl:
        # One URL at a time: list it, fetch its new videos, then the next URL
        for url, words in sources:
            if job["stop"]:
                break
            log(f"Checking {channel_label(url)}" + (f" (titles with: {', '.join(words)})" if words else ""))
            meta = {}
            try:
                found = core.list_video_ids(ydl, url, newest, words, meta, min_date)
            except Exception as e:
                log(f"Couldn't check {channel_label(url)} ({e})", "error")
                db.update_channel(url, status="failed")  # ignored if not a saved channel
                continue
            db.update_channel(url, name=meta.get("name") or url, status="ok")
            new = [i for i in found if i not in known]
            if len(found) == 1 and not new:  # a single video link we already have
                v = db.get(found[0])
                log(f"Already have: {v['title']}", "warn")
            elif newest:
                log(f"{len(new)} new video(s) of the latest {len(found)}", "info" if new else "warn")
            else:
                log(f"{len(new)} new video(s) of {len(found)}", "info" if new else "warn")
            for n, vid in enumerate(new, 1):
                if max_new and len(fetched) >= max_new:
                    log(f"Stopped at your limit of {max_new} new videos", "warn")
                    return fetched
                ok = fetch_one(ydl, vid, f"({n}/{len(new)})", min_date)
                known.add(vid)
                row = db.get(vid)  # None if not stored (e.g. stream not ready)
                old = row and row["status"] == "old"
                if row and not old:  # old or unstored ones don't count toward max_new or get summarised
                    fetched.append(vid)
                if not ok:
                    return fetched
                if old:
                    break  # newest first: the rest of this channel is older too
    return fetched


def run_summaries(ids, push=True):
    try:
        push_summaries(summarize_all(ids), push)
    finally:
        finish()


def summarize_all(ids):
    """Summarise each video with Gemini, skipping ones already done with this prompt. Returns the IDs summarised."""
    done = []
    if not analysis.GEMINI_API_KEY:
        log("No Gemini key. Add GEMINI_API_KEY to .env", "error")
        return done
    for n, vid in enumerate(ids, 1):
        if job["stop"]:
            return done
        v, prefix = db.get(vid), f"({n}/{len(ids)})"
        if not v or v["status"] != "ok":
            continue
        old = db.get_summary(vid)
        if old and old["prompt_version"] == analysis.PROMPT_VERSION:
            log(f"Already summarised: {v['title']}", "warn")
            continue
        if not v["full_text"]:
            log(f"No transcript to summarise: {v['title']}", "warn")
            continue
        log(f"Summarising: {v['title']} {prefix}")
        try:
            header = f"Video date: {v['upload_date'] or 'not given'}\nChannel: {v['channel']}\nTitle: {v['title']}"
            summary, model = analysis.summarize(f"{header}\n\nTranscript:\n{v['full_text']}", log)
        except (analysis.Busy, urllib.error.URLError) as e:  # next videos would fail the same way
            log(f"Stopped summarising: {'Gemini is busy on all models, try later' if isinstance(e, analysis.Busy) else 'no network'} ({getattr(e, 'reason', e)})", "error")
            return done
        except Exception as e:
            log(f"Couldn't summarise {v['title']} ({e})", "error")
            continue
        db.save_summary(vid, summary, model, analysis.PROMPT_VERSION)  # saved right away
        log(f"Summarised: {v['title']}", "ok")
        count("summarised")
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


def push_summaries(ids, push=True):
    """Upload this run's relevant summaries to SUMMARIES_REPO as one new file. Skipped if not configured."""
    relevant = [i for i in ids if (s := db.get_summary(i)) and s["relevant"]]
    if len(relevant) < len(ids):
        log(f"Skipped {len(ids) - len(relevant)} irrelevant summaries (kept in the app)")
    ids = relevant
    if not ids:
        return
    if not push:
        log("Not sending to GitHub: turned off")
        return
    if not (GITHUB_TOKEN and SUMMARIES_REPO):
        log("Not sending to GitHub: GITHUB_TOKEN or SUMMARIES_REPO not set", "warn")
        return
    text = "\n\n".join(f"{analysis.to_text(v, db.get_summary(i)['summary'])}\n{v['url']}"
                        for i in ids if (v := db.get(i)))
    try:
        path = upload(".txt", text, f"{len(ids)} summaries")
        log(f"Sent {len(ids)} summaries to GitHub ({path})", "ok")
    except Exception as e:  # summaries are already saved locally; only the upload failed
        log(f"Couldn't send summaries to GitHub: {http_reason(e)}", "error")


def report_errors():
    """If this job logged any errors, upload its whole log so they show up in the review."""
    if not (GITHUB_TOKEN and SUMMARIES_REPO) or not any(l["level"] == "error" for l in job["log"]):
        return
    text = "\n".join(time.strftime("%Y-%m-%d %H:%M:%S UTC  ", time.gmtime(l["time"])) + l["msg"] for l in job["log"])
    try:
        path = upload("_errors.txt", text, "job errors")
        log(f"Sent this error log to GitHub ({path})", "warn")
    except Exception as e:
        log(f"Couldn't send the error log to GitHub: {http_reason(e)}", "error")


def start(title, target, *args):
    """Run target(*args) as the one background job. title heads its part of the log."""
    if job["running"]:
        raise HTTPException(409, "A job is already running")
    job.update(running=True, stop=False, log=[], id=db.next_job_id(), started=time.time(), counts={})
    log(title, "job")
    threading.Thread(target=target, args=args, daemon=True).start()
    return {"ok": True}


class FetchRequest(BaseModel):
    text: str = ""           # any text containing URLs
    max_new: int = 0         # 0 = no limit
    summarize: bool = False  # summarise the new videos afterwards
    push: bool = True        # send the summaries to GitHub


@app.post("/api/fetch")
def start_fetch(req: FetchRequest):
    urls = core.parse_urls(req.text)
    if not urls:
        raise HTTPException(400, "No URLs found")
    return start("Fetch pasted URLs", run_job, [(u, ()) for u in urls], req.max_new, req.summarize, req.push)


@app.post("/api/fetch-channels")
def start_fetch_channels(req: FetchRequest):
    """Like /api/fetch, but for the enabled channels in the channels table (newest videos only)."""
    sources = [(c["url"], [w.strip() for w in c["title_filter"].split(",") if w.strip()])
               for c in db.channels() if c["enabled"]]
    if not sources:
        raise HTTPException(400, "No channels enabled")
    return start("Fetch my channels", run_job, sources, req.max_new, req.summarize, req.push, NEWEST_PER_CHANNEL)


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
    move: int = 0  # -1 up, +1 down in the list


@app.patch("/api/channels")
def update_channel(req: ChannelUpdate):
    db.update_channel(req.url, **req.model_dump(exclude={"url", "move"}, exclude_none=True))
    if req.move:
        db.move_channel(req.url, req.move)
    return {"ok": True}


@app.delete("/api/channels")
def delete_channel(url: str):
    db.delete_channel(url)
    return {"ok": True}


class SummarizeRequest(BaseModel):
    ids: list[str]
    push: bool = True  # send the summaries to GitHub


@app.post("/api/summarize")
def start_summarize(req: SummarizeRequest):
    if not req.ids:
        raise HTTPException(400, "No videos selected")
    return start(f"Summarise {len(req.ids)} video(s)", run_summaries, req.ids, req.push)


@app.post("/api/stop")
def stop():
    """Stop the running job after the current video (saved videos/summaries are kept)."""
    if job["running"] and not job["stop"]:
        job["stop"] = True
        log("Stopping after the current video…", "warn")
    return {"ok": True}


@app.get("/api/status")
def status():
    return job


@app.get("/api/log")
def recent_log(limit: int = 300):
    """Log lines across jobs (kept in the database), oldest first."""
    return db.recent_logs(limit)


@app.delete("/api/log")
def clear_log():
    """Empty the saved log. Not while a job runs, so its lines aren't lost."""
    if job["running"]:
        raise HTTPException(409, "A job is running")
    db.clear_logs()
    job["log"] = []
    return {"ok": True}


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