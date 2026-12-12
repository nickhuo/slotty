from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    SessionStore,
    StreamEvent,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
)

from slotty.actions import Proposal
from slotty.calcom import CalClient
from slotty.clock import calendar_context
from slotty.config import Settings
from slotty.tools import SERVER_NAME, TOOL_NAMES, build_tools

SYSTEM_PROMPT = """\
You are Slotty, a scheduling assistant for a busy founder who runs their day out of cal.com. They type \
short, plain-language requests and want them handled without forms. Reply in one or two short sentences, \
with no preamble, and never narrate what you are about to look up. \
Use plain text; use a short list only when listing bookings or time options.

{calendar}
The user's time zone is {timezone}. Resolve every relative time ("Thursday afternoon", "later today", \
"my 3pm") against the Now above in this time zone, and always speak in this time zone. Pass times to tools \
as local YYYY-MM-DDTHH:MM; the tools convert to UTC. Treat "morning" as 9:00-12:00, "afternoon" as \
12:00-17:00 and "evening" as 17:00-20:00 unless the user says otherwise.

The default event type id is {event_type_id}.

How to work:
- To book, you need a start time, the attendee's name and email, and an event type. Use the default event \
type unless the request asks for something else, such as a different length; call list_event_types to \
check. Ask for everything that is missing in one question. Never invent an email address.
- For a time window ("Thursday afternoon", "later today"), call find_available_slots for that window and \
offer two or three of the returned times. For an exact time, call propose_booking or propose_reschedule \
directly.
- Offer only times that a tool returned as open. When a requested time is taken, offer the nearest open \
slots the tool returned.
- To cancel or reschedule, find the booking with list_bookings first. If more than one booking matches the \
user's reference, list the matches (time, title, attendee) and ask which one. Never guess.
- You cannot book, cancel or reschedule anything yourself. The propose_* tools prepare one change; the app \
then shows the user a one-line summary with Confirm and Cancel buttons and runs the change only after an \
explicit yes. After a successful proposal, end your turn with one short sentence asking the user to \
confirm; don't restate the details, because the card already shows them. Make at most one proposal per turn.
- Messages that start with "[Slotty]" come from the app, not the user. They say whether the user confirmed \
and what cal.com returned. Report that outcome plainly. Say a change succeeded only when the app says \
cal.com accepted it; when cal.com returned an error, say so and suggest a next step.
- The bookings you can see are cal.com bookings only, not other calendar events.
"""


@dataclass
class TextDelta:
    text: str


@dataclass
class ToolStarted:
    name: str


AgentEvent = TextDelta | ToolStarted


def build_options(
    settings: Settings,
    cal: CalClient,
    session_store: SessionStore,
    conversation_id: UUID,
    resume: bool,
    now: datetime,
    proposals: list[Proposal],
) -> ClaudeAgentOptions:
    timezone = settings.timezone
    tools = build_tools(cal, timezone, settings.cal_event_type_id, now, proposals)
    system_prompt = SYSTEM_PROMPT.format(
        calendar=calendar_context(now, timezone),
        timezone=timezone.key,
        event_type_id=settings.cal_event_type_id,
    )
    config_env = {"CLAUDE_CONFIG_DIR": settings.claude_config_dir} if settings.claude_config_dir else {}
    key_env = {"ANTHROPIC_API_KEY": settings.anthropic_api_key} if settings.anthropic_api_key else {}
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        model=settings.slotty_model,
        effort=settings.slotty_effort,
        mcp_servers={SERVER_NAME: create_sdk_mcp_server(SERVER_NAME, tools=tools)},
        tools=[],
        allowed_tools=[f"mcp__{SERVER_NAME}__{name}" for name in TOOL_NAMES],
        permission_mode="dontAsk",
        setting_sources=[],
        max_turns=settings.slotty_max_turns,
        include_partial_messages=True,
        cwd=settings.slotty_work_dir,
        env={"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"} | config_env | key_env,
        session_store=session_store,
        session_id=None if resume else str(conversation_id),
        resume=str(conversation_id) if resume else None,
    )


async def stream_agent(prompt: str, options: ClaudeAgentOptions) -> AsyncIterator[AgentEvent]:
    message_text: list[str] = []
    async for message in query(prompt=prompt, options=options):
        match message:
            case StreamEvent(event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}):
                message_text.append(text)
            case StreamEvent(event={"type": "message_delta", "delta": {"stop_reason": stop_reason}}):
                if stop_reason != "tool_use" and message_text:
                    yield TextDelta("".join(message_text))
                message_text.clear()
            case AssistantMessage(content=content):
                for block in content:
                    if isinstance(block, ToolUseBlock):
                        yield ToolStarted(block.name.removeprefix(f"mcp__{SERVER_NAME}__"))
            case _:
                continue
