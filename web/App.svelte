<script>
  // --- UI settings remembered in this browser ---
  let saved = {}
  try {
    saved = JSON.parse(localStorage.getItem("ui")) || {}
  } catch {}
  let maxNew = $state(saved.maxNew ?? 50) // cap on new videos per run (0 = no limit)
  let autoSum = $state(saved.autoSum ?? true) // summarise new videos right after fetching
  let push = $state(saved.push ?? true) // send summaries to GitHub
  let sortBy = $state(saved.sortBy ?? "fetched") // list order
  let byChannel = $state(saved.byChannel ?? true) // "Recently fetched": split each day into channel groups
  let expanded = $state(saved.expanded ?? {}) // video group key -> true when unfolded
  let sections = $state(saved.sections ?? {}) // which foldable sections are open
  $effect(() => {
    try {
      localStorage.setItem("ui", JSON.stringify({ maxNew, autoSum, push, sortBy, byChannel, expanded, sections }))
    } catch {}
  })

  // --- state ---
  let urlText = $state("") // URLs pasted for a manual fetch
  let running = $state(false) // is a job running on the server
  let job = $state("") // which job this page started: "fetch" or "summarize"
  let started = $state(0) // when the running job started (ms, from the server)
  let now = $state(Date.now()) // updated each poll, for the elapsed time
  let busy = $state("") // button waiting for the server, e.g. "copy"
  let copied = $state("") // button that just copied, shows "Copied ✓" for 2s
  let log = $state([]) // job log lines
  let q = $state("") // search box
  let videos = $state([]) // stored videos (no text)
  let open = $state(null) // video being viewed, with text
  let viewMode = $state("filtered") // viewer: summary, filtered or full text
  let selected = $state([]) // ids ticked for copying together
  let shown = $state(1) // list pages shown: 50 videos each, or 14 fetch days each when grouped
  let chFilter = $state("") // filter for the channels table
  let channels = $state([]) // saved channels for "Fetch my channels"
  let chText = $state("") // channel links to add
  let chResult = $state("") // result of the last Add

  // fetched_at is UTC "2026-11-16 08:15:59" -> local date "2026-11-16"
  const fetchDay = (v) => new Date(v.fetched_at.replace(" ", "T") + "Z").toLocaleDateString("sv")
  const byDate = (a, b) => b.upload_date.localeCompare(a.upload_date)
  // newest fetched_at per day|channel group, so groups show in fetch order
  const groupLatest = $derived.by(() => {
    const latest = {}
    for (const v of videos) {
      const k = fetchDay(v) + "|" + v.channel
      if (!(latest[k] > v.fetched_at)) latest[k] = v.fetched_at
    }
    return latest
  })
  const sorters = {
    newest: byDate,
    oldest: (a, b) => -byDate(a, b),
    // newest fetch day first; within it, channel groups by their newest fetch, then newest fetch first
    fetched: (a, b) => {
      const ka = fetchDay(a) + "|" + a.channel, kb = fetchDay(b) + "|" + b.channel
      return (
        fetchDay(b).localeCompare(fetchDay(a)) ||
        (!byChannel && b.fetched_at.localeCompare(a.fetched_at)) ||
        groupLatest[kb].localeCompare(groupLatest[ka]) ||
        ka.localeCompare(kb) ||
        b.fetched_at.localeCompare(a.fetched_at)
      )
    },
    title: (a, b) => a.title.localeCompare(b.title),
    channel: (a, b) => a.channel.localeCompare(b.channel) || byDate(a, b),
    status: (a, b) => a.status.localeCompare(b.status) || byDate(a, b),
  }
  const sorted = $derived([...videos].sort(sorters[sortBy]))
  const days = $derived([...new Set(sorted.map(fetchDay))]) // newest first when grouped
  const visible = $derived(
    sortBy === "fetched"
      ? sorted.filter((v) => days.indexOf(fetchDay(v)) < 14 * shown)
      : sorted.slice(0, 50 * shown),
  )
  const shownChannels = $derived(
    channels.filter((c) => (c.name + c.url).toLowerCase().includes(chFilter.toLowerCase())),
  )

  // "Recently fetched" groups: day, and day|channel. Folded until clicked.
  const toggle = (key) => (expanded[key] = !expanded[key])
  const chKey = (v) => fetchDay(v) + "|" + v.channel
  // ids in a group; key is a day ("2026-11-16") or a day|channel
  const groupIds = (key) =>
    videos.filter((v) => fetchDay(v) === key || chKey(v) === key).map((v) => v.id)
  function tickGroup(key, on) {
    const ids = groupIds(key)
    selected = on ? [...new Set([...selected, ...ids])] : selected.filter((id) => !ids.includes(id))
  }
  const counts = $derived.by(() => {
    const c = {}
    for (const v of videos) for (const k of [fetchDay(v), chKey(v)]) c[k] = (c[k] || 0) + 1
    return c
  })

  // export URL: the ticked videos, or everything matching the search if none ticked
  const exportUrl = $derived(
    "/api/export?" +
      (selected.length
        ? `ids=${selected.join(",")}`
        : `q=${encodeURIComponent(q)}`),
  )

  const viewText = $derived(
    open ? { summary: open.summary, filtered: open.filtered_text, full: open.full_text }[viewMode] : "",
  )

  const getJson = async (url) => (await fetch(url)).json()

  async function loadVideos() {
    videos = await getJson(`/api/videos?q=${encodeURIComponent(q)}`)
  }

  // Ask the server for job progress every second while a job runs
  // Job status and the saved log: every second while a job runs, every 30 s otherwise
  // (so a cron run shows up without reloading)
  let pollTimer
  async function poll() {
    clearTimeout(pollTimer)
    const [s, lines] = await Promise.all([getJson("/api/status"), getJson("/api/log?limit=300")])
    if (lines.at(-1)?.id !== log.at(-1)?.id) loadVideos() // something happened: refresh the list
    now = Date.now()
    started = s.started * 1000
    if (!s.running) job = ""
    running = s.running
    log = lines
    pollTimer = setTimeout(poll, running ? 1000 : 30000)
  }

  async function clearLog() {
    if (!confirm("Clear the whole log?")) return
    await fetch("/api/log", { method: "DELETE" })
    poll()
  }

  async function summarize() {
    const res = await fetch("/api/summarize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids: selected, push }),
    })
    if (!res.ok) return alert((await res.json()).detail)
    job = "summarize"
    poll()
  }

  async function stopFetch() {
    await fetch("/api/stop", { method: "POST" })
  }

  // fetch the pasted URLs, or (channels=true) the ones in channels.local.txt on the server
  async function startFetch(channels = false) {
    const res = await fetch(channels ? "/api/fetch-channels" : "/api/fetch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: urlText, max_new: maxNew || 0, summarize: autoSum, push }),
    })
    if (!res.ok) return alert((await res.json()).detail)
    job = "fetch"
    poll()
  }

  const sendJson = (url, method, body) =>
    fetch(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })

  async function loadChannels() {
    channels = await getJson("/api/channels")
  }

  async function addChannels() {
    const r = await (await sendJson("/api/channels", "POST", { text: chText })).json()
    chResult = `Added ${r.added} · already listed ${r.existing}` +
      (r.rejected.length ? ` · not a channel ${r.rejected.length}: ${r.rejected.join(", ")}` : "")
    if (!r.rejected.length) chText = ""
    loadChannels()
  }

  async function updateChannel(url, fields) {
    await sendJson("/api/channels", "PATCH", { url, ...fields })
    loadChannels()
  }

  // switch all shown channels (all, or those matching the filter) on or off
  async function setAllChannels(on) {
    for (const c of shownChannels) await sendJson("/api/channels", "PATCH", { url: c.url, enabled: on })
    loadChannels()
  }

  async function removeChannel(c) {
    if (!confirm(`Remove ${c.name || c.url}?`)) return
    await fetch(`/api/channels?url=${encodeURIComponent(c.url)}`, { method: "DELETE" })
    loadChannels()
  }

  async function view(id) {
    open = await getJson(`/api/videos/${id}`)
    viewMode = open.summary ? "summary" : "filtered"
  }

  async function copy(text, key) {
    try {
      await navigator.clipboard.writeText(text) // only works on https or localhost
    } catch {
      // e.g. a phone opening http://<pc-ip>:5173: use the old copy method instead
      const ta = document.createElement("textarea")
      ta.value = text
      ta.readOnly = true // stops the phone keyboard popping up
      ta.style.position = "fixed"
      ta.style.opacity = "0"
      document.body.append(ta)
      ta.select()
      ta.setSelectionRange(0, text.length) // iPhone needs this to select everything
      const ok = document.execCommand("copy")
      ta.remove()
      if (!ok) return alert("Copy failed. Try again, or use Download.")
    }
    copied = key
    setTimeout(() => (copied = ""), 2000)
  }

  async function copyAll(key, extra = "") {
    busy = key
    const text = await (await fetch(exportUrl + extra)).text()
    busy = ""
    if (!text) return alert("Nothing to copy (no summaries yet?)")
    copy(text, key)
  }

  const logTime = (l) => new Date(l.time * 1000).toLocaleString("sv")
  const logIcons = { info: "•", ok: "✓", warn: "⚠", error: "✗" }
  // one log line as text: a divider for each job's title, else "time icon message"
  const logLine = (l) =>
    l.level === "job"
      ? `── ${l.msg} · ${new Date(l.time * 1000).toLocaleString("en-AU", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })} ──`
      : `${logTime(l)}  ${logIcons[l.level] || "•"} ${l.msg}`
  let logBox = $state() // the log <pre>, scrolled to the newest line when one arrives
  const lastLogId = $derived(log.at(-1)?.id)
  $effect(() => {
    if (lastLogId && logBox) logBox.scrollTop = logBox.scrollHeight
  })

  const elapsed = $derived.by(() => {
    const sec = Math.max(0, Math.round((now - started) / 1000))
    return sec < 60 ? `${sec}s` : `${Math.floor(sec / 60)}m ${sec % 60}s`
  })

  function toggleAll(e) {
    selected = e.target.checked ? videos.map((v) => v.id) : []
  }

  async function deleteVideos(ids) {
    if (!confirm(`Delete ${ids.length} video(s)? They will be fetched again next run.`)) return
    await fetch(`/api/videos?ids=${ids.join(",")}`, { method: "DELETE" })
    if (open && ids.includes(open.id)) open = null
    selected = selected.filter((id) => !ids.includes(id))
    loadVideos()
  }

  // reusable Tailwind class strings
  const btn =
    "rounded bg-blue-600 px-3 py-1.5 text-sm text-white hover:bg-blue-700 disabled:opacity-50"
  const btnGray =
    "rounded bg-gray-500 px-3 py-1.5 text-sm text-white hover:bg-gray-600"
  const input =
    "rounded border border-gray-300 px-2 py-1.5 text-sm dark:border-gray-600 dark:bg-gray-800"
  const box =
    "whitespace-pre-wrap rounded bg-gray-100 p-3 text-sm max-h-96 overflow-auto dark:bg-gray-800"
  const muted = "text-gray-500 dark:text-gray-400"
  const btnSm =
    "inline-flex items-center gap-1.5 rounded bg-blue-600 px-3 py-1.5 text-sm text-white hover:bg-blue-700 disabled:opacity-50"
  const heading = "border-b border-gray-200 pb-1 text-sm font-semibold uppercase tracking-wide dark:border-gray-700 " + muted
  const iconBtn = muted + " hover:text-gray-900 dark:hover:text-gray-100"
  const logColors = {
    job: "mt-3 font-semibold text-blue-700 first:mt-0 dark:text-blue-400",
    info: "",
    ok: "text-green-700 dark:text-green-400",
    warn: "text-amber-700 dark:text-amber-400",
    error: "font-medium text-red-600 dark:text-red-400",
  }

  poll() // on page load: show a running job if any, and the log
  loadVideos()
  loadChannels()
