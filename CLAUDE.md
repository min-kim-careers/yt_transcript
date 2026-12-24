# YouTube Summary Pipeline

Fetches Korean/English transcripts from YouTube channels/playlists/videos via yt-dlp, stores them in SQLite, summarises them with Gemini on any topic and publishes the relevant ones to GitHub. Also exports transcripts (full or keyword-filtered) for pasting into an LLM.

## Structure
- `core.py`: YouTube logic only (list videos, pick captions, parse json3/vtt, chunk, keyword filter). No web/DB code.
- `analysis.py`: LLM logic only. Builds the prompt and JSON schema from the topic file. Whole video (date, channel, title + full transcript, not the filtered text) in one Gemini call (OpenAI-compatible API, JSON schema); one try per model in `GEMINI_MODELS`; a busy one (429/503, reason logged) falls through to the next; only if all are busy, the list is retried after 10s and 30s. Formats the template. No web/DB code. `PROMPT_VERSION` comes from the topic file.
- `topic.toml`: the general topic (intro, what is relevant, fields to extract). `topic.local.toml` (gitignored) replaces it if present. Bump its `version` after changing it, and both after changing the rules in `analysis.py`. Read at start-up: restart after a change.
- `db.py`: SQLite (`transcripts.db`; tables `videos`, `summaries` (one per video; `relevant` 0/1 from Gemini), `channels` (`position` = list order: top channels are fetched and summarised first) and `logs` (newest 2,000 lines)).
- `app.py`: FastAPI server. One background job at a time (fetch or summarize). Serves `web/dist` at `/` if built.
- `web/`: Svelte 5 (runes) + Vite + Tailwind v4. Flat: `App.svelte`, `main.js`, `app.css`, `index.html`.

## Run
docker compose -f compose.dev.yml up -d    # http://localhost:5173, reloads on save
Without Docker: `uvicorn app:app --reload` + `pnpm dev` in web/ (proxies /api to :8000).
Summaries need `GEMINI_API_KEY` in `.env` (optional `GEMINI_MODELS`, comma-separated, tried in order). Optional `GITHUB_TOKEN` + `SUMMARIES_REPO`: each summary run uploads its relevant summaries (irrelevant ones are skipped, kept in the app) as one new UTC-timestamped file to that repo; a job with errors also uploads its log as `..._errors.txt`.

## API
POST /api/fetch {text, max_new, summarize, push} · POST /api/fetch-channels {max_new, summarize, push} (enabled rows of the `channels` table, newest 3 title-filter matches per channel, uploaded in the last 7 days; dates from yt-dlp `approximate_date` in the listing, checked exactly on fetch) · GET/POST/PATCH/DELETE /api/channels · POST /api/summarize {ids, push} · POST /api/stop · GET /api/status · GET /api/log?limit= (kept across jobs in the `logs` table) · DELETE /api/log (refused while a job runs) · GET /api/videos?q= · DELETE /api/videos?ids= · GET /api/videos/{id} · GET /api/export?q=&ids=&full=&summaries=&download=

## Key behaviour (don't break)
- Rate limit protection is the top priority: known video IDs (any status) are never re-fetched; 2s delay between videos; backoff 60/180/600s on 429/"not a bot", then stop; only one job runs at a time.
- Statuses: ok, no_captions, unavailable, old (channel run, older than MAX_AGE_DAYS; no captions fetched) are stored. Other errors are not stored, so they retry next run.
- Live streams (yt-dlp `live_status`): upcoming, live, post_live, or ended under 24h ago with no captions are not stored (`NotReady`), so retried next run.
- Caption priority: the video's own language (yt-dlp `language`) first, manual then auto (`*-orig`, then plain); then the other of ko/en. Don't trust `-orig` alone: YouTube marks many auto-translations `-orig` too.
- Filter: 45s chunks, keep keyword/number/ticker hits ±1 chunk, gaps marked `[...]`.
- Summaries: a fetch run with summarize also picks up ok videos from the last MAX_AGE_DAYS with no summary (missed when Gemini quota ran out), in channel order; skip videos already summarized with the current `PROMPT_VERSION`; stop the job if all Gemini models are busy or Google is unreachable.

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