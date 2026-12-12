import { fetchEventSource } from "https://esm.sh/@microsoft/fetch-event-source@2.0.1";
import { marked } from "https://esm.sh/marked@15.0.12";
import DOMPurify from "https://esm.sh/dompurify@3.2.6";

const STORAGE_KEY = "slotty.conversation";
const thread = document.querySelector("#thread");
const empty = document.querySelector("#empty");
const form = document.querySelector("#composer");
const input = document.querySelector("#input");
const sendButton = document.querySelector("#send");
const timezoneLabel = document.querySelector("#timezone");

let conversationId = localStorage.getItem(STORAGE_KEY) ?? startConversation();
let busy = false;

function startConversation() {
  const id = crypto.randomUUID();
  localStorage.setItem(STORAGE_KEY, id);
  return id;
}

function scrollToEnd() {
  window.scrollTo({ top: document.body.scrollHeight });
}

function append(element) {
  empty.hidden = true;
  thread.append(element);
  scrollToEnd();
  return element;
}

function userBubble(text) {
  const bubble = document.createElement("div");
  bubble.className = "message user";
  bubble.textContent = text;
  return append(bubble);
}

function assistantBubble() {
  const bubble = document.createElement("div");
  bubble.className = "message assistant";
  return append(bubble);
}

function renderMarkdown(bubble, text) {
  bubble.innerHTML = DOMPurify.sanitize(marked.parse(text.trim(), { breaks: true }));
}

function errorLine(text) {
  const line = document.createElement("p");
  line.className = "message error";
  line.textContent = text;
  return append(line);
}

function proposalCard(actionId, summary, isOpen) {
  const card = document.createElement("section");
  card.className = "card";
  card.dataset.actionId = actionId;
  card.setAttribute("aria-label", "Confirm this change");
  const label = document.createElement("p");
  label.className = "card-label";
  label.textContent = "Confirm";
  const text = document.createElement("p");
  text.className = "card-summary";
  text.textContent = summary;
  card.append(label, text);
  if (isOpen) {
    const actions = document.createElement("div");
    actions.className = "card-actions";
    const decline = document.createElement("button");
    decline.type = "button";
    decline.className = "decline";
    decline.textContent = "Cancel";
    const confirm = document.createElement("button");
    confirm.type = "button";
    confirm.className = "confirm";
    confirm.textContent = "Confirm";
    decline.addEventListener("click", () => send({ decision: "decline", action_id: actionId }));
    confirm.addEventListener("click", () => send({ decision: "confirm", action_id: actionId }));
    actions.append(decline, confirm);
    card.append(actions);
  }
  return append(card);
}

const RESULT_LABELS = { confirmed: "✓ Done", failed: "Didn't go through", declined: "Not confirmed. Nothing changed." };

function resolveCard(actionId, status, text) {
  const card = thread.querySelector(`.card[data-action-id="${actionId}"]`);
  if (!card) return;
  card.querySelector(".card-actions")?.remove();
  card.querySelector(".card-result")?.remove();
  const result = document.createElement("p");
  result.className = "card-result";
  result.dataset.status = status;
  result.textContent = status === "failed" ? `${RESULT_LABELS.failed}: ${text}` : RESULT_LABELS[status];
  card.append(result);
}

function setBusy(value) {
  busy = value;
  document.body.dataset.busy = String(value);
  input.disabled = false;
  sendButton.disabled = value || input.value.trim() === "";
  for (const button of thread.querySelectorAll(".card-actions button")) button.disabled = value;
}

async function send(turn) {
  if (busy) return;
  setBusy(true);
  if (turn.message) userBubble(turn.message);
  let bubble = null;
  let reply = "";
  let status = null;
  const clearStatus = () => {
    status?.remove();
    status = null;
  };
  try {
    await fetchEventSource("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: conversationId, ...turn }),
      openWhenHidden: true,
      async onopen(response) {
        if (!response.ok) throw new Error(`Slotty returned ${response.status}`);
      },
      onmessage(message) {
        const event = JSON.parse(message.data);
        switch (event.type) {
          case "status":
            status ??= append(Object.assign(document.createElement("p"), { className: "status" }));
            status.textContent = `${event.text}…`;
            thread.append(status);
            scrollToEnd();
            break;
          case "text":
            clearStatus();
            bubble ??= assistantBubble();
            reply += event.text;
            renderMarkdown(bubble, reply);
            scrollToEnd();
            break;
          case "proposal":
            clearStatus();
            proposalCard(event.action_id, event.text, true);
            break;
          case "outcome":
            resolveCard(event.action_id, event.status, event.text);
            break;
          case "error":
            clearStatus();
            errorLine(event.text);
            break;
        }
      },
      onclose() {},
      onerror(error) {
        throw error;
      },
    });
  } catch (error) {
    errorLine(`Couldn't reach Slotty. ${error.message ?? ""}`.trim());
  } finally {
    clearStatus();
    setBusy(false);
  }
}

async function loadHistory() {
  const response = await fetch(`/api/conversations/${conversationId}`);
  if (!response.ok) return;
  const history = await response.json();
  const zoneName = new Intl.DateTimeFormat("en-US", { timeZone: history.timezone, timeZoneName: "long" })
    .formatToParts(new Date())
    .find((part) => part.type === "timeZoneName")?.value;
  timezoneLabel.textContent = `Times in ${zoneName ?? history.timezone}`;
  for (const message of history.messages) {
    switch (message.role) {
      case "user":
        userBubble(message.body.text);
        break;
      case "assistant":
        renderMarkdown(assistantBubble(), message.body.text);
        break;
      case "proposal":
        proposalCard(message.body.action_id, message.body.text, message.body.action_id === history.open_action_id);
        break;
      case "outcome":
        resolveCard(message.body.action_id, message.body.status, message.body.text);
        break;
    }
  }
  for (const card of thread.querySelectorAll(".card")) {
    if (!card.querySelector(".card-actions, .card-result")) resolveCard(card.dataset.actionId, "declined", "");
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const message = input.value.trim();
  if (!message || busy) return;
  input.value = "";
  send({ message });
});

input.addEventListener("input", () => setBusy(busy));

input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
});

for (const suggestion of document.querySelectorAll(".suggestion")) {
  suggestion.addEventListener("click", () => send({ message: suggestion.textContent }));
}

document.querySelector("#new-chat").addEventListener("click", () => {
  if (busy) return;
  conversationId = startConversation();
  for (const element of [...thread.children]) if (element !== empty) element.remove();
  empty.hidden = false;
  input.focus();
});

loadHistory();
input.focus();
