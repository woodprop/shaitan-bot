<!-- GSD:project-start source:PROJECT.md -->

## Project

**Shaitan Bot**

Telegram userbot that monitors business-focused group chats (entrepreneur
communities, niche professional chats) and surfaces potential leads — people
writing about needs we can fulfil. When a message matches the lead ruleset, the
bot writes a lead card to Google Sheets and pushes a notification into our
internal Telegram chat so the sales team can react quickly.

Internal tool for one business. Not sold to external clients.

**Core Value:** **Never miss a potential client mentioning their need in a chat we monitor.**
A matched message must reach the team within seconds, with enough context to
decide whether to reach out.

### Constraints

- **Tech stack**: Python 3.14+ with Telethon or Pyrogram for MTProto (final choice during Phase 1 planning). Google Sheets API via a service account. SQLite for local state. No heavyweight frameworks.
- **Hosting**: Linux VPS on vdsina.com. Deployment via Docker or systemd — the service must survive reboots.
- **Legal / ToS**: Userbot must be read-only in monitored chats. No auto-posting, no DMs, no scraping of private user data beyond what the chat exposes.
- **Budget**: Hobby scale — VPS cost only, no managed services.
- **Secrets**: Telegram API credentials and Sheets service-account JSON must stay out of the repo. `.env` + `.gitignore` discipline.

<!-- GSD:project-end -->

<!-- GSD:stack-start source:research/STACK.md -->

## Technology Stack

## Decisions at a Glance

| Area | Decision | One-line reason |
|------|----------|-----------------|
| MTProto client | **Telethon 1.46.x** (pin `telethon>=1.46,<2`) | Pyrogram is archived; Telethon exposes the flood-wait and catch-up controls a 24/7 listener needs |
| Sheets | **gspread 6.2.x + google-auth** (service account) | De facto standard; sync API, so call it from one writer task |
| SQLite | **aiosqlite 0.22.x + raw SQL**, `PRAGMA user_version` migrations, no ORM | Five or six small tables; an ORM adds more code than the schema |
| Admin bot | **aiogram 3.33.x** | Asyncio-native, shares one event loop with Telethon, has FSM for multi-step dialogs |
| Config/secrets | **pydantic-settings 2.16.x** + root-owned env file loaded by systemd | Typed config, no secrets in repo, no extra secret manager |
| Logging | **stdlib `logging` to stderr; stdout reserved for structured data (JSON lines)**, both captured by journald | Zero deps; journald captures both streams; stdout stays a pure data channel for downstream consumers |
| Supervision | **systemd unit** (not Docker) | Single process on a single host; `Restart=always` plus `enable` survives reboots |
| Runtime | **Python 3.14** (floor 3.14), managed with **uv** | The stdlib `uuid.uuid7` used for lead ids needs 3.14; 3.14 is also on the bugfix branch |

## Recommended Stack

### Core Technologies

| Technology | Version | Purpose | Why Recommended |
|------------|---------|---------|-----------------|
| Python | 3.14.x (floor 3.14) | Runtime | 3.14 is on the bugfix branch per python.org (Oct 2026 releases). 3.13 is security-only now. 3.15 is a week-old release, so avoid it. Telethon's changelog lists Python 3.14 compatibility fixes in v1.42 and v1.43. Floor is 3.14 because the stdlib `uuid.uuid7` (DEDUP-03, lead ids) first appears in 3.14. Confidence: MEDIUM |
| Telethon | 1.46.0 (pin `>=1.46,<2`) | MTProto user client: listens to group updates, reads messages, builds deep links | Pyrogram is archived (see below). Telethon is the most-used maintained MTProto library in Python. It documents the controls this service needs: `flood_sleep_threshold`, `connection_retries`, `retry_delay`, `sequential_updates`, and `catch_up()`. The `<2` pin matters because Telethon v2 is not released and its date is unclear. Confidence: LOW by seam tier, corroborated across two PyPI endpoints |
| aiogram | 3.33.0 | Admin Telegram bot (Bot API) for keyword, stop-word, chat and niche management | Asyncio-native, so it runs in the same event loop as Telethon with `asyncio.gather`. Routers and FSM handle multi-step dialogs ("add keyword", then "add stop-word", then "pick niche"). Supports Bot API 10.4. Requires Python `<3.16,>=3.11`. Confidence: LOW by seam tier, two fetches agree |
| SQLite (stdlib `sqlite3`) via aiosqlite | aiosqlite 0.22.1 (requires >=3.9) | Local state: dedup, rule config, chat/niche mapping, Sheets outbox | Single-file, zero-ops, durable across restarts. aiosqlite bridges sqlite3 into asyncio without a thread-pool hand-rolled wrapper. Confidence: LOW by seam tier, single fetch |
| gspread | 6.2.1 | Append lead rows to Google Sheets | The standard Python Sheets wrapper. `gspread.service_account()` uses google-auth directly. Confidence: LOW by seam tier, two fetches agree |
| google-auth | 2.62.2 (requires >=3.10) | Service-account credentials for Sheets | The current Google auth library. Pulled in transitively by gspread, but pin it explicitly. Confidence: LOW by seam tier, single fetch |
| pydantic-settings | 2.16.3 (requires >=3.11) | Typed settings from environment variables and `.env` | Validates secrets and config at startup, so a missing `TG_API_HASH` fails fast with a clear error. Confidence: LOW by seam tier, two fetches agree |

