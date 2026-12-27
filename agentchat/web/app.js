"use strict";
// Agent Chat web page. Everything agents write is untrusted text: it is only
// ever put on the page with textContent, never as HTML.

const $ = (id) => document.getElementById(id);
const PALETTE = ["#c2562c", "#2f5bd6", "#1f8a4c", "#8a4fd0", "#b0336b", "#0f8a8a", "#a07a12", "#5b6472"];
const ACTIVE = ["queued", "planning", "running", "reviewing"];
const STATUS_TEXT = {
  queued: "Waiting to start", planning: "Deciding who does what",
  running: "Working", reviewing: "Being checked by a second agent",
  done: "Done", failed: "Could not be completed", cancelled: "Stopped",
  interrupted: "Interrupted by a restart",
};

let started = false;
const state = { token: "", agents: [], tasks: new Map(), lastId: 0, prompts: new Map(), seen: new Set() };

// ---------------------------------------------------------------- token
function loadToken() {
  const match = location.hash.match(/token=([^&]+)/);
  if (match) {
    localStorage.setItem("agentchat-token", decodeURIComponent(match[1]));
    history.replaceState(null, "", location.pathname);
  }
  state.token = localStorage.getItem("agentchat-token") || "";
}

function askForToken() {
  const dialog = $("token-dialog");
  if (!dialog.open) dialog.showModal();
}

$("token-form").addEventListener("submit", () => {
  const value = $("token-input").value.trim();
  if (value) {
    localStorage.setItem("agentchat-token", value);
    state.token = value;
    start();
  }
});

