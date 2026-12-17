"use strict";
/* Puntuale front end: vanilla JS, no build step, no third-party code. */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const app = $("#app");
const state = { config: null, places: [], add: { kind: "flight" }, timers: [], onScroll: null };

/* ---------------------------------------------------------------- helpers */
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
/* A link target from the server or a provider: only web addresses become links. */
const href = (u) => (/^https?:\/\//i.test(u || "") ? esc(u) : "#");
const ic = (name, cls = "") => `<svg class="ic ${cls}" aria-hidden="true"><use href="#i-${name}"/></svg>`;

async function api(path, opts = {}) {
  const o = { method: opts.method || "GET", headers: {} };
  if (opts.body !== undefined) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(opts.body); }
  if (opts.file) { o.headers["Content-Type"] = opts.file.type || "application/octet-stream"; o.body = opts.file; }
  const r = await fetch("/api" + path, o);
  let data = null;
  try { data = await r.json(); } catch (e) { /* empty body */ }
  if (!r.ok) {
    let msg = `HTTP ${r.status}`;
    if (data && data.detail) msg = typeof data.detail === "string" ? data.detail : data.detail.map((d) => d.msg).join("; ");
    throw new Error(msg);
  }
  return data;
}

/* What was deleted on the server must not stay in the phone's offline copy (sw.js keeps it in this cache).
   With a trip id: that trip's answers and the trip list. Without: everything, photos included. */
async function forgetCached(tripId) {
  if (!window.caches) return;
  if (tripId == null) { await caches.delete("puntuale-data-v1"); return; }
  const cache = await caches.open("puntuale-data-v1");
  for (const req of await cache.keys()) {
    const path = new URL(req.url).pathname;
    if (path === "/api/trips" || path === `/api/trips/${tripId}` || path.startsWith(`/api/trips/${tripId}/`)) await cache.delete(req);
  }
}

function toast(msg, ms = 3200) {
  $$(".toast").forEach((t) => t.remove());
  const t = document.createElement("div");
  t.className = "toast"; t.textContent = msg; t.setAttribute("role", "status");
  document.body.appendChild(t);
  setTimeout(() => t.remove(), ms);
}

const homeTz = () => (state.config && state.config.home_tz) || "Europe/London";
function fmt(iso, tz, opts) {
  if (!iso) return "–";
  try { return new Intl.DateTimeFormat("en-GB", { timeZone: tz || homeTz(), ...opts }).format(new Date(iso)); }
  catch (e) { return new Intl.DateTimeFormat("en-GB", opts).format(new Date(iso)); }
}
const fTime = (iso, tz) => fmt(iso, tz, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const fDay = (iso, tz) => fmt(iso, tz, { weekday: "short", day: "numeric", month: "short" });
const fDayTime = (iso, tz) => `${fDay(iso, tz)}, ${fTime(iso, tz)}`;
function tzAbbr(iso, tz) {
  try {
    return new Intl.DateTimeFormat("en-GB", { timeZone: tz, timeZoneName: "short" }).formatToParts(new Date(iso))
      .find((p) => p.type === "timeZoneName").value;
  } catch (e) { return ""; }
}
function localParts(iso, tz) {
  const p = {};
  new Intl.DateTimeFormat("en-GB", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
    .formatToParts(new Date(iso)).forEach((x) => { p[x.type] = x.value; });
  return { date: `${p.year}-${p.month}-${p.day}`, time: `${p.hour}:${p.minute}` };
}
function until(iso) {
  const m = Math.round((new Date(iso) - Date.now()) / 60000);
  if (m < -1) return "departed";
  if (m < 1) return "now";
  if (m < 60) return `in ${m} min`;
  const h = Math.round(m / 60);
  if (h < 36) return `in ${h} h`;
  return `in ${Math.round(h / 24)} days`;
}
/* The yellow pill: a countdown, or what's happening once it's under way. */
function whenLabel(t) {
  const u = until(t.sched_dep), l = t.live || {};
  if (u !== "departed") return cap(u);
  if (l.arr_act) return "Arrived";
  if (l.dep_act || t.state === "live") return t.kind === "flight" ? "In the air" : "On the way";
  return "Departed";
}
function dur(min) {
  if (min == null) return "";
  min = Math.round(min);
  const h = Math.floor(min / 60), m = min % 60;
  return h ? `${h} h${m ? " " + m + " min" : ""}` : `${m} min`;
}
function delayTxt(m) {
  if (m == null) return "?";
  m = Math.round(m);
  if (m === 0) return "on time";
  return m > 0 ? `+${m} min` : `${-m} min early`;
}
const todayIso = () => localParts(new Date().toISOString(), homeTz()).date;

const KIND = {
  flight: { icon: "plane", label: "Flight" },
  uk_rail: { icon: "train", label: "UK train" },
  it_rail: { icon: "train", label: "Italian train" },
};
const MODE_ICON = { walk: "walk", bus: "bus", coach: "bus", subway: "subway", rail: "train", tram: "tram", ferry: "ferry", plane: "plane", bike: "bike", car: "car", other: "pin" };

const shortName = (n) => String(n || "").replace(/\s*(International\s+)?Airport$/i, "");

const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);
const fDayLong = (iso, tz) => fmt(iso, tz, { weekday: "long", day: "numeric", month: "long" });
const POSTER = { flight: "flight", uk_rail: "train", it_rail: "train" };
function lateTxt(m) {
  m = Math.round(m || 0);
  return m === 0 ? "on time" : m > 0 ? `${m} min late` : `${-m} min early`;
}
/* The big name on a card: the city you're going to. Trains name a station, so take its town. */
const IT_STATION_WORDS = new Set(["centrale", "c.le", "termini", "tiburtina", "ostiense", "porta", "garibaldi", "rogoredo",
  "lambrate", "smistamento", "marittima", "aeroporto", "mestre", "afragola", "santa", "nord", "sud", "est", "ovest", "centro", "stazione"]);
function itTown(name) {
  const out = [];
  for (const tok of String(name || "").split(/\s+/).filter(Boolean)) {
    const low = tok.toLowerCase();
    if (out.length && (IT_STATION_WORDS.has(low) || /^[psc]\./.test(low))) break;
    out.push(tok);
  }
  return out.join(" ");
}
function destTitle(t) {
  if (t.kind === "flight") return t.arr_city || shortName(t.arr_name) || t.arr_code || "?";
  const name = t.arr_name || t.arr_code || "?";
  if (t.kind === "uk_rail" && /^london\s/i.test(name)) return "London";
  if (t.kind === "it_rail") return itTown(name) || name;
  return name;
}
/* The station, when the big title is its town. */
function destStation(t) {
  if (t.kind === "flight") return "";
  const name = t.arr_name || "", title = destTitle(t);
  if (!name || name === title) return "";
  return name.toLowerCase().startsWith(title.toLowerCase() + " ") ? name.slice(title.length + 1) : name;
}
const endLabel = (t, side) => (t.kind === "it_rail" ? t[`${side}_name`] : t[`${side}_code`] || t[`${side}_name`]) || "";
function serviceLabel(t) {
  if (t.kind === "flight") return t.code || "Flight";
  if (t.code) return `Train ${t.code}`;
  const mins = t.sched_arr ? (new Date(t.sched_arr) - new Date(t.sched_dep)) / 60000 : null;
  return mins ? dur(mins) : "Train";
}

/* Answers can arrive after you have moved on. viewNo goes up on every navigation; ask stillHere() before
   an await and call what it returns afterwards: false means the page now shows something else. */
let viewNo = 0;
function stillHere() { const mine = viewNo; return () => mine === viewNo; }

/* A button that waits for its request: disabled and relabelled while work() runs, a failure shown as a toast. */
async function busy(btn, label, work) {
  const was = btn.textContent;
  btn.disabled = true; btn.textContent = label;
  try { await work(); } catch (e) { toast(e.message); }
  btn.disabled = false; btn.textContent = was;
}

/* Deleting takes two taps: the first changes the label for 4 s, a second tap within that time does it. */
function twoTap(btn, armedHtml, act) {
  const label = btn.innerHTML;
  let timer = null;
  const rest = () => { clearTimeout(timer); timer = null; btn.innerHTML = label; };
  btn.addEventListener("click", () => {
    if (timer) { rest(); act(); return; }
    btn.innerHTML = armedHtml;
    timer = setTimeout(rest, 4000);
  });
}

function clearTimers() { state.timers.forEach(clearInterval); state.timers = []; if (fm.map) { fm.map.destroy(); fm.map = null; } }

/* ---------------------------------------------------------------- chrome */
const bar = (title) => `<header class="bar"><button class="icon-btn" data-act="back" aria-label="Back">${ic("back")}</button><h1>${title}</h1></header>`;
const settingsBtn = () => `<a class="icon-btn" href="#/settings" aria-label="Settings">${ic("gear")}</a>`;

function bindBar() {
  $$("[data-act=back]").forEach((b) => b.addEventListener("click", () => (history.length > 1 ? history.back() : (location.hash = "#/"))));
}
const errorCard = (e) => `<div class="card"><h2>Couldn't load</h2><p class="muted">${esc(e.message || e)}</p></div>`;

/* Live state in a service-status board's words. */
function liveStatus(l, kind) {
  if (!l || !l.found) return null;
  const late = Math.round(l.dep_delay_now || 0);
  if (l.cancelled) return { tone: "bad", text: "Cancelled" };
  if (l.arr_act) return { tone: "neutral", text: "Arrived" };
  if (kind === "it_rail" && l.dep_act && l.status) {
    const now = Math.round(l.arr_delay_now || 0);  // where it is now beats how it left
    return { tone: now >= 15 ? "bad" : now >= 5 ? "warn" : "good", text: l.status };
  }
  if (l.dep_act) return { tone: late >= 15 ? "warn" : "good", text: `${kind === "flight" ? "Departed" : "Left"} ${lateTxt(l.dep_delay_now)}` };
  if (late >= 15) return { tone: "bad", text: `Delayed ${late} min` };
  if (late >= 5) return { tone: "warn", text: `Delayed ${late} min` };
  if (l.unknown_delay) return { tone: "warn", text: "Delayed" };
  return { tone: "good", text: "On time" };
}

/* ---------------------------------------------------------------- photos */
const posterIcon = (t) => `<svg class="poster-ic" viewBox="0 0 24 24" aria-hidden="true"><use href="#i-${KIND[t.kind].icon}"/></svg>`;
const photoImg = (p) => (p ? `<img class="ph" src="${esc(p.url)}" alt="" decoding="async">` : "");
function creditHtml(p) {
  if (!p) return "";
  const who = [p.credit, p.license].filter(Boolean).join(", ");
  return `<a class="hero-credit" href="${href(p.source)}" target="_blank" rel="noopener noreferrer">Photo: ${esc(who)}, Wikimedia Commons</a>`;
}
function revealPhotos(root = document) {
  $$("img.ph", root).forEach((img) => {
    if (img.complete && img.naturalWidth) img.classList.add("shown");
    else img.addEventListener("load", () => img.classList.add("shown"), { once: true });
  });
}
/* Ask the Pi for photos it hasn't fetched yet, one at a time, and fade each in where it belongs. */
async function fillPhotos(trips) {
  if (state.config && state.config.photos === false) return;
  for (const t of trips) {
    if (t.photo) continue;
    let p = null;
    try { p = (await api(`/trips/${t.id}/photo`)).photo; } catch (e) { p = null; }
    if (!p) continue;
    trips.filter((x) => x.id === t.id).forEach((x) => { x.photo = p; });
    $$(`[data-ph="${t.id}"]`).forEach((w) => {
      if ($("img.ph", w)) return;
      w.insertAdjacentHTML("afterbegin", photoImg(p));
      const cr = $("#ph-credit");
      if (w.classList.contains("hero") && cr) cr.innerHTML = creditHtml(p);
      revealPhotos(w);
    });
  }
}

/* The time between two legs: a connection, or the days you spend there. */
function stopover(a, b) {
  if (!a.sched_arr) return "";
  const min = (new Date(b.sched_dep) - new Date(a.sched_arr)) / 60000;
  if (min <= 0) return "";
  const where = a.arr_city || shortName(a.arr_name) || a.arr_code || "";
  if (min <= 24 * 60) return `${dur(min)} connection${where ? ` in ${where}` : ""}`;
  const days = Math.round(min / 1440);
  return `${days} ${days === 1 ? "day" : "days"}${where ? ` in ${where}` : ""}`;
}
const stopRow = (txt) => (txt ? `<div class="stopover"><span>${esc(txt)}</span></div>` : "");

/* ---------------------------------------------------------------- trips list */
const bookingKey = (ref) => String(ref || "").replace(/\s+/g, "").toUpperCase();
function km(a1, o1, a2, o2) {
  const r = Math.PI / 180, x = Math.sin((a2 - a1) * r / 2) ** 2 + Math.cos(a1 * r) * Math.cos(a2 * r) * Math.sin((o2 - o1) * r / 2) ** 2;
  return 12742 * Math.asin(Math.sqrt(x));
}
/* Legs that share a booking reference travel together: one card, one stub per leg. */
function groupTrips(trips) {
  const groups = [], byRef = new Map();
  for (const t of trips) {
    const ref = bookingKey(t.booking_ref);
    if (ref && byRef.has(ref)) { byRef.get(ref).legs.push(t); continue; }
    const g = { ref, legs: [t] };
    if (ref) byRef.set(ref, g);
    groups.push(g);
  }
  for (const g of groups) {
    g.legs.sort((a, b) => new Date(a.sched_dep) - new Date(b.sched_dep));
    g.next = g.legs.find((t) => t.state !== "past") || g.legs[g.legs.length - 1];
    g.past = g.legs.every((t) => t.state === "past");
    // The destination is wherever the booking takes you farthest from where it starts.
    const a = g.legs[0];
    g.dest = a.dep_lat == null ? a : g.legs.reduce((best, t) => (t.arr_lat != null &&
      km(a.dep_lat, a.dep_lon, t.arr_lat, t.arr_lon) > km(a.dep_lat, a.dep_lon, best.arr_lat ?? a.dep_lat, best.arr_lon ?? a.dep_lon) ? t : best), a);
  }
  return groups;
}
function groupDates(g) {
  const first = g.legs[0], last = g.legs[g.legs.length - 1];
  const a = fDay(first.sched_dep, first.dep_tz), b = fDay(last.sched_dep, last.dep_tz);
  return g.legs.length === 1 || a === b ? fDayLong(first.sched_dep, first.dep_tz) : `${a} to ${b}`;
}
function stub(t, withDay) {
  return `<a class="stub${t.state === "past" ? " done" : ""}" href="#/trip/${t.id}">
      ${withDay ? `<div class="stub-day">${esc(fDayLong(t.sched_dep, t.dep_tz))}</div>` : ""}
      <div><div class="t">${fTime(t.sched_dep, t.dep_tz)}</div><div class="c">${esc(endLabel(t, "dep"))}</div></div>
      <div class="track">${ic(KIND[t.kind].icon)}<span>${esc(serviceLabel(t))}</span></div>
      <div class="r"><div class="t">${t.sched_arr ? fTime(t.sched_arr, t.arr_tz) : "–"}</div><div class="c">${esc(endLabel(t, "arr"))}</div></div></a>`;
}
function postcard(g, big) {
  const t = g.next, d = g.dest;
  const st = t.state === "live" ? liveStatus(t.live, t.kind) : null;
  const v = t.verdict;
  const right = st ? `<span class="pill ${st.tone}"><i></i>${esc(st.text)}</span>`
    : v && v.on_time_pct != null ? `<span class="pill ${esc(v.tone)}"><i></i>${Math.round(v.on_time_pct)}% on time</span>` : "";
  const many = g.legs.length > 1;
  return `<article class="postcard${big ? " big" : ""}">
    <a class="pc-link" href="#/trip/${t.id}" aria-label="${esc(destTitle(d))}, ${esc(groupDates(g))}">
      <div class="ph-wrap poster-${POSTER[d.kind]}" data-ph="${d.id}">${photoImg(d.photo)}${posterIcon(d)}
        <div class="pc-top"><span class="pill yellow">${esc(whenLabel(t))}</span>${right}</div>
        <div class="pc-city"><h2>${esc(destTitle(d))}</h2><p>${esc(groupDates(g))}${!many && destStation(d) ? `<br>${esc(destStation(d))}` : ""}</p></div>
      </div></a>
    ${g.legs.map((x, i) => (i ? stopRow(stopover(g.legs[i - 1], x)) : "") + stub(x, many && new Set(g.legs.map((y) => fDay(y.sched_dep, y.dep_tz))).size > 1)).join("")}</article>`;
}
function pastRow(g) {
  const d = g.dest, n = g.legs.length;
  const what = n > 1 ? `${n} ${g.legs.every((x) => x.kind === "flight") ? "flights" : "legs"}` : serviceLabel(d);
  return `<a class="past" href="#/trip/${g.legs[0].id}"><span class="thumb poster-${POSTER[d.kind]}" data-ph="${d.id}">${photoImg(d.photo)}${ic(KIND[d.kind].icon)}</span>
    <span class="grow"><b>${esc(destTitle(d))}</b><span class="s">${esc(n > 1 ? groupDates(g) : fDay(d.sched_dep, d.dep_tz))}, ${esc(what)}</span></span></a>`;
}

async function viewTrips() {
  app.innerHTML = `<header class="bar"><h1 class="brand"><img class="mark" src="/icons/favicon.svg" alt="" width="34" height="34">
      <span>Puntuale<small>${esc(fDayLong(new Date().toISOString(), homeTz()))}</small></span></h1>${settingsBtn()}</header>`
    + `<main><div class="sk tall"></div><div class="sk"></div></main>`
    + `<button class="fab" id="fab">${ic("add")} Add trip</button>`;
  bindBar();
  $("#fab").addEventListener("click", () => { location.hash = "#/add"; });
  const here = stillHere();
  let trips;
  try { trips = (await api("/trips")).trips; } catch (e) { if (here()) $("main").innerHTML = errorCard(e); return; }
  if (!here()) return;
  const groups = groupTrips(trips);
  const up = groups.filter((g) => !g.past).sort((a, b) => new Date(a.next.sched_dep) - new Date(b.next.sched_dep));
  const past = groups.filter((g) => g.past).reverse();
  let html = "";
  if (!state.places.length) {
    html += `<a class="nudge" href="#/settings">${ic("home", "lg")}<span><b>Add your home</b>
      <span>So Puntuale can tell you when to leave and how to get back.</span></span></a>`;
  }
  if (!trips.length) {
    html += `<div class="empty">${ic("luggage")}<h2>No trips yet</h2><p>Add a flight or train and Puntuale will tell you how often it runs late,
      remind you to pack your passport and show the ways home when you land.</p>
      <button class="btn" id="first-trip">${ic("add")} Add your first trip</button></div>`;
  }
  if (up.length) {
    html += postcard(up[0], true);
    if (up.length > 1) html += `<h2 class="section-title">Later</h2>` + up.slice(1).map((t) => postcard(t, false)).join("");
  }
  if (past.length) html += `<details class="more"><summary class="past-sum">Past trips (${past.length})</summary><div class="past-list">${past.map(pastRow).join("")}</div></details>`;
  if (trips.length && !(state.config && state.config.photos === false)) html += `<p class="credits-note">Photos from Wikimedia Commons. Each trip credits its photographer.</p>`;
  $("main").innerHTML = html;
  revealPhotos();
  const first = $("#first-trip");
  if (first) first.addEventListener("click", () => { location.hash = "#/add"; });
  fillPhotos([...up, ...past].map((g) => g.dest));
}

/* ---------------------------------------------------------------- typeahead */
function typeahead(input, fetcher, render, onPick) {
  let box = null, timer = null, items = [], asked = 0;
  const close = () => { if (box) box.remove(); box = null; };
  input.addEventListener("input", () => {
    clearTimeout(timer);
    input.dataset.code = "";
    timer = setTimeout(async () => {
      const q = input.value.trim(), mine = ++asked;
      if (q.length < 2) { close(); return; }
      let failed = null;
      try { items = await fetcher(q); } catch (e) { items = []; failed = e.message; }
      if (mine !== asked) return;  // a newer search is under way
      close();
      if (!items.length && !failed) return;
      box = document.createElement("div");
      box.className = "suggest";
      box.innerHTML = failed ? `<p class="err">Search failed: ${esc(failed)}</p>`
        : items.map((it, i) => `<button type="button" data-i="${i}">${render(it)}</button>`).join("");
      input.parentElement.appendChild(box);
      box.addEventListener("mousedown", (e) => e.preventDefault());
      $$("button", box).forEach((b) => b.addEventListener("click", () => { onPick(items[+b.dataset.i]); close(); }));
    }, 180);
  });
  input.addEventListener("blur", () => setTimeout(close, 200));
}
const stationFetch = async (q) => (await api(`/search/stations?q=${encodeURIComponent(q)}`)).results;
const stationRender = (s) => `<span class="code">${esc(s.crs)}</span><span>${esc(s.name)}</span>`;
const airportFetch = async (q) => (await api(`/search/airports?q=${encodeURIComponent(q)}`)).results;
const airportRender = (a) => `<span class="code">${esc(a.iata)}</span><span>${esc(a.name)}<br><span class="small muted">${esc(a.city)} · ${esc(a.country)}</span></span>`;
const itStationFetch = async (q) => (await api(`/search/it-stations?q=${encodeURIComponent(q)}`)).results;
const itStationRender = (s) => `<span>${ic("train", "sm")}</span><span>${esc(s.name)}${s.area ? `<br><span class="small muted">${esc(s.area)}</span>` : ""}</span>`;
const placeFetch = async (q) => (await api(`/search/places?q=${encodeURIComponent(q)}`)).results;
const placeRender = (p) => `<span>${ic("pin", "sm")}</span><span>${esc(p.name)}<br><span class="small muted">${esc(p.area || p.type || "")}</span></span>`;

/* ---------------------------------------------------------------- add trip */
function extrasHtml(kind) {
  return `<div id="extras" hidden>
    <div class="section-title">Your details (stay on your Pi)</div>
    <div class="row"><label class="f">Booking ref<input class="in" id="x-ref" autocomplete="off" autocapitalize="characters"></label>
    ${kind === "flight" ? `<label class="f">Seat<input class="in" id="x-seat" autocomplete="off" autocapitalize="characters"></label>` : `<span></span>`}</div>
    <label class="f">Staying at (optional, for the ways there)<div class="typeahead"><input class="in" id="x-stay" placeholder="Hotel or address" autocomplete="off"></div></label>
    <label class="f">Notes<textarea class="in" id="x-notes" placeholder="Anything to remember"></textarea></label>
    <div class="actions"><button class="btn block" id="x-save">${ic("check")} Save trip</button></div>
  </div>`;
}
/* "Staying at": a place counts once it is picked from the suggestions; typing again drops the pick. */
function stayField(input) {
  input.addEventListener("input", () => { delete input.dataset.lat; delete input.dataset.lon; });
  typeahead(input, placeFetch, placeRender, (p) => { input.value = p.name; input.dataset.lat = p.lat; input.dataset.lon = p.lon; });
}
const stayPicked = (input) => (input.dataset.lat ? { name: input.value, lat: +input.dataset.lat, lon: +input.dataset.lon } : null);
const STAY_PICK = "Pick where you're staying from the suggestions, or clear the field.";

function collectExtras() {
  const stayEl = $("#x-stay");
  if (stayEl.value.trim() && !stayEl.dataset.lat) throw new Error(STAY_PICK);
  return {
    booking_ref: $("#x-ref").value || null,
    seat: ($("#x-seat") || {}).value || null,  // only flights have a seat field
    notes: $("#x-notes").value || null,
    stay: stayPicked(stayEl),
  };
}
function bindExtras(saveFn) {
  stayField($("#x-stay"));
  $("#x-save").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const trip = await saveFn();
      const n = trip.reminders.filter((r) => r.status === "pending" && r.enabled).length;
      toast(n ? `Trip saved. ${n} ${n === 1 ? "reminder" : "reminders"} set.` : "Trip saved. No reminders set.");
      location.hash = `#/trip/${trip.id}`;
    } catch (err) { toast(err.message); btn.disabled = false; }
  });
}
const showExtras = () => { $("#extras").hidden = false; };

