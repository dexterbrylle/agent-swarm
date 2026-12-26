"use strict";
const $ = id => document.getElementById(id);
const dialog = document.querySelector("dialog");
const token = location.hash.slice(1) || sessionStorage.getItem("session");
sessionStorage.setItem("session", token);
history.replaceState(null, "", "/");

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function message(id, text) {
  $(id).hidden = !text;
  $(id).textContent = text;
}
async function api(path, body) {
  const response = await fetch("/api/" + path, {
    method: body ? "POST" : "GET",
    headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
    body: body && JSON.stringify(body)
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

let mission = "", role = "", paused = false, timer, version = 0, interval = 1000;
let lastView, lastHistory, lastFocus;
function pick(id, worker = "") {
  if (id !== mission) {
    $("filter").value = "all";
    message("notice", "");
  }
  mission = id;
  role = worker;
  paused = false;
  refresh();
}
$("follow").onclick = () => pick("");
$("picker").onchange = e => pick(e.target.value);
$("pause").onclick = () => {
  paused = !paused;
  showDetail(lastView);
};
$("filter").onchange = () => timeline(lastView);

function navigation(view) {
  const key = JSON.stringify([mission, view.history]);
  if (key === lastHistory) return;
  lastHistory = key;
  $("follow").setAttribute("aria-current", String(!mission));
  $("history").replaceChildren();
  $("picker").replaceChildren(new Option("Current mission", ""));
  const ids = new Set([mission, ...view.history]);
  for (const id of ids) {
    if (!id) continue;
    const label = id.replace(/^web-(.*)-[a-f0-9]{8}$/, "$1").replaceAll("-", " ");
    const button = el("button", label.charAt(0).toUpperCase() + label.slice(1));
    button.setAttribute("aria-current", String(id === mission));
    button.title = id;
    button.onclick = () => pick(id);
    $("history").append(button);
    $("picker").add(new Option(id, id));
  }
  $("picker").value = mission;
}
function group(w) {
  if (["running", "spawning"].includes(w.state)) return "active";
  if (w.state === "done" && !["ISSUES", "BLOCKED"].includes(w.verdict)) return "done";
  return "attention";
}
function duration(s) {
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m " + s % 60 + "s";
  return Math.floor(s / 3600) + "h " + Math.floor(s / 60) % 60 + "m";
}
function metric(label, value, note, color) {
  const item = el("div");
  item.append(el("small", label), el("strong", value, color), el("small", note));
  return item;
}
function timeline(view) {
  const filter = $("filter").value;
  const box = $("timeline");
  const axis = el("div", null, "axis");
  const ticks = el("div", null, "ticks");
  for (const part of [0, .5, 1]) ticks.append(el("span", duration(view.seconds * part)));
  axis.append(el("span", "Worker"), el("span", "Status"), ticks, el("span", "Duration"));
  const rows = [axis];
  for (const w of view.workers) {
    const category = group(w);
    if (filter !== "all" && category !== filter) continue;
    const lane = el("button", null, "lane");
    lane.setAttribute("aria-pressed", String(view.selected === w.name));
    lane.onclick = () => pick(mission, w.name);
    lane.dataset.role = w.name;
    const label = el("span", null, "identity");
    label.append(el("span", w.name.slice(0, 1).toUpperCase(), "avatar " + w.role_kind),
      el("span", w.name, "name"), el("span", w.model, "model"));
    const track = el("span", null, "track");
    const bar = el("i", null, category);
    const scale = 100 / Math.max(view.seconds, .001);
    bar.style.marginLeft = Math.min(99, Math.max(0, w.began * scale)) + "%";
    bar.style.width = Math.max(0, (w.ended - w.began) * scale) + "%";
    track.append(bar);
    const status = w.state === "done" && w.verdict ? w.verdict.toLowerCase() : w.state;
    lane.title = w.name + " · " + w.model;
    lane.append(label, el("span", status, "state " + category), track,
      el("span", duration(w.ended - w.began), "time"));
    rows.push(lane);
  }
  if (rows.length === 1) rows.push(el("div", view.workers.length ?
    "No workers match this filter." : "Waiting for workers to launch…", "placeholder muted"));
  const focused = document.activeElement.dataset.role;
  box.replaceChildren(...rows);
  if (focused) rows.find(r => r.dataset.role === focused)?.focus({preventScroll: true});
}
function showDetail(view) {
  const worker = view.workers.find(w => w.name === view.selected);
  $("detail").hidden = !worker;
  if (!worker) return;
  const focus = view.mission_id + "/" + worker.name;
  if (lastFocus !== focus) paused = false;
  lastFocus = focus;
  $("worker").textContent = worker.name + " output";
  $("info").textContent = [worker.harness, worker.model, worker.branch,
    worker.tokens !== "—" && worker.tokens + " tokens"].filter(Boolean).join("  ·  ");
  message("summary", worker.summary);
  $("pause").textContent = paused ? "Resume output" : "Pause output";
  const output = $("output");
  const text = view.output.join("\n");
  if (!paused && output.textContent !== text) {
    output.textContent = text;
    output.scrollTop = output.scrollHeight;
  }
}

const gates = {G1:"Liveness", G2:"Coverage", G3:"Integrity", G4:"Evidence"};
const actions = {INIT:"started mission", PLAN:"updated plan", SPAWN:"launching", RUN:"running",
  DONE:"completed", FAIL:"failed", REAP:"reaped", VERIFY:"verified claim", DECIDE:"recorded decision",
  FINISH:"finished mission", CHECK:"resolved item"};
function render(view) {
  navigation(view);
  $("empty").hidden = !!view.mission_id;
  $("dashboard").hidden = !view.mission_id;
  if (!view.mission_id) return;
  const changed = lastView?.mission_id !== view.mission_id || lastView?.event_count !== view.event_count;
  lastView = view;
  const counts = category => view.workers.filter(w => group(w) === category).length;
  const attention = counts("attention");
  $("objective").textContent = view.objective || view.mission_id;
  $("meta").replaceChildren(el("span", view.mode, view.mode === "active" ? "live" : ""),
    el("span", view.playbook), ...(view.wave ? [el("span", "Wave " + view.wave)] : []), el("span", view.mission_id));
  $("metrics").replaceChildren(
    metric("Active workers", counts("active"), "of " + view.workers.length + " workers", "live"),
    metric("Needs attention", attention, "Workers to review", attention ? "attention" : ""),
    metric("Checklist", view.checks_done + " / " + view.checks_total, "Items resolved"),
    metric("Elapsed", view.elapsed, view.mode === "finished" ? "Total time" : "Since launch"));
  timeline(view);
  showDetail(view);
  const passed = view.gates.filter(([,state]) => state === "ok").length;
  $("gateCount").textContent = passed + " passed";
  $("gates").replaceChildren(...view.gates.map(([key, state]) => {
    const row = el("div", null, "gate");
    row.append(el("small", key), el("span", gates[key]),
      el("span", ({BLOCK:"Open", ok:"Passed", off:"Off"})[state] || state, state.toLowerCase()));
    return row;
  }));
  let next = view.next_action;
  if (next === "resolve checklist") {
    next = counts("active") ? "Review each result as it arrives." : "Review the results and resolve the checklist with asw resolve.";
  } else if (next === "asw verify / asw resolve") {
    next = "Verify outstanding claims or resolve the remaining checks.";
  } else if (next.startsWith("asw ")) {
    next += " --mission-id " + view.mission_id;
  }
  $("next").replaceChildren(el("b", "Next step"), el("span", next));
  if (!changed) return;
  $("checkCount").textContent = view.checks_done + " of " + view.checks_total;
  $("checks").replaceChildren(el("p", view.done, "placeholder muted"));
  for (const c of view.checks) {
    const row = el("div", null, "check");
    row.append(el("span", c.resolved ? "✓" : "○", c.resolved ? "ok" : "muted"),
      el("b", c.item), el("small", c.id));
    $("checks").append(row);
  }
  $("count").textContent = view.event_count + " events";
  $("events").replaceChildren(...view.events.slice().reverse().map(event => {
    const row = el("div", null, "event " + event.kind.toLowerCase());
    row.append(el("span", event.role_name + " " + (actions[event.kind] || event.kind)),
      el("time", event.timestamp + " UTC"), el("p", event.summary));
    return row;
  }));
}
async function refresh() {
  clearTimeout(timer);
  const request = ++version;
  try {
    const data = await api("watch?" + new URLSearchParams({mission, role}));
    if (request !== version) return;
    render(data);
    $("connection").textContent = "Live";
    $("connection").className = "live";
    message("warning", "");
  } catch (err) {
    if (request !== version) return;
    message("warning", err.message);
    $("connection").textContent = "Disconnected";
    $("connection").className = "attention";
  } finally {
    if (request === version) timer = setTimeout(refresh, interval);
  }
}

let profiles = [];
function updateForm() {
  const n = $("team").children.length;
  $("add").disabled = n >= 20;
  $("submit").disabled = !n || !profiles.some(p => p.installed);
  $("cost").textContent = "Launches " + n + (n === 1 ? " worker" : " workers") +
    " using your local CLI accounts. Provider charges may apply. Review results and finish in the CLI.";
}
function addWorker() {
  const row = $("assignment").content.firstElementChild.cloneNode(true);
  const index = $("team").children.length;
  row.querySelector("[name=role]").value = ["scout", "analyst"][index] || "worker-" + (index + 1);
  const select = row.querySelector("select");
  for (const p of profiles) {
    const option = new Option([p.profile, p.harness, p.model, p.effort, !p.installed && "missing CLI"]
      .filter(Boolean).join(" · "), p.profile);
    option.dataset.provider = p.provider;
    option.disabled = !p.installed;
    select.add(option);
  }
  const installed = profiles.filter(p => p.installed);
  const preferred = installed.find(p => p.profile === (index ? "worker" : "scout")) || installed[0];
  select.selectedIndex = profiles.indexOf(preferred);
  row.querySelector("button").onclick = () => { row.remove(); updateForm(); };
  $("team").append(row);
  updateForm();
}
$("add").onclick = addWorker;
$("cancel").onclick = $("close").onclick = () => dialog.close();
dialog.oncancel = event => { if ($("submit").textContent === "Starting…") event.preventDefault(); };
for (const button of document.querySelectorAll(".new")) button.onclick = async () => {
  dialog.showModal();
  $("goal").focus();
  message("error", "");
  $("add").disabled = $("submit").disabled = true;
  try {
    profiles = await api("options");
    if (!profiles.some(p => p.installed)) throw new Error("No configured worker CLI found. Run asw doctor.");
    if (!$("team").children.length) { addWorker(); addWorker(); }
    updateForm();
  } catch (err) {
    message("error", err.message);
  }
};
$("plan").onsubmit = async event => {
  event.preventDefault();
  const workers = Array.from($("team").children, row => ({
    role: row.querySelector("[name=role]").value, profile: row.querySelector("select").value,
    provider: row.querySelector("option:checked").dataset.provider,
    task: row.querySelector("[name=task]").value, write: row.querySelector("[name=write]").checked
  }));
  message("error", "");
  $("submit").textContent = "Starting…";
  for (const control of $("plan").elements) control.disabled = true;
  try {
    const data = await api("start", {objective: $("goal").value, done: $("done").value, workers});
    dialog.close();
    $("plan").reset();
    $("team").replaceChildren();
    pick(data.mission);
    message("notice", data.errors.join(" • "));
  } catch (err) {
    message("error", err.message);
  } finally {
    for (const control of $("plan").elements) control.disabled = false;
    $("submit").textContent = "Start swarm";
    updateForm();
  }
};
api("setup").then(data => {
  $("project").textContent = data.project;
  mission = data.mission || "";
  interval = Math.max(250, data.interval * 1000);
  refresh();
}).catch(err => message("warning", err.message));