</script>

{#snippet spinner()}
  <span class="inline-block size-3 animate-spin rounded-full border-2 border-current border-t-transparent"></span>
{/snippet}

{#snippet fold(key, title)}
  <h2 class={heading}>
    <button class="w-full text-left uppercase" onclick={() => (sections[key] = sections[key] === false)}
      >{sections[key] === false ? "▸" : "▾"} {title}</button
    >
  </h2>
{/snippet}

<main class="mx-auto my-6 max-w-4xl space-y-8 px-4 font-sans">
  <div class="flex items-center justify-between">
    <h1 class="text-xl font-bold">YouTube Summary Pipeline</h1>
    <!-- folds every section and video group; settings like Max new stay -->
    <button class="text-sm {muted} hover:underline" onclick={() => ((sections = { fetch: false, log: false, videos: false }), (expanded = {}), (shown = 1))}
      >Collapse all</button
    >
  </div>

  <section class="space-y-3">
    {@render fold("fetch", "Fetch")}
    {#if sections.fetch !== false}
    <div class="flex flex-wrap items-center gap-3">
      <label class="text-sm">Max new <input type="number" min="0" class="{input} ml-1 w-16 py-1" bind:value={maxNew} /></label>
      <label class="text-sm"><input type="checkbox" bind:checked={autoSum} /> Summarize new</label>
      <label class="text-sm"><input type="checkbox" bind:checked={push} /> Send to GitHub</label>
      {#if running}
        <button class={btnGray} onclick={stopFetch}>Stop</button>
      {/if}
    </div>
    <div class="grid items-start gap-3 md:grid-cols-2">
      <div class="rounded-lg border border-gray-200 bg-gray-50 p-3 space-y-3 dark:border-gray-700 dark:bg-gray-800/50">
        <h3 class="text-sm font-medium">My channels</h3>
        <button class="{btn} inline-flex items-center gap-1.5 px-4 py-2 text-base" onclick={() => startFetch(true)} disabled={running}
          >{#if job === "fetch"}{@render spinner()} Fetching…{:else}Fetch my channels{/if}</button
        >
        <details bind:open={sections.channels}>
          <summary class="cursor-pointer text-sm {muted}">Manage channels ({channels.length})</summary>
          <div class="mt-3 space-y-3">
            <div class="flex items-start gap-2">
              <textarea class="{input} flex-1" rows="2" bind:value={chText} placeholder="Paste channel links / @handles"></textarea>
              <button class={btnSm} onclick={addChannels} disabled={!chText.trim()}>Add</button>
            </div>
            {#if chResult}<p class="text-sm {muted}">{chResult}</p>{/if}
            {#if channels.length > 8}
              <input class="{input} w-full py-1" placeholder="Filter channels" bind:value={chFilter} />
            {/if}
            <div class="max-h-80 overflow-auto">
              <table class="w-full table-fixed text-sm">
                <thead class="text-xs {muted}">
                  <tr><th class="w-14"></th><th class="text-left font-normal">Channel</th><th class="w-2/5 text-left font-normal">Title filter</th><th class="w-12 font-normal"
                    ><label class="relative inline-flex cursor-pointer align-middle" title="Switch all shown channels on or off">
                      <input type="checkbox" class="peer sr-only" checked={shownChannels.length > 0 && shownChannels.every((c) => c.enabled)}
                        onchange={(e) => setAllChannels(e.target.checked)} />
                      <span class="h-5 w-9 rounded-full bg-gray-300 transition peer-checked:bg-blue-600 dark:bg-gray-600 after:absolute after:left-0.5 after:top-0.5 after:size-4 after:rounded-full after:bg-white after:transition peer-checked:after:translate-x-4"></span>
                    </label></th
                  ><th class="w-8"></th></tr>
                </thead>
                <tbody>
                  {#each shownChannels as c (c.url)}
                    <tr class={c.enabled ? "" : "opacity-50"}>
                      <td class="whitespace-nowrap" title="Top channels are fetched and summarised first">
                        <button class="{iconBtn} px-1 text-base" onclick={() => updateChannel(c.url, { move: -1 })}>↑</button
                        ><button class="{iconBtn} px-1 text-base" onclick={() => updateChannel(c.url, { move: 1 })}>↓</button>
                      </td>
                      <td class="truncate py-1.5">
                        {#if c.status === "failed"}<span class="text-red-600" title="Last fetch failed">✗</span>{/if}
                        <a class="hover:underline" href={c.url} target="_blank">{c.name || c.url.split("/")[3]}</a>
                      </td>
                      <td>
                        <input
                          class="w-full rounded border border-transparent bg-transparent px-1 py-0.5 hover:border-gray-300 focus:border-gray-400 dark:hover:border-gray-600"
                          value={c.title_filter}
                          placeholder="all videos"
                          onchange={(e) => updateChannel(c.url, { title_filter: e.target.value })}
                        />
                      </td>
                      <td class="text-center">
                        <label class="relative inline-flex cursor-pointer align-middle" title="Include in Fetch my channels">
                          <input type="checkbox" class="peer sr-only" checked={!!c.enabled}
                            onchange={(e) => updateChannel(c.url, { enabled: e.target.checked })} />
                          <span class="h-5 w-9 rounded-full bg-gray-300 transition peer-checked:bg-blue-600 dark:bg-gray-600 after:absolute after:left-0.5 after:top-0.5 after:size-4 after:rounded-full after:bg-white after:transition peer-checked:after:translate-x-4"></span>
                        </label>
                      </td>
                      <td class="text-center">
                        <button class="{iconBtn} align-middle" title="Remove" onclick={() => removeChannel(c)}
                          ><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                            stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
                            ><path d="M3 6h18" /><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6" /><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2" /></svg
                          ></button
                        >
                      </td>
                    </tr>
                  {/each}
                </tbody>
              </table>
            </div>
          </div>
        </details>
      </div>
      <div class="rounded-lg border border-gray-200 bg-gray-50 p-3 space-y-3 dark:border-gray-700 dark:bg-gray-800/50">
        <h3 class="text-sm font-medium">Paste URLs</h3>
        <div class="flex items-start gap-2">
          <textarea class="{input} flex-1" rows="2" bind:value={urlText} placeholder="Channel / playlist / video URLs, any format"></textarea>
          <button class={btnSm} onclick={() => startFetch()} disabled={running || !urlText.trim()}>Fetch</button>
        </div>
      </div>
    </div>
    {/if}
  </section>

  {#if running || log.length}
    <section class="space-y-3">
      <div class="flex items-center justify-between">
        <div class="flex-1">{@render fold("log", "Log")}</div>
        <button class="text-sm {muted} hover:underline disabled:opacity-40" disabled={running} onclick={clearLog}
          >Clear</button
        >
      </div>
      {#if sections.log !== false}
      {#if running}
        <p class="flex items-center gap-2 text-sm {muted}">{@render spinner()} Working… {elapsed}</p>
      {/if}
      {#if log.length}
        <div class="relative">
          <button
            class="absolute right-2 top-2 {iconBtn}"
            title="Copy log"
            onclick={() => copy(log.map(logLine).join("\n"), "log")}
            ><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
              stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
              >{#if copied === "log"}<path d="M20 6 9 17l-5-5" />{:else}<rect width="14" height="14" x="8" y="8" rx="2" ry="2" /><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2" />{/if}</svg
            ></button
          >
          <pre class="{box} pr-8" bind:this={logBox}>{#each log as l (l.id)}<div class={logColors[l.level]}>{logLine(l)}</div>{/each}</pre>
        </div>
      {/if}
      {/if}
    </section>
  {/if}

  <section class="space-y-3">
    {@render fold("videos", "Videos")}
    {#if sections.videos !== false}
    <div class="flex items-center gap-2">
      <select class="{input} py-1" bind:value={sortBy} onchange={() => (shown = 1)}>
        <option value="newest">Newest</option>
        <option value="oldest">Oldest</option>
        <option value="fetched">Recently fetched</option>
        <option value="title">Title</option>
        <option value="channel">Channel</option>
        <option value="status">Status</option>
      </select>
      {#if sortBy === "fetched"}
        <label class="text-sm whitespace-nowrap"><input type="checkbox" bind:checked={byChannel} /> By channel</label>
      {/if}
      <input class="{input} min-w-0 flex-1 py-1" placeholder="Search title or channel" bind:value={q} oninput={() => ((shown = 1), loadVideos())} />
      <span class="text-sm whitespace-nowrap {muted}">{videos.length}</span>
    </div>
    <div class="flex flex-wrap items-center gap-2">
      {#if selected.length || job === "summarize"}
        <button class={btnSm} onclick={summarize} disabled={running}
          >{#if job === "summarize"}{@render spinner()} Summarizing…{:else}Summarize {selected.length}{/if}</button
        >
      {/if}
      <button class={btnSm} onclick={() => copyAll("summaries", "&summaries=true")} disabled={busy === "summaries"}
        >{#if busy === "summaries"}{@render spinner()}{/if}{copied === "summaries" ? "Copied ✓" : "Copy summaries"}</button
      >
      <button class={btnSm} onclick={() => copyAll("copy")} disabled={busy === "copy"}
        >{#if busy === "copy"}{@render spinner()}{/if}{copied === "copy" ? "Copied ✓" : selected.length ? `Copy ${selected.length}` : "Copy all"}</button
      >
      <a class="text-sm text-blue-600 hover:underline dark:text-blue-400" href={`${exportUrl}&download=true`}>Download</a>
      {#if selected.length}
        <button class="{btnSm} ml-auto bg-red-600 hover:bg-red-700" onclick={() => deleteVideos(selected)}>Delete</button>
      {/if}
    </div>
    <ul class="divide-y divide-gray-200 dark:divide-gray-700">
      <li class="py-2.5">
        <label class="text-sm {muted}">
          <input type="checkbox" class="mr-2" checked={videos.length > 0 && selected.length === videos.length} onchange={toggleAll} />
          Select all{selected.length ? ` (${selected.length} selected)` : ""}
        </label>
      </li>
      {#each visible as v, i (v.id)}
        {@const grouped = sortBy === "fetched"}
        {@const day = fetchDay(v)}
        {@const ch = chKey(v)}
        {@const prev = visible[i - 1]}
        {#if grouped && (!prev || fetchDay(prev) !== day)}
          <li class="py-2.5">
            <input
              type="checkbox"
              class="mr-2"
              checked={groupIds(day).every((id) => selected.includes(id))}
              onchange={(e) => tickGroup(day, e.target.checked)}
            />
            <button class="text-sm font-semibold {muted}" onclick={() => toggle(day)}
              >{expanded[day] ? "▾" : "▸"} Fetched {day} ({counts[day]})</button
            >
          </li>
        {/if}
        {#if grouped && byChannel && expanded[day] && (!prev || chKey(prev) !== ch)}
          <li class="py-2.5 pl-4">
            <input
              type="checkbox"
              class="mr-2"
              checked={groupIds(ch).every((id) => selected.includes(id))}
              onchange={(e) => tickGroup(ch, e.target.checked)}
            />
            <button class="text-sm font-medium" onclick={() => toggle(ch)}
              >{expanded[ch] ? "▾" : "▸"} {v.channel || "(unknown channel)"} ({counts[ch]})</button
            >
          </li>
        {/if}
        {#if !grouped || (expanded[day] && (!byChannel || expanded[ch]))}
        <li class="py-2 {grouped ? (byChannel ? 'pl-8' : 'pl-4') : ''}">
          <input
            type="checkbox"
            class="mr-2"
            value={v.id}
            bind:group={selected}
          />
          <button
            class="text-left text-blue-700 hover:underline disabled:text-gray-400 disabled:no-underline dark:text-blue-400 dark:disabled:text-gray-500"
            onclick={() => view(v.id)}
            disabled={v.status !== "ok"}>{v.title}</button
          >
          <small class="ml-2 {muted}"
            >{v.upload_date} · {v.channel} · {v.status}{v.summarized ? " · ✓ summary" : ""}{v.relevant === 0 ? " · irrelevant" : ""}</small
          >
        </li>
        {/if}
      {/each}
    </ul>
    {#if visible.length < sorted.length}
      <button class="w-full rounded py-2 text-sm {muted} hover:bg-gray-100 dark:hover:bg-gray-800" onclick={() => shown++}
        >Show more ({sorted.length - visible.length} hidden)</button
      >
    {/if}
    {/if}
  </section>

  {#if open}
    <section class="space-y-2">
      <div class="flex flex-wrap items-center gap-3">
        <strong class="flex-1">{open.title}</strong>
        <select class={input} bind:value={viewMode}>
          <option value="summary" disabled={!open.summary}>Summary</option>
          <option value="filtered">Filtered</option>
          <option value="full">Full text</option>
        </select>
        <button class={btn} onclick={() => copy(viewText, "view")}
          >{copied === "view" ? "Copied ✓" : "Copy"}</button>
        <button class="{btn} bg-red-600 hover:bg-red-700" onclick={() => deleteVideos([open.id])}
          >Delete</button
        >
        <button class={btnGray} onclick={() => (open = null)}>Close</button>
      </div>
      <pre class={box}>{viewText}</pre>
    </section>
  {/if}
</main>