function viewAdd() {
  clearTimers();
  const k = state.add.kind;
  app.innerHTML = bar("Add a trip") + `<main>
    <div class="seg" role="tablist">
      ${Object.entries(KIND).map(([key, v]) => `<button class="${key === k ? "on" : ""}" data-kind="${key}">${ic(v.icon, "sm")}${esc(v.label)}</button>`).join("")}
    </div>
    <div class="card" id="form"></div></main>`;
  bindBar();
  $$("[data-kind]").forEach((b) => b.addEventListener("click", () => { state.add.kind = b.dataset.kind; viewAdd(); }));
  ({ flight: formFlight, uk_rail: formUk, it_rail: formIt })[k]();
}

/* Read flights from a pasted booking email or a boarding pass; the Pi does the reading. */
function importHtml() {
  return `<div class="actions import">
      <button class="btn tonal" id="i-paste" type="button">Paste booking email</button>
      <button class="btn tonal" id="i-scan" type="button">Scan boarding pass</button>
      <input type="file" id="i-file" accept="image/*,application/pdf" hidden></div>
    <div id="i-pastebox" hidden>
      <label class="f">Your confirmation email<textarea class="in" id="i-text" rows="6" placeholder="Open the airline's email, select all, copy, and paste it here"></textarea></label>
      <div class="actions"><button class="btn" id="i-read" type="button">Find my flights</button></div>
    </div>
    <div id="i-found"></div>`;
}
const legKey = (l) => `${l.number}|${l.date}`;
function renderImported(onPick) {
  const box = $("#i-found"), imp = state.add.imported;
  if (!box) return;
  if (!imp || !imp.flights.length) { box.innerHTML = imp && imp.error ? `<p class="err">${esc(imp.error)}</p>` : ""; return; }
  const many = imp.flights.length > 1;
  box.innerHTML = (many ? `<p class="note">Found ${imp.flights.length} flights. Tap one to add it; come back here for the next.</p>` : "")
    + imp.flights.map((l, i) => {
      const done = imp.saved.includes(legKey(l));
      const day = l.date ? fmt(l.date + "T12:00:00Z", "UTC", { weekday: "short", day: "numeric", month: "short" }) : "date?";
      return `<div class="card cand tap${done ? " done" : ""}" data-i="${i}"><div class="mode-dot">${ic(done ? "check" : "plane")}</div>
        <div class="grow"><div class="trip-route">${esc(l.number)} · ${esc(day)}</div>
        <div class="trip-sub">${l.dep && l.arr ? `${esc(l.dep)} → ${esc(l.arr)}` : ""}${l.dep_time ? ` · ${esc(l.dep_time)}` : ""}${l.seat ? ` · seat ${esc(l.seat)}` : ""}${done ? " · added" : ""}</div></div></div>`;
    }).join("");
  $$(".cand", box).forEach((el) => el.addEventListener("click", () => {
    $$(".cand", box).forEach((x) => x.classList.remove("on"));
    el.classList.add("on");
    onPick(imp.flights[+el.dataset.i]);
  }));
  const left = imp.flights.filter((l) => !imp.saved.includes(legKey(l)));
  const fresh = imp.fresh;
  imp.fresh = false;
  if (fresh && left.length === 1) $(`.cand[data-i="${imp.flights.indexOf(left[0])}"]`, box).click();
}
function bindImport(onPick) {
  const got = (res) => {
    state.add.imported = { flights: res.flights || [], error: res.error, saved: [], fresh: true };
    renderImported(onPick);
    if (!res.flights || !res.flights.length) toast(res.error || "No flights found.");
  };
  $("#i-paste").addEventListener("click", () => {
    $("#i-pastebox").hidden = !$("#i-pastebox").hidden;
    if (!$("#i-pastebox").hidden) $("#i-text").focus();
  });
  $("#i-read").addEventListener("click", (e) => {
    const text = $("#i-text").value.trim();
    if (!text) { toast("Paste the email first."); return; }
    busy(e.currentTarget, "Reading…", async () => { got(await api("/parse/booking", { method: "POST", body: { text } })); $("#i-pastebox").hidden = true; });
  });
  $("#i-scan").addEventListener("click", () => $("#i-file").click());
  $("#i-file").addEventListener("change", (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    busy($("#i-scan"), "Reading…", async () => got(await api("/parse/boarding-pass", { method: "POST", file })));
  });
  renderImported(onPick);
}

