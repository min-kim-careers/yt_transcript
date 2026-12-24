# YouTube Transcripts

Daily pipeline that turns long Korean and English YouTube videos into short, structured summaries with Gemini, and publishes the relevant ones to a separate GitHub repo. Runs unattended on a Debian mini PC. The current prompt is set up for market news.

```
cron (daily) → yt-dlp: new videos from saved channels → transcript → SQLite
             → Gemini Flash (Flash-Lite fallback), JSON schema, relevance flag
             → relevant summaries → one file per run in yt_summaries
```

![A run falls back from Gemini Flash to Flash-Lite on a 429 and still finishes](screenshot.png)

- **Rate-limit safe:** never re-fetches known videos; 2s delay; 60/180/600s backoff on 429.
- **Model fallback:** tries each Gemini model in order, retries, then stops cleanly.
- **Versioned prompts:** a prompt change re-summarises only stale videos.
- **Web UI** to manage channels, browse transcripts and watch the job log.

Stack: Python, FastAPI, yt-dlp, SQLite, Gemini API, Svelte 5, Tailwind, Docker Compose.

**Dropped:** a local 8B model. Too slow, couldn't run 24/7, and long transcripts needed chunking.

**How it was built:** I designed it, reviewed every change and run it. Most code was written with Claude (AI pair programming); `CLAUDE.md` holds my rules for it.

## Run

```bash
docker compose -f compose.dev.yml up -d    # http://localhost:5173
```

`.env`: `GEMINI_API_KEY` (free from Google AI Studio). Optional: `GITHUB_TOKEN` (fine-grained, Contents read/write on one repo) and `SUMMARIES_REPO` to publish summaries. Optional `keywords.local.txt` (one per line) for the transcript filter.

For personal use. Follow YouTube's Terms of Service and don't redistribute transcripts. Not financial advice.
