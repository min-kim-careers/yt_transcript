# YouTube Transcripts App

Fetches Korean/English transcripts from YouTube channels/playlists/videos via yt-dlp, stores them in SQLite, filters market-relevant parts, summarises them with a local LLM (llama-server), for pasting into an LLM for market forecasting.

## Structure
- `core.py`: YouTube logic only (list videos, pick captions, parse json3/vtt, chunk, keyword filter). No web/DB code.
- `analysis.py`: LLM logic only. If `GEMINI_API_KEY` is set: whole video in one Gemini call (OpenAI-compatible API, JSON schema); on any Gemini error it falls back to llama-server: split filtered text into pieces at line breaks, summarise each with a JSON schema, merge. Formats the template. No web/DB code. `PROMPT_VERSION`: bump after changing the prompt/schema.
- `db.py`: SQLite (`transcripts.db`; tables `videos` and `summaries`, one summary per video).
- `app.py`: FastAPI server. One background job at a time (fetch or summarize). Serves `web/dist` at `/` if built.
- `web/`: Svelte 5 (runes) + Vite + Tailwind v4. Flat: `App.svelte`, `main.js`, `app.css`, `index.html`.

## Run
docker compose -f compose.dev.yml up -d    # http://localhost:5173, reloads on save
Without Docker: `uvicorn app:app --reload` + `pnpm dev` in web/ (proxies /api to :8000).
Summaries use Gemini if `GEMINI_API_KEY` is in `.env` (optional `GEMINI_MODELS`, tried in order; busy ones retried after 10s and 30s), else llama-server on the host at :8080 (`LLM_URL`); from Docker it must listen on 0.0.0.0.

## API
POST /api/fetch {text, max_new} · POST /api/summarize {ids} · POST /api/stop · GET /api/status · GET /api/videos?q= · DELETE /api/videos?ids= · GET /api/videos/{id} · GET /api/export?q=&ids=&full=&summaries=&download=

## Key behaviour (don't break)
- Rate limit protection is the top priority: known video IDs (any status) are never re-fetched; 2s delay between videos; backoff 60/180/600s on 429/"not a bot", then stop; only one job runs at a time.
- Statuses: ok, no_captions, unavailable are stored. Other errors are not stored, so they retry next run.
- Caption priority: the video's own language (yt-dlp `language`) first, manual then auto (`*-orig`, then plain); then the other of ko/en. Don't trust `-orig` alone: YouTube marks many auto-translations `-orig` too.
- Filter: 45s chunks, keep keyword/number/ticker hits ±1 chunk, gaps marked `[...]`.
- Summaries: skip videos already summarized with the current `PROMPT_VERSION`; stop the job if llama-server is unreachable.

## Conventions
- Keep code minimal and readable; the owner wants to understand every line.
- Root stays flat; only `web/` is a subfolder.
- pnpm, not npm. Plain Svelte, not SvelteKit (move to SvelteKit + adapter-static only when multiple pages are needed).
- When showing changes, show only changed files/diffs, never unchanged files.
- Be concise.

## Status
Fetching is in daily use. Summaries are new: check them against the transcript before trusting them.

## Later (not now)
Scheduler (APScheduler), dashboards.