### Supporting Libraries

| Library | Version | Purpose | When to Use |
|---------|---------|---------|-------------|
| uv | 0.13.9 | Venv creation, lockfile (`uv.lock`), deterministic installs on the VPS | Always. Use `uv sync --frozen` on deploy |
| structlog | 26.1.0 (requires >=3.10) | Structured (JSON) logging | Only if you later ship logs to a log aggregator. Not needed for v1 |
| loguru | 0.8.0 | Alternative logger with simple file sinks | Not recommended here. Its main draw (file rotation and ergonomic setup) is covered by journald |
| cryptg | latest (optional) | Faster MTProto crypto for Telethon | Optional. Telethon falls back to pure Python. Only add it if CPU use matters on the VPS, which is unlikely for 10–30 chats |
| ruff | latest (dev) | Lint and format | Dev only. Version not verified in this pass |
| pytest + pytest-asyncio | latest (dev) | Rule-engine unit tests (pure functions, no network) | Dev only. Version not verified in this pass. Most rule-engine logic should be testable without Telethon |

### Development Tools

| Tool | Purpose | Notes |
|------|---------|-------|
| uv | Python version and dependency management | Pin Python with `uv python pin 3.14`. Commit `pyproject.toml` and `uv.lock` |
| systemd-analyze verify | Lint the unit file before deploy | Catches typos in `[Service]` directives |
| journalctl -u shaitan-bot -f | Live log tail on VPS | Replaces log files entirely |

## Telethon vs Pyrogram: the call

- **v2 is pending.** The stable changelog says the v2 release date is "still unclear" and the author plans to "finish v2 some day." Pin `<2` so an upgrade cannot break the listener.
- **Parallel update handling is the default.** Telethon's `sequential_updates` defaults to `False`, so each incoming update becomes a separate task. Dedup-by-sender can race if two messages from the same sender arrive close together. Either set `sequential_updates=True`, or make dedup a single atomic SQLite statement (`INSERT ... ON CONFLICT DO NOTHING` on a unique `(niche_id, sender_id, window_start)` key). Do both if rule evaluation is slow.

## Google Sheets Client

- **gspread is synchronous.** Do not call it directly from Telethon handlers. Run it from a single writer task via `asyncio.to_thread`, fed by an asyncio queue. This also serializes writes, which keeps row order sane.
- **Quota.** Sheets API quotas are 300 requests per minute per project and 60 per minute per user per project. Lead volume (tens per day) is far below that. A backlog flush after an outage could hit it. Use exponential backoff on HTTP 429 with jitter, per Google's guidance.
- **Outbox pattern.** Write each lead to a SQLite `sheets_outbox` table first, then have the writer task drain it. A Sheets outage or quota hit then never drops a lead, and the Telegram push can still go out immediately.
- **Why not googleapiclient directly.** It works, but discovery-based calls and more verbose code buy nothing for a single append-row workload.
- **Do not use `oauth2client`.** It is superseded by google-auth. Use google-auth through gspread's `service_account` helper.

## SQLite Layer