function formFlight() {
  const f = $("#form");
  f.innerHTML = `${importHtml()}<div class="row"><label class="f">Flight number<input class="in" id="f-num" placeholder="FR8346" autocapitalize="characters" autocomplete="off"></label>
    <label class="f">Date<input class="in" type="date" id="f-date" value="${todayIso()}"></label></div>
    <div class="actions"><button class="btn text" id="f-manual">Enter manually</button><button class="btn" id="f-find">Find flight</button></div>
    <div id="f-results"></div>
    <div id="f-man" hidden>
      <div class="row"><label class="f">From<div class="typeahead"><input class="in" id="m-dep" placeholder="STN" autocomplete="off"></div></label>
      <label class="f">To<div class="typeahead"><input class="in" id="m-arr" placeholder="BRI" autocomplete="off"></div></label></div>
      <div class="row"><label class="f">Departs (local)<input class="in" type="time" id="m-dt"></label>
      <label class="f">Arrives (local)<input class="in" type="time" id="m-at"></label></div>
    </div>${extrasHtml("flight")}`;
  let chosen = null, manual = false, hint = null;
  const pickAirport = (el) => (a) => { el.value = `${a.iata} · ${a.city}`; el.dataset.code = a.iata; };
  typeahead($("#m-dep"), airportFetch, airportRender, pickAirport($("#m-dep")));
  typeahead($("#m-arr"), airportFetch, airportRender, pickAirport($("#m-arr")));
  $("#f-manual").addEventListener("click", () => {
    manual = true; chosen = null; $("#f-man").hidden = false; $("#f-results").innerHTML = ""; showExtras();
    if (hint) {  // fill what the email or pass told us, so only the gaps are left
      if (hint.dep && !$("#m-dep").value) { $("#m-dep").value = hint.dep; $("#m-dep").dataset.code = hint.dep; }
      if (hint.arr && !$("#m-arr").value) { $("#m-arr").value = hint.arr; $("#m-arr").dataset.code = hint.arr; }
      if (hint.dep_time && !$("#m-dt").value) $("#m-dt").value = hint.dep_time;
      if (hint.arr_time && !$("#m-at").value) $("#m-at").value = hint.arr_time;
    }
  });
  bindImport((leg) => {
    hint = leg;
    $("#f-num").value = leg.number;
    if (leg.date) $("#f-date").value = leg.date;
    $("#x-ref").value = leg.booking_ref || "";
    $("#x-seat").value = leg.seat || "";
    for (const id of ["#m-dep", "#m-arr", "#m-dt", "#m-at"]) { $(id).value = ""; $(id).dataset.code = ""; }
    if (leg.date) $("#f-find").click(); else toast("Pick the date, then tap Find flight.");
  });
  $("#f-find").addEventListener("click", (e) => {
    const num = $("#f-num").value.trim(), day = $("#f-date").value;
    if (!num || !day) { toast("Enter the flight number and date."); return; }
    busy(e.currentTarget, "Looking…", async () => {
      const res = await api("/lookup/flight", { method: "POST", body: { number: num, date: day } });
      const box = $("#f-results");
      if (!res.candidates.length) {
        box.innerHTML = `<p class="err">${esc(res.error || "Not found.")}</p>`;
        $("#f-manual").click();
      } else {
        box.innerHTML = res.candidates.map((c, i) => `<div class="card cand tap" data-i="${i}">
          <div class="mode-dot">${ic("plane")}</div><div class="grow"><div class="trip-route">${esc(c.dep_code)} ${fTime(c.sched_dep, c.dep_tz)} → ${esc(c.arr_code)} ${c.sched_arr ? fTime(c.sched_arr, c.arr_tz) : ""}</div>
          <div class="trip-sub">${esc(c.dep_city || c.dep_name)} → ${esc(c.arr_city || c.arr_name)}${c.operator ? " · " + esc(c.operator) : ""}</div></div></div>`).join("")
          + (res.error ? `<p class="note">${esc(res.error)}</p>` : "");
        $$(".cand", box).forEach((el) => el.addEventListener("click", () => {
          $$(".cand", box).forEach((x) => x.classList.remove("on"));
          el.classList.add("on"); chosen = res.candidates[+el.dataset.i]; manual = false; $("#f-man").hidden = true; showExtras();
        }));
        if (res.candidates.length === 1) $(".cand", box).click();
      }
    });
  });
  bindExtras(async () => {
    const day = $("#f-date").value, num = $("#f-num").value.trim();
    const body = { kind: "flight", date: day, number: num, ...collectExtras() };
    if (chosen && !manual) body.candidate = chosen;
    else {
      Object.assign(body, { dep: $("#m-dep").dataset.code || $("#m-dep").value.trim().slice(0, 3),
        arr: $("#m-arr").dataset.code || $("#m-arr").value.trim().slice(0, 3), dep_time: $("#m-dt").value, arr_time: $("#m-at").value || null });
    }
    const trip = await api("/trips", { method: "POST", body });
    if (state.add.imported && hint) state.add.imported.saved.push(legKey(hint));
    return trip;
  });
}

function formUk() {
  const f = $("#form");
  f.innerHTML = `<label class="f">From<div class="typeahead"><input class="in" id="u-dep" placeholder="London Liverpool Street" autocomplete="off"></div></label>
    <label class="f">To<div class="typeahead"><input class="in" id="u-arr" placeholder="Stansted Airport" autocomplete="off"></div></label>
    <div class="row3"><label class="f">Date<input class="in" type="date" id="u-date" value="${todayIso()}"></label>
    <label class="f">Departs<input class="in" type="time" id="u-dt"></label><label class="f">Arrives<input class="in" type="time" id="u-at"></label></div>
    <p class="note">Use the scheduled time on your ticket: delay history is looked up for exactly that departure.</p>${extrasHtml("uk_rail")}`;
  const pick = (el) => (s) => { el.value = s.name; el.dataset.code = s.crs; };
  typeahead($("#u-dep"), stationFetch, stationRender, pick($("#u-dep")));
  typeahead($("#u-arr"), stationFetch, stationRender, pick($("#u-arr")));
  showExtras();
  bindExtras(async () => {
    const dep = $("#u-dep").dataset.code, arr = $("#u-arr").dataset.code;
    if (!dep || !arr) throw new Error("Pick both stations from the suggestions.");
    if (!$("#u-dt").value) throw new Error("Add the departure time.");
    return api("/trips", { method: "POST", body: { kind: "uk_rail", date: $("#u-date").value, dep, arr,
      dep_time: $("#u-dt").value, arr_time: $("#u-at").value || null, ...collectExtras() } });
  });
}

function formIt() {
  const f = $("#form");
  f.innerHTML = `<div class="row"><label class="f">Train number<input class="in" id="i-num" placeholder="9580" inputmode="numeric" autocomplete="off"></label>
    <label class="f">Date<input class="in" type="date" id="i-date" value="${todayIso()}"></label></div>
    <label class="f">Get on at<div class="typeahead"><input class="in" id="i-board" placeholder="Bari Centrale" autocomplete="off"></div></label>
    <div class="actions"><button class="btn" id="i-find">Find train</button></div>
    <div id="i-res"></div>${extrasHtml("it_rail")}`;
  let pickState = null;
  const board = $("#i-board");
  const pickInto = (el) => (s) => { el.value = s.name; el.dataset.code = s.id; };
  typeahead(board, itStationFetch, itStationRender, pickInto(board));
  const manual = (msg) => {
    pickState = { cand: null };
    $("#i-res").innerHTML = `${msg ? `<p class="note">${esc(msg)}</p>` : ""}
      <label class="f">Get off at<div class="typeahead"><input class="in" id="i-to-t" placeholder="Taranto" autocomplete="off"></div></label>
      <div class="row"><label class="f">Departs<input class="in" type="time" id="i-dt"></label><label class="f">Arrives<input class="in" type="time" id="i-at"></label></div>`;
    typeahead($("#i-to-t"), itStationFetch, itStationRender, pickInto($("#i-to-t")));
    showExtras();
  };
  $("#i-find").addEventListener("click", (e) => {
    const num = $("#i-num").value.trim(), day = $("#i-date").value;
    if (!num) { toast("Enter the train number."); return; }
    if (!board.value.trim()) { toast("Enter the station where you get on."); return; }
    busy(e.currentTarget, "Looking…", async () => {
      const res = await api("/lookup/it-train", { method: "POST", body: { number: num, date: day,
        from_id: board.dataset.code || null, from_name: board.value.trim() } });
      if (!res.candidates.length) manual(res.error || "Not found.");
      else {
        const c = res.candidates[0];
        pickState = { cand: c };
        const opts = c.stops.map((s, i) => `<option value="${i}">${esc(s.name)}${s.dep || s.arr ? `, ${fTime(s.dep || s.arr, "Europe/Rome")}` : ""}</option>`).join("");
        $("#i-res").innerHTML = `<p class="note">${esc(c.name)}${c.operator ? `, ${esc(c.operator)}` : ""}: ${esc(c.origin_name)} to ${esc(c.destination)}.</p>
          <div class="row"><label class="f">Get on at<select class="in" id="i-from">${opts}</select></label>
          <label class="f">Get off at<select class="in" id="i-to">${opts}</select></label></div>
          <div class="row"><label class="f">Departs<input class="in" type="time" id="i-dt"></label><label class="f">Arrives<input class="in" type="time" id="i-at"></label></div>`;
        $("#i-from").value = String(c.board_index || 0);
        $("#i-to").value = String(c.stops.length - 1);
        const sync = () => {
          const a = c.stops[+$("#i-from").value], b = c.stops[+$("#i-to").value];
          if (a && a.dep) $("#i-dt").value = localParts(a.dep, "Europe/Rome").time;
          if (b && b.arr) $("#i-at").value = localParts(b.arr, "Europe/Rome").time;
        };
        $("#i-from").addEventListener("change", sync); $("#i-to").addEventListener("change", sync); sync();
        showExtras();
      }
    });
  });
  bindExtras(async () => {
    if (!pickState) throw new Error("Find the train first.");
    const c = pickState.cand;
    let depName, arrName, depCode, arrCode;
    if (c) {
      const i = +$("#i-from").value, j = +$("#i-to").value;
      if (j <= i) throw new Error("Pick a stop after the one where you get on.");
      depName = c.stops[i].name; arrName = c.stops[j].name; depCode = c.stops[i].code; arrCode = c.stops[j].code;
    } else {
      depName = board.value.trim(); arrName = $("#i-to-t").value.trim();
      depCode = board.dataset.code || null; arrCode = $("#i-to-t").dataset.code || null;
      if (!arrName) throw new Error("Add the station where you get off.");
    }
    if (!$("#i-dt").value) throw new Error("Add the departure time.");
    return api("/trips", { method: "POST", body: { kind: "it_rail", date: $("#i-date").value,
      number: c ? c.number : $("#i-num").value.trim(), dep_name: depName, arr_name: arrName, dep_code: depCode, arr_code: arrCode,
      trip_id: c ? c.trip_id : null, stops: c ? c.stops : null, operator: c ? c.operator : null,
      dep_time: $("#i-dt").value, arr_time: $("#i-at").value || null, ...collectExtras() } });
  });
}

/* ---------------------------------------------------------------- trip detail */
const onwardTitle = (t) => (t.kind === "flight" ? "After you land" : "After you arrive");

async function viewTrip(id) {
  clearTimers();
  app.innerHTML = `<div class="topbar" aria-hidden="true"><span id="tb-title"></span></div>
    <button class="float-btn back" data-act="back" aria-label="Back">${ic("back")}</button>
    <div class="float-tools"><button class="float-btn" id="t-edit" aria-label="Edit trip">${ic("edit")}</button>
      <button class="float-btn" id="t-refresh" aria-label="Refresh">${ic("refresh")}</button></div>
    <div id="trip"><div class="hero poster-flight"></div><div class="sheet"><div class="sheet-in"><div class="sk"></div><div class="sk"></div></div></div></div>`;
  bindBar();
  $("#t-edit").addEventListener("click", () => {
    const d = $("#c-details");
    if (!d || !d.innerHTML) return;
    d.open = true;
    d.scrollIntoView({ behavior: "smooth", block: "start" });
    setTimeout(() => { const f = $("#d-num") || $("#d-date"); if (f) f.focus({ preventScroll: true }); }, 450);
  });
  const here = stillHere(), shown = (fn) => (x) => { if (here()) fn(x); };
  let t;
  try { t = await api(`/trips/${id}`); } catch (e) { if (here()) $(".sheet-in").innerHTML = errorCard(e); return; }
  if (!here()) return;
  document.title = `${destTitle(t)} | Puntuale`;
  $("#tb-title").textContent = destTitle(t);
  const onScroll = () => {
    const hero = $(".hero");
    document.body.classList.toggle("scrolled", !!hero && window.scrollY > hero.offsetHeight - 70);
  };
  state.onScroll = onScroll;
  window.addEventListener("scroll", onScroll, { passive: true });
  $("#trip").innerHTML = tripHero(t) + `<div class="sheet"><div class="sheet-in">
      <div id="c-live"></div>
      <div id="c-map"></div>
      ${pass(t)}
      ${sameBooking(t)}
      ${bookingIssues(t)}
      <div id="c-leave"></div>
      <section class="sec" id="c-punct"><h2>How punctual it is</h2><div class="panel"><div class="sk"></div><div class="sk"></div></div></section>
      <details class="sec fold" id="c-routes">${fold(onwardTitle(t), "Loading")}</details>
      <details class="sec fold" id="c-rem"></details>
      <details class="sec fold" id="c-check"></details>
      <details class="sec fold" id="c-details"></details>
      <div id="ph-credit">${creditHtml(t.photo)}</div></div></div>`;
  flightMapInit(t);
  if (t.state !== "past") renderLive({ live: t.live, in_window: t.state === "live" }, t);
  revealPhotos($("#trip"));
  if (!t.photo) fillPhotos([t]);
  renderReminders(t); renderChecklist(t); renderDetails(t); bindIssues(t);
  const load = (refresh) => {
    const r = refresh ? "?refresh=1" : "";
    return Promise.all([
      loadKit(t),
      api(`/trips/${id}/stats${r}`).then(shown(renderPunct)).catch(shown((e) => { $("#c-punct").innerHTML = `<h2>How punctual it is</h2><div class="panel"><p class="err">${esc(e.message)}</p></div>`; })),
      api(`/trips/${id}/routes${r}`).then(shown((d) => renderRoutes(d, t))).catch(shown((e) => { $("#c-routes").innerHTML = fold(onwardTitle(t), "Couldn't load routes", `<div class="panel"><p class="err">${esc(e.message)}</p></div>`); })),
      // opening a trip offline is normal and the status box says when it was last updated; a refresh you asked for reports its failure
      t.state !== "past" && (lowData() && t.kind === "flight" && t.state === "live" ? pulse(t, refresh) :
        api(`/trips/${id}/live${r}`).then(shown((d) => renderLive(d, t))).catch(shown((e) => { if (refresh) toast(`Live status not refreshed: ${e.message}`); }))),
    ]);
  };
  load(false);
  $("#t-refresh").addEventListener("click", async (e) => {
    const b = e.currentTarget;
    b.disabled = true; b.classList.add("spin");
    await load(true);
    b.disabled = false; b.classList.remove("spin");
  });
  if (t.state === "live") {
    // Plane Wi-Fi mode: a few hundred bytes every 5 minutes instead of the full status every minute.
    state.timers.push(setInterval(() => { if (!(lowData() && t.kind === "flight")) api(`/trips/${id}/live`).then(shown((d) => renderLive(d, t))).catch(() => {}); }, 60000));
    state.timers.push(setInterval(() => { if (lowData() && t.kind === "flight" && navigator.onLine) pulse(t); }, 300000));
  }
  if (t.kind === "flight" && t.state !== "past") state.timers.push(setInterval(() => drawFlight(), 15000));  // the expected position moves on, signal or not
}