async function api(path, body) {
  const options = { headers: { Authorization: "Bearer " + state.token } };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (response.status === 401) {
    askForToken();
    throw new Error("not connected");
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

// ------------------------------------------------------------ rendering
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function agentInfo(name) {
  const index = state.agents.findIndex((a) => a.name === name);
  if (index >= 0) return { label: state.agents[index].label, color: PALETTE[index % PALETTE.length] };
  if (name === "user") return { label: "You", color: "#2f5bd6" };
  if (name === "coordinator") return { label: "Coordinator", color: "#5b6472" };
  return { label: name, color: "#5b6472" };
}

// Four of the six names start with C, so one letter is not enough.
function initials(name, label) {
  if (name === "coordinator") return "\u21C4";
  if (name === "chatgpt") return "GP";
  const words = label.trim().split(/\s+/);
  if (words.length > 1) return (words[0][0] + words[1][0]).toUpperCase();
  return label.slice(0, 1).toUpperCase() + label.slice(1, 2).toLowerCase();
}

function avatar(name, small) {
  const info = agentInfo(name);
  const node = el("div", "avatar" + (small ? " small" : ""), initials(name, info.label));
  node.style.setProperty("--c", info.color);
  node.title = info.label;
  return node;
}

// Minimal safe formatting: fenced code blocks become <pre>, the rest paragraphs.
function renderText(container, text) {
  const parts = String(text || "").split(/```/);
  parts.forEach((part, index) => {
    if (index % 2 === 1) {
      container.appendChild(el("pre", "", part.replace(/^[a-zA-Z0-9_+-]*\n/, "").replace(/\n$/, "")));
    } else if (part.trim()) {
      part.trim().split(/\n{2,}/).forEach((para) => container.appendChild(el("p", "", para)));
    }
  });
}

function taskSection(taskId) {
  const id = "task-" + (taskId || "room");
  let section = $(id);
  if (!section) {
    section = el("section", "task");
    section.id = id;
    section.appendChild(el("div", "messages"));
    const status = el("div", "status");
    status.hidden = true;
    section.appendChild(status);
    $("timeline").appendChild(section);
    $("empty").hidden = true;
  }
  return section;
}

function renderMessage(message) {
  if (state.seen.has(message.id)) return;
  state.seen.add(message.id);
  state.lastId = Math.max(state.lastId, message.id);
  const list = taskSection(message.task_id).querySelector(".messages");
  const row = el("div", "msg " + message.kind + (message.meta && message.meta.error ? " error" : ""));
  if (message.kind === "user") {
    const bubble = el("div", "bubble");
    bubble.appendChild(el("p", "", message.text));
    row.appendChild(bubble);
    list.appendChild(row);
    return;
  }
  const compact = ["tool", "system", "plan", "assign"].includes(message.kind);
  row.appendChild(avatar(message.sender, compact));
  const main = el("div", "main");
  const head = el("div", "head");
  head.appendChild(el("span", "who", agentInfo(message.sender).label));
  if (message.recipient) head.appendChild(el("span", "to", "to " + agentInfo(message.recipient).label));
  const tags = { plan: "plan", assign: "assignment", ask: "asks", tool: "action", review: "review" };
  if (tags[message.kind]) head.appendChild(el("span", "tag", tags[message.kind]));
  if (message.kind === "review" && message.meta && message.meta.verdict) {
    const verdict = message.meta.verdict;
    head.appendChild(el("span", "tag " + verdict, verdict === "approve" ? "approved" : "changes requested"));
  }
  if (message.meta && message.meta.merged) head.appendChild(el("span", "tag", "combined answer"));
  if (message.meta && message.meta.revision) head.appendChild(el("span", "tag", "revised"));
  head.appendChild(el("span", "time", new Date(message.ts * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })));
  main.appendChild(head);
  const body = el("div", "body");
  if (message.kind === "tool") body.appendChild(el("pre", "", message.text));
  else renderText(body, message.text);
  main.appendChild(body);
  row.appendChild(main);
  list.appendChild(row);
}

function renderTask(task) {
  state.tasks.set(task.id, task);
  const status = taskSection(task.id).querySelector(".status");
  status.hidden = false;
  status.className = "status " + task.status;
  status.replaceChildren();
  const active = ACTIVE.includes(task.status);
  if (active) status.appendChild(el("span", "spinner"));
  let text = STATUS_TEXT[task.status] || task.status;
  const review = task.meta && task.meta.review;
  if (task.status === "done" && review && review.verdict) {
    const who = agentInfo(review.by).label;
    text += review.verdict === "approve" ? ` · checked by ${who}`
      : review.verdict === "revise" ? ` · ${who} still has concerns, see the review above`
      : ` · not reviewed`;
  }
  status.appendChild(el("span", "", text));
  if (active) {
    const stop = el("button", "", "Stop");
    stop.type = "button";
    stop.addEventListener("click", () => api(`/api/tasks/${task.id}/cancel`, {}).catch(showError));
    status.appendChild(stop);
  }
}

function renderAgents() {
  const list = $("agents");
  list.replaceChildren();
  state.agents.forEach((agent) => {
    const item = el("li", agent.available ? "" : "off");
    item.title = agent.strengths || "";
    item.appendChild(avatar(agent.name));
    const box = el("div");
    const name = el("div", "agent-name");
    let cls = "ready", text = agent.via ? "Ready \u00B7 " + agent.via : "Ready";
    if (!agent.available) { cls = "bad"; text = "Not set up: " + agent.reason; }
    else if (agent.resting_s > 0) { cls = "bad"; text = `Resting ${agent.resting_s}s after errors`; }
    else if (agent.busy > 0) { cls = "busy"; text = "Working"; }
    name.appendChild(el("span", "dot " + cls));
    name.appendChild(el("span", "", agent.label));
    box.appendChild(name);
    box.appendChild(el("div", "agent-state " + (cls === "ready" ? "" : cls), text));
    item.appendChild(box);
    list.appendChild(item);
  });
}

function renderPrompt(prompt) {
  const existing = $("prompt-" + prompt.id);
  if (prompt.status !== "pending") {
    if (existing) existing.remove();
    state.prompts.delete(prompt.id);
    return;
  }
  if (existing) return;
  state.prompts.set(prompt.id, prompt);
  const handoff = prompt.kind === "handoff";
  const card = el("div", "prompt");
  card.id = "prompt-" + prompt.id;
  card.appendChild(el("h3", "", prompt.title));
  card.appendChild(el("pre", "", prompt.detail));
  const row = el("div", "row");
  const note = el("input");
  note.placeholder = handoff ? "What happened (optional)" : "Note for the agent (optional)";
  const yes = el("button", "yes", handoff ? "It finished" : "Approve");
  const no = el("button", "", handoff ? "It did not work" : "Deny");
  yes.type = no.type = "button";
  const answer = (decision) => api(`/api/prompts/${prompt.id}`, { decision, answer: note.value })
    .then(renderPrompt).catch(showError);
  yes.addEventListener("click", () => answer("approved"));
  no.addEventListener("click", () => answer("denied"));
  row.append(note, yes, no);
  card.appendChild(row);
  $("prompts").appendChild(card);
}

function showError(error) {
  if (error && error.message === "not connected") return;
  const list = taskSection(null).querySelector(".messages");
  const row = el("div", "msg system error");
  row.appendChild(avatar("coordinator", true));
  const body = el("div", "body");
  body.appendChild(el("p", "", String(error && error.message || error)));
  row.appendChild(body);
  list.appendChild(row);
  scrollDown(true);
}

function scrollDown(force) {
  const box = $("timeline");
  if (force || box.scrollHeight - box.scrollTop - box.clientHeight < 240) box.scrollTop = box.scrollHeight;
}

// ---------------------------------------------------------------- live
function handleEvent(event) {
  if (event.type === "message") { renderMessage(event.message); scrollDown(); }
  else if (event.type === "task") { renderTask(event.task); scrollDown(); }
  else if (event.type === "prompt") { renderPrompt(event.prompt); scrollDown(true); }
  else if (event.type === "agent") {
    const agent = state.agents.find((a) => a.name === event.name);
    if (agent) { agent.busy = event.busy; renderAgents(); }
  } else if (event.type === "settings") applySettings(event.settings);
}

function applySettings(settings) {
  $("set-autonomy").value = settings.autonomy;
  $("set-review").value = settings.review;
  $("set-planning").value = settings.planning;
}

async function refresh() {
  const data = await api("/api/state");
  state.agents = data.agents;
  renderAgents();
  applySettings(data.settings);
  $("demo-note").hidden = !data.demo;
  const history = await api("/api/messages?after=" + state.lastId);
  history.messages.forEach(renderMessage);
  data.tasks.slice().reverse().forEach(renderTask);
  data.prompts.forEach(renderPrompt);
  state.prompts.forEach((prompt, id) => {
    if (!data.prompts.some((p) => p.id === id)) renderPrompt({ ...prompt, status: "gone" });
  });
}

async function listen() {
  for (;;) {
    try {
      const response = await fetch("/api/events", { headers: { Authorization: "Bearer " + state.token } });
      if (response.status === 401) { started = false; askForToken(); return; }
      if (!response.ok || !response.body) throw new Error("stream failed");
      $("conn").className = "conn on";
      $("conn").textContent = "live";
      await refresh();
      scrollDown(true);
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let cut;
        while ((cut = buffer.indexOf("\n\n")) >= 0) {
          const chunk = buffer.slice(0, cut);
          buffer = buffer.slice(cut + 2);
          const line = chunk.split("\n").find((l) => l.startsWith("data: "));
          if (line) handleEvent(JSON.parse(line.slice(6)));
        }
      }
    } catch (error) { /* hub restarting or network blip: retry below */ }
    $("conn").className = "conn off";
    $("conn").textContent = "offline";
    await new Promise((resolve) => setTimeout(resolve, 2000));
  }
}

// ------------------------------------------------------------- composer
$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("input");
  const text = input.value.trim();
  if (!text) return;
  $("send").disabled = true;
  try {
    await api("/api/send", { text });
    input.value = "";
    input.style.height = "auto";
    scrollDown(true);
  } catch (error) { showError(error); }
  $("send").disabled = false;
  input.focus();
});

$("input").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});
$("input").addEventListener("input", (event) => {
  event.target.style.height = "auto";
  event.target.style.height = Math.min(event.target.scrollHeight, 220) + "px";
});

["autonomy", "review", "planning"].forEach((key) => {
  $("set-" + key).addEventListener("change", (event) =>
    api("/api/settings", { [key]: event.target.value }).then(applySettings).catch(showError));
});

setInterval(() => { if (state.token) api("/api/state").then((d) => { state.agents = d.agents; renderAgents(); }).catch(() => {}); }, 15000);

function start() {
  if (started) return;
  started = true;
  listen();
}

loadToken();
if (state.token) start(); else askForToken();
