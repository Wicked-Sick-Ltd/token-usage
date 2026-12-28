# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- **Window `insights` no longer books a resumed session on the day it was
  opened.** The halves behind `spend-trend` and `top-mover` were whole sessions
  placed by their first timestamp, so weeks of later spend in one long session
  counted in the first half and a rising window could be reported as falling.
  Each request, subagent requests included, now counts in the half it ran in.
  `first_half_sessions` counts sessions active in that half. The history index
  moves to version 5, so the first scan after upgrading re-parses transcripts.
- **Claude plugin manifest and `report` skill load without warnings** —
  `.claude-plugin/plugin.json` no longer carries `documentationUrl`, `supportUrl`
  and `privacyPolicyUrl`, which Claude's manifest schema does not know and the
  loader stripped. The `report` skill description is now under the 1024-character
  limit, so claude.ai no longer stores it cut short.
- **`cursor-cloud-sync` can no longer page forever** — a usage response that
  keeps `hasNextPage` set used to keep the sync, and its exclusive lock, going
  indefinitely. Paging now needs a boolean `true` and a non-empty page. A
  repeated page, more than 500 pages, a 10-minute sync, or an oversized or
  trickled response body aborts the sync before any ledger is rewritten.

### Added

- **`cursor-cloud` runtime for Cursor Cloud Agents** — attributes tokens and
  Cursor-charged cost to each Cloud Agent run (`bc-…`). `cursor-cloud-sync`
  pulls `POST /teams/filtered-usage-events` (Cursor Admin API, key from
  `CURSOR_ADMIN_API_KEY`) into per-agent ledgers without user emails; every
  report, history, top-consumers, insights, dashboard, export and MCP tool then
  reads them with `runtime: "cursor-cloud"`. Cost uses Cursor's `chargedCents`
  instead of the pricing table. Opt-in: no key, no network; `auto` never picks it.
  Both Cursor API calls refuse redirects, so a key never follows a `Location`
  header off `api.cursor.com`.
  A stray `bc-*.jsonl` entry (a name that is not an agent id, or a directory,
  symlink or FIFO) is skipped with a warning instead of aborting every sync,
  and one agent's unwritable ledger no longer stops the others.
- **Opt-in llm1 activity stream bridge** — `scripts/activity_bridge.py` and
  `scripts/token-usage-activity-sync`. Cursor (`beforeSubmitPrompt`, `stop`,
  `subagentStop`), Claude Code and Codex hooks forward a turn when
  `WIZZO_COORD_URL` or `WIZZO_TWIN_API_URL` (or `~/.config/wizzo/activity-bridge.env`)
  is set. Posts go to mcp-coordination (`/session/register`, `/session/heartbeat`,
  `/session/turn`, `/api/ai-sessions`, `/session/end`) and twin-api
  (`/v1/ingest`). A local SQLite spool and watermark keep turns across an
  unreachable llm1 and skip turns that were already delivered. `sync` backfills
  Cloud Agent and Grok Bot JSONL directories. The bridge is off by default.
  `WIZZO_ACTIVITY_BRIDGE=0` forces it off. The analyser still makes no network calls.
- **Google Antigravity native plugin manifests (`plugin.json`, `mcp_config.json`, `hooks.json`)** —
  ships root-level Antigravity plugin configuration alongside `gemini-extension.json`, plus
  camelCase `Stop` hook support (`conversationId`, `transcriptPath`, `{}` stdout response, or a
  budget `systemMessage` when `TOKEN_USAGE_BUDGET_USD` is crossed) and
  multi-runtime CLI examples in `skills/report/SKILL.md`.
- **Docs describe a multi-agent plugin.** README, security policy, submission copy,
  marketplace notes and the runtime guides lead with the assistants this repository
  supports (Claude Code, Cowork, Cursor, OpenAI Codex, Google Antigravity, Gemini CLI,
  Copilot CLI, plus Grok Build, VS Code agent plugins and any MCP client). They no
  longer present token-usage as a Claude-only plugin. Cloud Agent reporting is the
  explicit export path; local Cursor hooks and MCP do not follow the VM. The security
  contact is hello@wickedsick.com. Wall-clock duration and multi-machine fleet rollups
  are documented as unsupported.
- **Attribution and history-cache limits, per runtime.** Sticky labels, and
  `(no command)` as only the work before the first label, are documented for
  Claude Code and Cowork. Codex opens each turn unlabelled. Antigravity, Gemini
  CLI and Copilot open a new label on each user message. Claude Code and Cursor
  reuse a history-index entry when mtime, size and the pricing fingerprint match.
  Codex, Antigravity, Gemini CLI and Copilot parse again on every corpus scan.

### Fixed

- **One bad Codex rollout no longer breaks Codex discovery.** A `session_meta`
  `cwd` that is not a string, contains a NUL byte, or points at a symlink loop
  made the default project-scoped `report`, `json`, `live`, `export` and MCP
  `session_cost` lookup exit with a traceback. A non-string `cwd` did the same
  to `history`. Such a rollout is now left out of project matches, and a
  non-string `cwd` is reported under `codex:unknown`.
- **Text files check out as LF.** `.gitattributes` sets `eol=lf`. A Windows
  checkout was adding a CR per line, which pushed `scripts/token_usage.py`
  over the directory's 256 KiB review hold even though the committed blob
  is under it.
- **An unresolvable recorded path no longer aborts a corpus scan.** A Cursor
  hook-ledger workspace root or `workspace.json` folder with an embedded NUL
  byte (or an unknown `~user`) made pathlib raise `ValueError`/`RuntimeError`
  instead of `OSError`, stopping every Cursor report, history, insights and
  dashboard run. Such paths are now skipped, the hook no longer records NUL
  roots, and the Codex project filter and Antigravity project hash get the
  same treatment. The Codex filter resolves through that helper, so `~/` paths
  match and a symlink-loop `cwd` is still skipped.
