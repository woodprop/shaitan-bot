# Phase 4 runbook: notifier, burst control and heartbeat

This runbook takes an operator who has never seen the repository from "Phase 3 works" to a
running notifier: lead cards in the sales group, burst summaries, silence alerts, a startup
notice, a daily digest and a deaf-client watchdog. Every command is typed from the repository
root. Every secret is a placeholder; never paste real values into chats, tickets, commits or
this file.

The service has never been deployed or run live. Everything in section 5 is therefore a manual
check that can only be done after the first real start; the automated suite proves the logic
offline against a fake Bot API sender and cannot prove the real Bot API behavior.

Scope: Phase 4 only. Supervision (systemd, `Restart=always`, reboot survival) and what restarts
the service after exit code 5 or 6 are Phase 7 work. Until then you start the service by the
Phase 1 method (`uv run python -m shaitan.main`, see `docs/phase1-vps-runbook.md`).

## 1. What Phase 4 adds and what changed in configuration

- Leads are delivered to Telegram by a **BotFather bot**, not by the userbot. The userbot stays
  read-only. The bot posts the lead cards, burst summaries, silence alerts, the startup notice
  and the daily digest.
- Two new values are **required**: `ADMIN_BOT_TOKEN` and `NOTIFY_LEADS_CHAT_ID`.
  `NOTIFY_ADMIN_CHAT_ID` is optional and falls back to the leads chat.
- `login.py` now loads the full settings, so the **whole `.env` must be filled before the
  one-time login**: a missing `ADMIN_BOT_TOKEN` or `NOTIFY_LEADS_CHAT_ID` makes login fail fast
  with a configuration error (exit code 2), even though login never uses them.
- New background tasks run in the service: the notifier, the silence monitor, the daily digest
  and the watchdog. If any of them dies the service ends with a distinct exit code (section 6).
- New CLI command: `chats silence <chat> <seconds|off|default>` sets a per-chat silence
  threshold (section 3).

## 2. Prerequisites and the operator checklist

1. **Create the bot.** In Telegram open @BotFather, send `/newbot` (or `/token` for an existing
   bot) and copy the token. It looks like `<digits>:<url-safe characters>`. Put it in `.env`
   as `ADMIN_BOT_TOKEN=<token>` and nowhere else; `.env` is git-ignored and must be `chmod 600`.
   Do not paste the token into a chat or a ticket.
2. **Add the bot to both destination chats** by hand: the private sales group (leads) and, if
   you use one, the ops chat (alerts, digest, startup notice). Bots cannot join chats
   themselves.
3. **Administrator rights.** If a chat restricts posting to administrators, the bot must be made
   an administrator there. Posting permission is the single most common reason for "no cards".
4. **Marked ids.** Put the marked id of the sales group in `NOTIFY_LEADS_CHAT_ID` (a negative
   number such as `-100...`) and, optionally, the ops chat in `NOTIFY_ADMIN_CHAT_ID`. A link
   `https://t.me/c/<id>/<msg>` gives `<id>`; the marked id is `-100<id>`.
5. **Team membership.** Every salesperson must be a member of every monitored private
   supergroup, otherwise the `t.me/c/...` link on a card does not open for them.
6. **A destination chat must never be a monitored chat.** If the leads chat or the effective
   admin chat id is in the monitored chats table, the bot's own cards would be read back by the
   userbot and matched as leads. The service **refuses to start with exit code 2** and logs
   `destination chat id is also a monitored chat ids=[...]` (ids only, never titles). Fix it
   with `uv run python -m shaitan.cli chats list` and remove the chat from the allowlist, or
   change the destination id.
7. **Reachability of the Bot API from the VPS.** The bot talks to `api.telegram.org`. Check it:

   ```bash
   curl -sS -o /dev/null -m 10 -w "%{http_code}\n" https://api.telegram.org/
   ```

   Expected: an HTTP status line such as `302` or `200`. A timeout or a connection error means
   the VPS cannot reach the Bot API; fix the network before starting the service.

