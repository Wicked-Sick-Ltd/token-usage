<!-- PORTFOLIO_STATE:START company=Wicked Sick hash=795900a0 last_sync=2026-11-28T20:53Z -->
## Portfolio context (auto-generated — do not edit between the markers)

Repo company: **Wicked Sick**. Full inventory at `wicked-repo-inventory/PORTFOLIO_STATE.md` (canonical in Notion → Engineering Inventory).

**Secrets:** API credentials live in 1Password (Wicked Sick account), never in committed files. Map env vars to `op://vault/item/field` references in a committed `.env.op` (paths only, no secret values) and run via `op run --env-file=.env.op -- <cmd>` so secrets exist only for that process. Don't hardcode keys or commit real values.

Portfolio lists are omitted because this repo is public. See the inventory for related repos.
<!-- PORTFOLIO_STATE:END -->


# Repository Guidelines

## Project Structure

AI agent token-usage plugin for Claude Code, Cowork, OpenAI Codex, Cursor, Google Antigravity, Gemini CLI and GitHub Copilot CLI. Grok Build and VS Code agent plugins load an existing package; any MCP client can start the stdio server. Per-activity token attribution, subagent rollups, live session ledger, cache-aware cost estimates. MIT, copyright Wicked Sick Limited.

- `tests/` — automated tests and fixtures.
- `scripts/` — development and operational scripts.
- `docs/` — design and operational documentation.
- `data/` — repository data and configuration.

## Development and Validation

Run commands from the repository root unless the component documentation says otherwise. Configure local dependencies and test services before application tests.

- `python3 -m pip install pytest ruff` — install test and lint tools in an activated virtual environment.
- `python3 -m pytest tests/ -v -W error` — run plugin tests.
- `ruff check scripts tests` — lint Python code.

## Coding and Testing

Match the indentation and naming of neighboring files; avoid unrelated reformatting. Use the checks documented in the README and component directories; do not claim an automated suite exists without verifying it. Keep changes focused and follow existing test filenames. Add regression coverage for behavior changes, using isolated fixtures instead of live customer data. For documentation-only edits, verify commands, local links, and `git diff --check`.

## Working Agreement

Read `CONTRIBUTING.md` and `SECURITY.md` before contributing. Honor directory-specific agent instructions. Preserve existing local changes and use a separate branch or worktree when other work is in progress. Keep credentials, private datasets, and generated artifacts out of commits. Deployment, publishing, and live service changes require authorization for that environment.

Use concise commit subjects consistent with recent history (for example, `docs: clarify setup`). Pull requests should explain the change, link relevant issues, and record validation results and any skipped checks. Include screenshots when user-visible behavior changes.

## Licensing

MIT licensed; see [LICENSE](LICENSE). Preserve third-party notices.
