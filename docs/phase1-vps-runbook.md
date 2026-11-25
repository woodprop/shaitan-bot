# Phase 1 VPS runbook: login, ingest and acceptance

This runbook takes an operator who has never seen the repository from a bare Linux VPS to a
completed Phase 1 acceptance: one-time login, allowlist seeding, preflight, a live ingest run and the five
success-criteria checks. Every command is typed from the repository root. Every secret is a
placeholder; never paste real values into chats, tickets, commits or this file.

Scope: Phase 1 proves the account/session/ingest path with a raw `uv run` command.
**systemd is not involved.** Do not create a unit file or run `systemctl` for this acceptance;
supervision (systemd, `Restart=always`, reboot survival) is Phase 7 work.

## 1. Prerequisites

- Linux VPS with `uv` installed and shell access.
- Your own `api_id` and `api_hash` from <https://my.telegram.org> (API development tools, create
  an application). Never use public values from example code: shared credentials are a known
  trigger for flood and ban errors.
- The phone number of the **dedicated userbot account** (international format).
- The test chat, **joined manually** by that account. The bot never joins chats itself.
- A **second Telegram account** that can post in the test chat. Messages posted by the userbot
  account itself also reach the handler in Phase 1 (own-message filtering is Phase 3), so test posts
  must come from another account.
- The **marked chat id** of the test chat. Supergroup ids are `-100` followed by the channel id.
  A link `https://t.me/c/<id>/<msg>` from a private supergroup gives that `<id>`, so the marked id is
  `-100<id>`. A positive id is rejected by the CLI.
- A second chat the userbot account has joined that will **not** be on the allowlist (needed for check
  HC-5).

## 2. Deploy

```bash
git clone <repository-url> shaitan-bot   # first time only
cd shaitan-bot
git pull
uv sync --frozen
uv run python -c "import sys, telethon; print(sys.version_info[:2], telethon.__version__)"
```

Expected: a Python version tuple and a Telethon `1.46.x` version.

If the import smoke fails on Python 3.14, the documented fallback is:

```bash
uv python pin 3.13
uv sync --frozen
uv run python -c "import sys, telethon; print(sys.version_info[:2], telethon.__version__)"
```

Then re-run the full test suite below. Record any fallback in the phase SUMMARY.

### Run the test suite on the VPS (required)

The suite was developed on Windows, where 11 POSIX-only tests are skipped. They have never executed
anywhere. **Run them on the VPS before trusting the permission and signal behaviour:**

```bash
uv run pytest -x -q -rs
```

Expected: exit 0 and **no skipped tests** (the `-rs` flag prints the reason for any skip). The 11
tests that must actually run are:

| File | Count | Covers |
| ---- | ----- | ------ |
| `tests/test_login.py` | 8 | session file mode 0600, umask handling, repair of a loose file (POSIX modes) |
| `tests/test_service_run.py` | 3 | unauthorized path creates the session owner-only, a loose session file is repaired, real `SIGTERM` disconnects and exits 0 |

Any failure here blocks the acceptance below. Report it instead of editing around it.