### Operator decisions before the first real run

These are the operator-only items that no code can settle (RESEARCH open questions 3, 4 and 6).
Settle all three before the first real run.

| Decision | Who decides | How to check or set | What happens if skipped |
| -------- | ----------- | ------------------- | ----------------------- |
| (a) Who can send in the sales group | Group owner or an administrator of the sales group | Open the group's permissions screen in Telegram and confirm the bot may post; otherwise make the bot an administrator | Cards never arrive: the notifier logs a CRITICAL `destination unusable` line once, pauses, and leads pile up unsent in the outbox until the permission is fixed |
| (b) Team membership in the monitored private supergroups | Whoever manages the team | Every salesperson joins every monitored private supergroup | The `t.me/c/...` link on a card does not open for the person who is not a member |
| (c) Per-chat silence thresholds for chats that are silent by nature (holiday or announcement-style chats) | The sales lead, who knows which chats are quiet by design | Before go-live decide each such chat's threshold and set it with `uv run python -m shaitan.cli chats silence <chat> <seconds\|off\|default>` | The 6 hour default raises a silence alert for those chats every day |

## 3. The settings table

All values are environment variables read at start (`.env`). Nothing is applied without a
restart. Defaults are the values in `.env.example`.

| Variable | Default | Bound | Effect and when to tune it |
| -------- | ------- | ----- | -------------------------- |
| `ADMIN_BOT_TOKEN` | none, required | BotFather token shape | The notification bot. Never logged. |
| `NOTIFY_LEADS_CHAT_ID` | none, required | non-zero | Chat that receives lead cards and burst summaries. |
| `NOTIFY_ADMIN_CHAT_ID` | unset | non-zero | Chat for alerts, digest and startup notice; falls back to the leads chat. |
| `NOTIFY_BURST_MAX_CARDS` (burst N) | 5 | 1 or more | Cards sent one by one per niche inside the burst window before the rest collapse into one summary. Lower it if the sales group is noisy. |
| `NOTIFY_BURST_WINDOW_S` (burst window M) | 60 | 1 or more | Length of that window in seconds. |
| `NOTIFY_BURST_SUMMARY_LINES` | 20 | 1 or more | Lead lines listed in one summary message. |
| `NOTIFY_POLL_INTERVAL_S` | 15 | 1 or more | Fallback poll for pending leads. Normally a new lead wakes the notifier at once. |
| `NOTIFY_BACKOFF_MAX_S` | 300 | 5 or more | Cap on the retry wait after a failed send. Lower it for faster recovery after an outage, at the price of more attempts. |
| `NOTIFY_LATE_AFTER_S` | 300 | 0 or more | A card delivered more than this many seconds after the lead was recorded carries the late marker (`⏳ доставлено с задержкой N мин`). 0 marks every card. |
| `NOTIFY_CHAT_MAX_PER_MIN` | 20 | 1 or more | Messages per minute into one chat (token-bucket refill). Tune it from the 429 count of check HC-P4-6. |
| `NOTIFY_CHAT_BURST` | 5 | 1 or more | Messages that may go into one chat back to back before the per-minute rate applies. |
| `NOTIFY_ALERT_MAX_ATTEMPTS` | 10 | 1 or more | Delivery attempts for an alert, and the size of each digest retry series. |
| `HEARTBEAT_SILENCE_DEFAULT_S` | 21600 (6 h) | 60 or more | Seconds without an accepted message before a monitored chat is reported silent. Override per chat with the command below. |
| `HEARTBEAT_CHECK_INTERVAL_S` | 300 | 10 or more | Seconds between silence checks, and between retries of an undelivered digest while it is due. |
| `HEARTBEAT_PROBE_INTERVAL_S` | 120 | 10 or more | Seconds between the watchdog's read-only liveness probes. |
| `HEARTBEAT_DEAF_AFTER_S` | 1800 (30 min) | 60 or more | Seconds without any successful probe before the client counts as deaf and the service exits with code 6. |
| `DIGEST_TIME` | 09:00 | `HH:MM` | Local time of the daily digest. |
| `DISPLAY_TZ` | Europe/Moscow | IANA zone name | Zone for the digest schedule and for times shown to the team. |

