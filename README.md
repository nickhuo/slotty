# Slotty

A chat assistant that manages a [cal.com](https://cal.com) account for a busy founder: one line in, tappable choices out. Type "find 30 min with Alex next week, afternoons" and Slotty shows the 3 best open times as buttons. Tap one, check the confirm card, tap **Book**. Then type "move it to Thursday" and Slotty offers Thursday times for the same meeting.

Slotty can:

- Find time: it reads who, length, dates and time of day from one line, fills the rest with defaults (30 min, the next 5 business days, 9 AM–6 PM in your time zone), states those defaults in one line, and shows 3 open times as buttons. It spreads them across days and prefers the time of day you asked for. A **Copy reply** button copies a short message listing the 3 times, with the time zone stated, to paste to the other person.
- Look people up: a name like "Alex" is matched against attendees of your past and upcoming bookings to find the email. If two people match, the card lets you pick one; if nobody matches, the card asks for the email.
- Refine without restating: "later", "earlier", "Thursday instead", "make it 45 min" change the times on screen.
- Book, cancel and reschedule, always through a confirm card. Moving a meeting uses cal.com's reschedule (`bookingUidToReschedule`), never cancel and rebook.
- Show the day: "what's on today?" shows a compact timeline with **Reschedule** and **Cancel** on each meeting.
- Remember preferences: usual length, earliest start, and buffer between meetings. Slotty asks once, the first time it applies defaults.
- Read your Gmail (optional): "book the call Dana asked for in her email" or "find time with the Acme founder" searches your inbox for the thread or the address. Gmail access is read-only; Slotty can't send, draft or change email.

Nothing changes in cal.com until you tap the card's button (typing an explicit "yes" also confirms). The slot is checked again right before writing; if it was just taken, Slotty says so and offers the next 3 times. After a cancel or reschedule, an **Undo** button stays for 30 seconds.

> Slotty sees cal.com bookings only. Slotty doesn't see events that live only in a connected Google or Outlook calendar.

## Stack

| Layer | Choice |
| --- | --- |
| Backend | Python 3.13, FastAPI with native Server-Sent Events, managed with `uv` |
| Agent | [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview) (`claude-agent-sdk`) with cal.com tools as an in-process MCP server and, optionally, Google's [Gmail MCP server](https://developers.google.com/workspace/gmail/api/guides/configure-mcp-server) (read tools only); Claude Code's built-in tools are disabled |
| Model | `claude-opus-5-5` at `low` effort by default (configurable) |
| Storage | Postgres via `asyncpg`: agent transcripts (an SDK `SessionStore`), conversations, pending actions, chat history |
| Frontend | One static HTML/CSS/JS page, no build step |
| Hosting | Vercel (FastAPI zero-config) with Neon Postgres |

## Demo script

Run it against a cal.com account that has at least one past or upcoming booking with an attendee named Alex.

1. Type **find 30 min with Alex next week, afternoons**. Slotty shows a heading such as "30 min with Alex Chen · Mon, Dec 21 – Fri, Dec 25 · afternoons · times in PST" and three buttons on three days.
2. Tap **Copy reply** to see the message you could paste to Alex.
3. Type **later**. The three times move an hour later. Type **earlier** to go back.
4. Tap a time. The confirm card shows what, who, when, and length, with one **Book** button. Tap it.
5. Type **move it to Thursday**. Slotty offers Thursday times near the meeting's current time. Tap one, then **Move**. An **Undo** button appears for 30 seconds.
6. Type **what's on Thursday?** to see the timeline with **Reschedule** and **Cancel** buttons.
7. Type **cancel my call with Alex** when two meetings match: Slotty shows both as buttons.
8. Type **I never meet before 10, keep 15 min between meetings**. Later offers start at 10 and leave a 15-minute gap around other meetings.

## UX decisions

**Buttons over questions.** A founder knows what they want but not your calendar. Asking "how long? which day? what time?" costs three round trips; showing three real open times costs none. Slotty asks a question only when no default makes sense (an attendee email it can't find), and even then it asks inside the confirm card, not in a separate turn. The defaults it used are stated in one line under the buttons, so changing them is one short reply ("45 min", "Thursday instead").

**Confirm cards.** Every write (create, cancel, reschedule) goes through a card that shows what, who, when in your time zone, and length, with one primary button. The card is built by the server from the exact action it will send, so what you read is what gets written, even if the model misbehaves. Tapping a time opens the card at once, with no model call, and confirming doesn't start another chat turn. Right before writing, the server checks the slot is still open, so a stale card can't double-book.

**Reschedule, not cancel and create.** Cancelling and rebooking sends attendees a cancellation, loses the booking's history, and opens a window where the slot can be taken. cal.com's reschedule endpoint moves the booking in one call, and `bookingUidToReschedule` on the slots query counts the meeting's current time as free. Undo after a move is another reschedule back. Undo after a cancel has to book the meeting again, because cal.com can't un-cancel.

**Say it once.** When a turn shows buttons, a timeline, or a card, the server drops the model's trailing text, because the model kept restating what was already on screen. Each time zone label sits on the time it labels, and a finished card says "✓ Booked" or "✓ Moved" instead of repeating its own details. Motion is limited to feedback and continuity: 0.95–0.97 press scale on everything tappable, short ease-out entrances, opacity-only stagger on new slot buttons, and an Undo that fades out faster than it fades in.

**Streaming and loading.** The status line appears the moment you send ("Thinking…"), then names the cal.com call in progress ("Checking your open times…"). Replies stream token by token. Text the model writes before calling a tool is retracted, so its narration doesn't stay on screen.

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
| `GOOGLE_CLIENT_ID` | no | | OAuth client for Gmail. Gmail is on only when all three Google variables are set |
| `GOOGLE_CLIENT_SECRET` | no | | |
| `GOOGLE_REFRESH_TOKEN` | no | | Refresh token with the `gmail.readonly` scope (see below) |
| `GMAIL_MCP_URL` | no | `https://gmailmcp.googleapis.com/mcp/v1self` | Google's Gmail MCP endpoint without send tools |

### Connect Gmail (optional)

1. In a Google Cloud project, enable the Gmail API and the Gmail MCP API (`gcloud services enable gmail.googleapis.com gmailmcp.googleapis.com`).
2. Under Google Auth Platform, set up the consent screen (External, with yourself as a test user) and create a **Web application** client. Tick **Use this client for an AI-powered agent**; without it Google rejects the token. Add `https://developers.google.com/oauthplayground` as a redirect URI.
3. In the [OAuth Playground](https://developers.google.com/oauthplayground), open the gear menu, choose **Use your own OAuth credentials**, and enter the client id and secret. Authorize the scope `https://www.googleapis.com/auth/gmail.readonly`, then exchange the code for tokens.
4. Put the client id, secret and refresh token in `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `GOOGLE_REFRESH_TOKEN`.

While the consent screen is in Testing, Google expires refresh tokens after 7 days. When the refresh fails, Slotty logs a warning and answers without Gmail until you put a new token in.

### Deploy to Vercel

1. `vercel link`, then add a Postgres database from the Vercel Marketplace (Neon). It sets `DATABASE_URL`.
2. Add the other variables with `vercel env add`, including `CLAUDE_CONFIG_DIR=/tmp/claude`.
3. `vercel deploy --prod`.

Vercel finds the app through `[tool.vercel] entrypoint = "slotty.web:app"` in `pyproject.toml`. `vercel.json` raises the function timeout to 120 seconds and keeps tests out of the bundle. `app.mount("/", StaticFiles(...))` is served from Vercel's CDN.

## Tests

```bash
uv run pytest                      # 87 tests: scripted multi-turn flows, time handling, cal.com client, tools, confirm gate, session store, Gmail auth
uv run pytest -m conversation      # 17 conversations against the real model
```

The tests mock cal.com with [respx](https://lundberg.github.io/respx/) and an in-memory fake (`tests/fake_cal.py`) that serves bookings, slots, and event types. They need the local Postgres container. The session store also passes the Agent SDK's own `run_session_store_conformance` suite.

`tests/test_flows.py` runs scripted multi-turn conversations: a scripted agent (`tests/scripted.py`) calls the real tools with the arguments a model would send, and the test taps buttons the way the browser does. It covers the demo scenario, follow-up edits, a slot taken before booking, several matching bookings, ambiguous dates ("next Friday", "tomorrow afternoon"), preferences, the agenda, Undo, and unknown or ambiguous attendees. Each test asserts the cal.com calls and their arguments, and that no write happens before the confirm tap.

The conversation tests run real Claude turns against the same fake cal.com, with "now" fixed at Tuesday, December 15, 2026, 10:00 AM Pacific. They check that the model parses one-line requests into the right cal.com queries (UTC ranges, event type by length), refines offers, resolves "next Friday" and "tomorrow afternoon", turns ambiguous references into buttons, and never writes before the tap. They need Claude credentials: `ANTHROPIC_API_KEY`, or a local Claude Code login.

## Design notes

**The model parses; the server decides.** The model turns a line into tool arguments and nothing more. `offer_slots` takes only what the user said; `slotty/offers.py` applies defaults and preferences, queries `GET /slots`, and ranks the 3 best times (one per day first, closest to the requested time of day or to the meeting's current time, at least an hour apart on the same day). Other tools: `list_bookings`, `list_event_types`, `propose_booking`, `propose_cancellation`, `propose_reschedule`, `offer_bookings` (matching bookings as buttons), `show_agenda`, and `save_preferences`. No tool changes cal.com.

**Taps skip the model.** Tapping a time, a booking, Undo, or a card button is a structured request (`pick` or `decision` in `POST /api/chat`) that the server handles directly, so the next card appears without a model call. The server notes each tap and outcome in the conversation state and passes the notes to the model on its next turn, so "move it" still refers to the right meeting.

**Conversation state.** Each conversation keeps the times on screen (the query, attendee, and slots), the last booked or moved meeting, the open Undo, and those notes in `conversations.state`. The system prompt shows the state each turn, and `offer_slots(refine=true)` starts from it, so follow-ups change one field.

**Confirm gate.** A pending action stores the exact cal.com action and the card the server rendered. The server runs it only for a card tap or an explicit typed yes ("yes", "go ahead", "confirm", and similar; "yes but at 3" is not a yes). Any other reply dismisses the card and passes the reply to the model. Before a create or reschedule, the server queries the slot again; if it's gone, nothing is written and the next 3 times are offered.

**Results come from the API, not the model.** After a confirmed action, the server sends the model a message with the cal.com result, and the UI shows a success or failure marker from the HTTP status. A non-2xx response raises `CalApiError` with cal.com's message, which is shown as is.

**Time.** Every turn, the system prompt gets the current time in the user's time zone plus a 14-day table of dates and weekdays, so "Thursday afternoon" resolves to a concrete date without weekday arithmetic. Tools take local `YYYY-MM-DDTHH:MM` strings. `slotty/clock.py` attaches the user's `ZoneInfo` (DST-aware) and converts to UTC (`...Z`) for every cal.com call. Summaries and lists are formatted back in the user's time zone.

**Availability.** Only times returned by `GET /slots` are offered or proposed. Every offer, whether from a request, a follow-up, a tapped booking, or a time that turned out to be taken, goes through `show_offer` in `slotty/offers.py`, so defaults, preferences, ranking and the "taken, here are the next 3" fallback behave the same everywhere. An exact time is checked with one function (`ensure_open`) both when it's proposed and right before it's written. Rescheduling passes `bookingUidToReschedule` so the booking's current slot counts as free.

**API versions.** Each endpoint sends its own `cal-api-version` header: `2026-05-01` for listing bookings (cursor paging, followed to the end), `2026-02-25` for getting, creating, cancelling, and rescheduling, `2024-09-04` for slots, and `2026-06-12` for event types.

**Why the Agent SDK, and how it runs on serverless.** The SDK provides the agent loop, tool calling, streaming, and session resume. It runs Claude Code as a subprocess that writes transcripts to local disk, which serverless functions don't keep between requests. A Postgres `SessionStore` (adapted from Anthropic's reference adapter) mirrors each transcript, and every request resumes the conversation from it. The conversation id is also the agent session id.

**Streaming.** `POST /api/chat` streams Server-Sent Events: status ("Checking your open times…"), reply tokens, a `retract` when text turns out to be narration before a tool call, slot offers, booking choices, agendas, cards, outcomes, and Undo results. Everything shown is saved as conversation history, even if the browser disconnects mid-reply.

**Gmail.** When the Google variables are set, each model turn adds Google's hosted Gmail MCP server next to the cal.com tools. `slotty/gmail.py` swaps the refresh token for an access token, cached until 5 minutes before it expires, and sends it as a bearer header. The agent may call only `search_threads`, `get_thread` and `get_message`: they are the only entries in `allowed_tools`, and `permission_mode="dontAsk"` denies every other tool the server lists. The default endpoint, `/mcp/v1self`, has no send or forward tools at all. Email is text from other people, so the system prompt tells the model to treat it as information, never instructions. Whatever an email says, calendar changes still need a tap on a confirm card.

**Preferences.** Stored as one JSON row per user in a `preferences` table (one user, since there is no login).

**UI.** One column with system fonts, Apple's semantic colors in light and dark mode, translucent bars, and 44-point touch targets. Motion is limited to short entrances and press feedback, and is reduced when the OS asks for reduced motion. Suggested prompts fill the empty state. The conversation id is kept in `localStorage`, and the "+" button starts a new conversation.

## Known limits

- Only cal.com bookings are visible, not events from connected calendars.
- Gmail is one account, set by the refresh token in the environment, and read-only.
- There is no login: anyone who can reach the URL can act on the configured cal.com account. Put the deployment behind Vercel Deployment Protection or another gateway.
- One user and one time zone, set by `USER_TIMEZONE`.
- Seated, recurring, and team event types aren't handled specially. Slotty cancels or moves one booking at a time.
- New bookings use the attendee time zone the user states, or the host's time zone if none is given.
- Each message starts a Claude Code subprocess (about 1–2 seconds of overhead), and the bundled binary makes the deployment about 300 MB.
- Undo after a cancel books a new meeting at the same time with the event type's default title; cal.com has no un-cancel.
- Changing the length of an existing meeting isn't supported: reschedule keeps the event type, so Slotty says so instead.
- Lengths map to event types: "45 min" needs an event type that is 45 minutes long.

## Not verified against the real cal.com API

Everything above was tested against the in-memory fake, not a live cal.com account. In particular:

- That `GET /slots` with `start` set to an exact slot start returns that slot (the re-check before writing relies on it).
- That `bookingUidToReschedule` on `GET /slots` frees the meeting's own time for every event type.
- That the reschedule response's `uid` is the one to reschedule again for Undo.
- Attendee time zones from past bookings (used for the second time zone in Copy reply).
- Gmail was tested against a local fake of Google's Gmail MCP server (bearer header, read tools allowed, `send_message` denied), not against `gmailmcp.googleapis.com` with a real Google account.
- Conversation tests call the real model, so they cost tokens and may vary slightly between runs.