/* A section that stays shut until tapped, with a one-line summary so it's useful closed. */
function fold(title, summary, body = "") {
  return `<summary><span class="fold-h"><h2>${esc(title)}</h2><span class="fold-sum">${esc(summary)}</span></span>${ic("chevron", "fold-ic")}</summary>
    <div class="fold-body">${body}</div>`;
}

/* Every leg on the same booking as one itinerary, this one marked, with the time on the ground between them. */
function sameBooking(t) {
  const legs = [t, ...(t.booking_legs || [])].sort((a, b) => new Date(a.sched_dep) - new Date(b.sched_dep));
  if (legs.length < 2) return "";
  const ref = String(t.booking_ref || "").trim().toUpperCase();
  const row = (l) => {
    const inner = `<span class="it-time">${fTime(l.sched_dep, l.dep_tz)}</span>
      <span class="it-route"><b>${esc(l.dep_code || l.dep_name || "")}</b>${ic(KIND[l.kind].icon, "sm")}<b>${esc(l.arr_code || l.arr_name || "")}</b></span>
      <span class="it-meta">${esc([l.code, fDay(l.sched_dep, l.dep_tz)].filter(Boolean).join(", "))}</span>`;
    return l.id === t.id ? `<div class="it-leg here" aria-current="page">${inner}</div>` : `<a class="it-leg" href="#/trip/${l.id}">${inner}</a>`;
  };
  return `<nav class="itin" aria-label="Itinerary for booking ${esc(ref)}"><h3>Booking ${esc(ref)}</h3>
    ${legs.map((l, i) => (i ? stopRow(stopover(legs[i - 1], l)) : "") + row(l)).join("")}</nav>`;
}

/* A booking's legs checked against each other: a connection saved on the wrong day, or the booking reference
   typed as a flight number. Each with a one-tap fix. */
function bookingIssues(t) {
  const list = t.booking_issues || [];
  if (!list.length) return "";
  return `<div class="checkbook" role="status"><h3>${ic("bell", "sm")} Check booking ${esc(String(t.booking_ref || "").trim().toUpperCase())}</h3>
    ${list.map((x, i) => `<p>${esc(x.text)}</p><button class="btn ${x.action.method === "DELETE" ? "danger" : "tonal"}" data-fix="${i}">${esc(x.action.label)}</button>`).join("")}</div>`;
}
function bindIssues(t) {
  $$("[data-fix]").forEach((b) => {
    const a = t.booking_issues[+b.dataset.fix].action;
    const fix = async () => {
      b.disabled = true;
      try {
        if (a.method === "DELETE") { await api(`/trips/${a.trip_id}`, { method: "DELETE" }); await forgetCached(a.trip_id); }
        else await api(`/trips/${a.trip_id}`, { method: "PUT", body: a.body });
        toast(a.method === "DELETE" ? "Deleted" : "Moved");
        if (a.method === "DELETE" && a.trip_id === t.id) location.hash = "#/"; else route();
      } catch (e) { toast(e.message); b.disabled = false; }
    };
    if (a.method === "DELETE") twoTap(b, "Tap again to delete", fix); else b.addEventListener("click", fix);
  });
}

function tripHero(t) {
  const when = t.state === "past" ? "" : `, ${esc(whenLabel(t).toLowerCase())}`;
  return `<header class="hero poster-${POSTER[t.kind]}" data-ph="${t.id}">${photoImg(t.photo)}${posterIcon(t)}
    <div class="hero-text"><h1>${esc(destTitle(t))}</h1>${destStation(t) ? `<p class="hero-station">${esc(destStation(t))}</p>` : ""}
      <p>${esc(fDayLong(t.sched_dep, t.dep_tz))}${when}</p></div></header>`;
}