Per-chat silence threshold:

```bash
uv run python -m shaitan.cli chats silence <chat> <seconds|off|default>
```

`<chat>` is the marked id (`-100...`) or a `t.me/c/<id>/...` link. `<seconds>` is a whole number
from 60 to 31536000, `off` disables silence alerts for that chat, `default` returns the chat to
`HEARTBEAT_SILENCE_DEFAULT_S`. The command prints `silence chat id=<id> threshold=<value>`.

**What counts as chat activity (D-109).** For silence alerts and for the digest's per-chat
message figure, activity is every message from a monitored chat except the account's own,
including photos, stickers, forwards, service messages and bot posts. A chat that only posts
media is therefore never reported silent, and the digest's per-chat message number is a traffic
figure, not a count of lead candidates.

**Retry rules.** An undelivered daily digest is retried every `HEARTBEAT_CHECK_INTERVAL_S`
while it is due (D-108). A silence alert is retried in a bounded series and, if that series
fails, is re-evaluated on the next check, so a stuck alert is not lost but also not hammered.

## 4. First run

1. Fill the whole `.env` (all of section 2), then confirm the configuration and the database:

   ```bash
   uv run python -m shaitan.main --check
   ```

   Expected: exit code 0 and one `preflight ok chats=<n>` line. Exit code 2 names the missing or
   invalid variable (never its value).
2. Start the service by the Phase 1 method:

   ```bash
   uv run python -m shaitan.main
   ```

3. Within a few seconds expect, in the **admin chat** (the ops chat, or the leads chat when no
   ops chat is set), the **startup notice**:
   `🟢 Shaitan запущен · чатов <n> · неотправленных лидов <m>`. It is the smoke test for the
   token, the chat ids and the posting permission. Shortly after the first start expect **one
   daily digest** as well (an empty one on an empty database).
4. What a missing notice means:
   - No startup notice and a CRITICAL `destination unusable` log line: the bot is not a member
     of the chat, lacks posting rights, or the id is wrong (decision (a) in section 2).
   - No startup notice and no error: check the reachability command of section 2, step 7.
   - A startup notice but no digest: the digest shares the same destination and bucket, so
     look for `alert dropped kind=digest` in the log; a digest that is not delivered is
     retried every `HEARTBEAT_CHECK_INTERVAL_S` while it is due.
   - Exit code 2 immediately: see section 6.
5. Walk the section 2 decisions table once more and apply the per-chat silence thresholds for
   the chats that are silent by nature.

## 5. Manual live checks (HC-P4-1 to HC-P4-7)

These checks need the real bot and two real chats (the sales group and one monitored test
chat) and cannot run offline. They are deferred until the first deployment. Record each result;
the findings of HC-P4-3 and HC-P4-6 change configuration or code.

### HC-P4-1: real card layout, links and the user mention (NOTIFY-02, NOTIFY-03)

1. From a second account post a message in a monitored chat that matches a keyword.
2. In the sales group a card appears with the header `🎯 Лид · <niche>`, the sender line, the
   chat title, a timestamp, the rule line (`keyword#<id>: «<pattern>»`), a `🔗 Открыть сообщение`
   link, the quoted message text and the lead id.
3. Open the `🔗 Открыть сообщение` link as a member of the supergroup: it opens the message.
   As a non-member it does not (decision (b)).
4. Tap the sender name: it opens the sender's profile through the `tg://user?id=...` mention.
   For a sender with a public username the `@username` is shown next to the name.

Expected: all three links work for a member and the layout matches the above.

### HC-P4-2: the 4096 boundary with astral emoji (NOTIFY-04)

1. Post a matching message of about 4000 characters containing many astral-plane emoji (for
   example `😀`) in a monitored chat.