- **Schema is small.** Expect tables for `niches`, `chats`, `keywords` (with type: keyword, stop-word, regex), `niche_chat_map`, `seen_senders` (dedup), `sheets_outbox`, `admins`, and `schema_migrations` or a `user_version` pragma. That is a few hundred lines of SQL. An ORM adds models, sessions and an Alembic setup for no real gain.
- **Dedup query shape.** `seen_senders(niche_id, sender_id, first_seen_at)` with `UNIQUE(niche_id, sender_id)`. The 24-hour window is `first_seen_at > now - 86400`. Expire rows with a periodic `DELETE`. Insert with `ON CONFLICT` for atomicity.
- **Connection settings.** Enable WAL (`PRAGMA journal_mode=WAL`), set `busy_timeout`, and keep one connection owned by the app. Do not share a connection across threads.
- **Rules live in SQLite, not in YAML.** The admin bot edits them and the rule engine reloads them, so keyword changes apply without a restart. This is the only way to meet "no code edits for day-to-day tuning."
- **Keep the Telethon session in its own file.** Telethon writes its auth key and update state to a separate `.session` SQLite file. Do not point your app DB at it.
- **Alternative: SQLAlchemy 2.1.9.** Released Nov 16, 2026, requires Python >=3.11. Choose it only if you expect to move to Postgres within a year, or you want Alembic migrations. Its async session ceremony is not worth it at this size.

## Admin Bot

- **Same event loop as the userbot.** Run `Dispatcher.start_polling(bot)` and `TelegramClient.run_until_disconnected()` under one `asyncio.gather`. One process, one lifecycle, one log stream.
- **Access control.** Allowlist admin Telegram user IDs in config. Reject all other senders before any handler runs.
- **Alternative: python-telegram-bot 22.8.** Also async and Python >=3.10. Fine if the team prefers its API. I picked aiogram for router and FSM ergonomics on multi-step admin flows.
- **Two different credentials.** The admin bot uses a BotFather token. The userbot uses `api_id`/`api_hash` and a logged-in account session. Do not conflate them.

## Secrets and Configuration

| Secret | Location on VPS | Mode |
|--------|-----------------|------|
| `TG_API_ID`, `TG_API_HASH` | `/etc/shaitan-bot/bot.env` (loaded by systemd `EnvironmentFile=`) | 0640, root:shaitan |
| `ADMIN_BOT_TOKEN` | same env file | same |
| Sheets service-account JSON | `/etc/shaitan-bot/sheets-sa.json` | 0640, root:shaitan |
| Telethon session (`*.session`) | `/var/lib/shaitan-bot/` (systemd `StateDirectory=`) | 0600 |
- **Treat the `.session` file as a password.** It is a logged-in account. Anyone with that file can act as the userbot. Back it up encrypted if you back it up at all.
- **Get your own `api_id`/`api_hash`** from my.telegram.org. Do not reuse a public `api_id` from example code. Anecdotal reports tie reused public credentials to `API_ID_PUBLISHED_FLOOD` errors.
- **`.gitignore` must cover** `.env`, `*.session`, `*.session-journal`, and the service-account JSON.
- **Optional hardening:** `systemd-creds` can encrypt the env file at rest. Verify support on the VPS distro before relying on it. Not verified in this pass.
- **Not needed:** Vault, Doppler, or cloud secret managers. Hobby budget, one host.

## Process Supervision: systemd (not Docker)

- One Python process on one host, with no sidecars. Docker adds an image build, a volume for the `.session` and SQLite files, and a daemon to keep patched, all for no gain.
- Logs go to journald with no extra config. Rotation and retention are handled by `SystemMaxUse` in journald.
- `Restart=always` restarts even after a clean exit, verified in systemd docs. Telethon's `run_until_disconnected()` can return on a disconnect path, and a daemon should come back in that case. A manual `systemctl stop` still holds.
- `systemctl enable` makes it start after reboot.
- `StartLimitIntervalSec=0` in `[Unit]` disables start-rate limiting, so a crash loop never parks the unit in `failed` for good. Confidence MEDIUM, from systemd knowledge; confirm on the target systemd version.
- **systemd cannot see a hung-but-connected client.** A Telethon session can stay "connected" while receiving nothing. Add an app-level heartbeat: track time since the last update or a periodic `get_me()`. If it exceeds a threshold, log loudly and exit non-zero so systemd restarts the unit. Alternatively use `WatchdogSec` with `sd_notify`.

## Logging