- **Activity bridge turns with many tool calls.** Grouping a transcript into
  turns now keeps the open turn's tool-call dedupe keys and result lookups as
  calls are added. Before, every assistant record re-serialized every stored
  call and every tool result rescanned the list, so one JSONL file with many
  small tool-call lines held `sync` (and the live hook) on CPU and later files
  in the walk were never published.
- **Cursor cloud session lookup.** A symlink or other non-regular file at a
  ledger path is reported as not found. Lookup no longer opens it and aborts.
- **Deeply nested JSON no longer stops a scan.** The activity bridge parses
  transcript lines, tool-argument strings and hook stdin with a 256-level
  nesting limit and treats anything deeper as malformed. `sync` skips a file
  that still fails and goes on to the next one. The analyser and MCP server
  skip a line or file too deep for `json` instead of crashing.
- **Activity bridge usage accounting.** A trailing prompt no longer marks a
  generation included when the transcript has no counters for that turn. Turn
  allocation holds the high-water read, insert, and update in one immediate
  transaction. Codex `token_usage_record` rows whose `thread_id` belongs to
  another rollout are ignored and cannot disable the local cumulative stream.
  `sync` publishes combined usage, so a transcript without counters does not
  replace totals already stored by live hooks. A rescan clears inclusion for
  mapped turns inside the accepted snapshot before marking the turns that have
  counters, so a flag left on a trailing prompt cannot stick.   A transcript-backed
  stop covers the reader's turn when allocation has already moved past that index.
  That reader turn is stored separately from the publication index, so a later
  prompt-only sync keeps the generation inside the transcript total.   The first
  payload after an open prompt claims that turn, so a later sync or a retry
  behind a new prompt does not add the same counters again. A generation already
  mapped onto that turn blocks the claim. A stored association is not replaced
  by the publication index while its turn has no counters. Only a prompt with
  no assistant is open, and a shorter snapshot does not reopen one. A rejected
  shorter snapshot does not mark the generation included. An accepted rescan
  still publishes the combined total when a payload has already allocated past
  the file. A counter-free snapshot records its length without replacing
  retained counters, and the freshness read shares the snapshot's immediate
  transaction so an older scan cannot overwrite a newer one. A sync captures
  the combined total and its publication index together, so a hook that lands
  during the post cannot attach the stale total to the hook's newer index.
  Counter writes advance `usage_revision` in the same transaction, so a total
  read before those counters cannot be delivered as the later completion.
  A hook reads that total and revision together. An offline rescan of an
  unchanged transcript updates the queued summary to the newer revision
  instead of deleting it. The queued version is the later turn index, stage,
  and revision, so a higher revision at an older index cannot demote it. A
  repeated summary body advances the delivered revision without posting
  again. The hook publishes that summary at the high water captured with
  the counters; the body and the heartbeat stay on the generation's turn.
  Acknowledging a post keeps the later queued or delivered version of that
  same body when a rescan raises it during the request. A flush drops a stale
  queued row only when that row still has the version it fetched, and a
  duplicate already delivered is acknowledged the same way so a promotion
  after the fetch is kept.

## [0.9.0] — 2026-10-18

### Added

- **Google Antigravity support (`--runtime gemini`)** — discovers and parses Antigravity
  `transcript.jsonl` session logs under
  `~/.gemini/antigravity*/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`
  (`agy` CLI, Antigravity 2.0 desktop app, and Antigravity IDE) alongside legacy
  `~/.gemini/tmp/*/chats/` recordings, with slash-command and `SKILL.md` skill
  attribution, `<USER_SETTINGS_CHANGE>` model selection extraction, `<CONTEXT_SUMMARY>`
  compaction preservation, workspace path inference, and step-0 `SYSTEM_MESSAGE`
  subagent rollups.
- **Cursor marketplace readiness** — `.cursor-plugin/plugin.json` lists `logo`,
  `category`, listing URLs, and support contact `hello@wickedsick.com`; `SUBMISSION.md`
  adds a Cursor Marketplace section; `docs/marketplaces.md` documents the committed logo.

### Fixed