2. Check that a single card arrives, that it is cut with the `… [обрезано, всего N симв.]`
   marker and that it was not rejected as too long.

Expected: one delivered card. If Telegram counts emoji differently from the renderer, the card
is rejected as too long: note the lengths and report it, because the renderer's safety margin
must grow.

### HC-P4-3: bogus chat id error text (NOTIFY-06)

1. Stop the service. Set `NOTIFY_LEADS_CHAT_ID` to a valid-looking but unused marked id such as
   `-1009999999999`, start the service and produce one lead.
2. Read the journal or the terminal: the notifier logs one CRITICAL `destination unusable`
   line and pauses. If instead the send is retried as a transient error or rejected as a bad
   request, the classifier did not recognize the Bot API description.
3. Record the **HTTP status and the description** the Bot API returned (for example with
   `curl -sS "https://api.telegram.org/bot<token>/sendMessage" -d chat_id=-1009999999999 -d text=x`;
   do not paste the token anywhere else).
4. Add the lower-cased description fragment to `DESTINATION_400_FRAGMENTS` in
   `src/shaitan/notify/telegram.py` if it is not already matched, and add a test row.
5. Restore the correct id and restart.

Expected: a recognized destination error pauses delivery and never marks leads failed.

### HC-P4-4: flood of 40 leads in one niche plus one in another (NOTIFY-05)

1. In a monitored chat mapped to one niche post 40 distinct matching messages from several
   accounts (or replay them) within a minute; then post one matching message for a second niche.
2. Watch the sales group.

Expected: 5 individual cards (`NOTIFY_BURST_MAX_CARDS`) and then **one summary** for the first
niche instead of 35 further cards; the single lead of the other niche arrives as its own card
within seconds.

### HC-P4-5: Bot API outage recovery (NOTIFY-06)

1. With the service running, block `api.telegram.org` on the VPS for several minutes (for
   example with a temporary firewall rule; remove it afterwards).
2. Post two matching messages during the block.
3. Remove the block.

Expected: the log shows send failures with growing backoff while blocked, the leads exist in
the database with `tg_notified_at` empty, ingest keeps working, and after the block is removed
both cards are delivered, each once. No lead is lost.

### HC-P4-6: the real 429 rate (NOTIFY-06)

1. Produce a sustained load of about 20 messages per minute into the sales group (the flood of
   HC-P4-4 repeated for several minutes in several niches).
2. Count the 429 responses in the log (`grep -c` on the `retry after` or rate-limit lines).

Expected: a count of 429 responses to record. If there are any, lower `NOTIFY_CHAT_MAX_PER_MIN`
and repeat; the documented group limit is about 20 messages per minute and it is not guaranteed.

### HC-P4-7: a silent chat, its reminder and its recovery (OPS-03)

1. Pick a deliberately quiet monitored chat and set a short threshold:
   `uv run python -m shaitan.cli chats silence <chat> 120`. Restart the service.
2. Wait longer than the threshold plus one `HEARTBEAT_CHECK_INTERVAL_S`: expect one silence
   alert (`🔕 Чат «<title>» молчит ...`) in the admin chat.
3. Wait 24 hours (or accept a later check): expect one reminder, not one per check.
4. **Recovery, twice.** First post a text message from another account in that chat: expect the
   recovery notice and the alert row to be cleared. Let the chat go silent and alert again, then
   recover it a second time with a **media-only message or a sticker** from another account:
   it must also clear the alert (D-109).
5. Reset the threshold: `uv run python -m shaitan.cli chats silence <chat> default`.

Expected: one alert per silent episode, one reminder after 24 hours, and a recovery notice for
both a text message and a media-only message.

## 6. Exit codes

