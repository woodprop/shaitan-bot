# Deployment guide: Shaitan Bot on a Linux VPS

This guide takes an operator from a bare Linux VPS to a supervised, reboot-safe service that
reads the monitored chats and posts lead cards to the sales group. Every command is typed as
written unless a `<placeholder>` is shown. Every secret is a placeholder: never paste real
values into chats, tickets, commits or this file.

It covers the code up to Phase 4: ingest, rule engine, lead store, Telegram notifier, burst
control, silence alerts, daily digest and the deaf-client watchdog. Google Sheets (Phase 5) and
the admin bot (Phase 6) do not exist yet; rules and chats are managed with the CLI.

Related documents:

- `docs/phase1-vps-runbook.md`: Phase 1 acceptance checks (HC-1 to HC-5, HC-P3-4).
- `docs/phase4-notifier-runbook.md`: notifier settings, operator decisions, live checks
  HC-P4-1 to HC-P4-7, exit codes and known limits.

> **Status.** The service has never run live. The systemd unit below follows the decisions in
> `.claude/CLAUDE.md` (systemd, `Restart=always`, root-owned env file, `StateDirectory`) but is
> not yet verified on the VDSina image. Formal supervision work is Phase 7. Check every
> "Expected" line and report a difference instead of editing around it.

## Layout

| What | Path | Owner and mode |
| ---- | ---- | -------------- |
| Code checkout and virtualenv | `/opt/shaitan-bot` | `shaitan:shaitan` |
| Secrets and settings | `/etc/shaitan-bot/bot.env` | `root:shaitan`, `0640` |
| State: database, Telethon session, lock, spool | `/var/lib/shaitan-bot` | `shaitan:shaitan`, `0750` (session file `0600`) |
| systemd unit | `/etc/systemd/system/shaitan-bot.service` | `root:root`, `0644` |
| Logs | journald (`journalctl -u shaitan-bot`) | |

The service runs as the unprivileged system user `shaitan`. Nothing runs as root except
installation steps.

## 1. Before you start

Collect these first. The service refuses to start without them.

1. **Your own `api_id` and `api_hash`** from <https://my.telegram.org> (API development tools).
   Never reuse values from example code: shared credentials trigger flood and ban errors.
2. **The dedicated userbot account**: its phone number (international format) and access to
   its login codes and 2FA password. It must already be a member of every chat to monitor.
   **Join chats by hand from the account.** The bot never joins chats itself.
3. **A notification bot** from @BotFather (`/newbot`), and its token.
4. **The sales group** (receives lead cards) and, optionally, an **ops chat** (alerts, daily
   digest, startup notice). Add the bot to both by hand. If a chat allows posting only to admins,
   make the bot an administrator.
5. **Marked chat ids** of the sales group, the ops chat and every monitored chat. A private
   supergroup link `https://t.me/c/<id>/<msg>` gives `<id>`; the marked id is `-100<id>`.
6. **Rules to seed**: niche names, keywords, stop-words, and which chat feeds which niche.
7. **A second Telegram account** that can post in a monitored test chat, for the smoke test.
   Messages from the userbot account itself are ignored.

Rules that are easy to break:

- A destination chat (sales group or ops chat) must **never** be a monitored chat. The service
  refuses to start with exit code 2 if it is.
- Every salesperson must be a member of every monitored private supergroup, or the `t.me/c/...`
  link on a card will not open for them.
- Never run two copies of the service, or the service and `login.py`, on the same account. The
  instance lock refuses the second one with exit code 3.

## 2. Prepare the server

Run as root or with `sudo`. The commands assume Debian or Ubuntu.

```bash
apt-get update
apt-get install -y git curl ca-certificates sqlite3

# System user without a login password; it gets a home only for uv's Python and cache.
useradd --system --create-home --home-dir /home/shaitan --shell /bin/bash shaitan

install -d -m 0755 -o shaitan -g shaitan /opt/shaitan-bot
install -d -m 0750 -o shaitan -g shaitan /var/lib/shaitan-bot
install -d -m 0750 -o root    -g shaitan /etc/shaitan-bot
```

Check that the VPS reaches Telegram's Bot API:

```bash
curl -sS -o /dev/null -m 10 -w "%{http_code}\n" https://api.telegram.org/
```

Expected: an HTTP status such as `302` or `200`. A timeout means the bot cannot send cards from
this server; fix the network first.

Check the clock: lead times, the digest schedule and silence alerts depend on it.

```bash
timedatectl status    # expect "System clock synchronized: yes"
```