- **MCP stdio shutdown** — `scripts/mcp_server.py` exits cleanly on EOF or broken pipe
  during stdio shutdown and documents the stdin fallback (#25).

## [0.8.0] — 2026-10-11

### Added

- Gemini CLI extension and runtime: legacy JSON/current JSONL recording discovery,
  cached/thought/tool token accounting, duplicate-message handling and nested
  subagent rollups across reports, MCP tools and corpus commands.
- GitHub Copilot CLI plugin and runtime: a native, fail-open usage collector using
  the host-bundled SDK, command/skill attribution, subagent subsets, and cumulative
  shutdown-total recovery when per-call events were not captured.
- Synthetic regression coverage and an opt-in native Copilot offline test with
  OpenAI/Anthropic wire formats, resumed sessions and prompt-redaction checks.
- Five-host support matrix, installation paths, verification evidence and privacy
  documentation. Gemini/Copilot integrations target the CLI products.

- Grok Build, VS Code agent plugins and generic MCP client install paths in the
  README; Grok Build loads the Claude plugin unchanged.
- `NOTICE` with the Wicked Sick Limited credit request (the licence stays standard
  MIT), `docs/marketplaces.md`, and `.gitleaksignore` for a reviewed test-fixture
  false positive.
- Manifest listing metadata: Codex author contact, homepage, keywords, privacy URL
  and starter prompts; Cursor and Copilot homepage and keywords.

### Fixed

- Gemini, Copilot and Codex MCP servers launched `python`, which macOS and most
  Linux distributions do not provide, so the server installed but never connected
  (Gemini reported it Disconnected). Every manifest now launches `python3`.
- Codex hooks no longer repoint `latest.json`, the Claude Code statusline fallback
  (#18).
- Regression test that the Cursor MCP server pins `TOKEN_USAGE_RUNTIME=cursor` (#17).
- Codex MCP startup: resolve the server script from a plugin-relative working
  directory instead of passing an unexpanded `${PLUGIN_ROOT}` argument to Python.
- Fill the Codex plugin listing's description, publisher and website fields.

## [0.7.0] — 2026-10-03

Release for resubmission to Anthropic's plugin directory. It ships the Codex and
Cursor runtimes and the dashboard, live and export commands that were unreleased
since 0.6.1, and makes every manifest agree on one version.

### Added

- **Directory readiness checks** — `tests/test_directory_readiness.py` fails on the
  repository-level problems the plugin directory blocks or holds (files at or over
  256 KiB, more than 512 files, binaries, symlinks, OS junk files, non-portable file
  names, archive-rewriting `.gitattributes`, a README under 40 words, a missing
  licence, hook or MCP commands using variables other than `${CLAUDE_PLUGIN_ROOT}`,
  inline programs or unpinned package launchers) and when the Claude, Codex and
  Cursor manifest versions disagree with each other or with this changelog.
- **CI `plugin-validate` job** — runs `claude plugin validate .` with a pinned Claude
  Code release on every push and pull request; warnings are allowed, errors fail.
- **README "Privacy and data handling"** — one section listing what is read per
  runtime, what is written under `~/.cache/token-usage/` (including the 120-character
  prompt excerpts), retention, network (none) and what the hooks and MCP server run.
- **Claude manifest listing fields** — `displayName` ("Token Usage Profiler"),
  `homepage`, `documentationUrl`, `supportUrl` and `privacyPolicyUrl`; a shorter
  `description` that leads with per-command, skill and subagent attribution.
- **Codex runtime**: native plugin, report skill, MCP default, fail-open hooks, rollout discovery, response/cumulative deduplication, linked subagent rollups and all report formats. Standard API price estimates for current GPT models; see `docs/codex-adapter.md` for confidence and billing limits.

- **Cursor runtime support** — token-usage is no longer Claude-only. A
  `RuntimeAdapter` seam (`ClaudeAdapter`, `CursorAdapter`) discovers, parses and
  describes sessions per runtime; Claude Code remains the default and its
  numbers are unchanged.
- **`--runtime {claude,cursor,auto}`** on `report`, `json`, `history`,
  `insights` and `top_consumers`. `auto` picks one corpus only when it is
  unambiguous and never mixes Claude transcripts with Cursor conversations in a
  single call.
- **MCP `runtime` argument** on `session_cost`, `history`, `insights`, `diff`
  and `top_consumers`, with `runtime`, `measurement` and `warnings` in the
  results and the same disclosures in markdown.
- **`token-usage cursor-hook`** — a fail-open Cursor hook command. It always
  exits 0, prints `{}`, and never blocks the agent. `hooks/hooks-cursor.json`
  registers it for `beforeSubmitPrompt`, `stop`, `subagentStart` and
  `subagentStop`; `afterAgentResponse` payloads are also recognised as
  completion events, but that event is not registered.
- **Cursor hook ledger** — append-only JSONL under
  `~/.cache/token-usage/cursor/` (override with `TOKEN_USAGE_LEDGER_DIR`)
  holding the raw conversation id, UTC timestamps, workspace roots, truncated
  prompt previews and the hook's raw token fields. It is the highest-confidence
  Cursor read path, ahead of read-only Desktop SQLite and explicit Cloud Agent
  export JSON.
- **Cursor Plugin manifest** — `.cursor-plugin/plugin.json` bundles the stdio MCP
  server (`scripts/mcp_server.py`), Cursor hooks (`hooks/hooks-cursor.json`), and
  the `skills/report/` skill. Paths are relative to the plugin root;
  `${CURSOR_PLUGIN_ROOT}` is used in hook and MCP `args`. Manual `~/.cursor/mcp.json`
  registration remains documented in the README. There is still no repository-root
  `mcp.json` (Claude Code would treat it as project-scope config in a checkout).
- **`docs/cursor-adapter.md`** — evidence note distinguishing official hooks/plugin
  docs, reverse-engineered SQLite, observed Cloud export behavior, v1 limitations,
  privacy, and a future Gemini/Codex adapter contract.
- **README** — Cursor Plugin and manual MCP install, `--runtime cursor` CLI examples,
  and a concise v1 can/cannot measure section for Cursor.
- **`dashboard` CLI** — self-contained HTML from indexed history (inline CSS and SVG,
  no CDN or `<script>`); `--since`, `--project`, `--output`, and `--runtime`.
- **`live` CLI** — polling terminal refresh of the current session report;
  `--interval`, `--iterations`, `--agents`, `--models`; Ctrl-C exits 0.
- **`export` CLI** — RFC-8259 JSONL with schema `token-usage.aggregate.v1` and
  OTel-style metric names (local interchange, not OTLP wire format); session and
  history scopes with atomic file output. History records carry
  `measurement_counts`, the scan's per-session measurement tally, so a consumer
  can tell one weak session from an entirely unmeasured corpus (and an empty
  tally from either).
- **`examples/statusline.ps1`** — dependency-free **PowerShell 7+** statusline for
  **Claude Code on Windows**: reads the statusline JSON from stdin and resolves
  `TOKEN_USAGE_LEDGER_DIR/<session_id>.json` (or `~/.cache/token-usage/<session_id>.json`),
  falling back to `latest.json` — a best-effort symlink pointing at the latest
  session aggregate — only when there is no usable session id or that session has
  no ledger yet. Silent (exit 0, no output) on missing or malformed input and
  ledgers. Not for Cursor (JSONL hooks, no per-session JSON or `latest.json`).
- **README (0.7 surfaces)** — dashboard/live/export usage, privacy/redaction notes,
  Windows statusline setup, and MCP scope (dashboard/export remain CLI-only).
- **Roadmap disclosures** — HTTP/SSE MCP transport and true OTLP mapping deferred
  to 0.7.1+; user-configurable insight thresholds YAGNI; fleet aggregation and
  LLM-generated insights out of scope; Gemini/Codex via the adapter contract in
  `docs/cursor-adapter.md`.

### Changed

- **Version 0.7.0 everywhere** — `.claude-plugin/plugin.json`, `.cursor-plugin/plugin.json`
  and `.codex-plugin/plugin.json` all carry 0.7.0 (the Codex manifest already did).
  The non-standard `version` key is removed from `skills/report/SKILL.md` front
  matter; the manifests are the single version source.
- **SUBMISSION.md** — rewritten for the developer portal at claude.ai/directory/manage
  (the earlier Console and claude.ai admin forms are retired).
- **Statusline docs** — clarify `statusline.ps1` targets Claude Code's ledger
  layout on Windows, needs PowerShell 7+, and reads `session_id` from stdin;
  Cursor users should use `live --runtime cursor` because hook storage is JSONL
  with no per-session JSON or `latest.json`.
- **`skills/report/SKILL.md`** — Cursor runtime and MCP guidance without a single
  hardcoded tool prefix.
- **SECURITY.md** — scope now includes Cursor hook commands, read-only Cursor Desktop
  SQLite, and Cursor hook ledgers under `~/.cache/token-usage/cursor/`.

### Fixed

- **Cursor sessions counted twice** — a conversation captured by hooks and also
  present as a Cursor composer row is one session: ledger records now carry the
  raw `conversation_id`, which deduplicates them (ledger wins) and doubles as
  the session id the CLI and MCP report.
- **Destructive Cursor hook token capture** — raw `input_tokens` /
  `output_tokens` / `cache_read_tokens` / `cache_write_tokens` are stored
  verbatim and normalized at parse time. Cache is subtracted only when
  `input >= cache_read + cache_write`; otherwise the measured input is kept, a
  warning is emitted, and the session is downgraded to `partial` instead of
  being clamped to zero.
- **Cursor subagent usage missing from parent totals** — each captured child is
  merged into its spawning segment exactly once (per-agent rows remain subsets),
  so a turn that delegated all of its work no longer reports zero and vanishes.
- **Cursor `--project` returned nothing** — the project slug substring filter
  and the filesystem discovery hint were one argument. They are separate now,
  with Claude-compatible substring semantics.
- **Undated Cursor hook sessions** — hook segments take their generation's first
  event timestamp, so `--since`, `--by day`, history, top consumers and insights
  windows include them.
- **Cursor SQLite schema drift** — a missing or renamed `cursorDiskKV` warns and
  degrades to an empty/activity-only read instead of raising `sqlite3.Error`,
  and `--runtime auto` probes no longer fail an otherwise-valid Claude query.
- **`--runtime auto` traceback** — a selector the Cursor adapter rejects is
  reported as that adapter's own message when nothing else matched, never as a
  `CursorExplicitSelectorError` traceback (CLI) or stack trace (MCP).
- **Cursor measurement hidden in markdown** — report, history, top consumers,
  insights and their MCP markdown name a `partial` or activity-only measurement
  and the warnings behind it, so zero buckets cannot read as free usage; corpus
  JSON carries per-level `measurements` counts.
- **Cursor diff measurement missing entirely** — an MCP Cursor `diff` now carries
  the worst-side `measurement` (a Δ against an unmeasured session is not a Δ of
  `$0.00`), and `render_diff` names it and the warnings behind it. A default
  Claude diff is unchanged in both JSON and markdown.
- **Cursor session identity** — hook sessions take their project from the
  recorded workspace roots instead of all becoming `cursor-hooks`, ledgers are
  ordered by recency rather than filename, an MCP `session_id` that exists in no
  ledger and no composer row fails closed, and report *and* insights name an
  adapter session as `composer:<id>` rather than `/composer:<id>`.
- **Default Claude session JSON grew runtime keys** — routing Claude through the
  adapter seam added `runtime`, `measurement` and `warnings` to `token-usage
  json`. A default Claude run is byte-for-byte its pre-runtime payload again
  (warnings still go to stderr, as they always did), matching both the MCP
  session payload and the README's "the CLI's JSON shapes plus `transcript`,
  `resolved_via` and `warnings`". Cursor keeps all three.
- **Cursor discovery cost and privacy** — discovery selects only
  `composerData:%` rows (it used to read every bubble blob and then re-query
  each key), the ledger root is read lazily so a changed
  `TOKEN_USAGE_LEDGER_DIR` takes effect, the ledger directory is created
  owner-only where supported, and `sqlite3` is imported where it is used so the
  hook path never loads it.
- **Cursor hooks schema** — `hooks/hooks-cursor.json` now uses Cursor's documented
  `version: 1` flat entries (`command`/`timeout` per event, no nested `hooks` wrapper).
- **README Cursor examples** — removed nonexistent `--composer` CLI flag; document
  latest-session `--runtime cursor` and explicit Cloud export `.json` positional paths.
- **Cursor install docs** — align with official Customize / Marketplace flow; manual
  MCP for git checkouts before listing; link to local plugin testing docs.
- **Cursor CLI session errors** — messages no longer imply a bare composer id works
  as a positional selector; document `.json` export paths, local discovery, and MCP
  `session_id`.
- **Cursor explicit selector fallthrough** — a non-empty CLI/MCP `transcript` path
  must resolve to an existing Cloud export `.json`; bogus paths no longer silently
  analyze the latest local session. `session_id` composer lookup unchanged.

## [0.6.1] — 2026-09-07

### Fixed

- **MCP server registration moved inline into `.claude-plugin/plugin.json`**
  (was a root `.mcp.json`). Claude Code reads a repository's `.mcp.json` as
  project-scope MCP config too, so anyone working inside a checkout of this
  repo got a phantom `token-usage` server that failed to connect
  (`${CLAUDE_PLUGIN_ROOT}` is undefined outside the plugin loader). The
  plugin's own server is unaffected: same command, args and env, now read from
  the manifest's `mcpServers` field.

## [0.6.0] — 2026-09-04

### Added

- **MCP server** — `scripts/mcp_server.py`, a stdlib stdio JSON-RPC 2.0 server
  registered by the plugin's new `.mcp.json` (Claude Code auto-starts it; Claude
  desktop can register the same script). Tools: `session_cost`, `history`,
  `insights`, `diff`, `top_consumers`; `format: json|markdown`; tool failures
  are `isError` results, protocol problems are JSON-RPC errors; nothing but
  JSON-RPC reaches stdout. "Current session" resolves in order: explicit
  `transcript` → `session_id` → `TOKEN_USAGE_TRANSCRIPT` → the newest session
  for `TOKEN_USAGE_PROJECT_DIR` (or `CLAUDE_PROJECT_DIR`), which fails closed
  rather than falling through to another project → and only when no project
  dir is set: the cwd's own project, the Cowork mount, then the newest
  transcript anywhere.
- **MCP results disclose how they were produced.** `session_cost` and
  `insights` carry `resolved_via` (`explicit`, `session_id`, `env`,
  `project_dir`, `cwd`, `cowork`, `any_project`) in JSON, and their markdown
  adds a note when the session was merely the newest one found (`cwd` /
  `any_project`). Every tool result carries a `warnings` list in JSON and a
  `Warning: <text>` footnote per warning in markdown, so pricing-overlay
  problems and a non-numeric `TOKEN_USAGE_BUDGET_USD` — stderr lines on the
  CLI, invisible over MCP — reach the caller. `TOKEN_USAGE_PROJECT_DIR` that
  is blank or still holds an unexpanded `${CLAUDE_PROJECT_DIR}` (Claude Code
  before 2.1.139, or another host) counts as unset and falls back to
  discovery instead of erroring on every call.
- **`top_consumers` subcommand** — costliest sessions (`--by session`) or
  command labels aggregated across sessions (`--by command`) in a window;
  `--since`, `--project`, `--limit`, `--json`. Unpriced rows sort last and are
  disclosed: session mode reports `unpriced_rows` for the window (with a
  footnote when `--limit` cut any of them), and command mode marks a label
  `"partial": true` whenever any of its usage ran on an unpriced model —
  including a single session that mixed a priced and an unpriced model under
  one label, where the per-session cost is a number and hides the gap — so a
  priced subtotal is never mistaken for the whole cost.
- **Session-id lookup** — `locate_transcript()` resolves a Claude Code session
  id across every project; `resolve_transcript()` now fails cleanly on a
  non-existent explicit path (`transcript not found: <path>`) instead of
  crashing in the parser.
- **Pricing:** `claude-fable-5-1`, `claude-mythos-5-1` ($10/$50, cache hits
  $0.25/MTok) and `claude-opus-5` ($5/$25) in the bundled table. Fable 5.1
  usage previously fell through the prefix matcher to the `claude-fable-5`
  entry — right per-token rates, but cache reads overstated 4×. Legacy
  `claude-3-5-haiku` ($0.80/$4) added so old transcripts price too.
- **Per-model cache-hit rate** — pricing entries (bundled or user overlay)
  accept an optional `"cache_read"` ($/MTok). When present it replaces the
  0.1× input multiplier for that model in both cost and cache-savings
  figures; entries without it behave exactly as before. A non-numeric
  `cache_read` invalidates the entry (warned, skipped), like `input`/`output`.

### Changed

- **Transcript auto-discovery falls back further when there's no project
  context.** `report`, `json`, and `insights` used to return "no transcript
  found" when the cwd had no Claude Code project directory and no Cowork
  mount existed. They (and `find_latest_transcript()`, which the MCP server's
  "current session" resolution also uses) now fall back one step further to
  the newest transcript under *any* project on the machine. This is
  necessary for Claude desktop and MCP callers with no project context to
  anchor on, but it also means running these commands from a directory with
  no Claude Code history of its own can silently analyse a different
  project's most recent session instead of failing — pass an explicit
  transcript path or session id when that matters. MCP callers only reach
  this fallback when no project dir is set; with one, a project that has no
  sessions yet is an error.
- **`report` and `insights` now name the transcript they measured.** The
  markdown `report` gains a `Session: <project-slug>/<session>.jsonl` line
  directly below the table (the cache-savings, unpriced and `Models:` lines
  still follow it), `insights` text output gains an extra
  `(session: <project-slug>/<session>.jsonl)` — appended as its own line when
  rules fired, and on the same line as `No notable findings.` when none did —
  and `insights --json` gains `transcript_path` in session mode.
  Auto-discovery can land on a session in a different project (see the
  fallback change above), so which one was analysed is no longer left
  implicit. Scripts parsing the text output should expect the extra line.
- **MCP argument checking is stricter and speaks its own vocabulary.** A bad
  window value now reads `invalid since value …` (the CLI still says
  `--since`); `since`/`project` reject the empty string; `budget_usd` must be
  greater than 0; `transcript` and `session_id` together, and `project`
  without `since` on `insights` (window mode is the only mode that filters by
  project), are rejected instead of one silently winning; and a float where an integer is required reads
  `limit must be an integer`. A handler that exits without a message reports
  `<tool>: exited with status <code>` and an unexpected exception now leaves a
  traceback on stderr for the host log.
- **`top_consumers --by command` on an empty window** says "No commands in
  window." rather than "No sessions in window.".
- **The `report` skill also allows the user-scope tool names**
  (`mcp__token-usage__*`) alongside the plugin's
  `mcp__plugin_token-usage_token-usage__*`, so a hand-registered server is
  usable from the skill.
- **CI runs `ruff check scripts tests`** (ruff's default rule set, no config
  file) alongside the pytest matrix.
- **Sonnet 5 priced at $2/$10** (was $3/$15). Anthropic made the launch
  price permanent in September 2026 instead of raising it, so the "promo not
  modelled" caveat is gone. Sonnet 5 session costs drop by a third vs 0.5.0.

### Fixed

- **A corpus scan no longer reports "no usage" as a success.** An unwritable
  cache directory (`TOKEN_USAGE_LEDGER_DIR` / `~/.cache/token-usage/index`)
  made `history`, `top_consumers`, window `insights` and the `insights`
  baseline skip every transcript and print an empty table; a single
  unreadable transcript disappeared the same way. Cache-write failures now
  warn once per process and the freshly parsed summary is used anyway, and an
  unreadable transcript is warned about on stderr, listed as
  `skipped_transcripts` in the JSON — at the top level in both `insights`
  modes, since a thinned baseline silently switches every session-mode rule
  off — and footnoted in the markdown.
- **`insights` no longer prints a clean bill of health when the rules could
  not run.** An empty findings list also covered a window scan that matched no
  sessions at all (a missing or mistyped `TOKEN_USAGE_PROJECTS_DIR`, a fresh
  machine, a `--project` substring matching no slug) and a session-mode
  baseline below the five prior sessions the comparison rules need — only
  `--json`'s `baseline.sessions` gave either away. The window case now reads
  `No sessions in window — nothing was scanned.` (matching `top_consumers`),
  and the session case appends `(baseline: N prior session(s); the comparison
  rules need 5)` after the session name. A window whose sessions all land
  after its midpoint — any window longer than the project's history — is
  disclosed the same way: the spend-trend and top-mover rules are gated on the
  first half holding spend, so it appends `(baseline: no spend in the window's
  first half; the trend rules need both halves)`, and `--json` carries
  `baseline.first_half_sessions` / `first_half_cost`. Both qualifiers are
  appended whether or not findings fired, since the rules that need no
  baseline (ad-hoc dominance, unpriced models) fire happily on a young project
  — a single `[info]` line was being handed over as the whole story for a
  10,000× session.
- **The Stop hook survives well-formed JSON that isn't a hook payload.**
  `null`, a list, a bare string or a non-string `transcript_path` on stdin got
  past the `JSONDecodeError` guard and then raised `AttributeError` /
  `TypeError` outside the broad catch, exiting 1 with a traceback — the one
  thing a hook must never do. Non-object payloads and non-string transcript
  paths now exit 0 in silence.
- **`insights --project` without `--since` is an error, not a silent
  no-op.** `insights --project other` (and the MCP `insights
  {"project": …}`) took the session-mode path with the filter dropped, so it
  answered about whatever session discovery found, quite possibly in another
  project, with no warning. Both now say `--project applies to window mode
  (use --since)`.
- **The Stop hook says when it could not write the ledger.** An unwritable
  `TOKEN_USAGE_LEDGER_DIR` / `~/.cache/token-usage` (read-only home, a
  root-owned directory, a full disk) killed the budget nudge with no output
  on any channel; the hook now warns on stderr
  (`token-usage: hook: ledger update failed: …`) and still exits 0. It also
  flushes stdout while a failure can still be handled: a reader that closed
  the pipe used to turn a successful hook into rc=120 at interpreter
  shutdown, long after the hook body returned.
- **A broken `TOKEN_USAGE_TRANSCRIPT` is diagnosed by name.** Both the CLI and
  the MCP server used to answer "no transcript found"; they now say
  `TOKEN_USAGE_TRANSCRIPT is set to <path> but that file does not exist`.
- **History index no longer serves stale costs after a pricing change.**
  Cached per-transcript summaries bake `cost_usd` in but were re-validated
  only by (mtime, size), so `history --by project|day|command` and the
  `insights` 30-day baseline kept pricing old rates until a transcript
  changed. Entries now also carry a fingerprint of the effective pricing
  table (bundled + overlay) and re-parse when it differs. Expect a one-off
  full re-scan on first run after upgrading — `INDEX_VERSION` is also 3→4 in
  this release, so per-label entries can record whether any of their usage was
  unpriced.
- **The Stop hook survives any bytes at all on stdin.** `json.load(sys.stdin)`
  decodes before it parses, so a non-UTF-8 byte raised `UnicodeDecodeError` —
  a `ValueError`, but not a `json.JSONDecodeError` — straight past the guard:
  exit 1 with a traceback on every Stop/SubagentStop, and the ledger plus
  budget nudge silently dead for the rest of the session. The payload is now
  read as bytes and decoded as UTF-8 (which is what JSON is) with
  `errors="replace"`, whatever the locale says, so a POSIX-locale
  launchd/cron/container run also stops dying on an accented transcript path;
  and the whole hook body — diagnostics included — is wrapped so no exception
  class can escape. The nudge is computed before the ledger is written and is
  now emitted even when that write fails.
- **A few undecodable bytes in a transcript no longer traceback.**
  Transcripts, cache entries, ledgers, pricing layers and the plugin manifest
  are read as UTF-8 with `errors="replace"`, so `report`, `json`, `insights`,
  the hook and the corpus scan all survive a corrupt line instead of exiting
  1 on it. The MCP server reads its stdin the same way: one 0xff byte used to
  kill the process with rc=1 and *zero* replies, losing valid requests queued
  ahead of it, where it is now an ordinary `-32700` parse error. The loss is
  disclosed rather than absorbed: a transcript warns once on stderr
  (`token-usage: <path>: N line(s) had undecodable bytes`) for the lines it
  dropped, and a transcript that decodes to nothing parseable at all stays a
  *skipped* transcript — warned about, listed in `skipped_transcripts` and
  never counted in the Calls column as a free session.
- **A projects directory that cannot be read is disclosed, not answered with
  zeros.** `Path.glob()` on a non-existent path — or on a regular file, or on
  a directory this process may not list (`chmod 000`, a permission-denied
  mount) — yields nothing rather than raising, so a mistyped
  `TOKEN_USAGE_PROJECTS_DIR`, an MCP server started with a different `HOME` or
  an unmounted sandbox answered "what did I spend this week" with a clean,
  successful, empty table. Every
  corpus-scanning entry point (`history`, `top_consumers`, window `insights`,
  the `insights` baseline) now reports `projects_dir_missing` in `--json`,
  footnotes `No readable Claude Code projects directory at <path> — nothing was
  scanned.` in markdown, warns on stderr and passes it to MCP `warnings`.
- **A calendar-invalid `--since` is rejected instead of crashing.**
  `--since 2026-09-31` (September has 30 days; likewise `2026-02-30`,
  `2025-02-29`, `2026-13-45`, `2026-09-01 lunchtime`) passed the shape check
  and then died inside `insights` window mode with a raw
  `ValueError: day is out of range for month`, while `history` took the same
  value and silently matched nothing. Both now say
  `invalid --since value '…' — use Nd (e.g. 7d) or YYYY-MM-DD` (`invalid
  since value …` over MCP). A relative window is capped at 36500d (100 years)
  for the same reason: `--since 999999999999d` overflowed `timedelta` and
  exited 1 with an `OverflowError` traceback (over MCP, an `isError` reading
  "Python int too large to convert to C int").
- **Pricing rates must be finite and non-negative.** `json.loads` accepts the
  bare `NaN`/`Infinity` literals (and `1e400` overflows to `inf`), so a user
  overlay carrying one produced a `"cost_usd": NaN` in the MCP JSON payload —
  not RFC-8259 JSON, unparseable by a strict client — and in the Stop-hook
  ledger, and made the hook's `int(cost // limit)` raise on every Stop, which
  killed the budget nudge behind a single stderr line. Such entries are now
  warned about and skipped like any other invalid rate; `0` remains legal for
  free tiers.
- **`TOKEN_USAGE_BUDGET_USD=0` (or negative, or `nan`) says so.** It parsed
  fine and then silently switched off both the hook's nudge and the
  `insights` budget-pace rule, leaving the user believing budget monitoring
  was armed. It is now reported —
  `ignoring TOKEN_USAGE_BUDGET_USD='0' — must be > 0` — like a non-numeric
  typo, on stderr and in MCP `warnings`.
- **The unwritable-cache warning reaches MCP callers.** It was stderr-only
  and once per process, so a long-lived server re-parsed the whole corpus on
  every query in silence. It now travels in `warnings` for every call while
  staying once-per-process on stderr.
- **MCP rejects `NaN`/`Infinity` numbers and a non-object `arguments`.**
  `NaN` compares False against every bound, so `{"budget_usd": NaN}` ran the
  tool with the budget rule silently disabled; and `arguments` of `[]`, `0`,
  `""` or `false` was coerced to `{}`, answering about a session discovery
  guessed at instead of reporting the malformed call (now `-32602`; a missing
  or null `arguments` still means "no arguments").
- **The window caveat can no longer contradict the findings above it.**
  `insights --since` rounded the first half's cost to 6dp for the payload but
  the trend rules ran on the unrounded value, so a first half holding under
  ~$5e-7 (a few cache-read tokens) printed a spend-trend finding directly
  above "(baseline: no spend in the window's first half)". The window is now
  split once and shared with the rules, `--json` carries
  `baseline.first_half_spend` (the rules' own predicate) and the qualifier
  keys off it — and distinguishes `no sessions in the window's first half`
  from `no spend`, which the old wording could not.
- **`top_consumers` marks the rows its footnote is about.** A session or
  command whose cost is only a priced subtotal now renders `$2.00*` and is
  counted in `N session(s)/command(s) partially priced (marked *)`; session
  rows gained the `partial` flag command rows already had, and the count no
  longer includes rows that are wholly unpriced and already show `—`. A
  session mixing a priced and an unpriced model used to rank above an honest
  row with twice the tokens and the same figure, with nothing to show for it.
- **CI runs the suite the way the contributor guide does** — `-W error` on
  both interpreters, with `ruff` pinned to the version used locally.

## [0.5.0] — 2026-07-09

### Added

- **`insights` subcommand** — rule-based checks over token spend, pure
  arithmetic (no LLM, no network). Session mode (`insights [transcript]`)
  runs six rules: cost-outlier (warn ≥3× / info ≥2× the 30-day project
  median session cost; needs ≥5 prior sessions), cache-regression (warn on
  a ≥20 percentage-point cache-read-ratio drop vs a command's norm),
  adhoc-dominance (info at ≥50% of spend), unpriced-models (warn),
  agent-fanout (info at ≥70% of a command's cost from its subagents), and
  budget-pace (info at 75–100% of `TOKEN_USAGE_BUDGET_USD`). Window mode
  (`insights --since Nd|DATE [--project SUB]`) runs three rules:
  spend-trend (warn ≥+50% / info ≥±25% half-over-half), top-mover (≥30% of
  the increase), and unpriced-models. Prints `- [warn|info] message` lines,
  or exactly `No notable findings.` when nothing fires. `--json` for
  structured output.
- **User pricing overlay** — `~/.config/token-usage/pricing.json`
  (`XDG_CONFIG_HOME` respected) merges per-model-key over the bundled
  pricing table, letting you price models the plugin doesn't ship rates
  for yet without waiting on a release. Malformed overlay files warn once
  on stderr and are otherwise ignored — never fatal.
- **Unpriced-model footnotes** — `report`, `json`, and `history` now name
  any models they couldn't price in a footnote, pointing at the user
  overlay, instead of silently rendering `—` with no explanation.

### Changed

- **`history --by day` now splits sessions across every local day they
  touched** (previously a session's usage was attributed only to its
  start day). The `Calls` column for `--by day` now counts sessions
  touching that day. Daily figures for the same underlying data shift vs
  0.4.0 — same class of change as the 0.2.0 sticky-attribution rework.
  Index schema bumped to v3; existing caches re-parse once on the first
  scan after upgrading, then stay incremental.

## [0.4.0] — 2026-07-06

### Fixed

- **Pricing:** added `claude-sonnet-5` ($3/$15) and `claude-mythos-5`
  ($10/$50) to the bundled table — Sonnet 5 usage previously rendered `—`
  and was silently excluded from cost totals.
- Model-pricing prefix matching now stops at segment boundaries, so a
  future `claude-opus-4-10` falls through to the `claude-opus-4` family
  rate instead of mispricing against `claude-opus-4-1`.
- Project auto-discovery slugs the cwd with Claude Code's actual rule
  (every non-alphanumeric character → dash), fixing paths with spaces.

### Added

- `report --models` — per-model ↳ breakdown rows (subsets of the parent
  row); `json` output gains `models` arrays per label unconditionally.
- `history --by model` — cross-session rollup by model (calls = API
  requests). Index schema v2 caches per-model buckets; v1 entries
  re-parse once on the first scan after upgrading.
- `history --project SUBSTR` — substring filter composable with any `--by`.
- `history --csv` — raw-number CSV export.
- Burn-rate footer on `history --since Nd`: average $/day and projected
  $/week for the window.
- Budget nudges re-warn at each further multiple of
  `TOKEN_USAGE_BUDGET_USD` (2×, 3×, …); ledgers track
  `budget_notified_multiple` (legacy `budget_notified` bools read as
  1×-already-sent).
- The ledger hook also runs on `SubagentStop`, keeping the statusline
  fresh during long agent-heavy turns. (Measured: full parse of a 74MB
  transcript takes ~0.3s, so incremental parsing remains unnecessary.)
  SubagentStop payloads carry the subagent's own sidechain transcript, so
  the hook resolves the owning session transcript and re-aggregates the
  whole session; if it can't be found, it writes nothing rather than
  clobbering the ledger. Because SubagentStop hooks run in parallel,
  ledger temp files are per-process and budget nudges only fire (and only
  advance the multiple counter) from the serial Stop hook.

### Changed

- Budget nudge messages name the actual multiple crossed — a session
  first reporting in at $25 on a $10 budget says "2× your $10.00 budget".
  Non-positive `TOKEN_USAGE_BUDGET_USD` values are now inert (previously
  `0` warned once on any spend).
- `--since` values that are neither `Nd` nor `YYYY-MM-DD` now exit with
  an error instead of silently filtering out every session.
- `history --by model` labels its count column **Requests** (API
  requests), since the other groupings count sessions/invocations.

## [0.3.0] — 2026-06-13

### Added

- **Cowork support (Claude desktop app).** Transcript discovery now falls back
  to the Cowork sandbox mount (`<mount>/.claude/projects/…` and
  `/sessions/*/mnt/.claude/projects/…`) when no Claude Code project directory
  matches the cwd; Claude Code keeps priority when both are present.
- **Per-skill attribution.** Skills invoked mid-turn via the Skill tool (how
  Cowork runs them, rather than a `<command-name>` prompt) each get their own
  sticky segment, deduped by tool-use id so streamed duplicates don't reopen or
  double-count them.

## [0.2.0] — 2026-06-12

### Changed

- **Sticky attribution (behaviour change):** a slash command now owns every
  turn until the next command, so per-command numbers grow vs 0.1.x for the
  same transcript. `(no command)` covers only turns before the first command.

### Added

- `history` subcommand — cross-session rollups by project, day (local time),
  or command, with an incremental per-transcript cache (`--since 7d`, `--json`).
- `report --agents` — per-agent-type breakdown rows (subsets of the parent
  row); `json` output gains `agents` arrays per label and segment.
- `report|json --diff OLD NEW` — per-label cost/output deltas between two
  transcripts; deterministic ordering; unpriceable sides render as unknown.
- Budget nudges: set `TOKEN_USAGE_BUDGET_USD` and the Stop hook emits a
  one-time warning when the session's estimated cost crosses it.
- Test suite (pytest, 29 tests) and GitHub Actions CI (Python 3.9 + 3.12).

## [0.1.1] — 2026-06-12

### Changed

- Dedup hardened: streamed duplicates of one `requestId` now merge by
  per-field **maxima** instead of first-seen-wins, so partial usage
  snapshots can no longer undercount a request.
- Model pricing resolves provider-prefixed IDs: Bedrock
  (`us.anthropic.claude-…`) and OpenRouter/LiteLLM (`anthropic/claude-…`)
  formats map to the bundled rate table.

### Added

- Reports show estimated **prompt-caching savings** ("Prompt caching saved
  ~$X vs. full input rates"); `json` output gains `total.cache_savings_usd`.

## [0.1.0] — 2026-06-10

Initial release.

### Added

- Per-slash-command token attribution from Claude Code session transcripts,
  with an `(no command)` bucket so totals always reconcile.
- Subagent rollup — sidechain transcripts attributed to the command that
  spawned them, labelled `(+N agents)`.
- Deduplication by `requestId` (streamed transcript entries repeat usage; a
  naive sum overcounts ~2.5×).
- Cache-aware, per-model cost estimates (`data/pricing.json`): cache reads at
  0.1×, 5-minute cache writes at 1.25×, 1-hour writes at 2× the input rate.
- `/token-usage:report` skill (also answers "where did my tokens go?").
- Stop hook maintaining a live per-session ledger at
  `~/.cache/token-usage/<session-id>.json` (override with
  `TOKEN_USAGE_LEDGER_DIR`); never blocks the session.
- Standalone CLI: `python3 scripts/token_usage.py report|json [transcript]`.
- Optional statusline example (`examples/statusline.sh`, requires `jq`).

[Unreleased]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/Wicked-Sick-Ltd/token-usage/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Wicked-Sick-Ltd/token-usage/releases/tag/v0.1.0