- **Streams split by role.** `stdout` is reserved for structured data — one JSON line per record, UTF-8, no pretty-printing — so downstream consumers (fixtures, the Phase 1 output checker, later tooling) can read it without parsing around log noise. `stderr` carries all `logging` module output. `journald` captures both streams, so no information is lost. Ratified 2026-11-23 during Phase 1 planning (replaces the earlier "logging to stdout" wording, which predated the JSON-lines ingest contract).
- Format as `ts level logger msg key=value`. Keep the formatter in one module.
- Set `telethon` logger to WARNING. Keep `shaitan` at INFO. Make DEBUG a config switch.
- Log message IDs, chat IDs and rule IDs at INFO. Do not log full message bodies at INFO. Lead text is business data, and logs sit on the VPS indefinitely unless journald is capped.
- Use structlog (26.1.0) only if you later need JSON logs for an aggregator. loguru (0.8.0) adds nothing that journald does not already cover.

## Runtime and Packaging

- **Python 3.14** via `uv python pin`. Python 3.14 is required (`uuid.uuid7` for lead ids); no older interpreter is an alternative. Confidence MEDIUM.
- **Lockfile.** Commit `uv.lock`. On deploy: `git pull`, `uv sync --frozen`, `systemctl restart shaitan-bot`.
- **Dependency pins.** `telethon>=1.46,<2`, `aiogram>=3.33,<4`, `gspread>=6.2,<7`, `aiosqlite>=0.22,<0.23`, `pydantic-settings>=2.16,<3`. Let uv resolve the rest.

## Alternatives Considered

| Category | Recommended | Alternative | When to Use Alternative |
|----------|-------------|-------------|-------------------------|
| MTProto client | Telethon 1.46.x | Pyrogram | Never. Archived Dec 2024 |
| MTProto client | Telethon 1.46.x | Kurigram 2.2.27 | If you already have Pyrogram-style code, or if Telethon v2 breaks us and Kurigram proves active over six months |
| Sheets | gspread 6.2.x | googleapiclient | If you need Sheets features gspread does not wrap (rare) |
| SQLite | aiosqlite + raw SQL | SQLAlchemy 2.1.9 | Expected move to Postgres, or a team that wants ORM models and Alembic |
| SQLite | aiosqlite + raw SQL | peewee, SQLModel | Not needed at this size |
| Admin bot | aiogram 3.33.x | python-telegram-bot 22.8 | Team prefers PTB's API |
| Supervision | systemd | Docker Compose | Team already standardizes on containers, or you plan multiple services on the VPS |
| Logging | stdlib logging + journald | structlog 26.1.0 | JSON logs needed for an aggregator |
| Logging | stdlib logging + journald | loguru 0.8.0 | Only if the team prefers its API and does not mind a dependency |
| Secrets | env file + systemd | Vault, Doppler, cloud secret managers | Multiple hosts or compliance requirements. Not this project |

## What NOT to Use

| Avoid | Why | Use Instead |
|-------|-----|-------------|
| Pyrogram | Archived by owner Dec 23, 2024; last release Apr 2023 | Telethon 1.46.x (or Kurigram if you need a Pyrogram-style API) |
| aiogram for the userbot | aiogram is Bot API only. Bots cannot read group messages without admin rights, which chat owners will not grant | Telethon for the listener; aiogram only for the admin bot |
| Vercel or any serverless host | Cannot hold a persistent MTProto connection | VPS with systemd |
| Docker as the default for this service | Adds image, volume and daemon overhead for a single process on a single host | systemd unit (Docker is fine if it is already in use) |
| Reusing a public `api_id` from example code | Shared credentials are a known trigger for flood and ban errors | Your own `api_id`/`api_hash` from my.telegram.org |
| Storing rules in YAML or code | Forces a restart or deploy for every keyword tweak, which breaks the "no code edits" requirement | Rules in SQLite, edited via the admin bot |
| Calling Sheets from inside Telethon handlers | Synchronous gspread blocks the event loop and can drop leads on quota errors | Outbox table in SQLite, drained by one writer task |
| `oauth2client` | Superseded by google-auth | google-auth via gspread |
| Any read-acknowledgement or "mark as read" call | Telegram API ToS 1.4 prohibits tampering with read statuses, and it is visible to group members | Never call `send_read_acknowledge` or equivalents |
| Auto-joining chats from the userbot | Joining is an action on behalf of the user. ToS 1.4 requires consent | Join monitored chats manually from the account, then configure them in the admin bot |
| Any LLM enrichment that aggregates Telegram message data | ToS 1.5 prohibits aggregating platform data to develop or deploy AI or ML models. Out of scope for v1 anyway | Deterministic rules in v1. Get legal review before any v2 LLM step |