## 3. Install uv and the code

Everything in this section runs as the `shaitan` user.

```bash
sudo -iu shaitan
curl -LsSf https://astral.sh/uv/install.sh | sh    # installs uv to ~/.local/bin
source ~/.local/bin/env                            # or open a new shell
uv --version
```

Clone the repository. For a private repository add a read-only deploy key to the `shaitan`
user first.

```bash
git clone <repository-url> /opt/shaitan-bot
cd /opt/shaitan-bot
git checkout <branch-or-tag-to-deploy>
```

Until the phase branches are merged, the deployable code is on the latest phase branch
(currently `gsd/phase-04-notifier-burst-control-heartbeat`). Write down the commit you deploy:
`git rev-parse --short HEAD`.

### Run the test suite once on the server

The suite was developed on Windows, where 12 POSIX-only tests (file modes, umask, real
`SIGTERM`) never ran. They must pass here before you trust the service.

```bash
uv sync --frozen                 # installs Python 3.14 and all dependencies, including dev tools
uv run pytest -q -rs
```

Expected: exit code 0 and **no skipped tests** (`-rs` prints the reason for any skip). On
Windows `tests/test_lock.py::test_lock_is_acquirable_after_holder_is_killed` fails; on Linux it
must pass. Any failure blocks the deployment: report it, do not continue.

Then strip the dev tools from the runtime environment:

```bash
uv sync --frozen --no-dev
.venv/bin/python -c "import sys, telethon, aiogram; print(sys.version_info[:2], telethon.__version__, aiogram.__version__)"
exit                             # back to your admin shell
```

Expected: `(3, 14)`, a Telethon `1.46.x` version and an aiogram `3.x` version.

## 4. Secrets and settings

Create the env file as root. It is the only place that holds secrets.

```bash
install -m 0640 -o root -g shaitan /opt/shaitan-bot/.env.example /etc/shaitan-bot/bot.env
editor /etc/shaitan-bot/bot.env
```

Fill these values:

