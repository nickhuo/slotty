# Slotty

A chat assistant that manages a [cal.com](https://cal.com) account in plain language. Type "book a 30-min intro with a candidate Thursday afternoon", "what's on my calendar tomorrow?", "move my 3pm to later today", or "cancel my call with Alex", and Slotty handles it.

Slotty can:

- Book a new event: it asks for anything missing (time, attendee name and email, event type), checks real availability, then books.
- List bookings for a day or a range ("tomorrow", "this week").
- Cancel a booking.
- Reschedule a booking.

Nothing changes in cal.com until you confirm. Every booking, cancellation, or reschedule is shown as a one-line summary in your time zone with **Confirm** and **Cancel** buttons. Typing an explicit "yes" also confirms.

> Slotty sees cal.com bookings only. Slotty doesn't see events that live only in a connected Google or Outlook calendar.

## Stack

| Layer | Choice |
| --- | --- |
| Backend | Python 3.13, FastAPI with native Server-Sent Events, managed with `uv` |
| Agent | [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview) (`claude-agent-sdk`) with cal.com tools as an in-process MCP server; Claude Code's built-in tools are disabled |
| Model | `claude-opus-5-5` at `low` effort by default (configurable) |
| Storage | Postgres via `asyncpg`: agent transcripts (an SDK `SessionStore`), conversations, pending actions, chat history |
| Frontend | One static HTML/CSS/JS page, no build step |
| Hosting | Vercel (FastAPI zero-config) with Neon Postgres |

## Setup

Requirements: [uv](https://docs.astral.sh/uv/), Docker (for local Postgres), a cal.com account and API key, and an Anthropic API key.

```bash
uv sync
docker run -d --name slotty-pg -p 54329:5432 \
  -e POSTGRES_USER=slotty -e POSTGRES_PASSWORD=slotty -e POSTGRES_DB=slotty postgres:17-alpine
cp .env.example .env   # then fill in the values
uv run uvicorn slotty.web:app --reload
```

Open http://localhost:8000. Tables are created on startup.

### Environment variables

| Variable | Required | Default | Meaning |
| --- | --- | --- | --- |
| `CAL_API_KEY` | yes | | cal.com API key (Settings → Developer → API keys) |
| `CAL_EVENT_TYPE_ID` | yes | | Event type used when the request doesn't name one |
| `USER_TIMEZONE` | no | `America/Los_Angeles` | IANA time zone that relative times are resolved in |
| `ANTHROPIC_API_KEY` | yes | | Passed to the Agent SDK's Claude Code subprocess. Use a key created inside a Console workspace; a key that isn't scoped to a workspace gets HTTP 400 |
| `DATABASE_URL` | yes | | Postgres connection string |
| `SLOTTY_MODEL` | no | `claude-opus-5-5` | Claude model id |
| `SLOTTY_EFFORT` | no | `low` | `low`, `medium`, `high`, `xhigh`, or `max` |
| `SLOTTY_MAX_TURNS` | no | `12` | Cap on agent steps per message |
| `SLOTTY_WORK_DIR` | no | `/tmp/slotty` | Working directory for the agent subprocess (must be the same on every host) |
| `CLAUDE_CONFIG_DIR` | no | | Set to `/tmp/claude` on hosts where only `/tmp` is writable, such as Vercel |
| `CAL_API_BASE_URL` | no | `https://api.cal.com/v2` | |

### Deploy to Vercel

1. `vercel link`, then add a Postgres database from the Vercel Marketplace (Neon). It sets `DATABASE_URL`.
2. Add the other variables with `vercel env add`, including `CLAUDE_CONFIG_DIR=/tmp/claude`.
3. `vercel deploy --prod`.

Vercel finds the app through `[tool.vercel] entrypoint = "slotty.web:app"` in `pyproject.toml`. `vercel.json` raises the function timeout to 120 seconds and keeps tests out of the bundle. `app.mount("/", StaticFiles(...))` is served from Vercel's CDN.

## Tests

```bash
uv run pytest                      # 61 unit tests: time handling, cal.com client, tools, confirmation gate, session store
uv run pytest -m conversation      # 20 scripted conversations against the real model
```

The unit tests mock cal.com with [respx](https://lundberg.github.io/respx/) and an in-memory fake (`tests/fake_cal.py`) that serves bookings, slots, and event types. They need the local Postgres container. The session store also passes the Agent SDK's own `run_session_store_conformance` suite.

The conversation tests run real Claude turns against the same fake cal.com, with "now" fixed at Tuesday, December 15, 2026, 10:00 AM Pacific. They check which cal.com calls were made, their UTC times and time zones, that nothing is written before an explicit yes, that ambiguous references ("my 3pm", "my call with Alex") get a question back, and that API errors are reported plainly. They need Claude credentials: `ANTHROPIC_API_KEY`, or a local Claude Code login.

## Design notes

**The model proposes; the server executes.** The agent has read tools (`list_bookings`, `list_event_types`, `find_available_slots`) and three proposal tools (`propose_booking`, `propose_cancellation`, `propose_reschedule`). It has no tool that changes cal.com. A proposal tool validates the request against cal.com (the slot is open, the booking exists and is active) and stores a pending action with a summary the code writes, not the model. The server runs the action only when the next message is a Confirm click or an explicit yes ("yes", "go ahead", "confirm", and similar; "yes but at 3" is not a yes). Any other reply discards the proposal and passes the reply to the model. The rule therefore holds even if the model misbehaves, and the summary always matches what will be sent.

**Results come from the API, not the model.** After a confirmed action, the server sends the model a message with the cal.com result, and the UI shows a success or failure marker from the HTTP status. A non-2xx response raises `CalApiError` with cal.com's message, which is shown as is.

**Time.** Every turn, the system prompt gets the current time in the user's time zone plus a 14-day table of dates and weekdays, so "Thursday afternoon" resolves to a concrete date without weekday arithmetic. Tools take local `YYYY-MM-DDTHH:MM` strings. `slotty/clock.py` attaches the user's `ZoneInfo` (DST-aware) and converts to UTC (`...Z`) for every cal.com call. Summaries and lists are formatted back in the user's time zone.

**Availability.** Only times returned by `GET /slots` are offered or proposed. If a requested time isn't open, the tool fetches slots from two days before to three days after it and returns the three nearest, which the model offers. Rescheduling passes `bookingUidToReschedule` so the booking's current slot counts as free.

**API versions.** Each endpoint sends its own `cal-api-version` header: `2026-05-01` for listing bookings (cursor paging, followed to the end), `2026-02-25` for getting, creating, cancelling, and rescheduling, `2024-09-04` for slots, and `2026-06-12` for event types.

**Why the Agent SDK, and how it runs on serverless.** The SDK provides the agent loop, tool calling, streaming, and session resume. It runs Claude Code as a subprocess that writes transcripts to local disk, which serverless functions don't keep between requests. A Postgres `SessionStore` (adapted from Anthropic's reference adapter) mirrors each transcript, and every request resumes the conversation from it. The conversation id is also the agent session id.

**Streaming.** `POST /api/chat` streams Server-Sent Events: tool status ("Checking availability…"), the reply, proposal cards, and outcomes. Text the model writes before a tool call is dropped so status narration doesn't reach the user; the final reply arrives as one piece. Messages, proposals, and outcomes are saved even if the browser disconnects mid-reply.

**UI.** One column with system fonts, Apple's semantic colors in light and dark mode, translucent bars, and 44-point touch targets. Motion is limited to short entrances and press feedback, and is reduced when the OS asks for reduced motion. Suggested prompts fill the empty state. The conversation id is kept in `localStorage`, and the "+" button starts a new conversation.

## Known limits

- Only cal.com bookings are visible, not events from connected calendars.
- There is no login: anyone who can reach the URL can act on the configured cal.com account. Put the deployment behind Vercel Deployment Protection or another gateway.
- One user and one time zone, set by `USER_TIMEZONE`.
- Seated, recurring, and team event types aren't handled specially. Slotty cancels or moves one booking at a time.
- New bookings use the attendee time zone the user states, or the host's time zone if none is given.
- Each message starts a Claude Code subprocess (about 1–2 seconds of overhead), and the bundled binary makes the deployment about 300 MB.
- The final reply isn't streamed token by token (see Streaming above).
- Conversation tests call the real model, so they cost tokens and may vary slightly between runs.