## Telegram ToS and Ban-Risk Constraints That Shape the Stack

- **ToS 1.4 (actions on behalf of user).** The userbot must perform no actions beyond reading: no sends, reactions, joins, or read receipts. This is a stack constraint, not just policy: it means no `send_read_acknowledge` and no auto-join helpers.
- **ToS 1.5 (AI and ML use of platform data).** Prohibits aggregating Telegram data to develop or deploy AI or ML models. Flag this now. It affects the v2 LLM enrichment idea, and legal should read it before that work starts.
- **Ban risk is real but not quantified.** Official sources do not say whether passive, read-only monitoring is permitted. Anecdotal reports describe anti-abuse bans on fresh accounts, reused public `api_id`s, and login-time behavior. Mitigations: dedicated account with a warm-up period, your own `api_id`, no join bursts, respect `FloodWaitError` using the default threshold logic, and single-session operation (never run two clients on one account).
- **Read the Security Guidelines.** ToS section 1.1 references separate Telegram Security Guidelines that this research did not review. Read them before go-live.

## Version Compatibility

| Package | Requires Python | Notes |
|---------|-----------------|-------|
| telethon 1.46.x | >=3.5 (per PyPI metadata) | Python 3.14 compatibility fixed in v1.42/v1.43. Pin `<2` |
| aiogram 3.33.x | `<3.16,>=3.11` | Python 3.14 is inside the range |
| gspread 6.2.x | >=3.8 | Pure Python |
| google-auth 2.62.x | >=3.10 | Pulled in by gspread |
| aiosqlite 0.22.x | >=3.9 | Wraps stdlib sqlite3 |
| pydantic-settings 2.16.x | >=3.11 | Own requirement only; the project floor is 3.14 for `uuid.uuid7` |
| structlog 26.1.x (optional) | >=3.10 | Only if adopted |

## Installation

# Runtime

# Dev

## Open Items for Phase Planning

- **Confirm pins at install time.** Version numbers here are seam-tier LOW from WebFetch. Run `uv add` and compare. Telethon 1.46.0 is corroborated by two PyPI endpoints and is the most important to confirm.
- **`catch_up` on startup.** Telethon's `catch_up()` recovers messages missed while offline. Decide the policy before Phase 1: catching up replays a backlog through the rule engine, which can fire stale lead alerts. Recommended: catch up, but drop or tag alerts older than a threshold (for example 10 minutes) so the team is not paged on old chatter.
- **Heartbeat and hung-client detection.** Design the heartbeat before the first deploy. It is the one failure mode systemd cannot see.
- **Kurigram monitoring.** Re-check Kurigram activity in six months. If it stays active and Telethon v2 stalls, revisit.
- **Telegram Security Guidelines and legal review of ToS 1.5.** Not covered by this research.
- **systemd version on target VPS.** Confirm `StartLimitIntervalSec` placement and `systemd-creds` availability on the chosen distro.

## Sources