| Code | Meaning | What to do |
| ---- | ------- | ---------- |
| 0 | Clean stop (SIGTERM or Ctrl+C) | Nothing. |
| 2 | Configuration error, **including a destination chat that is also a monitored chat** | Read the printed message: it names the missing or invalid variable, or the offending ids. Fix `.env` or the allowlist. |
| 3 | The instance lock is held | Another service or `login.py` is running. Stop it first. |
| 4 | The session is not authorized | Stop the service and run `uv run python login.py` on the VPS, then restart. |
| 5 | A watched background task died: the worker, the notifier, the silence monitor, the digest or the watchdog (including a task that returned when it must not) | The log has `task failed name=<name> exc_type=<class> frames=...` or `task ended unexpectedly name=<name>`. The first fatal reason wins. Restart; report the log lines if it repeats. |
| 6 | The client was deaf: no successful state probe for `HEARTBEAT_DEAF_AFTER_S` | The watchdog sent a stop notice (best effort) to the admin chat. Restart; check the VPS network and the account's Active Sessions. |

Exit codes 5 and 6 both leave through the normal shutdown, so no lead is lost: an in-flight card
finishes and is marked before the database closes. **What restarts the service after exit code 5
or 6 is Phase 7 (systemd with `Restart=always`).** Until then you restart it by hand.

A Bot API failure, a paused notifier or a failing sender never stops ingest: leads keep being
recorded and are delivered when the destination works again.

## 7. Troubleshooting commands

The database is `<STATE_DIR>/shaitan.db` (`./var/shaitan.db` with the default `STATE_DIR`).
Without systemd the log is the terminal or the file you redirected it to; under systemd (Phase 7)
use `journalctl -u shaitan-bot -f`.

```bash
# Why are there no cards? Look for the paused-destination record and probe results.
grep -E "destination unusable|destination probe failed|destination recovered" <log file>
# or, under systemd: journalctl -u shaitan-bot | grep -E "destination (unusable|probe failed|recovered)"

# How many leads are not yet delivered to Telegram?
sqlite3 var/shaitan.db "SELECT count(*) FROM leads WHERE tg_notified_at IS NULL;"

# Which are they, oldest first, with their attempt counts?
sqlite3 var/shaitan.db "SELECT lead_id, created_at, tg_notify_attempts FROM leads WHERE tg_notified_at IS NULL ORDER BY created_at LIMIT 20;"

# Which chats currently have an open silence alert?
sqlite3 var/shaitan.db "SELECT chat_id, silent_since, alerted_at, last_reminded_at FROM silence_alerts;"
```

If `sqlite3` is not installed: `uv run python -c "import sqlite3; print(sqlite3.connect('var/shaitan.db').execute('SELECT count(*) FROM leads WHERE tg_notified_at IS NULL').fetchone())"`.

## 8. Known limits (stated plainly)

- **A marked duplicate card is possible (R-04-01).** If the process dies or a send times out
  between Telegram accepting a message and the service recording it, the lead is sent again and
  the repeat carries the marker `🔁 повторная отправка — возможен дубль`. This is accepted: a
  duplicate is preferred to a lost lead.
- **The burst window resets on restart.** A restart inside a burst can let up to
  `NOTIFY_BURST_MAX_CARDS` extra cards per niche through.
- **Silence alerts can arrive up to one check interval late** (`HEARTBEAT_CHECK_INTERVAL_S`).
- **Downtime longer than the threshold is not judged.** After a long outage the silence clock
  restarts from the service start, so a chat is not alerted for time the service was not
  watching.
- **Digest message counts may overcount by up to one hour** at the window edge: they come from
  hourly buckets (D-99).
- **Activity is broad (D-109, accepted).** Bot, forwarded or media-only traffic keeps a chat
  from being reported silent, and a reconnect replay of an old message counts as activity at the
  moment it arrives.
- **A digest whose delivery failed partway through a multi-part message is re-sent whole** on the
  next retry, so its first part can appear twice (D-108 residual).
- **A deaf client is detected by an active probe, not by silence.** A quiet account that still
  answers probes is never reported, however long it receives nothing.
- **Nothing here supervises the process.** Until Phase 7 a crash, an exit code 5 or 6, or a
  reboot leaves the service down until you start it again.