/* The boarding pass: where from and to, when, and the references you get asked for. */
function pass(t) {
  const mins = t.sched_arr ? (new Date(t.sched_arr) - new Date(t.sched_dep)) / 60000 : null;
  const long = t.kind === "it_rail";
  const code = (side) => (long ? t[`${side}_name`] : t[`${side}_code`] || t[`${side}_name`]) || "?";
  const place = (side) => (t.kind === "flight" ? shortName(t[`${side}_name`]) : t.kind === "uk_rail" ? t[`${side}_name`] : "");
  const tzNote = t.sched_arr && t.arr_tz !== t.dep_tz ? `<small>${esc(tzAbbr(t.sched_arr, t.arr_tz))}</small>` : "";
  const facts = [];
  if (t.code) facts.push([t.kind === "flight" ? "Flight" : "Train", t.code]);
  if (t.operator) facts.push(["Operator", t.operator]);
  if (t.booking_ref && !(t.booking_legs || []).length) facts.push(["Booking ref", t.booking_ref]);
  if (t.seat) facts.push(["Seat", t.seat]);
  return `<article class="pass" aria-label="Trip summary">
    <div class="pass-top">
      <div><div class="code${long ? " long" : ""}">${esc(code("dep"))}</div><div class="time">${fTime(t.sched_dep, t.dep_tz)}</div><div class="place">${esc(place("dep"))}</div></div>
      <div class="mid">${ic(KIND[t.kind].icon)}<span>${esc(mins ? dur(mins) : "")}</span></div>
      <div class="r"><div class="code${long ? " long" : ""}">${esc(code("arr"))}</div>
        <div class="time">${t.sched_arr ? fTime(t.sched_arr, t.arr_tz) : "–"}${tzNote}</div><div class="place">${esc(place("arr"))}</div></div>
    </div>
    ${facts.length ? `<div class="perf" aria-hidden="true"></div>
    <dl class="facts">${facts.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>` : ""}
  </article>`;
}

const TRACK_LABEL = { flight: "Track on FlightAware", uk_rail: "Live departures", it_rail: "Station board" };
const LIVE_LEAD = { flight: "4 h", uk_rail: "2 h", it_rail: "90 min" };

function trackLink(t, url) {
  url = url || t.track_url;
  return url && TRACK_LABEL[t.kind] ? `<a class="btn tonal trackbtn" href="${href(url)}" target="_blank" rel="noopener noreferrer">${ic("open", "sm")} ${TRACK_LABEL[t.kind]}</a>` : "";
}

function renderLive(d, t) {
  const el = $("#c-live");
  if (!el) return;
  const l = d.live;
  if (!d.in_window && !(l && l.found)) {
    const u = t.track_url && TRACK_LABEL[t.kind] ? `<a href="${href(t.track_url)}" target="_blank" rel="noopener noreferrer">${TRACK_LABEL[t.kind]}</a>` : "";
    el.innerHTML = `<p class="live-note">Live updates start ${LIVE_LEAD[t.kind]} before departure.${u ? ` ${u}` : ""}</p>`;
    return;
  }
  const url = l && l.fa_id ? `https://www.flightaware.com/live/flight/id/${encodeURIComponent(l.fa_id)}` : t.track_url;
  if (!l) {
    el.innerHTML = `<div class="status"><div class="s-main"><b>Live</b><span><span class="pulse"></span>Checking</span></div><div></div></div>
      <div class="live-links">${trackLink(t, url)}</div>`;
    return;
  }
  const flight = t.kind === "flight";
  const st = liveStatus(l, t.kind) || { tone: "neutral", text: l.status || "No live data yet" };
  const spot = flight ? l.gate : l.platform;
  const dep = l.dep_act || l.dep_est, arr = l.arr_act || l.arr_est;
  const cells = [];
  if (dep) cells.push(`<div><b>${fTime(dep, t.dep_tz)}</b><span>${l.dep_act ? "Left at" : "Expected to leave"}</span></div>`);
  if (arr) cells.push(`<div><b>${fTime(arr, t.arr_tz)}</b><span>${l.arr_act ? "Arrived at" : "Expected to arrive"}</span></div>`);
  if (!flight && l.arr_platform) cells.push(`<div><b>${esc(l.arr_platform)}</b><span>Arrival platform</span></div>`);
  if (flight && l.terminal) cells.push(`<div><b>${esc(l.terminal)}</b><span>Terminal</span></div>`);
  if (flight && l.baggage) cells.push(`<div><b>${esc(l.baggage)}</b><span>Baggage belt</span></div>`);
  const SOURCE = { flightaware: "FlightAware", aerodatabox: "AeroDataBox", ldb: "National Rail", rfi: "RFI station boards", transitous: "Transitous" };
  const said = `Live${l.source ? ` from ${SOURCE[l.source] || l.source}` : ""}`;
  const src = l.fetched_at ? `updated ${fTime(l.fetched_at)}` : "";
  const ex = d.explain;
  const why = ex && (ex.reasons || []).length ? `<div class="why">${ex.headline ? `<p class="why-h">${esc(ex.headline)}</p>` : ""}
      <ul>${ex.reasons.map((r) => `<li class="${esc(r.tone)}">${esc(r.text)}</li>`).join("")}</ul></div>` : "";
  el.innerHTML = `<div class="status ${st.tone}" aria-live="polite">
      <div class="s-main"><b>${esc(st.text)}</b><span><span class="pulse"></span>${esc(said)}${src ? `, ${esc(src)}` : ""}</span></div>
      <div class="s-spot">${spot ? `<b>${esc(spot)}</b><span>${flight ? "Gate" : "Platform"}${l.platform_changed ? ", changed" : ""}</span>` : ""}</div>
      ${cells.length ? `<div class="status-grid">${cells.join("")}</div>` : ""}</div>
    ${why || (l.reason ? `<p class="note">${esc(l.reason)}</p>` : "")}${l.error ? `<p class="err">${esc(l.error)}</p>` : ""}
    <div class="live-links">${trackLink(t, url)}${flight ? lowDataBtn() : ""}</div>`;
  bindLowData(t);
  if (flight) {
    fm.lv = l; fm.lvAt = Date.now();
    if (l.found && !lowData()) loadMap(t); else drawFlight();
  }
}

/* ---------------------------------------------------------------- the flight on a map, offline too
   The phone draws it (map.js) from land and borders it keeps offline. Before take-off it shows your plane
   wherever it is, often flying in to collect you; in the air, where it is, or where it should be by now when
   there is no signal (worked out from the last times the app had), so the map keeps moving at 10,000 m. */
const LOWDATA_KEY = "puntuale-lowdata";
const lowData = () => { try { return localStorage.getItem(LOWDATA_KEY) === "1"; } catch (e) { return false; } };
const fm = { t: null, lv: null, lvAt: 0, m: null, mAt: 0, map: null, tag: null, explain: null };
const mapAsked = new Set();  // trips whose map is on its way: a second ask would buy a second position

function flightMapInit(t) {
  if (fm.map) { fm.map.destroy(); fm.map = null; }
  Object.assign(fm, { t, lv: t.live || null, lvAt: 0, m: null, mAt: 0, tag: null });
  const box = $("#c-map");
  if (!box || t.kind !== "flight" || t.dep_lat == null || t.arr_lat == null || typeof PMap === "undefined") return;
  box.innerHTML = `<div class="mapcard"><div class="pmap-box"></div><div id="c-fly"></div><p class="src" id="map-note"></p></div>`;
  fm.map = PMap.create($(".pmap-box", box), { height: 260 });
  drawFlight(true);
}

async function loadMap(t) {
  if (mapAsked.has(t.id)) return;
  mapAsked.add(t.id);
  const here = stillHere();
  let m;
  try { m = await api(`/trips/${t.id}/map`); } catch (e) { return; } finally { mapAsked.delete(t.id); }
  if (!here() || !m.map) return;
  fm.m = m; fm.mAt = Date.now();
  drawFlight();
}

/* Plane Wi-Fi mode: everything in one small answer (/pulse), only when it changed. */
async function pulse(t, loud) {
  const here = stillHere();
  try {
    const r = await fetch(`/api/trips/${t.id}/pulse`, { headers: fm.tag ? { "If-None-Match": fm.tag } : {}, cache: "no-store" });
    if (!here()) return;
    if (r.status === 304) { fm.lvAt = fm.mAt = Date.now(); drawFlight(); if (loud) toast("No change"); return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    fm.tag = r.headers.get("ETag");
    const p = await r.json();
    if (!here()) return;
    const k = ["dep_sched", "dep_est", "dep_act", "dep_off", "arr_sched", "arr_est", "arr_act", "arr_on_est"];
    const lv = { ...(fm.lv || {}), found: true, status: p.s, cancelled: !!p.c, gate: p.g, baggage: p.b, fetched_at: p.f };
    k.forEach((key, i) => { lv[key] = p.t[i]; });
    const sched = new Date(lv.dep_sched || t.sched_dep), est = lv.dep_act || lv.dep_est;
    lv.dep_delay_now = est ? Math.round((new Date(est) - sched) / 60000) : lv.dep_delay_now;
    if (lv.arr_sched && (lv.arr_act || lv.arr_est)) lv.arr_delay_now = Math.round((new Date(lv.arr_act || lv.arr_est) - new Date(lv.arr_sched)) / 60000);
    const pos = (a, src) => (a ? { lat: a[0], lon: a[1], heading: a[2], alt_ft: a[3], speed_kt: a[4], at: a[5], estimated: !!a[6], source: a[6] ? "estimate" : src } : null);
    fm.m = { ...(fm.m || {}), position: pos(p.p, "radar"), inbound_position: pos(p.i, "radar"), airborne: !!(lv.dep_act && !lv.arr_act) };
    fm.mAt = Date.now();
    renderLive({ live: lv, in_window: true, explain: { headline: p.h, reasons: (p.r || []).map((text) => ({ text, tone: "warn" })) } }, t);
  } catch (e) { if (loud) toast(`Not refreshed: ${e.message}`); }
}

const lowDataBtn = () => `<button type="button" class="btn text lowdata" aria-pressed="${lowData()}">${ic("gps", "sm")} Plane Wi‑Fi mode${lowData() ? ": on" : ""}</button>`;
function bindLowData(t) {
  const b = $("#c-live .lowdata");
  if (!b) return;
  b.title = "Updates every 5 minutes in a few hundred bytes. Without signal the map keeps going from the last times.";
  b.addEventListener("click", () => {
    const on = !lowData();
    try { localStorage.setItem(LOWDATA_KEY, on ? "1" : "0"); } catch (e) { /* private mode */ }
    toast(on ? "Plane Wi-Fi mode: small updates every 5 minutes" : "Plane Wi-Fi mode off");
    b.setAttribute("aria-pressed", String(on));
    b.innerHTML = `${ic("gps", "sm")} Plane Wi‑Fi mode${on ? ": on" : ""}`;
    if (on && navigator.onLine) pulse(t); else if (!on) loadMap(t);
  });
}

/* Where the flight should be now, from the last times the app had: works with no signal at all. */
function flightNow(t, lv, now = Date.now()) {
  const ms = (x) => (x ? new Date(x).getTime() : null);
  const l = lv || {};
  const depPlan = ms(l.dep_act) || ms(l.dep_est) || ms(t.sched_dep);
  const off = ms(l.dep_off) || (ms(l.dep_act) ? ms(l.dep_act) + 12 * 60000 : null);
  const offPlan = off || ms(l.dep_off_est) || depPlan + 15 * 60000;
  const arrIn = ms(l.arr_act) || ms(l.arr_est) || ms(t.sched_arr) || depPlan + 2 * 3600000;
  const on = ms(l.arr_on_est) && ms(l.arr_on_est) > offPlan ? ms(l.arr_on_est) : arrIn - 8 * 60000;
  const phase = l.arr_act || now >= arrIn ? "landed" : off && now >= off ? "air" : now >= offPlan ? "air?" : "ground";
  const frac = phase === "landed" ? 1 : phase === "ground" ? 0 : Math.max(0, Math.min(1, (now - offPlan) / Math.max(1, on - offPlan)));
  const a = [t.dep_lat, t.dep_lon], b = [t.arr_lat, t.arr_lon];
  const [lat, lon] = PMap.along(a, b, Math.min(frac, 0.995));
  return { phase, frac, lat, lon, heading: PMap.bearing([lat, lon], b), off: offPlan, on, arrIn, km: PMap.kmBetween(a, b) };
}

function drawFlight(refit) {
  const t = fm.t;
  if (!t || !fm.map || !fm.map.alive) return;
  const lv = fm.lv || {}, m = fm.m || {};
  const now = Date.now();
  const dep = { lat: t.dep_lat, lon: t.dep_lon }, arr = { lat: t.arr_lat, lon: t.arr_lon };
  const est = flightNow(t, lv, now);
  const live = navigator.onLine && fm.mAt && now - fm.mAt < 6 * 60000;
  const radar = (p) => p && !p.estimated && (!p.at || now - new Date(p.at) < 10 * 60000);
  const airports = [
    { ...dep, code: t.dep_code, info: `<b>${esc(t.dep_name || t.dep_code)}</b><br>Leaves ${fTime(lv.dep_act || lv.dep_est || t.sched_dep, t.dep_tz)}` },
    { ...arr, code: t.arr_code, info: `<b>${esc(t.arr_name || t.arr_code)}</b><br>${lv.arr_act ? "Landed" : "Due"} ${fTime(lv.arr_act || lv.arr_est || t.sched_arr, t.arr_tz)}` },
  ];
  const routes = [{ a: [dep.lat, dep.lon], b: [arr.lat, arr.lon], dash: true, colour: "muted", width: 1.6 }];
  const planes = [], fit = [[dep.lat, dep.lon], [arr.lat, arr.lon]];
  let note = "";
  const plane = (p, colour, label, info, ghost) => planes.push({ lat: p.lat, lon: p.lon, heading: p.heading, colour, label, info, ghost });
  const altSpeed = (p) => [p.alt_ft ? `${Math.round(p.alt_ft).toLocaleString("en-GB")} ft` : "", p.speed_kt ? `${Math.round(p.speed_kt * 1.852)} km/h` : ""].filter(Boolean).join(" · ");
  const ac = [lv.aircraft_type, lv.registration].filter(Boolean).join(" ");
  if (est.phase === "air" || est.phase === "air?" || (lv.dep_act && !lv.arr_act)) {
    const p = radar(m.position) && live ? m.position : { lat: est.lat, lon: est.lon, heading: est.heading };
    const ghost = p !== m.position;
    routes.push({ a: [dep.lat, dep.lon], b: [p.lat, p.lon], colour: "blue", width: 3 });
    plane(p, "blue", "", `<b>${esc(t.code || "Your flight")}</b>${ac ? ` · ${esc(ac)}` : ""}<br>${ghost ? "Where it should be now" : esc(altSpeed(p) || "Live position")}`, ghost);
    note = ghost ? (navigator.onLine ? "Position worked out from the take-off and landing times." : "No signal: position worked out from the last times the app had. It keeps moving.")
      : `Position from ${m.position.source === "adsb" ? "ADS-B receivers (adsb.lol)" : "FlightAware"}${m.position.at ? ` at ${fTime(m.position.at)}` : ""}.`;
  } else if (lv.arr_act || est.phase === "landed") {
    routes.push({ a: [dep.lat, dep.lon], b: [arr.lat, arr.lon], colour: "blue", width: 3 });
    note = lv.arr_act ? `Landed at ${fTime(lv.arr_act, t.arr_tz)}.` : "Should have landed by now.";
  } else {
    const inb = m.inbound;
    const ip = m.inbound_position;
    if (inb && inb.from_lat != null && !inb.arr_act) {
      const from = [inb.from_lat, inb.from_lon];
      airports.push({ lat: inb.from_lat, lon: inb.from_lon, code: inb.from_code, r: 3.5, colour: "muted", info: `<b>${esc(inb.from_city || inb.from_code)}</b><br>Where your plane is coming from` });
      routes.push({ a: from, b: [dep.lat, dep.lon], dash: true, colour: "late", width: 1.6, alpha: 0.9 });
      fit.push(from);
      let p = ip;
      if ((!p || !live) && inb.dep_act) {  // no fresh sighting: where the incoming flight should be by now
        const tOff = new Date(inb.dep_off || inb.dep_act).getTime() + (inb.dep_off ? 0 : 12 * 60000);
        const tOn = new Date(inb.arr_on_est || inb.arr_est).getTime();
        const f = tOn > tOff ? Math.max(0, Math.min(0.995, (now - tOff) / (tOn - tOff))) : 0;
        const [la, lo] = PMap.along(from, [dep.lat, dep.lon], f);
        p = { lat: la, lon: lo, heading: PMap.bearing([la, lo], [dep.lat, dep.lon]), estimated: true };
      }
      const lands = inb.arr_est ? fTime(inb.arr_est, t.dep_tz) : "";
      const lateBy = inb.arr_delay_now >= 5 ? `, ${Math.round(inb.arr_delay_now)} min late` : "";
      if (p) {
        if (inb.dep_act) routes.push({ a: from, b: [p.lat, p.lon], colour: "late", width: 2.6 });
        plane(p, "late", "Your plane", `<b>Your plane${ac ? ` (${esc(ac)})` : ""}</b><br>${esc(inb.ident || "")} from ${esc(inb.from_city || inb.from_code)}${lands ? `, lands ${lands}${esc(lateBy)}` : ""}${!p.estimated && altSpeed(p) ? `<br>${esc(altSpeed(p))}` : ""}`, !!p.estimated);
        fit.push([p.lat, p.lon]);
      }
      note = !inb.dep_act ? `Your plane is still in ${inb.from_city || inb.from_code}: it flies here as ${inb.ident || "its previous flight"}${inb.dep_est ? `, leaving at ${fTime(inb.dep_est, inb.from_tz || t.dep_tz)}` : ""}.`
        : p && !p.estimated ? `Your plane, live from ${ip.source === "adsb" ? "ADS-B receivers (adsb.lol)" : "FlightAware"}${ip.at ? ` at ${fTime(ip.at)}` : ""}: on its way from ${inb.from_city || inb.from_code}${lands ? `, landing ${lands}` : ""}.`
          : `Your plane is on its way from ${inb.from_city || inb.from_code} (position estimated)${lands ? `, landing ${lands}` : ""}.`;
    } else if (ip && live && radar(ip)) {
      plane(ip, "late", "Your plane", `<b>Your plane${ac ? ` (${esc(ac)})` : ""}</b><br>${ip.on_ground ? "On the ground" : esc(altSpeed(ip))}`, false);
      if (PMap.kmBetween([ip.lat, ip.lon], [dep.lat, dep.lon]) > 3) fit.push([ip.lat, ip.lon]);
      note = inb && inb.arr_act ? `Your plane landed here at ${fTime(inb.arr_act, t.dep_tz)}.` : "Your plane, where ADS-B receivers last saw it.";
    } else if (inb && inb.arr_act) {
      note = `Your plane is here: it landed from ${inb.from_city || inb.from_code} at ${fTime(inb.arr_act, t.dep_tz)}.`;
    } else {
      note = t.state === "live" ? "The map shows your plane once the airline names it, usually a few hours before departure." : "";
    }
  }
  fm.map.set({ airports, routes, planes, fit }, refit);
  const nb = $("#map-note");
  if (nb) nb.textContent = note + (m.error ? ` ${m.error}` : "");
  renderFly(t, lv, est, live);
}

/* In the air: how far, how long to go, and when you land, ticking on with or without signal. */
function renderFly(t, lv, est, live) {
  const el = $("#c-fly");
  if (!el) return;
  if (!(est.phase === "air" || est.phase === "air?") || lv.cancelled) { el.innerHTML = ""; return; }
  const left = Math.max(0, Math.round((est.on - Date.now()) / 60000));
  const pct = Math.round(est.frac * 100);
  const lastAt = lv.fetched_at ? fTime(lv.fetched_at) : "";
  const src = live ? "" : `<p class="src">${navigator.onLine ? "Expected" : "No signal: expected"} from the last update${lastAt ? ` (${lastAt})` : ""}. Landing is ${est.phase === "air?" ? "assumed from the timetable" : "worked out from the take-off time"}.</p>`;
  el.innerHTML = `<div class="fly">
    <div class="fly-bar" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100" aria-label="Flight progress"><i style="width:${pct}%"></i><span style="left:${pct}%">${ic("plane", "sm")}</span></div>
    <div class="map-stats"><div><b>${left >= 60 ? `${Math.floor(left / 60)} h ${String(left % 60).padStart(2, "0")}` : `${left} min`}</b><span>to landing</span></div>
      <div><b>${fTime(new Date(est.arrIn).toISOString(), t.arr_tz)}</b><span>at the gate, ${esc(t.arr_city || t.arr_code || "")} time</span></div>
      <div><b>${Math.round(est.km * est.frac).toLocaleString("en-GB")} km</b><span>of ${Math.round(est.km).toLocaleString("en-GB")} km</span></div></div>${src}</div>`;
}
window.addEventListener("online", () => drawFlight());
window.addEventListener("offline", () => drawFlight());

function periodTxt(p) {
  if (!p.period_from) return "";
  const a = fmt(p.period_from + (p.period_from.length === 10 ? "T12:00:00Z" : ""), "UTC", { day: "numeric", month: "short" });
  const b = fmt(p.period_to + (p.period_to.length === 10 ? "T12:00:00Z" : ""), "UTC", { day: "numeric", month: "short", year: "numeric" });
  return `${a} – ${b}`;
}

const shortDate = (d) => (d ? fmt(String(d).length === 10 ? d + "T12:00:00Z" : d, "UTC", { day: "numeric", month: "short" }) : "");

/* Recent runs as a chart: late above the line, early below it, the on-time limit dashed. */
function runsChart(p) {
  const runs = [...p.recent].reverse();
  const limit = p.on_time_limit || 15;
  const late = runs.map((r) => (r.cancelled ? 0 : Math.max(0, r.delay || 0)));
  const early = runs.map((r) => (r.cancelled ? 0 : Math.max(0, -(r.delay || 0))));
  const top = Math.max(limit * 2, ...late), bottom = Math.max(10, ...early);
  const UP = 84, DOWN = 22;  // px above and below the zero line
  const cols = runs.map((r, i) => {
    const tip = `${shortDate(r.date)}: ${r.cancelled ? "cancelled" : delayTxt(r.delay)}`;
    if (r.cancelled) return `<div class="rc" title="${esc(tip)}"><i class="x" style="bottom:${DOWN}px;height:${UP}px"></i></div>`;
    const cls = late[i] > 30 ? "vlate" : late[i] > limit ? "late" : "ok";
    const bar = late[i] > 0 ? `<i class="${cls}" style="bottom:${DOWN}px;height:${Math.max(2, Math.round((late[i] / top) * UP))}px"></i>`
      : `<i class="early" style="top:${UP}px;height:${Math.max(2, Math.round((early[i] / bottom) * DOWN))}px"></i>`;
    return `<div class="rc" title="${esc(tip)}">${bar}</div>`;
  }).join("");
  const worst = Math.max(...late);
  return `<figure class="runs-fig" aria-label="Delay on the last ${runs.length} runs">
    <div class="runs" style="height:${UP + DOWN}px">
      <span class="rl limit" style="bottom:${DOWN + Math.round((limit / top) * UP)}px"><em>+${limit} min</em></span>
      <span class="rl zero" style="bottom:${DOWN}px"><em>on time</em></span>
      ${worst > limit * 2 ? `<span class="rl top" style="bottom:${DOWN + UP}px"><em>+${Math.round(worst)} min</em></span>` : ""}
      ${cols}</div>
    <figcaption class="runs-cap"><span>${esc(shortDate(runs[0].date))}</span><span>Last ${runs.length} ${p.source === "aerodatabox" ? "flights" : "runs"}</span><span>${esc(shortDate(runs[runs.length - 1].date))}</span></figcaption></figure>`;
}

function panelBody(p, main) {
  const unit = p.source === "aerodatabox" ? "flights" : "runs";
  let html = "";
  if (main) {
    html += `<div class="punct"><div class="big-num">${Math.round(p.on_time_pct)}<small>%</small></div>
      <p class="punct-lines">${p.estimated ? "About " : ""}<b>on time</b>, ${p.basis === "departure" ? "leaving" : "arriving"} within ${p.on_time_limit} min of schedule.
      <br>${p.n} ${unit}${p.period_from ? `, ${esc(periodTxt(p))}` : ""}.</p></div>`;
  }
  if (p.within) {
    html += `<div class="pct-row">${Object.entries(p.within).map(([k, v]) => `<div><b>${v == null ? "–" : Math.round(v) + "%"}</b><span>within ${esc(k)} min</span></div>`).join("")}</div>`;
  } else {
    html += `<div class="pct-row">
      <div><b>${esc(delayTxt(p.median))}</b><span>Typical</span></div>
      <div><b>${p.p90 == null ? "–" : esc(delayTxt(p.p90))}</b><span>1 in 10 later than</span></div>
      <div><b>${p.late30_pct == null ? "–" : Math.round(p.late30_pct) + "%"}</b><span>30 min+ late${p.cancelled != null ? " or cancelled" : ""}</span></div></div>`;
  }
  if (main && p.recent && p.recent.length >= 3) html += runsChart(p);
  else if (p.buckets) {
    const tone = { good: "seg-good", ok: "seg-ok", warn: "seg-warn", bad: "seg-bad" };
    html += `<div class="stack">${p.buckets.filter((b) => b.pct > 0).map((b) => `<span class="${tone[b.tone]}" style="width:${b.pct}%"></span>`).join("")}</div>
      <div class="legend">${p.buckets.filter((b) => b.count > 0).map((b) => `<span><i class="${tone[b.tone]}"></i>${esc(b.label)} ${Math.round(b.pct)}%</span>`).join("")}</div>`;
  }
  if (main && p.why && p.why.length) {
    html += `<div class="why hist"><p class="why-h">Why it's late</p><ul>${p.why.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>`;
  }
  if (p.percentiles && p.percentiles.length && !main) {
    const pick = p.percentiles.filter((x) => [50, 75, 90].includes(x.p));
    html += `<p class="note">${pick.map((x) => `P${x.p}: ${esc(delayTxt(x.min))}`).join(", ")}</p>`;
  }
  html += `<div class="src">${esc(p.label)}${p.estimated ? ", estimated from percentiles" : ""}</div>`;
  return html;
}

function renderPunct(st) {
  const el = $("#c-punct");
  const p = st.primary, v = st.verdict;
  let html = p ? panelBody(p, true) : `<p class="muted" style="margin:0">No delay data yet.</p>`;
  const others = st.panels.filter((x) => x !== p && !(p && x.label === p.label && x.basis === p.basis));
  if (others.length) {
    html += `<details class="more"><summary>Other sources (${others.length})</summary>${others.map((o) => `<div class="panel-mini">
      <div class="punct-lines"><b>${o.on_time_pct == null ? "–" : Math.round(o.on_time_pct) + "%"}</b> on time (${esc(o.basis)}, within ${o.on_time_limit} min), ${o.n || 0} ${o.source === "aerodatabox" ? "flights" : "runs"}</div>
      ${panelBody(o, false)}</div>`).join("")}</details>`;
  }
  html += (st.notes || []).map((n) => `<p class="note">${esc(n)}</p>`).join("") + (st.errors || []).map((e) => `<p class="err">${esc(e)}</p>`).join("");
  el.innerHTML = `<h2>How punctual it is<span class="grow"></span>${v ? `<span class="chip ${esc(v.tone)}">${esc(v.label)}</span>` : ""}</h2><div class="panel">${html}</div>`;
}

/* Line colours as on the Tube map; other services get a neutral badge with their mode icon. */
const LINE = {
  bakerloo: "#B36305", central: "#E32017", circle: "#FFD300", district: "#00782A", "hammersmith & city": "#F3A9BB",
  jubilee: "#A0A5A9", metropolitan: "#9B0056", northern: "#000000", piccadilly: "#003688", victoria: "#0098D4",
  "waterloo & city": "#95CDBA", elizabeth: "#6950A1", dlr: "#00A4A7",
};
const DARK_TEXT = new Set(["circle", "hammersmith & city", "jubilee", "waterloo & city"]);
function linePill(mode, line, minutes) {
  if (mode === "walk") return `<span class="lp walk">${ic("walk")}${minutes ? `${Math.round(minutes)} min` : ""}</span>`;
  const key = String(line || "").toLowerCase().replace(/\s+line$/, "").replace(" and ", " & ").trim();
  const bg = LINE[key];
  const style = bg ? ` style="background:${bg};color:${DARK_TEXT.has(key) ? "#121a33" : "#fff"}"` : "";
  return `<span class="lp"${style}>${ic(MODE_ICON[mode] || "pin")}${esc(line || mode)}</span>`;
}
const SEP = `<span class="leg-sep" aria-hidden="true">›</span>`;
function legChips(o) {
  const legs = (o.legs || []).filter((l) => l.mode !== "walk" || l.minutes >= 3);
  return legs.map((l) => linePill(l.mode, l.line, l.minutes)).join(SEP);
}
/* Directions in the maps app (Google Maps, or the browser if it isn't installed), from wherever you are then. */
const mapsLink = (lat, lon) => `https://www.google.com/maps/dir/?api=1&destination=${lat},${lon}&travelmode=transit`;
const OUT = 'target="_blank" rel="noopener noreferrer"';

/* The yellow block: when to leave, the lines that get you there, and the way there in your maps app. */
function renderLeave(d, t) {
  const el = $("#c-leave");
  const leave = d.leave, dep = d.departure;
  if (!el) return;
  if (t.state === "past" || new Date(t.sched_dep) < new Date()) { el.innerHTML = ""; return; }
  const before = t.connection && t.connection.before;
  if (before) { el.innerHTML = ""; return; }  // you're already there: the itinerary shows the connection
  const where = dep ? (t.kind === "flight" ? shortName(dep.name) || dep.name : dep.name) : "";
  const maps = dep ? `<a class="maplink" href="${esc(mapsLink(dep.lat, dep.lon))}" ${OUT}>${ic("map", "sm")} Directions to ${esc(where)}</a>` : "";
  if (!leave || !leave.at) {
    el.innerHTML = dep ? `<div class="getthere"><div><b>Getting to ${esc(where)}</b>
      ${state.places.length ? "" : `<span>Add your home in Settings for a time to leave.</span>`}</div>
      <a class="btn tonal" href="${esc(mapsLink(dep.lat, dep.lon))}" ${OUT}>${ic("map", "sm")} Directions</a></div>` : "";
    return;
  }
  const late = new Date(leave.at) < new Date();
  const legs = (leave.legs && leave.legs.length) ? leave.legs
    : String(leave.summary || "").split(" + ").filter((x) => x && x !== "Walk")
      .map((x) => ({ mode: LINE[x.toLowerCase().replace(/\s+line$/, "")] ? "subway" : "rail", line: x }));
  el.innerHTML = `<div class="leave${late ? " late" : ""}">
    <div class="l-row"><div><span class="l-lab">${late ? "Should have left" : "Leave"} ${esc(leave.from)} by</span><b class="l-time">${fTime(leave.at)}</b></div>
      <div class="l-dur">${esc(dur(leave.minutes))} door to door</div></div>
    ${legs.length ? `<div class="legs">${legs.map((l) => linePill(l.mode, l.line)).join(SEP)}</div>` : ""}
    <ol class="day">
      <li><b>${fTime(leave.at)}</b><span>Leave</span></li>
      ${leave.arrive ? `<li><b>${fTime(leave.arrive)}</b><span>${esc(where)}</span></li>` : ""}
      <li><b>${fTime(t.sched_dep, t.dep_tz)}</b><span>${t.kind === "flight" ? "Departs" : "Train leaves"}</span></li></ol>
    ${leave.estimated ? `<div class="l-sub">Estimated: there's no timetable for that day yet. Puntuale checks again nearer the time.</div>` : ""}
    ${maps}</div>`;
}

function renderRoutes(d, t) {
  renderLeave(d, t);
  const el = $("#c-routes");
  const on = d.onward;
  if (on.connection) { el.hidden = true; return; }  // the itinerary at the top already shows the connection
  let body = "";
  if (on.note) body += `<div class="panel"><p class="note" style="margin:0">${esc(on.note)}</p></div>`;
  for (const r of on.routes || []) {
    let h = `<h3>${esc(r.label)}<span class="km">${esc(r.km)} km</span></h3>`;
    if (r.error && !(r.options || []).length) h += `<p class="note">${esc(r.error)}</p>`;
    for (const o of (r.options || []).slice(0, 3)) {
      const n = Number(o.transfers) || 0;
      const changes = n ? `${n} ${n === 1 ? "change" : "changes"}` : "Direct";
      const tz = r.provider === "tfl" ? "Europe/London" : t.arr_tz;
      const wait = o.wait_min >= 45 ? `<span class="wait">${esc(dur(o.wait_min))} wait</span>` : "";
      h += `<div class="opt"><div class="opt-top"><b>${esc(dur(o.minutes))}</b>
        ${o.start ? `<span class="when">${fTime(o.start, tz)} → ${fTime(o.end, tz)}</span>` : ""}${wait}
        <span class="muted">${changes}${o.fare ? `, £${o.fare.toFixed(2)}` : ""}</span></div><div class="legs">${legChips(o)}</div></div>`;
    }
    h += `<a class="btn text" href="${esc(mapsLink(r.lat, r.lon))}" ${OUT}>${ic("map", "sm")} Directions</a>`;
    body += `<div class="panel route-target">${h}</div>`;
  }
  const lead = (on.routes || []).length ? `<p class="small muted" style="margin:-4px 4px 10px">From ${esc(on.from)}${on.when
    ? `, leaving about ${fTime(on.when, t.arr_tz)} on ${fDay(on.when, t.arr_tz)} (timetables for that time of day)` : ""}</p>` : "";
  const tx = d.tickets;
  if (tx && (tx.links || []).length) {
    body = `<div class="panel tickets"><h3>${ic("ticket", "sm")} ${esc(tx.title)}</h3>
      ${tx.links.map((l) => `<a class="tix" href="${href(l.url)}" ${OUT}><b>${esc(l.name)}</b>${l.note ? `<span>${esc(l.note)}</span>` : ""}</a>`).join("")}
      ${tx.source === "known" ? "" : `<p class="note" style="margin:8px 0 0">Links search the web for the operators on these routes.</p>`}</div>` + body;
  }
  const attr = [];
  if ((on.routes || []).some((r) => r.provider === "tfl")) attr.push("Powered by TfL Open Data");
  if ((on.routes || []).some((r) => r.provider === "transitous")) attr.push(`Routing by <a href="https://transitous.org/sources/" target="_blank" rel="noopener noreferrer">Transitous and its data sources</a>, © OpenStreetMap contributors`);
  const sum = (on.routes || []).map((r) => (r.options || [])[0] ? `${r.label} ${dur(r.options[0].minutes)}` : "").filter(Boolean).join(", ")
    || on.note || "No routes yet";
  el.innerHTML = fold(onwardTitle(t), sum, `${lead}${body || `<div class="panel"><p class="muted" style="margin:0">No routes yet.</p></div>`}
    ${attr.length ? `<p class="attrib">${attr.join(". ")}.</p>` : ""}`);
}

const REM_LABEL = { night_before: "Pack & passport", checkin: "Online check-in", leave: "Time to leave", departing_soon: "Departing soon", custom: "Reminder" };
const remLabel = (r, t) => (r.kind === "night_before" && t.kind !== "flight" ? "Pack the night before" : REM_LABEL[r.kind] || r.kind);
function renderReminders(t) {
  const el = $("#c-rem");
  const rows = (t.reminders || []).map((r) => {
    const status = r.status === "sent" ? "sent ✓" : r.status === "skipped" ? "skipped" : r.status === "failed" ? "failed" : "";
    return `<li><span class="muted">${ic("bell", "sm")}</span><div class="grow"><div class="t1">${esc(r.auto ? remLabel(r, t) : r.title)}</div>
      <div class="t2">${esc(fDayTime(r.due, t.dep_tz))}${status ? ", " + status : ""}${r.auto ? ". " + esc(r.title) : ""}</div></div>
      ${r.status === "pending" ? `<label class="switch"><input type="checkbox" data-rem="${r.id}" ${r.enabled ? "checked" : ""}><span></span></label>` : ""}
      ${!r.auto ? `<button class="icon-btn" data-del-rem="${r.id}" aria-label="Delete">${ic("delete", "sm")}</button>` : ""}</li>`;
  }).join("");
  const pending = (t.reminders || []).filter((r) => r.status === "pending" && r.enabled);
  const remSum = pending.length ? `${pending.length} to come, next ${fDayTime(pending[0].due, t.dep_tz)}` : "None scheduled";
  el.innerHTML = fold("Reminders", remSum, `<div class="panel">${rows ? `<ul class="list">${rows}</ul>` : `<p class="muted" style="margin:0">None scheduled.</p>`}
    <hr class="soft"><label class="f">Add a reminder<input class="in" id="r-text" placeholder="Don't forget your passport" maxlength="200"></label>
    <div class="row"><label class="f">When<select class="in" id="r-when">
      <option value="-180">3 h before</option><option value="-1440">1 day before</option><option value="-4320">3 days before</option>
      <option value="-10080">1 week before</option><option value="custom">At a time…</option></select></label>
      <label class="f" id="r-at-wrap" hidden>Time (${esc(tzAbbr(t.sched_dep, t.dep_tz))})<input class="in" type="datetime-local" id="r-at"></label></div>
    <div class="actions"><button class="btn tonal" id="r-add">${ic("add")} Add reminder</button></div></div>`);
  $("#r-when").addEventListener("change", () => { $("#r-at-wrap").hidden = $("#r-when").value !== "custom"; });
  $$("[data-rem]", el).forEach((cb) => cb.addEventListener("change", async () => {
    try {
      await api(`/reminders/${cb.dataset.rem}`, { method: "PUT", body: { enabled: cb.checked } });
      t.reminders.find((r) => String(r.id) === cb.dataset.rem).enabled = cb.checked ? 1 : 0;
      toast(cb.checked ? "Reminder on" : "Reminder off");
    } catch (e) { toast(e.message); cb.checked = !cb.checked; }
  }));
  $$("[data-del-rem]", el).forEach((b) => b.addEventListener("click", async () => {
    const here = stillHere();
    try { await api(`/reminders/${b.dataset.delRem}`, { method: "DELETE" }); } catch (e) { toast(e.message); return; }
    t.reminders = t.reminders.filter((r) => String(r.id) !== b.dataset.delRem);
    if (here()) renderReminders(t);
  }));
  $("#r-add").addEventListener("click", async () => {
    const text = $("#r-text").value.trim();
    if (!text) { toast("Type what to remind you about."); return; }
    const when = $("#r-when").value;
    const body = { text };
    if (when === "custom") { if (!$("#r-at").value) { toast("Pick a time."); return; } body.due_local = $("#r-at").value.slice(0, 16); }
    else body.offset_min = +when;
    const here = stillHere();
    try { const nt = await api(`/trips/${t.id}/reminders`, { method: "POST", body }); t.reminders = nt.reminders; toast("Reminder added"); }
    catch (e) { toast(e.message); return; }
    if (here()) renderReminders(t);
  });
}

/* ---------------------------------------------------------------- packing: Kit's bags, then the trip's own list
   Kit is the packing app on the same Pi. Choose which of its bags this trip takes and tick what's in them: the tick
   is saved in Kit. Without Kit (not set up, not answering, offline with nothing kept) the trip's own list works alone. */
const kitSetUp = () => !!(state.config && state.config.providers && state.config.providers.kit && state.config.providers.kit.configured);

function kitChosen(t, pieces) {
  const want = t.options && Array.isArray(t.options.kit_bags) ? t.options.kit_bags : null;
  return want ? pieces.filter((p) => want.includes(p.id)) : pieces.filter((p) => p.total);  // until you choose: every bag with something in it
}

async function loadKit(t, quiet) {
  if (t.state === "past") return;  // ticking would change the bags you have now
  const here = stillHere();
  let d;
  try { d = await api("/kit"); } catch (e) {  // offline with no copy kept (the server itself never fails this one)
    if (quiet || !here() || !kitSetUp()) return;
    d = { configured: true, pieces: null, error: null };
  }
  if (!here() || !d.configured || (t.kitBusy || 0) > 0) return;
  const same = t.kit && JSON.stringify(t.kit) === JSON.stringify(d);
  t.kit = d;
  if (!same) renderChecklist(t, true);
}

function kitHtml(t) {
  const k = t.kit;
  if (!k) return "";
  if (!k.pieces || k.error) {
    const why = k.error ? `${/^kit\b/i.test(k.error) ? cap(k.error) : `Kit: ${k.error}`}.` : "Kit's bags show here once this page has been opened online.";
    return `<p class="note kit-note">${ic("luggage", "sm")}<span>${esc(why)} This trip's own list still works.</span></p><hr class="soft">`;
  }
  if (!k.pieces.length) return `<p class="note kit-note">${ic("luggage", "sm")}<span>Kit has no luggage yet: add a bag in its Luggage section.</span></p><hr class="soft">`;
  const chosen = kitChosen(t, k.pieces), ids = chosen.map((p) => p.id);
  const chips = k.pieces.map((p) => {
    const on = ids.includes(p.id);
    return `<button type="button" class="kbag${on ? " on" : ""}" data-kb="${esc(p.id)}" aria-pressed="${on}">${ic("luggage", "sm")}${esc(p.name)}<small>${p.packed}/${p.total}</small></button>`;
  }).join("");
  const bags = chosen.map((p) => `<h4 class="kit-bag">${esc(p.name)}<span>${p.packed} of ${p.total} packed</span></h4>
    ${p.items.length ? `<ul class="list">${p.items.map((it) => `<li class="${it.packed ? "done" : ""}"><button type="button" class="check ${it.packed ? "on" : ""}" data-ki="${esc(it.id)}"
      aria-pressed="${it.packed}" aria-label="Packed: ${esc(it.name)}">${it.packed ? ic("check") : ""}</button>
      <div class="grow t1">${esc(it.name)}${it.qty > 1 ? ` <span class="muted">×${it.qty}</span>` : ""}</div></li>`).join("")}</ul>`
      : `<p class="note">Nothing in it in Kit yet.</p>`}`).join("");
  return `<div class="kit"><h3 class="kit-h">From Kit</h3>
    <div class="kit-bags" role="group" aria-label="Bags this trip takes">${chips}</div>
    ${bags || `<p class="note">No Kit bags for this trip. Tap a bag to take it.</p>`}</div>
    <hr class="soft"><h3 class="kit-h">For this trip</h3>`;
}

function renderChecklist(t, keep) {
  const el = $("#c-check");
  if (!el) return;
  const items = t.checklist || [];
  const k = t.kit && t.kit.pieces && !t.kit.error ? kitChosen(t, t.kit.pieces) : [];
  const packed = items.filter((i) => i.done).length + k.reduce((n, p) => n + p.packed, 0);
  const total = items.length + k.reduce((n, p) => n + p.total, 0);
  // An answer landing while you're in the list keeps your place: the button you were on, what you were typing.
  const act = document.activeElement, typed = keep && $("#c-new") ? $("#c-new").value : "";
  const back = act && el.contains(act) ? ["ki", "kb", "ci"].find((a) => act.dataset[a] != null) : null;
  const backSel = back ? `[data-${back}="${CSS.escape(act.dataset[back])}"]` : act && act.id === "c-new" ? "#c-new" : null;
  el.innerHTML = fold("Packing list", `${packed} of ${total} packed`, `<div class="panel">${kitHtml(t)}<ul class="list">${items.map((it, i) => `<li class="${it.done ? "done" : ""}"><button type="button" class="check ${it.done ? "on" : ""}" data-ci="${i}" aria-pressed="${!!it.done}" aria-label="Packed: ${esc(it.text)}">${it.done ? ic("check") : ""}</button>
      <div class="grow t1">${esc(it.text)}</div><button class="icon-btn" data-cd="${i}" aria-label="Remove ${esc(it.text)}">${ic("delete", "sm")}</button></li>`).join("")}</ul>
    <div class="row" style="grid-template-columns:1fr auto;align-items:end"><input class="in" id="c-new" placeholder="Add item" aria-label="Add an item to this trip's list" maxlength="60"><button class="btn tonal" id="c-add" aria-label="Add">${ic("add")}</button></div>
    <p class="note">Unpacked items${k.length ? ", Kit's too," : ""} go into the night-before and time-to-leave pushes.</p></div>`);
  if (typed) $("#c-new").value = typed;
  if (backSel && $(backSel, el)) $(backSel, el).focus({ preventScroll: true });
  const save = async () => {
    const here = stillHere();
    try { const nt = await api(`/trips/${t.id}`, { method: "PUT", body: { checklist: t.checklist } }); t.checklist = nt.checklist; }
    catch (e) { toast(e.message); return; }
    if (here()) renderChecklist(t);
  };
  $$("[data-ci]", el).forEach((b) => b.addEventListener("click", () => { const it = t.checklist[+b.dataset.ci]; it.done = !it.done; save(); }));
  $$("[data-cd]", el).forEach((b) => b.addEventListener("click", () => { t.checklist.splice(+b.dataset.cd, 1); save(); }));
  const add = () => { const v = $("#c-new").value.trim(); if (!v) return; t.checklist.push({ text: v, done: false }); save(); };
  $("#c-add").addEventListener("click", add);
  $("#c-new").addEventListener("keydown", (e) => { if (e.key === "Enter") add(); });
  $$("[data-kb]", el).forEach((b) => b.addEventListener("click", () => kitBag(t, b.dataset.kb)));
  $$("[data-ki]", el).forEach((b) => b.addEventListener("click", () => kitTick(t, b.dataset.ki)));
}

/* A bag in or out of this trip: shown at once, saved with the trip, put back if that fails. */
async function kitBag(t, id) {
  const pieces = t.kit.pieces, before = { ...(t.options || {}) };
  const now = kitChosen(t, pieces).map((p) => p.id);
  const next = pieces.map((p) => p.id).filter((x) => (x === id ? !now.includes(x) : now.includes(x)));
  const here = stillHere();
  t.options = { ...before, kit_bags: next };
  renderChecklist(t, true);
  try { const nt = await api(`/trips/${t.id}`, { method: "PUT", body: { kit_bags: next } }); t.options = nt.options || t.options; }
  catch (e) {
    t.options = before;
    toast(navigator.onLine ? e.message : "You're offline: the bags for this trip weren't saved.");
  }
  if (here()) renderChecklist(t, true);
}

/* A tick in Kit: shown at once, put back with a toast when Kit doesn't take it (offline, Kit down). */
async function kitTick(t, id) {
  const p = t.kit.pieces.find((x) => x.items.some((i) => i.id === id));
  if (!p) return;
  const it = p.items.find((i) => i.id === id), was = { ...it };
  const recount = () => { p.packed = p.items.filter((i) => i.packed).length; };
  it.packed = !was.packed; it.qty = it.packed ? Math.max(1, was.qty) : 0; recount();
  const here = stillHere();
  t.kitBusy = (t.kitBusy || 0) + 1;
  renderChecklist(t, true);
  try { Object.assign(it, (await api(`/kit/items/${encodeURIComponent(id)}`, { method: "PUT", body: { packed: it.packed } })).item); }
  catch (e) {
    Object.assign(it, was);
    toast(navigator.onLine ? `Not saved in Kit: ${e.message}` : `You're offline: “${was.name}” wasn't ticked in Kit.`);
  }
  recount();
  t.kitBusy -= 1;
  if (!here()) return;
  renderChecklist(t, true);
  // Once the ticks have settled, read Kit again, so the copy kept for offline use has them.
  clearTimeout(t.kitSync);
  if (!t.kitBusy) t.kitSync = setTimeout(() => { if (!t.kitBusy) loadKit(t, true); }, 1500);
}

function renderDetails(t) {
  const el = $("#c-details");
  const lp = localParts(t.sched_dep, t.dep_tz || homeTz());
  const la = t.sched_arr ? localParts(t.sched_arr, t.arr_tz || homeTz()).time : "";
  const liveOn = !(t.options && t.options.live_alerts === false);
  const detSum = [t.booking_ref ? `Booking ref ${t.booking_ref}` : "", t.seat ? `seat ${t.seat}` : "", t.stay_name ? `staying at ${t.stay_name}` : ""]
    .filter(Boolean).join(", ") || "Booking ref, seat and notes";
  const num = t.kind === "uk_rail" ? "" : `<label class="f">${t.kind === "flight" ? "Flight number" : "Train number"}<input class="in" id="d-num"
    value="${esc(t.code || "")}" autocapitalize="characters" autocomplete="off"></label>`;
  el.innerHTML = fold("Edit trip", cap(detSum), `<div class="panel">
    ${num}<div class="row"><label class="f">Booking ref<input class="in" id="d-ref" value="${esc(t.booking_ref || "")}" autocapitalize="characters"></label>
    <label class="f">Seat<input class="in" id="d-seat" value="${esc(t.seat || "")}" autocapitalize="characters"></label></div>
    <label class="f">Staying at<div class="typeahead"><input class="in" id="d-stay" value="${esc(t.stay_name || "")}" placeholder="Hotel or address" autocomplete="off"></div></label>
    <label class="f">Notes<textarea class="in" id="d-notes">${esc(t.notes || "")}</textarea></label>
    <div class="row3"><label class="f">Date<input class="in" type="date" id="d-date" value="${lp.date}"></label>
      <label class="f">Departs<input class="in" type="time" id="d-dt" value="${lp.time}"></label>
      <label class="f">Arrives<input class="in" type="time" id="d-at" value="${la}"></label></div>
    <ul class="list" style="margin-top:8px"><li><div class="grow"><div class="t1">Live alerts on travel day</div><div class="t2">Delays, ${t.kind === "flight" ? "gate" : "platform"}, cancellation, arrival</div></div>
      <label class="switch"><input type="checkbox" id="d-live" ${liveOn ? "checked" : ""}><span></span></label></li></ul>
    <div class="actions"><button class="btn danger" id="d-del">${ic("delete", "sm")} Delete trip</button><button class="btn" id="d-save">Save changes</button></div></div>`);
  const stay = $("#d-stay");
  stayField(stay);
  $("#d-live").addEventListener("change", async (e) => {
    try { await api(`/trips/${t.id}`, { method: "PUT", body: { live_alerts: e.target.checked } }); toast(e.target.checked ? "Live alerts on" : "Live alerts off"); }
    catch (err) { toast(err.message); e.target.checked = !e.target.checked; }
  });
  $("#d-save").addEventListener("click", async () => {
    const body = { booking_ref: $("#d-ref").value, seat: $("#d-seat").value, notes: $("#d-notes").value };
    if ($("#d-num") && $("#d-num").value.trim() && $("#d-num").value.trim().toUpperCase() !== String(t.code || "").toUpperCase()) body.number = $("#d-num").value.trim();
    if (stayPicked(stay)) body.stay = stayPicked(stay);
    else if (!stay.value.trim()) { if (t.stay_name) body.clear_stay = true; }
    else if (stay.value !== (t.stay_name || "")) { toast(STAY_PICK); return; }
    if ($("#d-date").value !== lp.date) body.date = $("#d-date").value;
    if ($("#d-dt").value && $("#d-dt").value !== lp.time) body.dep_time = $("#d-dt").value;
    if ($("#d-at").value && $("#d-at").value !== la) body.arr_time = $("#d-at").value;
    try { await api(`/trips/${t.id}`, { method: "PUT", body }); toast("Changes saved"); route(); } catch (e) { toast(e.message); }
  });
  twoTap($("#d-del"), `${ic("delete", "sm")} Tap again to delete`, async () => {
    try { await api(`/trips/${t.id}`, { method: "DELETE" }); } catch (err) { toast(err.message); return; }
    await forgetCached(t.id); toast("Trip deleted"); location.hash = "#/";
  });
}

/* ---------------------------------------------------------------- settings */
const CENTRES = [
  { name: "Charing Cross", lat: 51.5080, lon: -0.1247 }, { name: "Bank", lat: 51.5133, lon: -0.0890 },
  { name: "Oxford Circus", lat: 51.5152, lon: -0.1419 }, { name: "Liverpool Street", lat: 51.5178, lon: -0.0823 },
  { name: "King's Cross", lat: 51.5308, lon: -0.1238 },
];

async function viewSettings() {
  clearTimers();
  app.innerHTML = bar("Settings") + `<main id="set"><div class="sk"></div><div class="sk"></div></main>`;
  bindBar();
  const here = stillHere();
  let s;
  try {
    const [got, c] = await Promise.all([api("/settings"), api("/config")]);
    state.places = got.places; state.config = c; s = got.settings;
  } catch (e) { if (here()) $("#set").innerHTML = errorCard(e); return; }
  if (!here()) return;
  const c = state.config, P = c.providers;
  const prov = (key, name, extra) => `<div class="provider"><span class="dot ${P[key].configured ? "on" : ""}"></span><div class="grow">
    <div class="t1">${esc(name)}</div><div class="t2 small muted">${P[key].configured ? esc(extra || "Connected") : "Not configured"}</div></div></div>`;
  $("#set").innerHTML = `
    <div class="card"><h2>Places</h2>
      <ul class="list">${state.places.map((p) => `<li><span class="place-ic">${ic(p.is_home ? "home" : "pin", "sm")}</span><div class="grow"><div class="t1">${esc(p.name)}</div>
        <div class="t2">${p.is_home ? "Home, " : ""}${p.lat.toFixed(4)}, ${p.lon.toFixed(4)}</div></div><button class="icon-btn" data-del-place="${p.id}" aria-label="Delete ${esc(p.name)}">${ic("delete", "sm")}</button></li>`).join("") || `<li class="muted">No places yet. Add home for leave-by times and the way back.</li>`}</ul>
      <details class="add-place"${state.places.length ? "" : " open"}><summary>${ic("add", "sm")} Add a place</summary>
        <label class="f">Find a place<div class="typeahead"><input class="in" id="p-q" placeholder="Postcode, address or station" autocomplete="off"></div></label>
        <div class="row"><label class="f">Name<input class="in" id="p-name" placeholder="Home"></label>
        <label class="f">&nbsp;<button class="btn tonal block" id="p-gps" type="button">${ic("gps", "sm")} Use my location</button></label></div>
        <div class="set-row"><div class="t1">This is home</div><label class="switch"><input type="checkbox" id="p-home" ${state.places.some((p) => p.is_home) ? "" : "checked"}><span></span></label></div>
        <p class="small muted" id="p-coords"></p>
        <div class="actions"><button class="btn" id="p-save">Save place</button></div></details>
      <p class="note">Routing only ever sees your places rounded to about 100 m. Search text goes to Transitous and postcodes.io; your location stays on your phone and Pi.</p></div>

    <div class="card"><h2>Reminders</h2>
      <div class="set-group">
        <div class="set-row"><div><div class="t1">Pack and passport</div><div class="t2">The evening before, or that morning for afternoon trips</div></div>
          <label class="switch"><input type="checkbox" id="s-nb" ${s.night_before_enabled ? "checked" : ""}><span></span></label></div>
        <div class="set-row sub"><label class="t1" for="s-night">Evening reminder at</label><input class="in sm" type="time" id="s-night" value="${esc(s.night_before_time)}"></div>
      </div>
      <div class="set-group">
        <div class="set-row"><div class="t1">Online check-in</div><label class="switch"><input type="checkbox" id="s-ci" ${s.checkin_enabled ? "checked" : ""}><span></span></label></div>
        <div class="set-row sub"><label class="t1" for="s-checkin">Before departure</label><span class="unit"><input class="in sm" type="number" min="1" max="72" id="s-checkin" value="${s.checkin_hours}"><em>h</em></span></div>
      </div>
      <div class="set-group">
        <div class="set-row"><div class="t1">Time to leave</div><label class="switch"><input type="checkbox" id="s-lv" ${s.leave_enabled ? "checked" : ""}><span></span></label></div>
        <div class="set-row sub"><label class="t1" for="s-abuf">At the airport</label><span class="unit"><input class="in sm" type="number" min="30" max="300" id="s-abuf" value="${s.airport_buffer_min}"><em>min before</em></span></div>
        <div class="set-row sub"><label class="t1" for="s-sbuf">At the station</label><span class="unit"><input class="in sm" type="number" min="0" max="120" id="s-sbuf" value="${s.station_buffer_min}"><em>min before</em></span></div>
      </div>
      <div class="set-group">
        <div class="set-row"><div class="t1">Live alerts on travel day</div><label class="switch"><input type="checkbox" id="s-live" ${s.live_alerts ? "checked" : ""}><span></span></label></div>
        <div class="set-row sub"><label class="t1" for="s-fd">Flight delays from</label><span class="unit"><input class="in sm" type="number" min="5" max="120" id="s-fd" value="${s.delay_alert_min}"><em>min</em></span></div>
        <div class="set-row sub"><label class="t1" for="s-td">Train delays from</label><span class="unit"><input class="in sm" type="number" min="1" max="60" id="s-td" value="${s.train_delay_alert_min}"><em>min</em></span></div>
      </div>
      <label class="f">Packing list for flights, one per line<textarea class="in" id="s-clf">${esc(s.checklist_flight.join("\n"))}</textarea></label>
      <label class="f">Packing list for trains<textarea class="in" id="s-clt">${esc(s.checklist_train.join("\n"))}</textarea></label>
      <label class="f">"City centre" when you land in London<select class="in" id="s-centre">${CENTRES.map((x) => `<option ${x.name === s.london_centre.name ? "selected" : ""}>${esc(x.name)}</option>`).join("")}</select></label>
      <div class="actions spread"><span class="small muted">Applies to trips you add or edit from now on.</span><button class="btn" id="s-save">Save</button></div></div>

    <div class="card"><h2>Appearance</h2>
      <div class="seg" id="theme-seg" role="radiogroup" aria-label="Appearance">
        ${[["system", "Automatic"], ["light", "Light"], ["dark", "Dark"]].map(([k, l]) => `<button type="button" role="radio" data-theme-pick="${k}">${l}</button>`).join("")}</div></div>

    <div class="card"><h2>Notifications</h2>
      <p class="muted" style="margin-top:0">Pushed to your ntfy server, topic <b>${esc(P.ntfy.topic)}</b>. Subscribe to it in the ntfy app on your Pixel.</p>
      <div class="actions"><button class="btn tonal" id="n-test">Send a test</button></div></div>

    <div class="card"><h2>Data sources</h2>
      ${prov("flightaware", "FlightAware AeroAPI", `$${P.flightaware.spend.toFixed(2)} of $${P.flightaware.budget.toFixed(2)} budget this month`)}
      ${prov("aerodatabox", "AeroDataBox", `${P.aerodatabox.units} of ${P.aerodatabox.cap || "∞"} units this month (${P.aerodatabox.via})`)}
      ${prov("hsp", "National Rail history (HSP)", `${P.hsp.calls} calls this month`)}
      ${prov("ldb", "National Rail live boards", `${P.ldb.calls} calls this month`)}
      ${prov("rfi", "RFI station boards (Italian trains, live)", `${P.rfi.calls} calls this month`)}
      ${prov("tfl", "TfL journey planner", P.tfl.app_key ? "With app key" : "No app key (lower rate limit)")}
      ${prov("transitous", "Transitous routing and Italian timetables", `${P.transitous.calls} calls this month`)}
      <div class="provider" id="kit-row"><span class="dot"></span><div class="grow"><div class="t1">Kit (bags to pack)</div>
        <div class="t2 small muted" aria-live="polite">${P.kit && P.kit.configured ? "Checking…" : "Not set up (KIT_URL)"}</div></div></div>
      <p class="note">Keys live in the .env file on the Pi, never in the app.</p></div>

    <div class="card"><h2>Your data</h2>
      <p class="muted" style="margin-top:0">Everything is stored in one SQLite file on your server. Providers see flight and train numbers, station names and codes, rounded coordinates, and what you type into place and Italian station search.
      Destination photos are fetched by your Pi from Wikimedia Commons using only the place name, and kept on the Pi.</p>
      <div class="actions"><button class="btn tonal" id="e-export">Export JSON</button><button class="btn danger" id="e-wipe">Delete everything</button></div></div>

    <div class="card"><h2>About</h2>
      <p class="small muted" style="margin-top:0">Puntuale ${esc(c.version)} · MIT licence. Rail data: National Rail Enquiries (Darwin/HSP, OGL). Journey planning powered by TfL Open Data and
      <a href="https://transitous.org/sources/" target="_blank" rel="noopener noreferrer">Transitous</a> (© OpenStreetMap contributors). Airports: mwgg/Airports (MIT). GB stations: davwheat/uk-railway-stations (ODbL).
      Flight data: FlightAware, AeroDataBox. Italian trains: RFI station boards, timetables via Transitous. Destination photos: Wikimedia Commons contributors, credited on each trip.
      Typeface: Barlow by Jeremy Tribby (SIL Open Font License).</p>
      ${window.PuntualeApp ? `<div class="actions"><button class="btn tonal" id="a-server">Change server address</button></div>` : ""}</div>`;

  // Kit: is it answering, and with how many bags
  if (P.kit && P.kit.configured) {
    const say = (on, text) => { const r = $("#kit-row"); if (!r || !here()) return; $(".dot", r).classList.toggle("on", on); $(".t2", r).textContent = text; };
    api("/kit").then((d) => {
      const n = (d.pieces || []).length;
      if (d.error) say(false, cap(d.error.replace(/^Kit isn't answering/, "Not answering")));
      else say(true, `Connected, ${n} ${n === 1 ? "bag" : "bags"}`);
    }).catch(() => say(false, "Not answering"));
  }

  // appearance
  const themeNow = () => { try { return localStorage.getItem("theme") || "system"; } catch (e) { return "system"; } };
  const markTheme = () => $$("[data-theme-pick]").forEach((b) => { const on = b.dataset.themePick === themeNow(); b.classList.toggle("on", on); b.setAttribute("aria-checked", on); });
  markTheme();
  $$("[data-theme-pick]").forEach((b) => b.addEventListener("click", () => {
    const k = b.dataset.themePick;
    try { if (k === "system") localStorage.removeItem("theme"); else localStorage.setItem("theme", k); } catch (e) { /* storage blocked */ }
    applyTheme();
    markTheme();
  }));

  // places
  const pq = $("#p-q");
  let picked = null;
  const showCoords = () => { $("#p-coords").textContent = picked ? `${picked.lat.toFixed(5)}, ${picked.lon.toFixed(5)}` : ""; };
  typeahead(pq, placeFetch, placeRender, (p) => { picked = { lat: p.lat, lon: p.lon }; pq.value = p.name; if (!$("#p-name").value) $("#p-name").value = p.name; showCoords(); });
  $("#p-gps").addEventListener("click", () => {
    if (!navigator.geolocation) { toast("Location isn't available in this browser."); return; }
    navigator.geolocation.getCurrentPosition((pos) => { picked = { lat: pos.coords.latitude, lon: pos.coords.longitude }; showCoords(); toast("Got your location"); },
      (err) => toast(`Location failed: ${err.message}`), { enableHighAccuracy: true, timeout: 15000 });
  });
  $("#p-save").addEventListener("click", async () => {
    if (!picked) { toast("Search for a place or use your location first."); return; }
    const name = $("#p-name").value.trim() || ($("#p-home").checked ? "Home" : "Place");
    try { await api("/places", { method: "POST", body: { name, lat: picked.lat, lon: picked.lon, is_home: $("#p-home").checked } }); toast("Place saved"); viewSettings(); }
    catch (e) { toast(e.message); }
  });
  $$("[data-del-place]").forEach((b) => b.addEventListener("click", async () => {
    try { await api(`/places/${b.dataset.delPlace}`, { method: "DELETE" }); } catch (e) { toast(e.message); return; }
    viewSettings();
  }));

  $("#s-save").addEventListener("click", async () => {
    const lines = (id) => $(id).value.split("\n").map((x) => x.trim()).filter(Boolean);
    const centre = CENTRES.find((x) => x.name === $("#s-centre").value) || CENTRES[0];
    const values = {
      night_before_time: $("#s-night").value || "21:00", checkin_hours: +$("#s-checkin").value || 24,
      airport_buffer_min: +$("#s-abuf").value || 120, station_buffer_min: +$("#s-sbuf").value || 0,
      night_before_enabled: $("#s-nb").checked, checkin_enabled: $("#s-ci").checked, leave_enabled: $("#s-lv").checked,
      live_alerts: $("#s-live").checked, delay_alert_min: +$("#s-fd").value || 15, train_delay_alert_min: +$("#s-td").value || 5,
      checklist_flight: lines("#s-clf"), checklist_train: lines("#s-clt"), london_centre: centre,
    };
    try { await api("/settings", { method: "PUT", body: { values } }); toast("Settings saved"); } catch (e) { toast(e.message); }
  });
  $("#n-test").addEventListener("click", async () => {
    try { await api("/notify/test", { method: "POST" }); toast("Sent. Check the ntfy app."); } catch (e) { toast(e.message, 6000); }
  });
  $("#e-export").addEventListener("click", () => { window.location.href = "/api/export?download=1"; });
  const srv = $("#a-server");
  if (srv) srv.addEventListener("click", () => window.PuntualeApp.changeServer());
  twoTap($("#e-wipe"), "Tap again: deletes all trips", async () => {
    try { await api("/wipe", { method: "POST", body: { confirm: "DELETE" } }); await forgetCached(); toast("All data deleted"); state.places = []; location.hash = "#/"; }
    catch (err) { toast(err.message); }
  });
}

/* ---------------------------------------------------------------- router & boot */
function route() {
  viewNo++;
  clearTimers();
  if (state.onScroll) { window.removeEventListener("scroll", state.onScroll); state.onScroll = null; }
  document.body.classList.remove("scrolled");
  window.scrollTo(0, 0);
  document.title = "Puntuale";
  const h = location.hash || "#/";
  const m = h.match(/^#\/trip\/(\d+)/);
  if (m) return viewTrip(+m[1]);
  if (h.startsWith("#/add")) return viewAdd();
  if (h.startsWith("#/settings")) return viewSettings();
  return viewTrips();
}
window.addEventListener("hashchange", route);

(async function boot() {
  try {
    const [c, s] = await Promise.all([api("/config"), api("/settings")]);
    state.config = c; state.places = s.places;
  } catch (e) { /* offline: views show cached data via the service worker */ }
  route();
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
})();