- Telethon PyPI JSON, `https://pypi.org/pypi/Telethon/json` and `https://pypi.org/pypi/Telethon/1.46.0/json`. Version 1.46.0, upload 2026-11-17. LOW (seam), corroborated across two endpoints
- Telethon stable changelog, `https://docs.telethon.dev/en/stable/misc/changelog.html`. v2 not released; v1.42 to v1.45 entries; Python 3.14 compatibility notes. LOW
- Telethon client reference, `https://docs.telethon.dev/en/stable/modules/client.html`. `flood_sleep_threshold` 60, `connection_retries` 5, `retry_delay` 1, `sequential_updates` False, `catch_up` description under UpdateMethods. LOW
- Telethon errors page, `https://docs.telethon.dev/en/stable/concepts/errors.html`. FloodWaitError auto-sleep semantics. LOW
- Telethon updates page, `https://docs.telethon.dev/en/stable/concepts/updates.html`. `sequential_updates` description; no catch-up detail. LOW
- Pyrogram GitHub, `https://github.com/pyrogram/pyrogram`. Archived Dec 23, 2024; "no longer maintained or supported". LOW
- Pyrogram PyPI, `https://pypi.org/project/Pyrogram/`. Latest 2.0.106, Apr 30, 2023. LOW
- Kurigram PyPI, `https://pypi.org/project/Kurigram/`. Version 2.2.27, Nov 9, 2026, Python >=3.10, Pyrogram fork. LOW
- gspread PyPI, `https://pypi.org/project/gspread/` and JSON API. Version 6.2.1, May 14, 2025, Python >=3.8. LOW
- google-auth JSON API, `https://pypi.org/pypi/google-auth/json`. Version 2.62.2, Python >=3.10. LOW
- Google Sheets API limits, `https://developers.google.com/workspace/sheets/api/limits`. 300 per minute per project, 60 per minute per user per project; exponential backoff. LOW
- SQLAlchemy changelog, `https://docs.sqlalchemy.org/en/21/changelog/changelog_21.html`. 2.1.9, Nov 16, 2026. LOW
- SQLAlchemy PyPI JSON, `https://pypi.org/pypi/SQLAlchemy/json`. Version 2.1.9, Python >=3.11. LOW
- aiosqlite PyPI JSON, `https://pypi.org/pypi/aiosqlite/json`. Version 0.22.1, Python >=3.9. LOW
- aiogram PyPI, `https://pypi.org/project/aiogram/` and JSON API. Version 3.33.0, Nov 19, 2026, Python `<3.16,>=3.11`, Bot API 10.4. LOW, two fetches agree
- python-telegram-bot PyPI JSON, `https://pypi.org/pypi/python-telegram-bot/json`. Version 22.8, Python >=3.10. LOW
- pydantic-settings PyPI JSON, `https://pypi.org/pypi/pydantic-settings/json`. Version 2.16.3, Python >=3.11. LOW, two fetches agree
- structlog PyPI, `https://pypi.org/project/structlog/`. Version 26.1.0, Jun 6, 2026, Python >=3.10. LOW
- loguru PyPI JSON, `https://pypi.org/pypi/loguru/json`. Version 0.8.0, Python >=3.5. LOW
- uv PyPI JSON, `https://pypi.org/pypi/uv/json`. Version 0.13.9. LOW
- Python downloads, `https://www.python.org/downloads/`. 3.15.2, 3.14.10, 3.13.18 and others, Oct 25, 2026 releases; 3.14 and 3.15 bugfix, 3.13 to 3.11 security. LOW
- systemd.service, `https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html`. `Restart=always` restarts after clean exit; `RestartSec` default 100 ms. LOW
- Docker restart policies, `https://docs.docker.com/engine/containers/start-containers-automatically/`. `unless-stopped` semantics. LOW
- Telegram API Terms of Service, `https://core.telegram.org/api/terms`. Sections 1.1, 1.4, 1.5, 4.1, 4.2. LOW (quoted directly)
- Userbot ban-risk discussion, WebSearch, gotd SUPPORT.md and community reports. Anecdotal; MEDIUM (verified WebSearch tier)

<!-- GSD:stack-end -->

<!-- GSD:conventions-start source:CONVENTIONS.md -->

## Conventions

Conventions not yet established. Will populate as patterns emerge during development.
<!-- GSD:conventions-end -->

<!-- GSD:architecture-start source:ARCHITECTURE.md -->

## Architecture

Architecture not yet mapped. Follow existing patterns found in the codebase.
<!-- GSD:architecture-end -->

<!-- GSD:skills-start source:skills/ -->

## Project Skills

No project skills found. Add skills to any of: `.claude/skills/`, `.agents/skills/`, `.cursor/skills/`, `.github/skills/`, or `.codex/skills/` with a `SKILL.md` index file.
<!-- GSD:skills-end -->

<!-- GSD:workflow-start source:GSD defaults -->

## GSD Workflow Enforcement

Before using Edit, Write, or other file-changing tools, start work through a GSD command so planning artifacts and execution context stay in sync.

Use these entry points:
- `/gsd-fast` for a trivial task inline, with no subagents and no PLAN.md
- `/gsd-quick` for small fixes, doc updates, and ad-hoc tasks
- `/gsd-debug` for investigation and bug fixing
- `/gsd-execute-phase` for planned phase work

Do not make direct repo edits outside a GSD workflow unless the user explicitly asks to bypass it.
<!-- GSD:workflow-end -->

<!-- GSD:profile-start -->

## Developer Profile

> Profile not yet configured. Run `/gsd-profile-user` to generate your developer profile.
> This section is managed by `generate-claude-profile` -- do not edit manually.
<!-- GSD:profile-end -->
