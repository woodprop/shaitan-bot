# Shaitan Bot

## What This Is

Telegram userbot that monitors business-focused group chats (entrepreneur
communities, niche professional chats) and surfaces potential leads — people
writing about needs we can fulfil. When a message matches the lead ruleset, the
bot writes a lead card to Google Sheets and pushes a notification into our
internal Telegram chat so the sales team can react quickly.

Internal tool for one business. Not sold to external clients.

## Core Value

**Never miss a potential client mentioning their need in a chat we monitor.**
A matched message must reach the team within seconds, with enough context to
decide whether to reach out.

## Business Context

- **Customer**: Internal — our own sales/outreach team
- **Revenue model**: Enables outbound sales (indirect — leads convert to deals)
- **Success metric**: Qualified leads per week surfaced from monitored chats
- **Strategy notes**: Pilot for internal use; multi-tenant SaaS variant is out of scope for v1

## Requirements

### Validated

(None yet — ship to validate)

### Active

- [ ] Monitor 10–30 Telegram chats in real time via a userbot (MTProto) account
- [ ] Match incoming messages against a rule engine: keywords + stop-words + regex
- [ ] Support rule sets grouped by niche (e.g. "construction", "startups") mapped to chat groups
- [ ] Deduplicate leads by sender inside a 24-hour window
- [ ] Write each matched lead to Google Sheets with: TG contact (username, user_id, display name), raw message text + deep link to the source message, chat name + timestamp
- [ ] Send a lead card to our private Telegram chat on every new (non-dedup) match
- [ ] Mini admin interface via a Telegram bot for managing keywords, stop-words, chat list and niche mappings — no code edits for day-to-day tuning
- [ ] Run 24/7 on a VDSina Linux VPS as a resilient service (survive network blips, auto-restart on crash)

### Out of Scope

- VK, Discord, WhatsApp — Telegram only in v1 to keep scope tight
- Official bot-API mode — admins of target chats will not invite our bot; userbot is the only viable path
- LLM-based intent classification — v1 uses deterministic rules; LLM enrichment deferred to v2
- Multi-tenant / external customer access — internal tool only
- Outbound replies or auto-DM to leads — the bot only listens and reports; outreach is manual
- Historical backfill of pre-existing chat messages — only live stream matters for v1
- Vercel / serverless hosting — fundamentally incompatible with a persistent MTProto listener (established during questioning)

## Context

- **Platform constraint**: Telegram's regular Bot API cannot read group messages without admin rights, and target chat owners will not grant that. Hence userbot on MTProto (Telethon or Pyrogram), running under a dedicated personal account we create and warm up.
- **Risk profile**: Userbot accounts can be flagged for spam/bot-like behavior by Telegram. The bot is read-only (no messages sent into monitored chats) which keeps the risk low, but we still need human-like session hygiene (sensible start-up, no bursts of API calls, respect flood-wait).
- **Data destination**: Google Sheets is already used by the team, so no new tool to learn. Dedup state lives in a small local SQLite database on the VPS — not in Sheets.
- **Keyword rules in practice**: Business chats generate noise. A plain keyword list produces too many false positives ("ищу работу" in a freelance chat isn't our lead). Stop-words and regex proximity rules will carry most of the signal quality.

## Constraints

- **Tech stack**: Python 3.11+ with Telethon or Pyrogram for MTProto (final choice during Phase 1 planning). Google Sheets API via a service account. SQLite for local state. No heavyweight frameworks.
- **Hosting**: Linux VPS on vdsina.com. Deployment via Docker or systemd — the service must survive reboots.
- **Legal / ToS**: Userbot must be read-only in monitored chats. No auto-posting, no DMs, no scraping of private user data beyond what the chat exposes.
- **Budget**: Hobby scale — VPS cost only, no managed services.
- **Secrets**: Telegram API credentials and Sheets service-account JSON must stay out of the repo. `.env` + `.gitignore` discipline.

## Key Decisions

| Decision | Rationale | Outcome |
|----------|-----------|---------|
| Telegram only in v1 | Scope control; VK/Discord have different APIs and would double the engineering cost | — Pending |
| Userbot (MTProto), not Bot API | Bot API cannot read group messages without admin rights, which chat owners won't grant | — Pending |
| Deterministic rule engine (keywords + stop-words + regex), no LLM in v1 | Predictable, free to run, debuggable; LLM adds cost and latency without proven need | — Pending |
| Google Sheets as lead storage | Team already uses Sheets; zero onboarding; good enough for 10–30 chats | — Pending |
| Dedup by sender in a 24h window | One message per person is the valuable signal; repeats of the same intent should not re-notify | — Pending |
| Mini admin via Telegram bot | Team manages the bot from their phones; no separate web panel to build or host | — Pending |
| VPS, not serverless | MTProto needs a persistent listener; serverless (incl. Vercel) cannot host it | — Pending |

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase transition** (via `/gsd-transition`):
1. Requirements invalidated? → Move to Out of Scope with reason
2. Requirements validated? → Move to Validated with phase reference
3. New requirements emerged? → Add to Active
4. Decisions to log? → Add to Key Decisions
5. "What This Is" still accurate? → Update if drifted

**After each milestone** (via `/gsd-complete-milestone`):
1. Full review of all sections
2. Core Value check — still the right priority?
3. Audit Out of Scope — reasons still valid?
4. Update Context with current state

---
*Last updated: 2026-11-20 after initialization*