| Variable | Value |
| -------- | ----- |
| `TG_API_ID`, `TG_API_HASH` | Your own values from my.telegram.org |
| `TG_ACCOUNT_PHONE` | Phone of the userbot account, `+<country><number>`. Only `login.py` reads it |
| `STATE_DIR` | `/var/lib/shaitan-bot` (**change it** from the template's `./var`) |
| `LOG_LEVEL` | `INFO`. `DEBUG` writes full message text to stdout, so use it only briefly |
| `ADMIN_BOT_TOKEN` | The BotFather token |
| `NOTIFY_LEADS_CHAT_ID` | Marked id of the sales group (`-100...`) |
| `NOTIFY_ADMIN_CHAT_ID` | Marked id of the ops chat; leave empty to use the sales group |

Tuning values (burst size, silence threshold, digest time and so on) can stay commented out.
Their meaning is in `docs/phase4-notifier-runbook.md`, section 3. Every change needs a service
restart.

Check the file:

```bash
stat -c '%U:%G %a' /etc/shaitan-bot/bot.env     # expect root:shaitan 640
```

Never keep a second copy of the secrets in `/opt/shaitan-bot/.env`. The service runs from the
checkout and would also read a `.env` there.

### A helper for operator commands

Every command that touches the account or the database must run as `shaitan` with the env file
loaded. Add this function to your admin shell (for example in `~/.bashrc`):

```bash
shaitan() {
  sudo -u shaitan bash -c 'set -a; . /etc/shaitan-bot/bot.env; set +a; cd /opt/shaitan-bot && exec .venv/bin/python "$@"' _ "$@"
}
```

Then `shaitan login.py`, `shaitan -m shaitan.cli ...` and `shaitan -m shaitan.main --check` all
run with the production settings.

## 5. One-time login

The login is interactive and is done once, before the service is ever started.

```bash
shaitan login.py
```

- Enter the code Telegram sends to the userbot account, and the 2FA password if asked. The
  password is never stored.
- On success it prints `Logged in: user_id=...`, the session path and the pinned device line.

Check the session file:

```bash
sudo stat -c '%U %a' /var/lib/shaitan-bot/shaitan.session    # expect shaitan 600
```

The session file **is** the logged-in account: anyone with it can act as the userbot. Never copy
it off the server unencrypted.

In Telegram on the userbot account, open **Settings, Devices**. Expect one new session showing
`Desktop / Windows 10 / 7.4.6 x64`. This identity is pinned by design; never change it.

## 6. Seed chats and rules

```bash
# Monitored chats (repeat for each). Never add the sales group or the ops chat.
shaitan -m shaitan.cli chats add <marked-id> --title "<title>" [--username <public-username>]
shaitan -m shaitan.cli chats list

# Niches, their keywords and stop-words
shaitan -m shaitan.cli niches add "<niche name>"
shaitan -m shaitan.cli keywords add "<niche name>" "<word, word* or exact phrase>"
shaitan -m shaitan.cli stopwords add "<pattern>" --global          # or --niche "<niche name>"

# Which chat feeds which niche
shaitan -m shaitan.cli niches map "<niche name>" <marked-id>
shaitan -m shaitan.cli niches mappings

# Chats that are quiet by nature: raise or disable their silence threshold (default is 6 hours)
shaitan -m shaitan.cli chats silence <marked-id> <seconds|off|default>
```

A pattern that starts with `-` goes after `--`. The full command list is in
`shaitan -m shaitan.cli --help`.

The service reads chats and rules **at start**. After any change here, restart it
(`systemctl restart shaitan-bot`).

## 7. Preflight

```bash
shaitan -m shaitan.main --check; echo "exit=$?"
```

Expected: `exit=0` and a log line `preflight ok chats=<n>` with `n` greater than 0. This checks
the settings, the lock and the database without contacting Telegram. Exit code 2 names the
missing or invalid variable, or the destination chat that is also monitored.

## 8. The systemd unit

Create `/etc/systemd/system/shaitan-bot.service` as root:

```ini
[Unit]
Description=Shaitan Bot (Telegram lead monitor)
Wants=network-online.target
After=network-online.target
# Never park the unit in "failed" because of repeated restarts.
StartLimitIntervalSec=0

[Service]
Type=simple
User=shaitan
Group=shaitan
WorkingDirectory=/opt/shaitan-bot
EnvironmentFile=/etc/shaitan-bot/bot.env
# Keep STATE_DIR in line with StateDirectory even if the env file says otherwise.
Environment=STATE_DIR=/var/lib/shaitan-bot
ExecStart=/opt/shaitan-bot/.venv/bin/python -m shaitan.main
StateDirectory=shaitan-bot
StateDirectoryMode=0750
UMask=0077

# Restart after crashes, a dead background task (exit 5) and a deaf client (exit 6).
Restart=always
RestartSec=10
# Do not loop on errors a restart cannot fix: 2 = bad configuration, 4 = session not authorized.
RestartPreventExitStatus=2 4

# SIGTERM drains cleanly: the in-flight card finishes and is recorded before exit.
KillSignal=SIGTERM
TimeoutStopSec=45

NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=read-only

[Install]
WantedBy=multi-user.target
```

`ProtectHome=read-only` keeps `/home/shaitan` visible because the virtualenv's Python lives
there (uv installs it under `~/.local/share/uv`). Do not set `ProtectHome=true`.

Check and enable it:

```bash
systemd-analyze verify /etc/systemd/system/shaitan-bot.service
systemctl daemon-reload
systemctl enable --now shaitan-bot
systemctl status shaitan-bot --no-pager
```

Expected: `active (running)`, and in the log:

```bash
journalctl -u shaitan-bot -n 50 --no-pager
```

a line `service ready chats=<n>`.

## 9. Smoke test

1. **Startup notice.** Within seconds the admin chat (or the sales group, if no ops chat is set)
   receives `🟢 Shaitan запущен · чатов <n> · неотправленных лидов <m>`. It proves the token,
   the chat ids and the bot's posting rights in one go. Soon after the first start one daily
   digest arrives too, empty on an empty database.
2. **A real lead.** From the second account, post a message containing a seeded keyword in a
   monitored chat. Within a few seconds a lead card appears in the sales group. Open its link:
   it must jump to the exact message.
3. **Reboot survival.** `reboot`, then after the server is back:
   `systemctl is-active shaitan-bot` prints `active` and a new startup notice arrives.

If the startup notice does not arrive:

| Symptom in `journalctl -u shaitan-bot` | Cause and fix |
| -------------------------------------- | ------------- |
| CRITICAL `destination unusable` | The bot is not in the chat, has no posting right, or the id is wrong. Fix it in Telegram; delivery resumes on its own |
| `destination chat id is also a monitored chat`, exit 2 | Remove that chat from `chats list` or change `NOTIFY_*_CHAT_ID` |
| A variable name and exit 2 | Fix `/etc/shaitan-bot/bot.env`, then `systemctl restart shaitan-bot` |
| Exit 4 | The session is not authorized. Stop the service and redo section 5 |
| No error at all | Check the `curl` line in section 2 |

Then run the live checks HC-P4-1 to HC-P4-7 from `docs/phase4-notifier-runbook.md`, section 5,
and record the results with `/gsd-verify-work 04`.

## 10. Day-to-day operation

```bash
systemctl status shaitan-bot --no-pager          # is it running
journalctl -u shaitan-bot -f                     # live log
journalctl -u shaitan-bot --since "1 hour ago"   # recent log
systemctl restart shaitan-bot                    # apply settings, rule or chat changes
systemctl stop shaitan-bot                       # clean stop (exit 0, no restart)
```

Logs never contain message text at `INFO`. Cap journald so logs do not grow forever, for example
`SystemMaxUse=500M` in `/etc/systemd/journald.conf`, then `systemctl restart systemd-journald`.

Useful read-only queries (as root, or as `shaitan`):

```bash
DB=/var/lib/shaitan-bot/shaitan.db
sqlite3 "file:$DB?mode=ro" "SELECT count(*) FROM leads WHERE tg_notified_at IS NULL;"   # undelivered leads
sqlite3 "file:$DB?mode=ro" "SELECT chat_id, silent_since, alerted_at FROM silence_alerts;" # open silence alerts
```

### Exit codes

| Code | Meaning | systemd does |
| ---- | ------- | ------------ |
| 0 | Clean stop | Restarts it, unless you ran `systemctl stop` |
| 2 | Bad configuration, or a destination chat that is also monitored | Does **not** restart. Fix and `systemctl restart` |
| 3 | Instance lock held (another copy or `login.py` is running) | Restarts after 10 s |
| 4 | Session not authorized | Does **not** restart. Redo section 5 |
| 5 | A background task died (worker, notifier, silence monitor, digest, watchdog) | Restarts. If it repeats, keep the `task failed name=...` lines for a bug report |
| 6 | Deaf client: no successful probe for `HEARTBEAT_DEAF_AFTER_S` | Restarts. Check the network and the account's active sessions |

A restart never loses a lead: an undelivered lead stays in the database and is sent after the
restart.

## 11. Updating

```bash
systemctl stop shaitan-bot
cp /var/lib/shaitan-bot/shaitan.db /var/lib/shaitan-bot/shaitan.db.bak-$(date +%Y%m%d%H%M)

sudo -iu shaitan
cd /opt/shaitan-bot
git rev-parse --short HEAD          # note the current commit for a rollback
git fetch
git checkout <new-branch-or-tag>
uv sync --frozen && uv run pytest -q -rs && uv sync --frozen --no-dev
exit

shaitan -m shaitan.main --check; echo "exit=$?"
systemctl start shaitan-bot
journalctl -u shaitan-bot -n 50 --no-pager
```

Take the backup while the service is stopped, so the copy is consistent. If the new version adds
required settings, `--check` names them; add them to `/etc/shaitan-bot/bot.env` first. The
database schema is migrated automatically on start.

## 12. Rollback

```bash
systemctl stop shaitan-bot
sudo -iu shaitan bash -c 'cd /opt/shaitan-bot && git checkout <previous-commit> && uv sync --frozen --no-dev'
# Only if the new version migrated the schema (the old code then refuses to start with
# "database user_version N is newer than supported M"): restore the pre-update backup.
sudo -u shaitan cp /var/lib/shaitan-bot/shaitan.db.bak-<stamp> /var/lib/shaitan-bot/shaitan.db
systemctl start shaitan-bot
```

Restoring the backup loses the leads recorded since the update. If the leads matter, export them
first: `sqlite3 "file:$DB?mode=ro" ".mode csv" "SELECT * FROM leads;" > leads.csv`.

## 13. Backups and security

- **Back up** `/etc/shaitan-bot/bot.env`, `/var/lib/shaitan-bot/shaitan.session` and a stopped
  copy of `/var/lib/shaitan-bot/shaitan.db`. Encrypt the backup: the session is a logged-in
  account and the env file holds the tokens.
- **Never** commit, paste or email `bot.env` or the session file. `git status` in
  `/opt/shaitan-bot` must stay clean.
- **If the session leaks**, terminate it in Telegram (Settings, Devices) on the userbot account,
  then redo section 5. **If the bot token leaks**, use `/revoke` in @BotFather, then put the new
  token in `bot.env` and restart.
- **Read-only userbot.** The service only reads the monitored chats. It never posts, reacts,
  joins or marks messages read. Do not add tooling that does.
