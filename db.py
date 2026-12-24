"""SQLite storage. One file: transcripts.db next to this script. Tables: videos, summaries, channels, logs."""
import json
import os
import sqlite3
from pathlib import Path

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).with_name("transcripts.db")))
COLUMNS = ["id", "url", "title", "channel", "upload_date", "lang", "status", "full_text", "filtered_text"]


def _run(sql, params=()):
    """Run one query, return rows as dicts."""
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in con.execute(sql, params)]
        con.commit()
        return rows
    finally:
        con.close()


def init():
    _run("""CREATE TABLE IF NOT EXISTS videos (
        id TEXT PRIMARY KEY, url TEXT, title TEXT, channel TEXT, upload_date TEXT,
        lang TEXT, status TEXT, full_text TEXT, filtered_text TEXT,
        fetched_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    # One summary per video. summary is the model's JSON answer; prompt_version marks stale ones.
    _run("""CREATE TABLE IF NOT EXISTS summaries (
        video_id TEXT PRIMARY KEY, summary TEXT, model TEXT, prompt_version INTEGER,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    # relevant: 0 if Gemini judged the video not relevant to the topic (kept, but not pushed). Added later.
    if "relevant" not in {c["name"] for c in _run("PRAGMA table_info(summaries)")}:
        _run("ALTER TABLE summaries ADD COLUMN relevant INTEGER DEFAULT 1")
    # Channels for "Fetch my channels". name/status are filled in by the first fetch.
    _run("""CREATE TABLE IF NOT EXISTS channels (
        url TEXT PRIMARY KEY, name TEXT DEFAULT '', title_filter TEXT DEFAULT '',
        enabled INTEGER DEFAULT 1, status TEXT DEFAULT '', added_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    # position: list order of channels; top ones are fetched and summarised first. Added later.
    if "position" not in {c["name"] for c in _run("PRAGMA table_info(channels)")}:
        _run("ALTER TABLE channels ADD COLUMN position INTEGER DEFAULT 0")
        _renumber([c["url"] for c in _run("SELECT url FROM channels ORDER BY added_at, url")])
    # Job log, kept across jobs and restarts (only the newest LOG_KEEP lines)
    _run("""CREATE TABLE IF NOT EXISTS logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, job INTEGER, time REAL, level TEXT, msg TEXT)""")


LOG_KEEP = 2000


def add_log(job, t, level, msg):
    _run("INSERT INTO logs (job, time, level, msg) VALUES (?,?,?,?)", (job, t, level, msg))


def recent_logs(limit):
    """The newest `limit` lines, oldest first. Also trims the table to LOG_KEEP lines."""
    _run("DELETE FROM logs WHERE id <= (SELECT MAX(id) FROM logs) - ?", (LOG_KEEP,))
    return _run("SELECT * FROM (SELECT * FROM logs ORDER BY id DESC LIMIT ?) ORDER BY id", (limit,))


def clear_logs():
    _run("DELETE FROM logs")


def next_job_id():
    return (_run("SELECT MAX(job) AS j FROM logs")[0]["j"] or 0) + 1


def channels():
    return _run("SELECT * FROM channels ORDER BY position")


def add_channel(url):
    """Returns True if added, False if already listed."""
    if _run("SELECT 1 FROM channels WHERE url = ?", (url,)):
        return False
    _run("INSERT INTO channels (url, position) VALUES (?, (SELECT COALESCE(MAX(position), -1) + 1 FROM channels))", (url,))
    return True


def update_channel(url, **fields):
    """Set any of name, title_filter, enabled, status. A URL that isn't a listed channel is ignored."""
    fields = {k: v for k, v in fields.items() if k in ("name", "title_filter", "enabled", "status")}
    if fields:
        sets = ",".join(f"{k} = ?" for k in fields)
        _run(f"UPDATE channels SET {sets} WHERE url = ?", (*fields.values(), url))


def move_channel(url, step):
    """Move a channel up (step -1) or down (+1) one place in the list."""
    urls = [c["url"] for c in channels()]
    i = urls.index(url) if url in urls else -1
    j = i + step
    if i >= 0 and 0 <= j < len(urls):
        urls[i], urls[j] = urls[j], urls[i]
        _renumber(urls)


def _renumber(urls):
    """Save the list order: position 0, 1, 2... in the order given."""
    for pos, url in enumerate(urls):
        _run("UPDATE channels SET position = ? WHERE url = ?", (pos, url))


def delete_channel(url):
    _run("DELETE FROM channels WHERE url = ?", (url,))


def known_ids(include_old=True):
    """IDs already handled -> never fetched again. include_old=False leaves out "old" ones (pasted links refetch them)."""
    return {r["id"] for r in _run("SELECT id FROM videos" + ("" if include_old else " WHERE status != 'old'"))}


def save(v):
    placeholders = ",".join("?" * len(COLUMNS))
    _run(f"INSERT OR REPLACE INTO videos ({','.join(COLUMNS)}) VALUES ({placeholders})",
         [v[c] for c in COLUMNS])


def delete(ids):
    """Remove videos. They count as new again, so the next fetch re-downloads them."""
    marks = ",".join("?" * len(ids))
    _run(f"DELETE FROM videos WHERE id IN ({marks})", ids)
    _run(f"DELETE FROM summaries WHERE video_id IN ({marks})", ids)


def save_summary(vid, summary, model, prompt_version):
    _run("INSERT OR REPLACE INTO summaries (video_id, summary, model, prompt_version, relevant) VALUES (?,?,?,?,?)",
         (vid, json.dumps(summary, ensure_ascii=False), model, prompt_version, int(summary.get("relevant", True))))


def get_summary(vid):
    """Summary row with summary parsed back into a dict, or None."""
    rows = _run("SELECT * FROM summaries WHERE video_id = ?", (vid,))
    if not rows:
        return None
    return rows[0] | {"summary": json.loads(rows[0]["summary"])}


def search(q=""):
    """Video list without the text, for the UI. summarized = 1 if the video has a summary;
    relevant = its summary's flag (null if none)."""
    return _run("""SELECT id, title, channel, upload_date, status, lang, fetched_at,
                          EXISTS(SELECT 1 FROM summaries WHERE video_id = videos.id) AS summarized,
                          (SELECT relevant FROM summaries WHERE video_id = videos.id) AS relevant
                   FROM videos
                   WHERE title LIKE ? OR channel LIKE ? ORDER BY upload_date DESC""", (f"%{q}%",) * 2)


def unsummarised(since):
    """IDs of transcripts uploaded on or after since ("YYYY-MM-DD") with no summary yet,
    in channel list order (channels not in the list last)."""
    return [r["id"] for r in _run("""SELECT v.id FROM videos v LEFT JOIN channels c ON c.name = v.channel
                                      WHERE v.status = 'ok' AND v.upload_date >= ?
                                        AND NOT EXISTS (SELECT 1 FROM summaries WHERE video_id = v.id)
                                      ORDER BY c.position IS NULL, c.position, v.upload_date DESC""", (since,))]


def get(vid):
    rows = _run("SELECT * FROM videos WHERE id = ?", (vid,))
    return rows[0] if rows else None


def with_text(q=""):
    """Videos with transcripts matching the search, for export."""
    return _run("""SELECT * FROM videos WHERE status = 'ok' AND (title LIKE ? OR channel LIKE ?)
                   ORDER BY upload_date DESC""", (f"%{q}%",) * 2)
