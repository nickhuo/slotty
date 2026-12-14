# Slotty

A web chat that manages a [cal.com](https://cal.com) account in plain language. Type "find 30 min with Alex Thursday afternoon", tap one of the open times it offers, and confirm.

It can book, list ("what's on tomorrow?"), cancel, and reschedule meetings. Every change goes through a confirm card showing what, who, and when in your time zone; nothing is written to cal.com until you tap the card's button or type an explicit yes. If a request matches more than one meeting ("cancel my call with Alex"), Slotty shows each match as a button and you pick one.

## Setup

Requirements: [uv](https://docs.astral.sh/uv/), Docker, a cal.com API key, and an Anthropic API key.

```bash
uv sync
docker run -d --name slotty-pg -p 54329:5432 \
  -e POSTGRES_USER=slotty -e POSTGRES_PASSWORD=slotty -e POSTGRES_DB=slotty postgres:17-alpine
cp .env.example .env   # fill in the values
uv run uvicorn slotty.web:app --reload
```

Open http://localhost:8000.

| Variable | Required | Meaning |
| --- | --- | --- |
| `CAL_API_KEY` | yes | cal.com API key (Settings → Developer → API keys) |
| `CAL_EVENT_TYPE_ID` | yes | Event type used when the request doesn't name one |
| `USER_TIMEZONE` | no | IANA time zone, default `America/Los_Angeles` |
| `ANTHROPIC_API_KEY` | yes | Must be created inside a Console workspace |
| `DATABASE_URL` | yes | Postgres connection string |
| `SLOTTY_MODEL` | no | Default `claude-opus-5-5` |
| `SLOTTY_EFFORT` | no | Default `low` |

## Tests

```bash
uv run pytest                  # 81 tests, cal.com mocked
uv run pytest -m conversation  # 17 conversations against the real model
```

Both need the local Postgres container. The mocked tests cover time parsing, the cal.com client, the tools, and scripted multi-turn flows. The conversation tests fix "now" at Tue Dec 15, 2026, 10:00 AM Pacific and check that the model picks the right slot and time zone and never writes before confirmation.

## Design notes

- **The model parses, the server decides.** Claude (via the Claude Agent SDK) turns a message into tool arguments. Python code applies defaults, queries cal.com, ranks the 3 best open times, and builds the confirm card. No tool writes to cal.com; only a confirm tap does.
- **Only real availability.** Every offered time comes from `GET /slots`. The slot is checked again right before writing; if it was taken, Slotty offers the next 3.
- **Reschedule, not cancel and rebook.** Moves use cal.com's reschedule endpoint, so attendees don't get a cancellation.
- **Time zones.** Each turn gives the model the current time and a 14-day date table in the user's time zone. The server converts to UTC for every API call.
- **Results come from the API.** Success is shown only on a `2xx` response; cal.com's error message is shown as is.
- **API versions.** Each endpoint sends its own `cal-api-version`: `2026-05-01` for listing bookings, `2026-02-25` for create, cancel, and reschedule, `2024-09-04` for slots, `2026-06-12` for event types.

## Known limits

- Slotty sees cal.com bookings only, not events from connected Google or Outlook calendars.
- One user, one time zone, and no login: anyone who can reach the URL can act on the account.
- A length like "45 min" needs a matching event type; changing an existing meeting's length isn't supported.