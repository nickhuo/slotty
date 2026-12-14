import { fetchEventSource } from "https://esm.sh/@microsoft/fetch-event-source@2.0.1";
import { marked } from "https://esm.sh/marked@15.0.12";
import DOMPurify from "https://esm.sh/dompurify@3.2.6";

const STORAGE_KEY = "slotty.conversation";
const EMAIL_PATTERN = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
const thread = document.querySelector("#thread");
const empty = document.querySelector("#empty");
const form = document.querySelector("#composer");
const input = document.querySelector("#input");
const sendButton = document.querySelector("#send");
const timezoneLabel = document.querySelector("#timezone");
const connectError = document.querySelector("#connect-error");
const pickError = document.querySelector("#pick-error");
const eventTypeList = document.querySelector("#event-types");
const signOutButton = document.querySelector("#sign-out");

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

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(className, text, onClick) {
  const node = element("button", className, text);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

function append(node) {
  empty.hidden = true;
  thread.append(node);
  scrollToEnd();
  return node;
}

function userBubble(text) {
  return append(element("div", "message user", text));
}

function assistantBubble() {
  return append(element("div", "message assistant"));
}

function renderMarkdown(bubble, text) {
  bubble.innerHTML = DOMPurify.sanitize(marked.parse(text.trim(), { breaks: true }));
}

function errorLine(text) {
  return append(element("p", "message error", text));
}

const CARD_LABELS = { book: "New meeting", cancel: "Cancel meeting", reschedule: "Move meeting" };

function fact(list, term, value) {
  if (!value) return;
  const row = element("div");
  row.append(element("dt", "", term), element("dd", "", value));
  list.append(row);
}

function attendeePicker(card, options, onChange) {
  const picker = element("div", "attendee");
  const name = Object.assign(element("input"), { type: "text", placeholder: "Name", autocomplete: "off" });
  const email = Object.assign(element("input"), { type: "email", placeholder: "Email", autocomplete: "off" });
  name.setAttribute("aria-label", "Attendee name");
  email.setAttribute("aria-label", "Attendee email");
  if (options.length) {
    const chips = element("div", "chips");
    for (const person of options) {
      const chip = button("chip", person.name, () => {
        for (const other of chips.children) other.setAttribute("aria-pressed", String(other === chip));
        name.value = person.name;
        email.value = person.email;
        onChange();
      });
      chip.title = person.email;
      chip.setAttribute("aria-pressed", "false");
      chips.append(chip);
    }
    picker.append(element("p", "picker-label", "Which one?"), chips);
  } else {
    picker.append(element("p", "picker-label", "Who is it with?"));
  }
  const fields = element("div", "fields");
  fields.append(name, email);
  picker.append(fields);
  for (const field of [name, email]) field.addEventListener("input", onChange);
  card.attendee = () => ({ name: name.value.trim(), email: email.value.trim() });
  return picker;
}

function proposalCard(actionId, card, isOpen) {
  const section = element("section", "card");
  section.dataset.actionId = actionId;
  section.dataset.kind = card.kind;
  section.setAttribute("aria-label", "Confirm this change");
  section.append(element("p", "card-label", CARD_LABELS[card.kind]), element("p", "card-title", card.title));
  const facts = element("dl", "card-facts");
  fact(facts, "With", card.who);
  fact(facts, "When", card.when);
  fact(facts, "Was", card.previous);
  fact(facts, "Length", `${card.duration_minutes} min`);
  section.append(facts);
  if (isOpen) {
    const primary = button(card.kind === "cancel" ? "confirm destructive" : "confirm", card.button, () =>
      send({ decision: "confirm", action_id: actionId, ...(card.needs_attendee ? { attendee: section.attendee() } : {}) }),
    );
    if (card.needs_attendee) {
      const update = () => (primary.disabled = busy || !EMAIL_PATTERN.test(section.attendee().email));
      section.append(attendeePicker(section, card.attendee_options, update));
      section.validate = update;
    }
    const actions = element("div", "card-actions");
    actions.append(primary, button("link", "Not now", () => send({ decision: "decline", action_id: actionId })));
    section.append(actions);
    section.validate?.();
  }
  return append(section);
}

const DONE_LABELS = { book: "✓ Booked", cancel: "✓ Cancelled", reschedule: "✓ Moved" };

function cardResult(card, status, text) {
  card.querySelector(".card-result")?.remove();
  const result = element("p", "card-result");
  result.dataset.status = status;
  result.textContent =
    status === "confirmed"
      ? DONE_LABELS[card.dataset.kind] ?? "✓ Done"
      : status === "failed"
        ? `Didn't go through: ${text}`
        : "Not now. Nothing changed.";
  if (status === "confirmed") result.title = text;
  card.append(result);
  return result;
}

function undoButton(card, undo) {
  const remaining = new Date(undo.expires_at).getTime() - Date.now();
  if (remaining <= 0) return;
  const control = button("undo", undo.label, () => send({ pick: { kind: "undo", undo_id: undo.undo_id } }));
  card.append(control);
  setTimeout(() => {
    control.classList.add("leaving");
    control.disabled = true;
    control.addEventListener("transitionend", () => control.remove(), { once: true });
  }, remaining);
}

function resolveCard(actionId, status, text, undo, undoOpen) {
  const card = thread.querySelector(`.card[data-action-id="${actionId}"]`);
  if (!card) return;
  card.querySelector(".card-actions")?.remove();
  card.querySelector(".attendee")?.remove();
  cardResult(card, status, text);
  if (undo && undoOpen) undoButton(card, undo);
}

function undone(actionId, status, text) {
  const card = thread.querySelector(`.card[data-action-id="${actionId}"]`);
  if (!card) return;
  card.querySelector(".undo")?.remove();
  card.querySelector(".card-result")?.remove();
  const line = element("p", "card-result", status === "confirmed" ? "↩ Undone" : text);
  line.dataset.status = status === "confirmed" ? "declined" : status;
  if (status === "confirmed") line.title = text;
  card.append(line);
}

function retireOffers() {
  for (const old of thread.querySelectorAll(".offer:not(.stale)")) {
    old.classList.add("stale");
    for (const control of old.querySelectorAll(".slot")) control.disabled = true;
  }
}

function offerBlock(offer, isOpen) {
  if (isOpen) retireOffers();
  const section = element("section", "offer");
  section.dataset.offerId = offer.offer_id;
  section.append(element("p", "offer-heading", offer.heading));
  if (offer.note) section.append(element("p", "offer-note", offer.note));
  const slots = element("div", "slots");
  for (const slot of offer.slots) {
    const control = button("slot", "", () => {
      for (const other of slots.children) other.setAttribute("aria-pressed", String(other === control));
      send({ pick: { kind: "slot", offer_id: offer.offer_id, start: slot.start } });
    });
    control.append(element("span", "slot-day", slot.day), element("span", "slot-clock", slot.clock));
    control.setAttribute("aria-pressed", "false");
    control.disabled = !isOpen;
    slots.append(control);
  }
  if (offer.slots.length) section.append(slots);
  const footer = element("div", "offer-footer");
  if (offer.defaults) footer.append(element("p", "offer-defaults", offer.defaults));
  if (offer.copy_text) {
    const copy = button("copy", "Copy reply", async () => {
      await navigator.clipboard.writeText(offer.copy_text);
      copy.textContent = "Copied";
      setTimeout(() => (copy.textContent = "Copy reply"), 1500);
    });
    copy.title = offer.copy_text;
    footer.append(copy);
  }
  if (footer.childElementCount) section.append(footer);
  if (!isOpen) section.classList.add("stale");
  return append(section);
}

function bookingLine(row, showDay = true) {
  const line = element("span", "booking-line");
  line.append(
    element("span", "booking-time", showDay ? `${row.day} · ${row.clock}` : row.clock),
    element("span", "booking-title", row.title),
  );
  if (row.who) line.append(element("span", "booking-who", row.who));
  return line;
}

function choiceBlock(choice) {
  const section = element("section", "choice");
  section.append(element("p", "offer-heading", choice.intent === "cancel" ? "Which one should I cancel?" : "Which one should I move?"));
  for (const row of choice.rows) {
    const control = button("booking", "", () => send({ pick: { kind: "booking", booking_uid: row.uid, intent: choice.intent } }));
    control.append(bookingLine(row));
    section.append(control);
  }
  return append(section);
}

function agendaBlock(agenda) {
  const section = element("section", "agenda");
  section.append(element("p", "offer-heading", agenda.heading));
  if (!agenda.rows.length) section.append(element("p", "agenda-empty", "Nothing booked."));
  const singleDay = new Set(agenda.rows.map((row) => row.day)).size <= 1;
  for (const row of agenda.rows) {
    const item = element("div", "agenda-row");
    const actions = element("div", "agenda-actions");
    actions.append(
      button("small", "Reschedule", () => send({ pick: { kind: "booking", booking_uid: row.uid, intent: "reschedule" } })),
      button("small destructive", "Cancel", () => send({ pick: { kind: "booking", booking_uid: row.uid, intent: "cancel" } })),
    );
    item.append(bookingLine(row, !singleDay), actions);
    section.append(item);
  }
  return append(section);
}

function setBusy(value) {
  busy = value;
  document.body.dataset.busy = String(value);
  sendButton.disabled = value || input.value.trim() === "";
  for (const control of thread.querySelectorAll(".card-actions button, .offer:not(.stale) .slot, .choice button, .agenda button, .undo, .chip")) {
    control.disabled = value;
  }
  for (const card of thread.querySelectorAll(".card")) card.validate?.();
}

async function send(turn) {
  if (busy) return;
  setBusy(true);
  if (turn.message) userBubble(turn.message);
  const bubble = assistantBubble();
  let reply = "";
  let status = null;
  const showStatus = (text) => {
    status ??= element("p", "status");
    status.textContent = `${text}…`;
    thread.append(status);
    scrollToEnd();
  };
  const clearStatus = () => {
    status?.remove();
    status = null;
  };
  showStatus(turn.message ? "Thinking" : "One moment");
  try {
    await fetchEventSource("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ conversation_id: conversationId, ...turn }),
      openWhenHidden: true,
      async onopen(response) {
        if (response.status === 401) showSignIn("Your cal.com session ended. Sign in again.");
        if (response.status === 409) showPicker();
        if (!response.ok) throw new Error(`Slotty returned ${response.status}`);
      },
      onmessage(message) {
        const event = JSON.parse(message.data);
        switch (event.type) {
          case "status":
            showStatus(event.text);
            break;
          case "text":
            reply += event.text;
            renderMarkdown(bubble, reply);
            if (status) thread.append(status);
            scrollToEnd();
            break;
          case "retract":
            reply = "";
            bubble.replaceChildren();
            break;
          case "proposal":
            clearStatus();
            proposalCard(event.action_id, event.card, true);
            break;
          case "offer":
            clearStatus();
            offerBlock(event.offer, true);
            break;
          case "choice":
            clearStatus();
            choiceBlock(event.choice);
            break;
          case "agenda":
            clearStatus();
            agendaBlock(event.agenda);
            break;
          case "outcome":
            clearStatus();
            resolveCard(event.action_id, event.status, event.text, event.undo, true);
            break;
          case "undone":
            clearStatus();
            undone(event.action_id, event.status, event.text);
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
  if (response.status === 404) conversationId = startConversation();
  if (!response.ok) return;
  const history = await response.json();
  const zoneName = new Intl.DateTimeFormat("en-US", { timeZone: history.timezone, timeZoneName: "long" })
    .formatToParts(new Date())
    .find((part) => part.type === "timeZoneName")?.value;
  timezoneLabel.textContent = `Times in ${zoneName ?? history.timezone}`;
  for (const message of history.messages) {
    const body = message.body;
    switch (message.role) {
      case "user":
        userBubble(body.text);
        break;
      case "assistant":
        renderMarkdown(assistantBubble(), body.text);
        break;
      case "proposal":
        proposalCard(body.action_id, body.card, body.action_id === history.open_action_id);
        break;
      case "outcome":
        resolveCard(body.action_id, body.status, body.text, body.undo, body.undo?.undo_id === history.open_undo_id);
        break;
      case "offer":
        offerBlock(body.offer, body.offer.offer_id === history.open_offer_id);
        break;
      case "choice":
        choiceBlock(body.choice);
        break;
      case "agenda":
        agendaBlock(body.agenda);
        break;
      case "undone":
        undone(body.action_id, body.status, body.text);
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

async function loadSuggestions() {
  const response = await fetch("/api/suggestions");
  if (!response.ok) return;
  const suggestions = await response.json();
  document.querySelector("#suggestions").replaceChildren(
    ...suggestions.map((text) => button("suggestion", text, () => send({ message: text }))),
  );
}

function clearThread() {
  for (const node of [...thread.children]) if (node !== empty) node.remove();
  empty.hidden = false;
}

document.querySelector("#new-chat").addEventListener("click", () => {
  if (busy) return;
  conversationId = startConversation();
  clearThread();
  loadSuggestions();
  input.focus();
});

function showSignIn(message) {
  document.body.dataset.stage = "signed-out";
  connectError.hidden = !message;
  connectError.textContent = message ?? "";
}

function showPickError(message) {
  pickError.hidden = !message;
  pickError.textContent = message ?? "";
}

async function showPicker() {
  document.body.dataset.stage = "pick";
  showPickError();
  const response = await fetch("/api/event-types");
  if (response.status === 401) return showSignIn();
  if (!response.ok) return showPickError(`Couldn't load your event types. Slotty returned ${response.status}.`);
  const options = await response.json();
  if (!options.length) showPickError("This cal.com account has no event types yet. Create one in cal.com, then reload.");
  eventTypeList.replaceChildren(
    ...options.map((option) => {
      const control = button("event-type", "", () => pickEventType(option.id));
      control.append(
        element("span", "event-type-title", option.title),
        element("span", "event-type-length", `${option.length_in_minutes} min`),
      );
      return control;
    }),
  );
}

async function pickEventType(eventTypeId) {
  for (const control of eventTypeList.children) control.disabled = true;
  showPickError();
  const response = await fetch("/api/session/event-type", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ event_type_id: eventTypeId }),
  });
  if (response.status === 401) return showSignIn();
  const body = await response.json();
  if (response.ok) {
    enter(body);
  } else {
    showPickError(typeof body.detail === "string" ? body.detail : `Slotty returned ${response.status}.`);
    for (const control of eventTypeList.children) control.disabled = false;
  }
}

function enter(session) {
  document.body.dataset.stage = "ready";
  signOutButton.title = `Sign out of cal.com (new bookings use ${session.event_type_title})`;
  clearThread();
  loadHistory();
  loadSuggestions();
  input.focus();
}

signOutButton.addEventListener("click", async () => {
  if (busy) return;
  await fetch("/api/session", { method: "DELETE" });
  conversationId = startConversation();
  clearThread();
  showSignIn();
});

async function boot() {
  const connectErrorMessage = new URLSearchParams(location.search).get("connect_error");
  if (connectErrorMessage) history.replaceState(null, "", "/");
  const response = await fetch("/api/session");
  if (response.status === 401) return showSignIn(connectErrorMessage ?? undefined);
  if (!response.ok) return showSignIn(`Slotty returned ${response.status}.`);
  const session = await response.json();
  if (session.event_type_id === null) showPicker();
  else enter(session);
}

boot();
