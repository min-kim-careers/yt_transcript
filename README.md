# YouTube Summary Pipeline

Follow YouTube channels without watching every video. Each day it finds new videos on your channels, summarises them with Gemini and publishes the useful ones to a GitHub repo. Works for any topic, with Korean or English captions. Runs unattended on a Debian mini PC.

```
cron (daily) → yt-dlp: new videos from saved channels → transcript → SQLite
             → Gemini Flash (Flash-Lite fallback), fields from topic.toml, relevance flag
             → relevant summaries → one file per run in your summaries repo
```

![A run falls back from Gemini Flash to Flash-Lite on a 429 and still finishes](screenshot.png)

- **Rate-limit safe:** never re-fetches known videos; 2s delay; 60/180/600s backoff on 429.
- **Model fallback:** tries each Gemini model in order, retries, then stops cleanly.
- **Any topic:** one small file sets what counts as relevant and which fields to extract; the prompt and JSON schema are built from it.
- **Versioned topics:** summaries made with an older version count as stale and can be redone.
- **Web UI** to manage channels, browse transcripts and watch the job log.

Stack: Python, FastAPI, yt-dlp, SQLite, Gemini API, Svelte 5, Tailwind, Docker Compose.

**Dropped:** a local 8B model. Too slow, couldn't run 24/7, and long transcripts needed chunking.

**How it was built:** I designed it, reviewed every change and run it. Most code was written with Claude (AI pair programming); `CLAUDE.md` holds my rules for it.

## Run

```bash
docker compose -f compose.dev.yml up -d    # http://localhost:5173
```

Add your channels in the web UI, then run it daily with cron (`crontab -e`):

```
0 7 * * * curl -s -X POST localhost:5173/api/fetch-channels -H 'Content-Type: application/json' -d '{"summarize": true}'
```

## Change the topic

`topic.toml` is a general summary: main point, key points, facts, what to do, what's coming up. For your own, copy it to `topic.local.toml` (not committed), edit it and restart the app. For example, a field for cooking channels:

```toml
[fields.ingredients]
max = 15
chars = 80
ask = "each ingredient with its amount."
```

`.env`: `GEMINI_API_KEY` (free from Google AI Studio). Optional: `GITHUB_TOKEN` (fine-grained, Contents read/write on one repo) and `SUMMARIES_REPO` to publish summaries. Optional `keywords.local.txt` (one per line) for the transcript filter.

For personal use. Follow YouTube's Terms of Service and don't redistribute transcripts. Not financial advice.