## 3. Secrets

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env` and fill `TG_API_ID`, `TG_API_HASH` and `TG_ACCOUNT_PHONE`. `STATE_DIR` (default
`./var`) and `LOG_LEVEL` (default `INFO`) are optional. `.env`, `var/` and `*.session` are
git-ignored; never commit or paste their contents.

**Phase 1 deviation from CLAUDE.md, Secrets and Configuration (intentional, scoped to this spike).**
This runbook keeps `.env` inside the repository checkout and the Telethon session under `./var/`.
The production layout is `/etc/shaitan-bot/bot.env` (0640, root:shaitan) for credentials and
`/var/lib/shaitan-bot/` as the systemd `StateDirectory` for the session, database and lock file. That
layout is Phase 7 (OPS) work. Do not promote this checkout layout to a long-running deployment. See
the appendix for an optional rehearsal of the production paths.

The `.session` file is a logged-in account: treat it as a password.

## 4. One-time login

The login is interactive. Run it once, on the VPS, while the service is **not** running (both take
the same instance lock):

```bash
uv run python login.py
```

- Enter the login code that Telegram sends to the dedicated account (in the Telegram app).
- If the account has two-step verification, enter the 2FA password when asked. It is read without
  echo and is never stored.
- On success the script prints `Logged in: user_id=...`, the session file path and the pinned
  device identity line, then reminds you to check Active Sessions.

Confirm the session file is owner-only:

```bash
stat -c %a var/shaitan.session
```

Expected: `600`. Adjust the path if `STATE_DIR` is set. Then open Telegram on a phone or desktop client
for the dedicated account, go to **Settings, Devices (Active Sessions)** and note the entry's device
and app strings. This is used by HC-4.

The pinned identity (D-11, never edited):

| Field | Value |
| ----- | ----- |
| Summary string | `Desktop / Windows 10 / 7.4.6 x64 / ru / ru` |
| `device_model` | `Desktop` |
| `system_version` | `Windows 10` |
| `app_version` | `7.4.6 x64` |
| `lang_code` | `ru` |
| `system_lang_code` | `ru` |

## 5. Seed the allowlist

```bash
uv run python -m shaitan.cli chats add <marked-id> --title "<title>" [--username <public username>]
uv run python -m shaitan.cli chats list
```

`chats list` prints one tab-separated row per chat. Expected: exactly the test chat. Only the allowlisted
chat will be ingested; the second chat from the prerequisites stays off the list on purpose.

## 6. Preflight

```bash
uv run python -m shaitan.main --check
```

Expected: exit code 0 and a log line on stderr containing `preflight ok chats=1`. This checks
configuration, takes the instance lock, opens the database and exits; it does not contact Telegram.

## 7. Run and capture

```bash
mkdir -p var
uv run python -m shaitan.main | tee var/burst.jsonl
```

stdout carries JSON records only (one line per message, UTF-8); logs go to stderr, so the capture file
holds data only. The `tee` lets you watch records appear while they are saved. `var/` is git-ignored.
Expected stderr line once connected: `service ready chats=1`.

Stop the service with Ctrl+C or `kill -TERM <pid>`. It disconnects cleanly and exits 0. Message text in
`var/burst.jsonl` is real business data; section 9 deletes it.

## 8. The five acceptance checks

Each check is a **human-check**: it needs a real account, the real VPS and a person reading the
result. Tick the box only after observing the expected result. Success criteria refer to the Phase 1
list in `.planning/ROADMAP.md`.

### HC-1: login once, then three silent restarts (success criterion 1, SESS-01)

> **HUMAN-CHECK HC-1**
>
> - [ ] `uv run python login.py` was run exactly once. That was the only login-code prompt ever shown.
> - [ ] Start `uv run python -m shaitan.main | tee var/burst.jsonl`, then stop it (Ctrl+C or
>   `kill -TERM <pid>`) and start it again, three starts in total. Each start prints
>   `service ready chats=1` with no code prompt, and each stop ends without a traceback.
> - [ ] `stat -c %a var/shaitan.session` prints `600`.
>
> Why a human: needs the real dedicated account, a real login code and the VPS shell.

### HC-2: a second instance is refused (success criterion 2, SESS-02)

> **HUMAN-CHECK HC-2**
>
> - [ ] While the service runs in terminal 1, run `uv run python -m shaitan.main` in terminal 2.
> - [ ] Terminal 2 prints `Another instance is holding the lock at <path>; refusing to start.` on
>   stderr and exits with code **3** (`echo $?`).
> - [ ] Terminal 1 keeps running and still prints a record when a new message is posted in the
>   allowlisted chat.
>
> Why a human: two live processes on the VPS and real messages arriving.

### HC-3: missing configuration fails fast and secrets stay out of git (success criterion 3, SESS-03, SESS-04)

> **HUMAN-CHECK HC-3**
>
> - [ ] `mv .env .env.off`, then `uv run python -m shaitan.main --check`. It exits with code **2**
>   immediately and its message names the missing variables (`TG_API_ID`, `TG_API_HASH`).
> - [ ] `mv .env.off .env` restores the file; `chmod 600 .env` if the mode changed.
> - [ ] `git status --short` shows no `.env`, session or service-account file (tracked or untracked).
> - [ ] `git check-ignore -v .env var/shaitan.session` reports both paths as ignored.
>
> Why a human: runs against the real VPS checkout and the real `.env`.

### HC-4: one stable session in Active Sessions (success criterion 4, SESS-05)

> **HUMAN-CHECK HC-4**
>
> - [ ] After the three restarts, open Telegram, **Settings, Devices (Active Sessions)** on the
>   dedicated account. Exactly one entry exists for the userbot session; restarts did not add more.
> - [ ] The entry shows the pinned identity: `Desktop / Windows 10 / 7.4.6 x64 / ru / ru`
>   (device `Desktop`, system `Windows 10`, app `7.4.6 x64`, language `ru`).
> - [ ] If a real Telegram Desktop entry exists on that account, compare the two. Write any difference
>   (device model, system version) into the plan SUMMARY and escalate to the operator. Do **not** edit
>   the constants: the pin is one-way (D-11, assumption A2), because rotating it later can look like a
>   new client or a session takeover.
>
> Why a human: the Devices screen is only visible in a logged-in Telegram client.

### HC-5: live ingest, boundary and checker (success criterion 5, INGEST-01, INGEST-02)

> **HUMAN-CHECK HC-5**
>
> - [ ] With the service running under `tee var/burst.jsonl`, post a single message from the second
>   account into the allowlisted chat. Exactly one JSON line appears on stdout within a few seconds.
> - [ ] Post one message into the non-allowlisted chat. **No** JSON line appears for it (stderr logs
>   nothing for it either).
> - [ ] Post about 20 messages quickly into the allowlisted chat (and 2 more into the non-allowlisted
>   chat). Each appears within seconds, in posting order.
> - [ ] Stop the service, then run
>   `uv run python scripts/check_ingest_output.py --allow <marked-id> var/burst.jsonl`.
>   It exits **0** and prints `OK lines=<n> chats=1`, where `<n>` is every message you posted into the
>   allowlisted chat (one single message plus the burst, so 21 if you posted exactly 20 more).
> - [ ] `systemctl` was not used at any point: the service ran under a raw `uv run` command.
>
> Why a human: real posting from another account and a person judging "within seconds".

Checker details: `scripts/check_ingest_output.py` needs no credentials and no database. It verifies that
every line is a JSON object (stdout is pure data, D-07), that the keys are exactly the eight D-08
fields in order, that `ts` is `YYYY-MM-DDTHH:MM:SS.mmmZ`, that every `chat_id` is allowlisted and that
`message_id` strictly increases within a chat. Exit codes: 0 OK, 1 violations (per-line reasons printed
with line numbers), 2 unreadable input or bad usage. An empty capture fails (exit 1): a run that
captured nothing proves nothing. Several chats: `--allow=-100111,-100222` or repeat `--allow`.

## 9. Cleanup

The capture holds real message text from monitored chats. Delete it as soon as the acceptance is done:

```bash
rm -f var/burst.jsonl
git status --short   # must stay empty of secrets and captures
```

Also make sure `.env` was restored from `.env.off` (HC-3) and that no `.env.off` remains.

## 10. Known gaps (stated plainly)

- **Own messages.** Messages posted by the userbot account itself also reach the handler in Phase 1.
  Own-message filtering is Phase 3 (INGEST-03). Always post test messages from another account.
- **Sparse sender data.** `sender_username` can be `null` and `sender_display_name` empty when Telegram
  did not supply the sender with the update. `sender_id` is `null` for anonymous-admin and channel posts.
- **Not a full fingerprint match.** The `lang_pack` field in the client's init request is empty and
  cannot be matched to real Telegram Desktop, so the masquerade is not a full fingerprint match.
- **`catch_up=False` is a restart policy only.** It controls what happens after a restart. Telethon can
  still run its in-session gap recovery after a network drop and deliver earlier messages through the
  same handler. The Phase 3 age filter (INGEST-06) guards that. This is why check HC-5 looks at posting
  order and not at the absence of replays.
- **Session file.** It is a credential. A `StringSession` fallback exists in Telethon if the file ever
  proves unreliable on the VPS, but it is not enabled in v1.
- **Silent deafness is unaddressed.** The Telethon client can stay `.connected` while receiving no
  updates, and systemd cannot see that. CLAUDE.md flags this as the failure mode to design for before the
  first long-running deploy. Phase 4 (requirement OPS-03) owns the app-level heartbeat. Until then,
  Phase 1 operators must monitor the stdout line rate by hand.
- **Empty allowlist looks healthy.** With no chats configured the service logs a warning and runs,
  ingesting nothing. Always check for `service ready chats=<n>` with `n` greater than 0.

## Appendix: rehearse the production paths (optional, not part of the acceptance)

Phase 7 will run the service under systemd with `StateDirectory=shaitan-bot`. To rehearse the layout by
hand, use a dedicated `shaitan` user and group (create them first) and point the process at the
production paths through the environment, which takes priority over `./.env`:

```bash
sudo install -d -m 0750 -o shaitan -g shaitan /var/lib/shaitan-bot
sudo install -d -m 0750 -o root -g shaitan /etc/shaitan-bot
sudo install -m 0640 -o root -g shaitan /dev/null /etc/shaitan-bot/bot.env
sudo editor /etc/shaitan-bot/bot.env     # TG_API_ID, TG_API_HASH, TG_ACCOUNT_PHONE, STATE_DIR=/var/lib/shaitan-bot
sudo -u shaitan bash -c 'set -a; . /etc/shaitan-bot/bot.env; set +a; uv run python login.py'
```

Use the same `set -a; . /etc/shaitan-bot/bot.env; set +a` prefix for `shaitan.cli`, `shaitan.main
--check` and `shaitan.main`. The Sheets service-account file (`/etc/shaitan-bot/sheets-sa.json`,
0640 root:shaitan) is not used until a later phase. Do not leave a copy of the credentials in the
checkout `.env` once this layout is in use.
