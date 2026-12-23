"use strict";
/* NaspiFly front end: vanilla JS, no build step, no third-party code. */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const app = $("#app");
const state = { config: null, places: [], add: { kind: "flight" }, timers: [], onScroll: null, cleanup: [], arcYear: null, hash: "", prevHash: "" };

/* ---------------------------------------------------------------- helpers */
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
/* A link target from the server or a provider: only web addresses become links. */
const href = (u) => (/^https?:\/\//i.test(u || "") ? esc(u) : "#");
const ic = (name, cls = "") => `<svg class="ic ${cls}" aria-hidden="true"><use href="#i-${name}"/></svg>`;

/* Is the server answering? Not the same as navigator.onLine: a plane's or an airport's Wi-Fi can be "online" and
   answer nothing, and the Android WebView may never say it went offline. sw.js marks the copies it answers with
   when the network fails (X-NaspiFly-Offline), so they show what was last seen without passing for fresh news. */
const net = { down: false };
const keptCopies = new WeakSet();  // answers that came from the phone's offline copy, not the server
const fromCopy = (d) => !!d && typeof d === "object" && keptCopies.has(d);
// X-Puntuale-Offline: what the offline copy said before the app was renamed, until the phone has the new one
const heard = (r) => { net.down = !!(r.headers.get("X-NaspiFly-Offline") || r.headers.get("X-Puntuale-Offline")); return !net.down; };

async function api(path, opts = {}) {
  const o = { method: opts.method || "GET", headers: {} };
  if (opts.body !== undefined) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(opts.body); }
  if (opts.file) { o.headers["Content-Type"] = opts.file.type || "application/octet-stream"; o.body = opts.file; }
  let r;
  try { r = await fetch("/api" + path, o); } catch (e) { net.down = true; throw e; }
  const fresh = heard(r);
  let data = null;
  try { data = await r.json(); } catch (e) { /* empty body */ }
  if (!fresh && data && typeof data === "object") keptCopies.add(data);
  if (!r.ok) {
    let msg = `HTTP ${r.status}`;
    if (data && data.detail) msg = typeof data.detail === "string" ? data.detail : data.detail.map((d) => d.msg).join("; ");
    throw new Error(msg);
  }
  return data;
}

/* What was deleted on the server must not stay in the phone's offline copy (sw.js keeps it in this cache).
   With a trip id: that trip's answers, the trip list and the archive (its entry there no longer opens the trip).
   Without: everything, photos included. */
const archived = (path) => path.startsWith("/api/archive") || path.startsWith("/api/wrapped/");
// The offline copy's cache (sw.js), and its name before the app was renamed until sw.js has moved it over
const DATA_CACHES = ["naspifly-data-v1", "puntuale-data-v1"];
async function keptCaches() {
  const out = [];
  for (const name of DATA_CACHES) if (await caches.has(name)) out.push(await caches.open(name));
  return out;
}
async function forgetCached(tripId) {
  forgetFlight(tripId);
  if (!window.caches) return;
  if (tripId == null) { for (const name of DATA_CACHES) await caches.delete(name); return; }
  for (const cache of await keptCaches()) {
    for (const req of await cache.keys()) {
      const path = new URL(req.url).pathname;
      if (path === "/api/trips" || path === `/api/trips/${tripId}` || path.startsWith(`/api/trips/${tripId}/`) || archived(path)) await cache.delete(req);
    }
  }
}
/* An archive entry added or deleted: the archive and year-in-travel answers kept for offline use are out of date. */
async function forgetArchive() {
  if (!window.caches) return;
  for (const cache of await keptCaches()) {
    for (const req of await cache.keys()) if (archived(new URL(req.url).pathname)) await cache.delete(req);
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

function clearTimers() {
  state.timers.forEach(clearInterval); state.timers = [];
  if (fm.map) { fm.map.destroy(); fm.map = null; }
  // what a page set up outside itself (key listeners, maps, a locked scroll) goes with it
  state.cleanup.splice(0).forEach((f) => { try { f(); } catch (e) { /* already gone */ } });
}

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

/* The time between two legs: a connection, or the time you spend there. */
function stopover(a, b) {
  if (!a.sched_arr) return "";
  const min = (new Date(b.sched_dep) - new Date(a.sched_arr)) / 60000;
  if (min <= 0) return "";
  const where = a.arr_city || shortName(a.arr_name) || a.arr_code || "";
  // "connection" only where the server says b connects from a (not the way back of a there-and-back); a trip saved
  // offline by an older version doesn't say, so a day or less reads as before
  const joined = b.connects_from === undefined ? min <= 24 * 60 : b.connects_from === a.id;
  if (joined) return `${dur(min)} connection${where ? ` in ${where}` : ""}`;
  if (min <= 24 * 60) return `${dur(min)}${where ? ` in ${where}` : ""}`;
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
      <span>NaspiFly<small>${esc(fDayLong(new Date().toISOString(), homeTz()))}</small></span></h1>${settingsBtn()}</header>`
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
  let html = `<div id="use-nudge">${useNudge(state.config)}</div>`;
  if (!state.places.length) {
    html += `<a class="nudge" href="#/settings">${ic("home", "lg")}<span><b>Add your home</b>
      <span>So NaspiFly can tell you when to leave and how to get back.</span></span></a>`;
  }
  if (!trips.length) {
    html += `<div class="empty">${ic("luggage")}<h2>No trips yet</h2><p>Add a flight or train and NaspiFly will tell you how often it runs late,
      remind you to pack your passport and show the ways home when you land.</p>
      <button class="btn" id="first-trip">${ic("add")} Add your first trip</button></div>`;
  }
  if (up.length) {
    html += postcard(up[0], true);
    if (up.length > 1) html += `<h2 class="section-title">Later</h2>` + up.slice(1).map((t) => postcard(t, false)).join("");
  }
  if (past.length) html += `<details class="more"><summary class="past-sum">Past trips (${past.length})</summary><div class="past-list">${past.map(pastRow).join("")}</div></details>`;
  html += `<div id="home-arc"></div>`;
  if (trips.length && !(state.config && state.config.photos === false)) html += `<p class="credits-note">Photos from Wikimedia Commons. Each trip credits its photographer.</p>`;
  $("main").innerHTML = html;
  revealPhotos();
  const first = $("#first-trip");
  if (first) first.addEventListener("click", () => { location.hash = "#/add"; });
  homeArchive(trips.length > 0);
  fillPhotos([...up, ...past].map((g) => g.dest));
  // the limits may have moved since the app opened (it can stay open for days)
  api("/config").then((c) => { if (fromCopy(c) || !here()) return; state.config = c; const n = $("#use-nudge"); if (n) n.innerHTML = useNudge(c); }).catch(() => {});
}

/* Under the trips: the way into the archive, and in December and January the year in travel. The archive is only
   asked when the answer changes what shows: with no trips (is there anything archived?) or in the season. */
async function homeArchive(hasTrips) {
  const today = todayIso(), y = +today.slice(0, 4), mo = +today.slice(5, 7);
  const season = mo === 12 ? y : mo === 1 ? y - 1 : null;
  const link = `<a class="nudge arc-link" href="#/archive">${ic("map", "lg")}<span><b>Archive</b>
    <span>Every trip you've taken, on a map</span></span></a>`;
  if (hasTrips) $("#home-arc").innerHTML = link;
  if (hasTrips && !season) return;
  const here = stillHere();
  let a;
  try { a = await api(`/archive?year=${season || y}`); } catch (e) { return; }  // offline with nothing kept: the link is enough
  const box = $("#home-arc");
  if (!here() || !box) return;
  const card = season && a.trips.some((t) => !t.cancelled) ? `<a class="wr-card" href="#/wrapped/${season}">
      ${ic(a.trips.some((t) => t.kind === "flight") ? "plane" : "train", "wr-card-ic")}<span class="wr-card-k">${season === y ? "This year" : "Last year"}</span>
      <b>Your ${season} in travel</b><span class="s">How far you went, where to, and how late</span></a>` : "";
  box.innerHTML = card + (hasTrips || a.years.length ? link : "");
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
  document.title = `${destTitle(t)} | NaspiFly`;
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
  // fm.lv: the newer of the trip's own copy and what Plane Wi-Fi mode last brought
  if (t.state !== "past") renderLive({ live: fm.lv, in_window: t.state === "live", explain: fm.explain }, t);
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
      t.state !== "past" && (lowData(t) && t.state === "live" ? pulse(t, refresh) :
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
    state.timers.push(setInterval(() => { if (!lowData(t)) api(`/trips/${id}/live`).then(shown((d) => renderLive(d, t))).catch(() => {}); }, 60000));
    state.timers.push(setInterval(() => { if (lowData(t) && navigator.onLine) pulse(t); }, 300000));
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
    twoTap(b, a.method === "DELETE" ? "Tap again to delete" : "Tap again to move", fix);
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
  const flight = t.kind === "flight";
  let l = d.live, ex = d.explain;
  // The phone's offline copy of /live can be older than what Plane Wi-Fi mode last brought: the newer one stays
  if (flight && fm.t === t && fm.lv && newer(fm.lv, l)) { l = fm.lv; ex = fm.explain; }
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
  const why = ex && (ex.reasons || []).length ? `<div class="why">${ex.headline ? `<p class="why-h">${esc(ex.headline)}</p>` : ""}
      <ul>${ex.reasons.map((r) => `<li class="${esc(r.tone)}">${esc(r.text)}</li>`).join("")}</ul></div>` : "";
  el.innerHTML = `<div class="status ${st.tone}" aria-live="polite">
      <div class="s-main"><b>${esc(st.text)}</b><span><span class="pulse"></span>${esc(said)}${src ? `, ${esc(src)}` : ""}</span></div>
      <div class="s-spot">${spot ? `<b>${esc(spot)}</b><span>${flight ? "Gate" : "Platform"}${l.platform_changed ? ", changed" : ""}</span>` : ""}</div>
      ${cells.length ? `<div class="status-grid">${cells.join("")}</div>` : ""}</div>
    ${why || (l.reason ? `<p class="note">${esc(l.reason)}</p>` : "")}${l.error ? `<p class="err">${esc(l.error)}</p>` : ""}
    <div class="live-links">${trackLink(t, url)}${flight ? lowDataBtn(t) : ""}</div>`;
  bindLowData(t);
  if (flight) {
    fm.lv = l; fm.explain = ex || null;
    // Plane Wi-Fi mode: the whole map once, while still on the ground; /pulse brings the rest in a few hundred bytes
    if (l.found && (!lowData(t) || (!fm.mNet && !l.dep_act))) loadMap(t); else drawFlight();
  }
}

/* ---------------------------------------------------------------- the flight on a map, offline too
   The phone draws it (map.js) from land and borders it keeps offline. Before take-off it shows your plane
   wherever it is, often flying in to collect you; in the air, where it is, or where it should be by now when
   there is no signal (worked out from the last times the app had), so the map keeps moving at 10,000 m. */
const fm = { t: null, lv: null, m: null, mAt: 0, mNet: false, mSeen: false, map: null, tag: null, explain: null };
const mapAsked = new Set();  // trips whose map is on its way: a second ask would buy a second position
const ts = (x) => (x ? new Date(x).getTime() || 0 : 0);
const newer = (a, b) => ts(a && a.fetched_at) > ts(b && b.fetched_at);
// The free plane-position feeds, credited (with the link they ask for) whenever they are the one that saw it
const ADSB_FEEDS = { "adsb.lol": "https://adsb.lol/", "adsb.fi": "https://adsb.fi/" };

/* Plane Wi-Fi mode is for one flight: switched on for this trip only. Its last answers are kept on the phone too,
   so a page reopened in the air with no signal starts from them, not from what it knew at the gate. */
// The Android app's bridge: NaspiFlyApp, or PuntualeApp in versions 1.2.0 and older
const nativeApp = () => window.NaspiFlyApp || window.PuntualeApp || null;
const LOWDATA = "naspifly-lowdata-", PULSE = "naspifly-pulse-";
const flightStore = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode, or full */ } },
  del(k) { try { localStorage.removeItem(k); } catch (e) { /* storage blocked */ } },
};
// Each is kept with the flight it was for: a deleted trip's id goes to the next trip added, which isn't that flight
const flightOf = (t) => `${t.code || ""} ${t.sched_dep}`;
function flightKept(prefix, t) {
  try { const v = JSON.parse(flightStore.get(prefix + t.id)); return v && v.flight === flightOf(t) ? v : null; } catch (e) { return null; }
}
const lowData = (t) => !!t && t.kind === "flight" && t.state !== "past" && !!flightKept(LOWDATA, t);
function savedPulse(t) { return flightKept(PULSE, t); }
function savePulse(t) {
  const m = fm.m || {};
  flightStore.set(PULSE + t.id, JSON.stringify({ saved: Date.now(), flight: flightOf(t), lv: fm.lv, explain: fm.explain,
    m: { position: m.position, inbound_position: m.inbound_position, inbound: m.inbound, fetched_at: m.fetched_at } }));
}
/* A trip deleted (or every trip, with no id): its mode and kept answers go too. */
function forgetFlight(tripId) {
  try {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const k = localStorage.key(i) || "";
      if (tripId == null ? k.startsWith(LOWDATA) || k.startsWith(PULSE) : k === LOWDATA + tripId || k === PULSE + tripId) localStorage.removeItem(k);
    }
  } catch (e) { /* storage blocked */ }
}
(function pruneFlights() {
  try {
    // Kept on this phone before the app was renamed (Puntuale): the same under the new name; the old switch, one
    // for every flight at once, goes. The keys are listed first: adding and removing while walking them skips some
    const old = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i) || "";
      if (k.startsWith("puntuale-")) old.push(k);
    }
    for (const k of old) {
      const v = localStorage.getItem(k), to = "naspifly-" + k.slice("puntuale-".length);
      localStorage.removeItem(k);
      if (k !== "puntuale-lowdata" && v != null && localStorage.getItem(to) == null) localStorage.setItem(to, v);
    }
  } catch (e) { /* storage blocked */ }
  try {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const k = localStorage.key(i) || "";
      if (!k.startsWith(LOWDATA) && !k.startsWith(PULSE)) continue;
      let at = 0;
      try { at = JSON.parse(localStorage.getItem(k)).saved; } catch (e) { /* unreadable: goes */ }
      if (!(Date.now() - at < 3 * 86400000)) localStorage.removeItem(k);
    }
  } catch (e) { /* storage blocked */ }
})();

function flightMapInit(t) {
  if (fm.map) { fm.map.destroy(); fm.map = null; }
  Object.assign(fm, { t, lv: t.live || null, m: null, mAt: 0, mNet: false, mSeen: false, tag: null, explain: null });
  if (t.state === "past") forgetFlight(t.id);
  const last = t.kind === "flight" && t.state !== "past" ? savedPulse(t) : null;
  if (last && last.lv && newer(last.lv, fm.lv)) Object.assign(fm, { lv: last.lv, explain: last.explain || null, m: last.m || null });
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
  try { m = await api(`/trips/${t.id}/map`); } catch (e) { if (here()) drawFlight(); return; } finally { mapAsked.delete(t.id); }
  if (!here() || !m.map) return;
  const copy = fromCopy(m);  // the phone's offline copy: what was last seen, never live news
  if (copy && fm.m && ts(fm.m.fetched_at) > ts(m.fetched_at)) { drawFlight(); return; }
  const first = !fm.mSeen;  // the first map: it may bring the plane coming to collect you, far off the route
  fm.m = m; fm.mSeen = true;
  if (!copy) { fm.mAt = Date.now(); fm.mNet = true; }
  drawFlight(first);
}

/* Plane Wi-Fi mode: everything in one small answer (/pulse), only when it changed. */
const PULSE_TIMES = ["dep_sched", "dep_est", "dep_act", "dep_off", "arr_sched", "arr_est", "arr_act", "arr_on_est"];
const PULSE_INBOUND = ["ident", "from_code", "from_city", "from_lat", "from_lon", "from_tz", "dep_est", "dep_act", "dep_off",
  "arr_est", "arr_on_est", "arr_act", "arr_delay_now", "registration"];
async function pulse(t, loud) {
  const here = stillHere();
  let r;
  try { r = await fetch(`/api/trips/${t.id}/pulse`, { headers: fm.tag ? { "If-None-Match": fm.tag } : {}, cache: "no-store" }); }
  catch (e) { net.down = true; if (here()) drawFlight(); if (loud) toast("Not refreshed: no signal"); return; }
  try {
    heard(r);
    if (!here()) return;
    if (r.status === 304) { fm.mAt = Date.now(); drawFlight(); if (loud) toast("No change"); return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    fm.tag = r.headers.get("ETag");
    const p = await r.json();
    if (!here()) return;
    // Only what this answer says: whether the flight is found, and an error, aren't carried over from an older one
    const lv = { ...(fm.lv || {}), error: null, reason: null, unknown_delay: null,
      found: !!p.n, status: p.s, cancelled: !!p.c, gate: p.g, baggage: p.b, fetched_at: p.f };
    if (p.e) lv.error = p.e;
    PULSE_TIMES.forEach((key, i) => { lv[key] = p.t[i]; });
    const sched = new Date(lv.dep_sched || t.sched_dep), est = lv.dep_act || lv.dep_est;
    lv.dep_delay_now = est ? Math.round((new Date(est) - sched) / 60000) : lv.found ? lv.dep_delay_now : null;
    lv.arr_delay_now = lv.arr_sched && (lv.arr_act || lv.arr_est) ? Math.round((new Date(lv.arr_act || lv.arr_est) - new Date(lv.arr_sched)) / 60000)
      : lv.found ? lv.arr_delay_now : null;
    const pos = (a) => (a ? { lat: a[0], lon: a[1], heading: a[2], alt_ft: a[3], speed_kt: a[4], at: a[5], estimated: !!a[6],
      source: a[7] || (a[6] ? "estimate" : null) } : null);
    const inbound = p.j ? Object.fromEntries(PULSE_INBOUND.map((key, i) => [key, p.j[i]])) : null;
    fm.m = { ...(fm.m || {}), position: pos(p.p), inbound_position: pos(p.i), inbound, error: null, fetched_at: p.f };
    fm.mAt = Date.now();
    renderLive({ live: lv, in_window: true, explain: { headline: p.h, reasons: (p.r || []).map((text) => ({ text, tone: "warn" })) } }, t);
    savePulse(t);
  } catch (e) { if (loud) toast(`Not refreshed: ${e.message}`); }
}

const lowDataLabel = (on) => `${ic("gps", "sm")} Plane Wi‑Fi mode${on ? ": on" : ""}`;
const lowDataBtn = (t) => `<button type="button" class="btn text lowdata" aria-pressed="${lowData(t)}">${lowDataLabel(lowData(t))}</button>`;
function bindLowData(t) {
  const b = $("#c-live .lowdata");
  if (!b) return;
  b.title = "For this flight: updates every 5 minutes in a few hundred bytes. Without signal the map keeps going from the last times.";
  b.addEventListener("click", () => {
    const on = !lowData(t);
    if (on) flightStore.set(LOWDATA + t.id, JSON.stringify({ saved: Date.now(), flight: flightOf(t) })); else flightStore.del(LOWDATA + t.id);
    toast(on ? "Plane Wi-Fi mode for this flight: small updates every 5 minutes" : "Plane Wi-Fi mode off");
    b.setAttribute("aria-pressed", String(on));
    b.innerHTML = lowDataLabel(on);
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
  // With no time it left, guess it has gone ("air?") only when the app can't know better: no signal, or nothing new
  // from the server for longer than its polls take (10 minutes until half an hour after departure, then 20; 30 on
  // AeroDataBox), plus the 5 minutes between asks in Plane Wi-Fi mode. Fresh news with no take-off time means it hasn't
  // left: late, or still at the gate. A poll that failed isn't news, though the server stamps it with the time it tried.
  const poll = (l.source === "aerodatabox" ? 30 : now <= ms(l.dep_sched || t.sched_dep) + 30 * 60000 ? 10 : 20) + (lowData(t) ? 5 : 0);
  const stale = !l.found || !!l.error || !navigator.onLine || net.down || !l.fetched_at || now - ms(l.fetched_at) > (poll + 5) * 60000;
  const phase = l.cancelled ? "ground" : l.arr_act ? "landed" : off ? (now >= arrIn ? "landed" : now >= off ? "air" : "ground")
    : !stale ? "ground" : now >= arrIn ? "landed" : now >= offPlan ? "air?" : "ground";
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
  const signal = navigator.onLine && !net.down;
  // the map came from the server a moment ago (not from the phone's offline copy)
  const live = signal && fm.mAt && now - fm.mAt < 6 * 60000;
  // a real sighting, under 10 minutes old by its own clock (or, with none, in a map that has just come)
  const seen = (p) => !!p && !p.estimated && (p.at ? now - new Date(p.at) < 10 * 60000 : !!live);
  // Credit whoever saw the plane: the ADS-B feed that answered (adsb.lol, adsb.fi), or FlightAware
  const seenBy = (p) => {
    const feed = p.source === "adsb" ? "adsb.lol" : p.source;  // older answers said only "adsb"
    return ADSB_FEEDS[feed] ? `ADS-B receivers (<a href="${ADSB_FEEDS[feed]}" target="_blank" rel="noopener noreferrer">${feed}</a>)`
      : p.source === "flightaware" ? "FlightAware" : "live tracking";
  };
  const at = (p) => (p.at ? ` at ${fTime(p.at)}` : "");
  const airports = [
    { ...dep, code: t.dep_code, info: `<b>${esc(t.dep_name || t.dep_code)}</b><br>Leaves ${fTime(lv.dep_act || lv.dep_est || t.sched_dep, t.dep_tz)}` },
    { ...arr, code: t.arr_code, info: `<b>${esc(t.arr_name || t.arr_code)}</b><br>${lv.arr_act ? "Landed" : "Due"} ${fTime(lv.arr_act || lv.arr_est || t.sched_arr, t.arr_tz)}` },
  ];
  const routes = [{ a: [dep.lat, dep.lon], b: [arr.lat, arr.lon], dash: true, colour: "muted", width: 1.6 }];
  const planes = [], fit = [[dep.lat, dep.lon], [arr.lat, arr.lon]];
  let note = "";  // HTML: anything from a provider goes through esc()
  const plane = (p, colour, label, info, ghost) => planes.push({ lat: p.lat, lon: p.lon, heading: p.heading, colour, label, info, ghost });
  const altSpeed = (p) => [p.alt_ft ? `${Math.round(p.alt_ft).toLocaleString("en-GB")} ft` : "", p.speed_kt ? `${Math.round(p.speed_kt * 1.852)} km/h` : ""].filter(Boolean).join(" · ");
  const ac = [lv.aircraft_type, lv.registration].filter(Boolean).join(" ");
  if (lv.cancelled) {
    note = "Cancelled: there is no plane to show.";
  } else if (est.phase === "air" || est.phase === "air?" || (lv.dep_act && !lv.arr_act)) {
    const p = seen(m.position) ? m.position : { lat: est.lat, lon: est.lon, heading: est.heading };
    const ghost = p !== m.position;
    // FlightAware's departure time is the gate's: until take-off (or 12 minutes on) the plane is taxiing
    const taxi = ghost && est.phase === "ground" && lv.source === "flightaware";
    if (!taxi) routes.push({ a: [dep.lat, dep.lon], b: [p.lat, p.lon], colour: "blue", width: 3 });
    plane(p, "blue", "", `<b>${esc(t.code || "Your flight")}</b>${ac ? ` · ${esc(ac)}` : ""}<br>${taxi ? "Taxiing to the runway" : ghost ? "Where it should be now" : esc(altSpeed(p) || "Live position")}`, ghost && !taxi);
    note = taxi ? `Left the gate at ${fTime(lv.dep_act, t.dep_tz)}: taxiing to the runway.`
      : !ghost ? `Position from ${seenBy(p)}${at(p)}.`
        : !signal ? "No signal: position worked out from the last times the app had. It keeps moving."
          : est.phase === "air?" ? "No take-off time yet: where it should be if it left as expected."
            : "Position worked out from the take-off and landing times.";
  } else if (lv.arr_act || est.phase === "landed") {
    routes.push({ a: [dep.lat, dep.lon], b: [arr.lat, arr.lon], colour: "blue", width: 3 });
    note = lv.arr_act ? `Landed at ${fTime(lv.arr_act, t.arr_tz)}.` : "Should have landed by now.";
  } else {
    const inb = m.inbound;
    const ip = m.inbound_position;
    // the plane the server looks for is the one the incoming flight names: after a swap, not the one first put on yours
    const yours = inb && inb.registration && inb.registration !== lv.registration ? inb.registration : ac;
    if (inb && inb.from_lat != null && !inb.arr_act && !inb.cancelled && !inb.diverted) {
      const from = [inb.from_lat, inb.from_lon], where = esc(inb.from_city || inb.from_code);
      airports.push({ lat: inb.from_lat, lon: inb.from_lon, code: inb.from_code, r: 3.5, colour: "muted", info: `<b>${where}</b><br>Where your plane is coming from` });
      routes.push({ a: from, b: [dep.lat, dep.lon], dash: true, colour: "late", width: 1.6, alpha: 0.9 });
      fit.push(from);
      // a fresh sighting, else (once it has left) where the incoming flight should be by now
      let p = seen(ip) ? ip : null;
      if (!p && inb.dep_act) {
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
        plane(p, "late", "Your plane", `<b>Your plane${yours ? ` (${esc(yours)})` : ""}</b><br>${esc(inb.ident || "")} from ${where}${lands ? `, lands ${lands}${esc(lateBy)}` : ""}${!p.estimated && altSpeed(p) ? `<br>${esc(altSpeed(p))}` : ""}`, !!p.estimated);
        fit.push([p.lat, p.lon]);
      }
      note = !inb.dep_act ? `Your plane is still in ${where}: it flies here as ${esc(inb.ident || "its previous flight")}${inb.dep_est ? `, leaving at ${fTime(inb.dep_est, inb.from_tz || t.dep_tz)}` : ""}.`
        : p && !p.estimated ? `Your plane, live from ${seenBy(p)}${at(p)}: on its way from ${where}${lands ? `, landing ${lands}` : ""}.`
          : `Your plane is on its way from ${where} (position estimated)${lands ? `, landing ${lands}` : ""}.`;
    } else if (seen(ip)) {
      plane(ip, "late", "Your plane", `<b>Your plane${yours ? ` (${esc(yours)})` : ""}</b><br>${ip.on_ground ? "On the ground" : esc(altSpeed(ip))}`, false);
      if (PMap.kmBetween([ip.lat, ip.lon], [dep.lat, dep.lon]) > 3) fit.push([ip.lat, ip.lon]);
      note = inb && inb.arr_act ? `Your plane landed here at ${fTime(inb.arr_act, t.dep_tz)}.` : `Your plane, where ${seenBy(ip)} last saw it${at(ip)}.`;
    } else if (inb && inb.arr_act) {
      note = `Your plane is here: it landed from ${esc(inb.from_city || inb.from_code)} at ${fTime(inb.arr_act, t.dep_tz)}.`;
    } else {
      note = t.state === "live" ? "The map shows your plane once the airline names it, usually a few hours before departure." : "";
    }
  }
  fm.map.set({ airports, routes, planes, fit }, refit);
  const nb = $("#map-note");
  if (nb) nb.innerHTML = note + (m.error ? ` ${esc(m.error)}` : "");
  renderFly(t, lv, est, live, signal);
}

/* In the air: how far, how long to go, and when you land, ticking on with or without signal. */
function renderFly(t, lv, est, live, signal) {
  const el = $("#c-fly");
  if (!el) return;
  if (!(est.phase === "air" || est.phase === "air?") || lv.cancelled) { el.innerHTML = ""; return; }
  const left = Math.max(0, Math.round((est.on - Date.now()) / 60000));
  const pct = Math.round(est.frac * 100);
  const lastAt = lv.fetched_at ? fTime(lv.fetched_at) : "";
  const src = live ? "" : `<p class="src">${signal ? "Expected" : "No signal: expected"} from the last update${lastAt ? ` (${lastAt})` : ""}. Landing is ${est.phase === "air?" ? "assumed from the timetable" : "worked out from the take-off time"}.</p>`;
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

function panelBody(p, main, why) {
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
  if (main && why && why.length) {
    html += `<div class="why hist"><p class="why-h">Why it's late</p><ul>${why.map((x) => `<li>${esc(x)}</li>`).join("")}</ul></div>`;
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
  // The sentences come from the runs one by one, which the main panel may not have (HSP's 28-day totals, say):
  // then from the first panel that does.
  const why = p && p.why && p.why.length ? p.why : (st.panels.find((x) => x.why && x.why.length) || {}).why;
  let html = p ? panelBody(p, true, why) : `<p class="muted" style="margin:0">No delay data yet.</p>`;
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
  if (before) {  // you're already there: on the same booking the itinerary shows the connection, otherwise it's said here
    el.innerHTML = before.self_transfer === false ? "" : `<div class="getthere"><div><b>You'll already be here</b>
      <span>You arrive on <a href="#/trip/${Number(before.id)}">${esc(before.code || "your earlier leg")}</a> at
      ${fTime(before.sched_arr, before.arr_tz)}, ${esc(dur(before.minutes))} before this leaves.</span></div></div>`;
    return;
  }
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
    ${leave.estimated ? `<div class="l-sub">Estimated: there's no timetable for that day yet. NaspiFly checks again nearer the time.</div>` : ""}
    ${maps}</div>`;
}

function renderRoutes(d, t) {
  renderLeave(d, t);
  const el = $("#c-routes");
  const on = d.onward;
  const c = on.connection;
  // A connection: no ways into town here, only at the end of the journey. On the same booking the itinerary at the
  // top already shows it; one booked separately (or a night's stay in between) is said here.
  if (c && c.self_transfer === false && !(on.routes || []).length) { el.hidden = true; return; }
  el.hidden = false;
  let body = "";
  if (c) {
    const to = c.arr_city || c.arr_name || c.arr_code;
    body += `<div class="panel"><p style="margin:0">You change here to <a href="#/trip/${Number(c.id)}">${esc(c.code || "your connection")}</a>${to ? ` to ${esc(to)}` : ""},
      leaving ${esc(c.dep_code || c.dep_name || "")} at ${fTime(c.sched_dep, c.dep_tz)} (${esc(dur(c.minutes))} after you ${t.kind === "flight" ? "land" : "arrive"}).
      ${c.self_transfer !== true ? "" : t.kind === "flight" && c.kind === "flight" ? "It's a separate booking: collect your bags, check in again and go back through security." : "It's a separate ticket."}
      Ways into town are shown for where the journey ends.</p></div>`;
  }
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
    || (c ? `Change to ${c.code || "your connection"}` : "") || on.note || "No routes yet";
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
  if (want) return pieces.filter((p) => want.includes(p.id));
  return t.kind === "flight" ? pieces.filter((p) => p.total) : [];  // until you choose: a flight every bag with something in it, a train none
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
  if (!t.kitBusy) {
    t.kitSync = setTimeout(() => { if (here() && !t.kitBusy) loadKit(t, true); }, 1500);
    state.timers.push(t.kitSync);  // gone with the page (clearInterval clears a timeout too)
  }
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

/* ---------------------------------------------------------------- archive: every trip taken, on a map
   The Pi files a trip here two hours after it gets in, with what really happened; flights from before NaspiFly
   are typed in at the bottom. */
const fNum = (x, digits = 0) => Number(x).toLocaleString("en-GB", { maximumFractionDigits: digits });
const plural = (n, one, many = `${one}s`) => `${fNum(n)} ${n === 1 ? one : many}`;
/* A day the archive keeps as YYYY-MM-DD: the date it was there, whatever the phone's time zone is now. */
const dayDate = (d, opts) => fmt(`${d}T12:00:00Z`, "UTC", opts);
const longDate = (d) => dayDate(d, { day: "numeric", month: "short", year: "numeric" });
const arc = { map: null, ask: 0, shown: null };

/* A /api/archive/map answer as map layers. Both directions of a route share one line (and its tap), wider the
   more you took it; places are bigger the more often you went. */
function pastLayers(m) {
  const lines = new Map();
  for (const r of m.routes) {
    if (r.dep.lat == null || r.arr.lat == null) continue;
    const rail = !r.kinds.includes("flight");
    const key = `${rail ? "rail" : "air"}|${[r.dep.code || r.dep.label, r.arr.code || r.arr.label].sort().join("|")}`;
    const text = esc(`${r.dep.label} → ${r.arr.label} · ${plural(r.count, rail ? "train" : "flight")} · last ${longDate(r.last_date)}`);
    const l = lines.get(key);
    if (l) { l.count += r.count; l.info += `<br>${text}`; continue; }
    lines.set(key, { a: [r.dep.lat, r.dep.lon], b: [r.arr.lat, r.arr.lon], count: r.count, rail, info: text });
  }
  const routes = [...lines.values()].sort((x, y) => x.count - y.count)  // the busiest drawn last, on top
    .map((l) => ({ a: l.a, b: l.b, colour: l.rail ? "good" : "blue", width: 1.5 + Math.log2(l.count), alpha: 0.85, info: l.info, rail: l.rail }));
  const places = m.airports.filter((p) => p.lat != null && p.lon != null);
  const most = Math.max(1, ...places.map((p) => p.visits));
  const airports = places.map((p) => {
    const short = String(p.label || "").length <= 4;  // an Italian station is labelled by its name: too long for the map
    return { lat: p.lat, lon: p.lon, code: p.label || p.code, label: short, colour: p.kind === "station" ? "good" : "ink",
      r: 3.5 + (most > 1 ? (3.5 * Math.log(p.visits)) / Math.log(most) : 0),
      info: `<b>${esc(p.name || p.label)}</b><br>${esc([short ? p.label : p.city, plural(p.visits, "visit")].filter(Boolean).join(" · "))}` };
  });
  return { routes, airports, fit: airports.map((p) => [p.lat, p.lon]), onRoute: true };
}

async function viewArchive() {
  document.title = "Archive | NaspiFly";
  app.innerHTML = bar("Archive") + `<main id="arc"><div id="arc-top"><div class="sk tall"></div></div>
    <details class="sec fold" id="arc-add">${fold("Add a past flight", "Flights from before NaspiFly", addPastHtml())}</details>
    <div id="arc-list"></div></main>`;
  bindBar();
  bindAddPast();
  state.cleanup.push(() => { if (arc.map) { arc.map.destroy(); arc.map = null; } });
  loadArchive();
}

async function loadArchive(focusChip) {
  const here = stillHere(), mine = ++arc.ask;
  const y = state.arcYear, q = y ? `?year=${y}` : "";
  let list, m;
  try { [list, m] = await Promise.all([api(`/archive${q}`), api(`/archive/map${q}`)]); } catch (e) {
    const top = $("#arc-top");
    if (!here() || mine !== arc.ask || !top) return;
    if ($(".arc-years", top)) {
      // What's on screen stays, with its chip: offline, a year never opened online isn't kept.
      state.arcYear = arc.shown;
      $$("[data-year]", top).forEach((x) => x.setAttribute("aria-pressed", String(x.dataset.year === String(arc.shown || ""))));
      const offline = e.message === "Offline" || !navigator.onLine;
      toast(offline && y !== arc.shown ? `${y || "Every year"} isn't kept for offline use.` : e.message);
      return;
    }
    if (y) { state.arcYear = null; loadArchive(focusChip); return; }  // nothing on screen yet: every year, which may be kept
    top.innerHTML = errorCard(e); $("#arc-list").innerHTML = "";
    return;
  }
  if (!here() || mine !== arc.ask) return;  // another page, or another year asked for since
  if (y && !list.years.includes(y)) { state.arcYear = null; loadArchive(focusChip); return; }  // its last entry has gone
  renderArchive(list, m, focusChip);
}

function renderArchive(list, m, focusChip) {
  const top = $("#arc-top"), box = $("#arc-list");
  if (!top || !box) return;
  if (arc.map) { arc.map.destroy(); arc.map = null; }
  arc.shown = state.arcYear;
  if (!list.years.length) {
    top.innerHTML = `<div class="empty">${ic("map")}<h2>Nothing here yet</h2><p>Trips come here two hours after they get in,
      with what really happened: the times, the delay, the plane. Flights from before NaspiFly can be added by hand.</p></div>`;
    box.innerHTML = "";
    $("#arc-add").open = true;
    return;
  }
  const y = state.arcYear, t = m.totals, L = pastLayers(m);
  const drawn = L.routes.length > 0 && typeof PMap !== "undefined";
  const chips = [null, ...list.years].map((v) => `<button type="button" class="ychip" data-year="${v || ""}" aria-pressed="${v === y}">${v || "All"}</button>`).join("");
  const cells = [[t.flights, t.flights === 1 ? "flight" : "flights"], ...(t.trains ? [[t.trains, t.trains === 1 ? "train" : "trains"]] : []),
    [t.km, "km"], [t.airports, t.airports === 1 ? "airport" : "airports"], [t.countries, t.countries === 1 ? "country" : "countries"]];
  const notes = [];
  if (drawn && L.routes.some((r) => r.rail) && L.routes.some((r) => !r.rail)) notes.push("Flights in blue, trains in green.");
  if (t.cancelled) notes.push(`${plural(t.cancelled, "cancelled trip")} not counted.`);
  top.innerHTML = `<div class="arc-years" role="group" aria-label="Which year">${chips}</div>
    <div class="mapcard arc-map">${drawn ? `<div class="pmap-box tall" role="group" aria-label="Map of ${esc(plural(L.routes.length, "route"))} you've taken"></div>` : ""}
      <div class="map-stats">${cells.map(([v, l]) => `<div><b>${fNum(v)}</b><span>${l}</span></div>`).join("")}</div>
      ${notes.length ? `<p class="src">${esc(notes.join(" "))}</p>` : ""}</div>`;
  if (drawn) {
    arc.map = PMap.create($(".pmap-box", top), { height: 300 });
    arc.map.set(L, true);
  }
  $$("[data-year]", top).forEach((b) => b.addEventListener("click", () => {
    const v = b.dataset.year ? +b.dataset.year : null;
    if (v === state.arcYear) return;
    state.arcYear = v;
    $$("[data-year]", top).forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    loadArchive(true);
  }));
  if (focusChip) { const b = $(`[data-year="${y || ""}"]`, top); if (b) b.focus({ preventScroll: true }); }
  box.innerHTML = arcListHtml(list.trips);
  $$("[data-arc-del]", box).forEach((b) => twoTap(b, `${ic("delete", "sm")} Tap again to delete`, async () => {
    const here = stillHere();
    b.disabled = true;
    try { await api(`/archive/${b.dataset.arcDel}`, { method: "DELETE" }); } catch (e) { toast(e.message); b.disabled = false; return; }
    await forgetArchive();
    toast("Deleted from the archive");
    if (here()) loadArchive();
  }));
}

/* By year, then month, newest first (as the server sends them). */
function arcListHtml(rows) {
  const years = [];
  for (const r of rows) {
    let g = years[years.length - 1];
    if (!g || g.year !== r.year) years.push((g = { year: r.year, months: [], taken: false }));
    if (!r.cancelled) g.taken = true;
    const key = r.local_date.slice(0, 7);
    let mg = g.months[g.months.length - 1];
    if (!mg || mg.key !== key) g.months.push((mg = { key, rows: [] }));
    mg.rows.push(r);
  }
  return years.map((g) => `<section class="arc-y"><div class="arc-year"><h2>${Number(g.year)}</h2>
      ${g.taken ? `<a class="btn tonal" href="#/wrapped/${Number(g.year)}">Your ${Number(g.year)} in travel</a>` : ""}</div>
    ${g.months.map((mg) => `<h3 class="arc-month">${esc(dayDate(`${mg.key}-15`, { month: "long" }))}</h3>
      <div class="arc-list">${mg.rows.map(arcRow).join("")}</div>`).join("")}</section>`).join("");
}

/* On time as the rest of the app counts it: by arrival (or departure when that's all there is), within 15 min for
   a flight and 5 for a train. */
function arcPill(r) {
  if (r.cancelled) return `<span class="pill bad"><i></i>Cancelled</span>`;
  if (r.diverted) return `<span class="pill warn"><i></i>Diverted</span>`;
  const d = r.arr_delay != null ? r.arr_delay : r.dep_delay;
  if (d == null) return "";
  const m = Math.round(d), limit = r.kind === "flight" ? 15 : 5;
  return `<span class="pill ${m <= limit ? "good" : m >= 30 ? "bad" : "warn"}"><i></i>${m <= 0 ? "On time" : `+${m} min<span class="vh"> late</span>`}</span>`;
}

const arcEnd = (r, side) => (r.kind === "flight" ? r[`${side}_code`] || r[`${side}_name`] : r[`${side}_name`] || r[`${side}_code`]) || "?";

function arcRow(r) {
  const flight = r.kind === "flight";
  const sub = [flight ? r.code : r.code ? `Train ${r.code}` : "", r.operator, r.aircraft_type].filter(Boolean).join(" · ");
  return `<details class="arc${r.cancelled ? " cancelled" : ""}"><summary>
      <span class="arc-day"><b>${esc(dayDate(r.local_date, { day: "numeric" }))}</b><small>${esc(dayDate(r.local_date, { weekday: "short" }))}</small></span>
      <span class="arc-what"><span class="arc-route${flight ? "" : " long"}">${ic((KIND[r.kind] || KIND.flight).icon, "sm")}<span>${esc(arcEnd(r, "dep"))} → ${esc(arcEnd(r, "arr"))}</span></span>
        ${sub ? `<span class="arc-sub">${esc(sub)}</span>` : ""}</span>
      ${arcPill(r)}</summary>
    <div class="arc-more">${arcDetails(r)}</div></details>`;
}

/* What happened: the timetable against the real times (each on its own clock), and everything else it kept. */
function arcDetails(r) {
  const flight = r.kind === "flight", x = r.extra || {};
  const place = (s) => (flight ? shortName(r[`${s}_name`]) || r[`${s}_city`] : r[`${s}_name`]) || r[`${s}_code`] || "?";
  const time = (s) => {
    const sched = r[`sched_${s}`], act = r[`act_${s}`], tz = r[`${s}_tz`] || homeTz(), d = r[`${s}_delay`];
    const at = act || sched;
    if (!at) return "";
    const board = !act && d != null && x.delay_from === "board";  // the departure board's last word, not a measured time
    const bits = [act ? (sched ? `planned ${fTime(sched, tz)}` : "") : "timetable", d != null ? delayTxt(d) + (board ? " on the board" : "") : "", tzAbbr(at, tz)];
    return `<div><span>${s === "dep" ? "Departure" : "Arrival"}</span><b>${fTime(at, tz)}</b><small>${esc(bits.filter(Boolean).join(" · "))}</small></div>`;
  };
  const times = time("dep") + time("arr");
  const facts = [];
  if (r.code) facts.push([flight ? "Flight" : "Train", r.code]);
  if (r.operator) facts.push(["Operator", r.operator]);
  if (r.aircraft_type || r.registration) facts.push(["Plane", [r.aircraft_type, r.registration].filter(Boolean).join(" · ")]);
  if (x.terminal) facts.push(["Terminal", x.terminal]);
  if (r.gate) facts.push(["Gate", r.gate]);
  if (x.platform) facts.push(["Platform", x.platform]);
  if (x.baggage) facts.push(["Baggage belt", x.baggage]);
  if (r.seat) facts.push(["Seat", r.seat]);
  if (r.booking_ref) facts.push(["Booking ref", r.booking_ref]);
  if (r.distance_km != null) facts.push([flight ? "Distance" : "As the crow flies", `${fNum(r.distance_km)} km`]);
  if (r.minutes) facts.push([r.act_dep && r.act_arr ? "Time taken" : "Timetable time", dur(r.minutes)]);
  return `<p class="arc-when">${esc(dayDate(r.local_date, { weekday: "long", day: "numeric", month: "long", year: "numeric" }))}: ${esc(place("dep"))} to ${esc(place("arr"))}</p>
    ${times ? `<div class="arc-times">${times}</div>` : ""}
    ${facts.length ? `<dl class="facts">${facts.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>` : ""}
    ${x.notes ? `<p class="arc-notes">${esc(x.notes)}</p>` : ""}
    ${r.source === "manual" ? `<p class="note">Added by hand.</p>` : ""}
    <div class="actions">${r.trip_id != null ? `<a class="btn tonal" href="#/trip/${Number(r.trip_id)}">${ic("open", "sm")} Open trip</a>` : ""}
      <button type="button" class="btn danger" data-arc-del="${Number(r.id)}">${ic("delete", "sm")} Delete</button></div>`;
}

function addPastHtml() {
  return `<div class="panel"><p class="note" style="margin:0">The date and where from and to are enough. Times are local, at each airport.</p>
    <div class="row"><label class="f">Date<input class="in" type="date" id="a-date" min="1900-01-01" max="${todayIso()}"></label>
      <label class="f">Flight number<input class="in" id="a-num" placeholder="AZ201" maxlength="12" autocapitalize="characters" autocomplete="off"></label></div>
    <div class="row"><label class="f">From<div class="typeahead"><input class="in" id="a-dep" placeholder="LCY" autocomplete="off"></div></label>
      <label class="f">To<div class="typeahead"><input class="in" id="a-arr" placeholder="LIN" autocomplete="off"></div></label></div>
    <div class="row"><label class="f">Departed<input class="in" type="time" id="a-dt"></label>
      <label class="f">Arrived<input class="in" type="time" id="a-at"></label></div>
    <div class="row"><label class="f">Seat<input class="in" id="a-seat" maxlength="20" autocapitalize="characters" autocomplete="off"></label><span></span></div>
    <label class="f">Notes<textarea class="in" id="a-notes" maxlength="2000"></textarea></label>
    <div class="actions"><button type="button" class="btn" id="a-save">${ic("add")} Add to the archive</button></div></div>`;
}

function bindAddPast() {
  const pick = (el) => (a) => { el.value = `${a.iata || a.icao} · ${a.city}`; el.dataset.code = a.iata || a.icao; };
  typeahead($("#a-dep"), airportFetch, airportRender, pick($("#a-dep")));
  typeahead($("#a-arr"), airportFetch, airportRender, pick($("#a-arr")));
  const code = (el) => el.dataset.code || el.value.trim().toUpperCase();
  $("#a-save").addEventListener("click", (e) => busy(e.currentTarget, "Adding…", async () => {
    const body = { date: $("#a-date").value, dep: code($("#a-dep")), arr: code($("#a-arr")), number: $("#a-num").value.trim() || null,
      dep_time: $("#a-dt").value || null, arr_time: $("#a-at").value || null, seat: $("#a-seat").value.trim() || null,
      notes: $("#a-notes").value.trim() || null };
    if (!body.date) throw new Error("Pick the date.");
    if (!body.dep || !body.arr) throw new Error("Add where you flew from and to.");
    if (![body.dep, body.arr].every((c) => /^[A-Z0-9]{3,4}$/.test(c))) throw new Error("Pick each airport from the suggestions, or type its code (LCY or EGLC).");
    const here = stillHere();
    const row = await api("/archive", { method: "POST", body });
    await forgetArchive();
    toast(`Added: ${row.dep_code} → ${row.arr_code}, ${longDate(row.local_date)}`);
    if (!here()) return;
    for (const id of ["#a-num", "#a-dep", "#a-arr", "#a-dt", "#a-at", "#a-seat", "#a-notes"]) { $(id).value = ""; $(id).dataset.code = ""; }
    if (state.arcYear && state.arcYear !== row.year) state.arcYear = row.year;  // show where it went
    loadArchive();
  }));
}

/* ---------------------------------------------------------------- your year in travel: full-screen stories
   Tap the right third (or swipe left, or the right arrow key) for the next one, the left third to go back; Escape
   closes. Every slide is the archive's own numbers: a slide with nothing to say is left out. */
let wrUrl = null;  // the picture offered for download, freed when the page goes
let regions = null;
const flag = (cc) => (/^[A-Z]{2}$/.test(cc || "") ? String.fromCodePoint(...[...cc].map((c) => 0x1f1e6 + c.charCodeAt(0) - 65)) : "");
function countryName(cc) {
  try { regions = regions || new Intl.DisplayNames(["en"], { type: "region" }); return regions.of(cc) || cc; } catch (e) { return cc; }
}

/* The headline numbers, for the last slide and the picture. */
function wrappedStats(w) {
  const out = [[fNum(w.trips), w.trips === 1 ? "trip" : "trips"]];
  if (w.km_flown != null) out.push([fNum(w.km_flown), "km flown"]);
  else if (w.km_rail != null) out.push([fNum(w.km_rail), "km by train"]);
  if (w.hours_air != null) out.push([fNum(w.hours_air, 1), w.hours_air === 1 ? "hour in the air" : "hours in the air"]);
  if ((w.countries || []).length) out.push([fNum(w.countries.length), w.countries.length === 1 ? "country" : "countries"]);
  if ((w.airports || []).length) out.push([fNum(w.airports.length), w.airports.length === 1 ? "airport" : "airports"]);
  if (w.punctuality) out.push([`${Math.round(w.punctuality.on_time_pct)}%`, "on time"]);
  return out;
}

function wrappedSlides(w) {
  const S = [];
  const add = (label, html, after) => S.push({ label, html, after });
  const kick = (t) => `<p class="wr-k">${esc(t)}</p>`;
  const big = (v, small) => `<p class="wr-big">${esc(v)}${small ? `<small>${esc(small)}</small>` : ""}</p>`;
  const head = (t) => `<h2 class="wr-h">${esc(t)}</h2>`;
  const line = (t) => `<p class="wr-p">${esc(t)}</p>`;
  const rows = (list) => `<dl class="wr-dl">${list.map(([k, v, s]) => `<div><dt>${esc(k)}</dt><dd><b>${esc(v)}</b>${s ? `<span>${esc(s)}</span>` : ""}</dd></div>`).join("")}</dl>`;
  const trip = (r) => [r.code, r.route].filter(Boolean).join(" ");

  const kinds = [w.flights ? plural(w.flights, "flight") : "", w.trains ? plural(w.trains, "train") : ""].filter(Boolean);
  add("Your year", kick("NaspiFly") + big(String(w.year)) + head("Your year in travel")
    + line(kinds.length > 1 ? `${plural(w.trips, "trip")}: ${kinds.join(" and ")}.` : `${kinds[0] || plural(w.trips, "trip")}.`)
    + (w.first ? line(w.last ? `First ${w.first.route} on ${shortDate(w.first.date)}, last ${w.last.route} on ${shortDate(w.last.date)}.`
      : `${w.first.route} on ${shortDate(w.first.date)}.`) : "")
    + (w.cancelled ? line(w.cancelled === 1 ? "And one that was cancelled." : `And ${fNum(w.cancelled)} that were cancelled.`) : "")
    + `<p class="wr-hint">Tap the right side or swipe for more</p>`);

  if (w.km_flown != null) {
    const laps = fNum(w.earth_laps, 1), round = w.km_flown / 400.75;  // per cent of the way round the Earth
    const earth = w.earth_laps >= 1 ? (laps === "1" ? "once round the Earth" : `${laps} times round the Earth`)
      : `${fNum(round, round < 10 ? 1 : 0)}% of the way round the Earth`;
    add("Distance", kick("Distance") + big(fNum(w.km_flown), " km") + head("flown")
      + line(`That's ${earth}${w.moon_pct >= 0.1 ? `, and ${fNum(w.moon_pct, 1)}% of the way to the Moon` : ""}.`)
      + (w.km_rail ? line(`Plus ${fNum(w.km_rail)} km by train, as the crow flies.`) : ""));
  } else if (w.km_rail != null) {
    add("Distance", kick("Distance") + big(fNum(w.km_rail), " km") + head("by train") + line("As the crow flies, from where you got on to where you got off."));
  }

  if (w.hours_air != null) {
    const h = Math.round(w.hours_air), days = Math.floor(h / 24);
    add("Time in the air", kick("Time in the air") + big(fNum(w.hours_air, 1)) + head(w.hours_air === 1 ? "hour in the air" : "hours in the air")
      + line(days ? `That's ${plural(days, "day")}${h % 24 ? ` and ${plural(h % 24, "hour")}` : ""}, gate to gate.` : `Gate to gate, over ${plural(w.flights, "flight")}.`));
  }

  const ap = w.airports || [], cs = w.countries || [];
  if (ap.length || cs.length) {
    const MAX = 12;
    const named = (c) => `<span class="flag" aria-hidden="true">${flag(c)}</span> ${esc(countryName(c))}`;
    const list = `<ul class="wr-flags">${cs.slice(0, MAX).map((c) => `<li>${named(c)}</li>`).join("")}${cs.length > MAX ? `<li>and ${cs.length - MAX} more</li>` : ""}</ul>`;
    const nc = w.new_countries || [];
    const fresh = nc.length ? `<p class="wr-p">New this year: ${nc.slice(0, MAX).map(named).join(", ")}${nc.length > MAX ? `, and ${nc.length - MAX} more` : ""}.</p>` : "";
    add("Places", kick("Places") + (ap.length
      ? big(fNum(ap.length)) + head(ap.length === 1 ? "airport" : "airports")
        + `<p class="wr-codes">${esc(ap.slice(0, 10).map((a) => a.code).join(" · "))}${ap.length > 10 ? " …" : ""}</p>`
        + (cs.length ? `<h3 class="wr-h3">${esc(plural(cs.length, "country", "countries"))}</h3>${list}` : "")
      : big(fNum(cs.length)) + head(cs.length === 1 ? "country" : "countries") + list) + fresh);
  }

  const L = w.map ? pastLayers(w.map) : null;
  if (L && L.routes.length && typeof PMap !== "undefined") {
    add("Your map", kick("Where you went") + `<div class="wr-map"><div class="pmap-box" role="group" aria-label="Map of the year's trips"></div></div>`
      + line(`${plural(L.routes.length, "route")} between ${plural(L.airports.length, "place")}. Tap a line for when.`),
    (el) => { const map = PMap.create($(".pmap-box", el), { expand: false }); map.set(L, true); return () => map.destroy(); });
  }

  const favs = [];
  if (w.top_route) favs.push(["Top route", w.top_route.route, plural(w.top_route.count, "time")]);
  if (w.top_airport && w.top_airport.visits >= 2) {
    favs.push(["Top airport", w.top_airport.code, [shortName(w.top_airport.name), plural(w.top_airport.visits, "visit")].filter(Boolean).join(", ")]);
  }
  if (w.top_airline) favs.push(["Top airline", w.top_airline.name, plural(w.top_airline.count, "flight")]);
  const plane = (w.aircraft || [])[0];
  if (plane && plane.count >= 2) favs.push(["The plane you flew most", plane.type, plural(plane.count, "flight")]);
  if (favs.length) add("Favourites", kick("Favourites") + rows(favs));

  const pu = w.punctuality;
  if (pu) {
    const md = pu.most_delayed;
    add("Punctuality", kick("Punctuality") + big(String(Math.round(pu.on_time_pct)), "%") + head("on time")
      + line(`Of ${plural(pu.n_with_data, "trip")} with times: a flight counts within 15 min${w.trains ? ", a train within 5" : ""}.`)
      + (pu.total_delay_min ? line(`You got in ${plural(pu.total_delay_min, "minute")} late in all${pu.total_delay_min >= 120 ? `, about ${fNum(pu.total_delay_min / 60, 1)} hours` : ""}.`) : "")
      + (md ? line(`Most delayed: ${trip(md)} on ${shortDate(md.date)}, ${md.delay_min} min late.`) : ""));
  }

  const rec = [];
  if (w.longest) rec.push(["Longest flight", w.longest.route, `${fNum(w.longest.km)} km, ${shortDate(w.longest.date)}`]);
  if (w.shortest) rec.push(["Shortest flight", w.shortest.route, `${fNum(w.shortest.km)} km, ${shortDate(w.shortest.date)}`]);
  if (w.earliest) rec.push(["Earliest start", w.earliest.time, `${w.earliest.route}, ${shortDate(w.earliest.date)}`]);
  if (w.latest) rec.push(["Latest start", w.latest.time, `${w.latest.route}, ${shortDate(w.latest.date)}`]);
  if (w.busiest_month && w.busiest_month.count >= 2) rec.push(["Busiest month", w.busiest_month.name, plural(w.busiest_month.count, "trip")]);
  if (rec.length) add("Records", kick("Records") + rows(rec));

  if (w.persona) add("Your travel type", kick("Your travel type") + `<p class="wr-persona">${esc(w.persona.name)}</p>` + line(w.persona.why));

  add("Summary", kick(`${w.year} in travel`)
    + `<div class="wr-sum">${wrappedStats(w).map(([v, l]) => `<div><b>${esc(v)}</b><span>${esc(l)}</span></div>`).join("")}</div>`
    + (w.persona ? `<p class="wr-p"><b>${esc(w.persona.name)}.</b> ${esc(w.persona.why)}</p>` : "")
    + `<div class="wr-actions"><button type="button" class="btn" id="wr-share">Share</button><a class="btn tonal" href="#/archive">Archive</a></div>
      <div id="wr-dl"></div>`,
  (el) => {
    // made as the slide opens, so the share sheet still counts as the tap's answer when it's asked for
    let pic = wrappedPicture(w).catch(() => null);
    $("#wr-share", el).addEventListener("click", (e) => busy(e.currentTarget, "Making the picture…", async () => {
      const blob = (await pic) || (await wrappedPicture(w));
      pic = Promise.resolve(blob);
      await shareWrapped(w, blob);
    }));
  });
  return S;
}

async function viewWrapped(year) {
  document.title = `Your ${year} in travel | NaspiFly`;
  document.body.classList.add("wr-open");
  app.innerHTML = `<div class="wr" data-tone="0" role="dialog" aria-modal="true" aria-label="Your ${year} in travel">
    <div class="wr-top"><div class="wr-prog" aria-hidden="true"></div><button type="button" class="wr-x" aria-label="Close">✕</button></div>
    <button type="button" class="wr-nav prev" aria-label="Back" hidden></button><button type="button" class="wr-nav next" aria-label="Next" hidden></button>
    <div class="wr-stage" aria-live="polite"><p class="wr-k">${year}</p><div class="sk wr-sk"></div></div></div>`;
  const wr = $(".wr"), stage = $(".wr-stage"), prog = $(".wr-prog");
  let slides = [], at = 0, undo = null, swipedAt = 0, sx = null, sy = 0;
  const close = () => { if (state.prevHash === "#/archive") history.back(); else location.replace("#/archive"); };
  const show = (i) => {
    if (undo) { undo(); undo = null; }
    at = i;
    const s = slides[i];
    wr.dataset.tone = String(i % 3);
    prog.innerHTML = slides.map((_, j) => `<i class="${j < i ? "done" : j === i ? "on" : ""}"></i>`).join("");
    stage.innerHTML = `<section class="wr-slide" aria-roledescription="slide" aria-label="${esc(s.label)}"><span class="vh">${i + 1} of ${slides.length}. </span>${s.html}</section>`;
    if (s.after) undo = s.after(stage) || null;
  };
  const go = (d) => { const i = Math.max(0, Math.min(slides.length - 1, at + d)); if (slides.length && i !== at) show(i); };
  const onKey = (e) => {
    if (e.key === "Escape") { e.preventDefault(); close(); }
    else if (e.key === "ArrowRight" || e.key === "PageDown") { e.preventDefault(); go(1); }
    else if (e.key === "ArrowLeft" || e.key === "PageUp") { e.preventDefault(); go(-1); }
  };
  document.addEventListener("keydown", onKey);
  state.cleanup.push(() => {
    document.removeEventListener("keydown", onKey);
    document.body.classList.remove("wr-open");
    if (undo) { undo(); undo = null; }
    if (wrUrl) { URL.revokeObjectURL(wrUrl); wrUrl = null; }
  });
  $(".wr-x").addEventListener("click", close);
  // Every tap, by the third of the screen it landed in: the words take taps too, so a slide taller than the screen
  // scrolls. The back and next buttons are there for the keyboard; other buttons, links and the map keep their own.
  wr.addEventListener("click", (e) => {
    const nav = e.target.closest(".wr-nav");
    if (!nav && e.target.closest("a, button, input, .pmap, .wr-top")) return;
    if (Date.now() - swipedAt <= 400) return;  // a swipe ends with a click where it ended: that one doesn't count
    if (nav) { go(nav.classList.contains("next") ? 1 : -1); return; }
    const box = wr.getBoundingClientRect(), x = (e.clientX - box.left) / box.width;
    if (x >= 2 / 3) go(1);
    else if (x < 1 / 3) go(-1);
  });
  wr.addEventListener("pointerdown", (e) => { sx = e.target.closest(".pmap") ? null : e.clientX; sy = e.clientY; });  // the map pans instead
  wr.addEventListener("pointerup", (e) => {
    if (sx == null) return;
    const dx = e.clientX - sx, dy = e.clientY - sy;
    sx = null;
    if (Math.abs(dx) > 50 && Math.abs(dx) > 1.5 * Math.abs(dy)) { swipedAt = Date.now(); go(dx < 0 ? 1 : -1); }
  });
  wr.addEventListener("pointercancel", () => { sx = null; });
  $(".wr-x").focus({ preventScroll: true });

  const here = stillHere();
  let w;
  try { w = await api(`/wrapped/${year}`); } catch (e) {
    if (here()) stage.innerHTML = `<p class="wr-k">${year}</p><h1 class="wr-h">Couldn't load</h1><p class="wr-p">${esc(e.message)}</p>
      <div class="wr-actions"><a class="btn" href="#/archive">Open the archive</a></div>`;
    return;
  }
  if (!here()) return;
  if (!w.ready) {
    stage.innerHTML = `<p class="wr-k">${year}</p><h1 class="wr-h">No trips in ${year}${year >= +todayIso().slice(0, 4) ? " yet" : ""}</h1>
      <p class="wr-p">Trips come into the archive two hours after they get in. Flights from before NaspiFly can be added there by hand.</p>
      <div class="wr-actions"><a class="btn" href="#/archive">Open the archive</a></div>`;
    return;
  }
  slides = wrappedSlides(w);
  $$(".wr-nav").forEach((b) => { b.hidden = false; });
  show(0);  // focus stays on Close: arrow keys move through the slides, and a focused tap zone would draw a ring
}

/* The last slide as a picture to share: 1080 × 1350, the app's own type on the poster colours. */
async function wrappedPicture(w) {
  const W = 1080, H = 1350, M = 88;
  const UI = '"Barlow", system-ui, sans-serif', BIG = '"Barlow Condensed", "Arial Narrow", sans-serif';
  if (document.fonts && document.fonts.load) {
    try { await Promise.all([`700 100px ${BIG}`, `600 40px ${UI}`, `500 40px ${UI}`].map((f) => document.fonts.load(f))); }
    catch (e) { /* drawn in the fallback fonts */ }
  }
  const cv = document.createElement("canvas");
  cv.width = W; cv.height = H;
  const c = cv.getContext("2d");
  const bg = c.createLinearGradient(0, 0, 0, H);
  bg.addColorStop(0, "#1d2a44"); bg.addColorStop(1, "#0f141c");
  c.fillStyle = bg; c.fillRect(0, 0, W, H);
  const icon = $(`#i-${w.flights ? "plane" : "train"} path`);  // the posters' big faint plane
  if (icon) {
    c.save(); c.translate(W - 500, 70); c.scale(24, 24);
    c.fillStyle = "rgba(255, 255, 255, .05)"; c.fill(new Path2D(icon.getAttribute("d")));
    c.restore();
  }
  c.textBaseline = "alphabetic";
  c.fillStyle = "#ffcc00"; c.font = `600 34px ${UI}`;
  c.fillText("NASPIFLY", M, 132);
  c.fillStyle = "#ffffff"; c.font = `700 200px ${BIG}`;
  c.fillText(String(w.year), M - 6, 320);
  c.font = `600 60px ${UI}`;
  c.fillText("My year in travel", M, 400);
  const stats = wrappedStats(w).slice(0, 6), colW = (W - 2 * M) / 2;
  stats.forEach(([v, l], i) => {
    const x = M + (i % 2) * colW, y = 560 + Math.floor(i / 2) * 185;
    c.fillStyle = "#ffffff"; c.font = `700 116px ${BIG}`; c.fillText(v, x, y, colW - 30);
    c.fillStyle = "rgba(255, 255, 255, .72)"; c.font = `500 36px ${UI}`; c.fillText(l, x, y + 50, colW - 30);
  });
  let y = 560 + (Math.ceil(stats.length / 2) - 1) * 185 + 150;
  if (w.persona) {
    c.fillStyle = "#ffcc00"; c.font = `700 64px ${BIG}`; c.fillText(w.persona.name, M, y, W - 2 * M);
    c.fillStyle = "rgba(255, 255, 255, .85)"; c.font = `500 34px ${UI}`;
    y = wrapText(c, w.persona.why, M, y + 52, W - 2 * M, 44, 2);
  }
  const flags = (w.countries || []).map(flag).filter(Boolean);
  if (flags.length) {
    c.fillStyle = "#ffffff"; c.font = `52px "Noto Color Emoji", "Apple Color Emoji", "Segoe UI Emoji", sans-serif`;
    c.fillText(flags.slice(0, 14).join(" "), M, Math.max(y + 96, H - 90), W - 2 * M);
  }
  return new Promise((ok, fail) => cv.toBlob((b) => (b ? ok(b) : fail(new Error("The picture couldn't be made."))), "image/png"));
}

/* Lines of text on a canvas, at most maxLines (the last one cut short); returns the last line's baseline. */
function wrapText(c, text, x, y, maxW, lineH, maxLines) {
  const lines = [];
  let cur = "";
  for (const word of String(text).split(/\s+/).filter(Boolean)) {
    const next = cur ? `${cur} ${word}` : word;
    if (cur && c.measureText(next).width > maxW) { lines.push(cur); cur = word; } else cur = next;
  }
  if (cur) lines.push(cur);
  const shown = lines.slice(0, maxLines);
  if (lines.length > maxLines) shown[maxLines - 1] += "…";
  shown.forEach((l, i) => c.fillText(l, x, y + i * lineH, maxW));
  return y + (shown.length - 1) * lineH;
}

/* The phone's share sheet with the picture; where there isn't one (or it can't take files), a download link. */
async function shareWrapped(w, blob) {
  const name = `naspifly-${w.year}.png`;
  let file = null;
  try { file = new File([blob], name, { type: "image/png" }); } catch (e) { file = null; }
  if (file && navigator.canShare && navigator.canShare({ files: [file] })) {
    try { await navigator.share({ files: [file], title: `My ${w.year} in travel` }); return; }
    catch (e) { if (e.name === "AbortError") return; }  // the share sheet closed without sharing: nothing to do
  }
  const box = $("#wr-dl");
  if (!box) return;
  if (wrUrl) URL.revokeObjectURL(wrUrl);
  wrUrl = URL.createObjectURL(blob);
  box.innerHTML = `<a class="btn tonal" href="${esc(wrUrl)}" download="${esc(name)}">Download the picture</a>`;
  $("a", box).focus();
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

    <div class="card"><h2>Data sources and usage</h2>
      ${useMeterRow("FlightAware AeroAPI", P.flightaware.configured, P.flightaware.spend, P.flightaware.budget, "usd", P.flightaware.status)}
      ${useMeterRow("AeroDataBox", P.aerodatabox.configured, P.aerodatabox.units, P.aerodatabox.cap, "units", P.aerodatabox.status)}
      <div class="provider" id="kit-row"><span class="dot"></span><div class="grow"><div class="t1">Kit (bags to pack)</div>
        <div class="t2 small muted" aria-live="polite">${P.kit && P.kit.configured ? "Checking…" : "Not set up (KIT_URL)"}</div></div></div>
      <div class="actions"><a class="btn tonal block" href="#/usage">Every API: usage, limits and costs</a></div>
      <p class="note">Keys live in the .env file on the Pi, never in the app.</p></div>

    <div class="card"><h2>Your data</h2>
      <p class="muted" style="margin-top:0">Everything is stored in one SQLite file on your server, the archive of past trips too. Providers see flight and train numbers, station names and codes, rounded coordinates, and what you type into place and Italian station search.
      The free plane-position feeds (adsb.lol, adsb.fi) see only your plane's registration, and aviationweather.gov only airport codes. Maps are drawn on your phone, so no map service sees where you look.
      Destination photos are fetched by your Pi from Wikimedia Commons using only the place name, and kept on the Pi. Kit is asked on the Pi itself, for its bags only, never its lockers or PINs.
      Delete everything keeps only what the APIs have cost this month and your limits for them, so a budget can't be spent twice.</p>
      <div class="actions"><button class="btn tonal" id="e-export">Export JSON</button><button class="btn danger" id="e-wipe">Delete everything</button></div></div>

    <div class="card"><h2>About</h2>
      <p class="small muted" style="margin-top:0">NaspiFly ${esc(c.version)} · MIT licence. Rail data: National Rail Enquiries (Darwin/HSP, OGL). Journey planning powered by TfL Open Data and
      <a href="https://transitous.org/sources/" target="_blank" rel="noopener noreferrer">Transitous</a> (© OpenStreetMap contributors). Airports: mwgg/Airports (MIT). GB stations: davwheat/uk-railway-stations (ODbL).
      Flight data: FlightAware, AeroDataBox. Plane positions: <a href="https://adsb.lol/" target="_blank" rel="noopener noreferrer">adsb.lol</a> (ODbL) and <a href="https://adsb.fi/" target="_blank" rel="noopener noreferrer">adsb.fi</a>. Airport weather: aviationweather.gov (NOAA).
      Italian trains: RFI station boards, timetables via Transitous. Destination photos: Wikimedia Commons contributors, credited on each trip. Maps: Natural Earth (public domain).
      Typeface: Barlow by Jeremy Tribby (SIL Open Font License).</p>
      ${nativeApp() ? `<div class="actions"><button class="btn tonal" id="a-server">Change server address</button></div>` : ""}</div>`;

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
  if (srv) srv.addEventListener("click", () => nativeApp().changeServer());
  twoTap($("#e-wipe"), "Tap again: deletes all trips", async () => {
    try { await api("/wipe", { method: "POST", body: { confirm: "DELETE" } }); await forgetCached(); toast("All data deleted"); state.places = []; location.hash = "#/"; }
    catch (err) { toast(err.message); }
  });
}

/* ---------------------------------------------------------------- usage and limits
   What every data source has cost this month and today, the limits the paid ones are held to, a pause for them,
   and what a provider says is left of its own quota. NaspiFly's own count: FlightAware has no API for your spend. */
const usd = (v) => "$" + (Math.abs(v * 100 - Math.round(v * 100)) > 1e-6 ? v.toFixed(3) : v.toFixed(2));
const useAmount = (v, unit) => (unit === "usd" ? usd(v) : `${Math.round(v)} ${unit === "units" ? (Math.round(v) === 1 ? "unit" : "units") : unit}`);
const resetDay = (isoDay) => new Date(`${isoDay}T00:00:00Z`).toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
const nextReset = () => { const d = new Date(); return new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1)).toISOString().slice(0, 10); };
function agoText(iso) {
  const m = Math.max(0, Math.round((Date.now() - new Date(iso)) / 60000));
  if (m < 2) return "just now";
  if (m < 90) return `${m} min ago`;
  const h = Math.round(m / 60);
  return h < 36 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
}
/* A bar showing how much of a limit is used. Its colour is the server's verdict (amber near the limit, red once
   nothing more is called), so bar, label, home nudge and push never disagree. */
const TONE = { warn: "warn", stop: "stop", paused: "paused" };
function useMeter(used, capv, label, status) {
  const pct = capv > 0 ? Math.min(100, (100 * used) / capv) : 100;
  return `<div class="meter ${TONE[status] || ""}" role="img" aria-label="${esc(label)}"><i style="width:${pct.toFixed(1)}%"></i></div>`;
}
/* Settings' short version: the two paid sources. A cap of null is no cap; 0 is a limit that stops every call. */
function useMeterRow(name, on, used, capv, unit, status) {
  if (!on) return `<div class="provider"><span class="dot"></span><div class="grow"><div class="t1">${esc(name)}</div><div class="t2 small muted">Not configured</div></div></div>`;
  const capped = capv != null;
  let text = capped ? `${unit === "usd" ? usd(used) : Math.round(used)} of ${useAmount(capv, unit)} this month` : `${useAmount(used, unit)} this month, no cap`;
  if (status === "paused") text += ", paused";
  else if (status === "stop") text += ", stopped";
  return `<div class="provider use-row"><span class="dot on"></span><div class="grow"><div class="t1">${esc(name)}</div>
    <div class="t2 small muted">${esc(text)}</div>${capped ? useMeter(used, capv, text, status) : ""}</div></div>`;
}
/* 30 days as bars, today last. Drawn, so it says the same in words for screen readers. */
function useSpark(series, unit, firstDay, rep) {
  const max = Math.max(...series, 0);
  const total = series.reduce((a, b) => a + b, 0);
  if (!max) return `<p class="small muted spark-none">${useNew(rep) ? "Counted day by day from today, so the chart fills in from here." : `Nothing in the last ${series.length} days.`}</p>`;
  const w = 4, gap = 2, h = 28, W = series.length * (w + gap) - gap;
  const bars = series.map((v, i) => {
    const bh = v ? Math.max(2, (v / max) * h) : 0;
    return bh ? `<rect x="${i * (w + gap)}" y="${(h - bh).toFixed(1)}" width="${w}" height="${bh.toFixed(1)}" rx="1"${i === series.length - 1 ? ' class="today"' : ""}/>` : "";
  }).join("");
  const peak = series.indexOf(max);
  const peakDay = new Date(Date.parse(`${firstDay}T00:00:00Z`) + peak * 86400000).toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
  const words = `Last ${series.length} days: ${useAmount(total, unit)}, the most on ${peakDay} (${useAmount(max, unit)})`;
  return `<div class="spark"><svg viewBox="0 0 ${W} ${h}" width="${W}" height="${h}" preserveAspectRatio="none" aria-hidden="true">${bars}</svg>
    <span class="small muted">${esc(words)}</span></div>`;
}
/* Day-by-day counting began with this page: on its first day "today" is only part of the day. */
const useNew = (rep) => !rep.daily_since || rep.daily_since >= rep.at.slice(0, 10);
const marketName = (x) => (x.key === "aerodatabox" ? (x.via === "apimarket" ? "API.Market" : "RapidAPI") : x.name);
/* What the provider itself said is left, in words: "RapidAPI says 60 of 400 requests are left". */
const saidLeft = (x, why) => `${marketName(x)} says ${why.remaining}${why.limit ? ` of ${why.limit}` : ""} ${why.what} ${why.remaining === 1 ? "is" : "are"} left`;
function useChip(p) {
  const why = p.why || {};
  let tone = "good", text = "Fine";
  if (p.status === "off") { tone = "neutral"; text = "Not set up"; }
  else if (p.status === "paused") { tone = "neutral"; text = why.reason === "zero" ? "Stopped: limit 0" : "Paused"; }
  else if (p.status === "stop") { tone = "bad"; text = why.reason === "provider" ? "Stopped: plan used up" : "Stopped: limit reached"; }
  else if (p.status === "warn") { tone = "warn"; text = why.reason === "limit" && p.limit && p.limit.pct != null ? `${p.limit.pct}% used` : "Running low"; }
  return `<span class="chip ${tone}">${esc(text)}</span>`;
}
function useReported(p) {
  return (p.reported || []).map((q) => {
    const left = q.remaining != null && q.limit != null ? `${q.remaining} of ${q.limit} left` : q.remaining != null ? `${q.remaining} left` : `limit ${q.limit}`;
    const reset = q.reset_at ? `, resets ${fDayTime(q.reset_at)}` : "";
    return `<p class="small use-said">${ic("check", "sm")} <span>${esc(marketName(p))} says, ${esc(q.what)}: ${esc(left)}${esc(reset)} <span class="muted">(seen ${esc(agoText(q.at))})</span></span></p>`;
  }).join("");
}
function usePaid(p, rep) {
  const L = p.limit;
  const reset = resetDay(rep.resets_on);
  const stopped = p.status === "stop" || (L && L.full);
  let body = `<p class="muted use-for">${esc(p.use)}</p>`;
  if (!p.configured) {
    body += `<p class="small muted">No key in the .env file, so NaspiFly never calls it.</p>`;
  } else if (L) {
    const capped = L.cap != null;
    const line = capped ? `${useAmount(L.used, L.unit)} of ${useAmount(L.cap, L.unit)} this month` : `${useAmount(L.used, L.unit)} this month, no cap`;
    body += `<div class="use-big"><b>${esc(useAmount(L.used, L.unit))}</b><span class="muted"> ${capped ? `of ${esc(useAmount(L.cap, L.unit))}${L.own ? " (your limit)" : ""}` : "this month, no cap"}</span></div>`;
    if (capped) body += useMeter(L.used, L.cap, line, p.status);
    const bits = [];
    if (L.left != null) bits.push(`${useAmount(L.left, L.unit)} left`);
    bits.push(`resets ${reset}`);
    body += `<p class="small muted">${esc(cap(bits.join(", ")))}</p>`;
    if (L.cap === 0) body += `<p class="small muted">Your limit of 0 stops every call, every month, until you change it.</p>`;
    else if (L.full) body += `<p class="small use-over">Not even the cheapest call fits in what's left, so NaspiFly doesn't call it until ${esc(reset)}.</p>`;
    else if (L.projected > L.used && rep.day_of_month < rep.month_days && !stopped && p.status !== "paused") {
      const over = capped && L.projected > L.cap;
      body += `<p class="small ${over ? "use-over" : "muted"}">At this month's pace, about ${esc(useAmount(L.projected, L.unit))} by the end of the month${over ? ": it will stop at the limit before then" : ""}.</p>`;
    }
  }
  if (p.configured) {
    if (p.why && p.why.reason === "provider") {
      body += `<p class="small use-over">${esc(saidLeft(p, p.why))}${p.status === "stop" ? `, so NaspiFly doesn't call it until ${esc(fDayTime(p.why.reset_at))}` : ""}.</p>`;
      if (p.status === "stop") body += `<div class="actions use-again"><button class="btn tonal" type="button" data-recheck="${p.key}">Upgraded the plan? Ask again</button></div>`;
    }
    if (!useNew(rep)) body += `<p class="small muted">Today: ${esc(useAmount(p.today.calls, p.key === "aerodatabox" ? "units" : "calls"))}${p.key === "flightaware" ? `, ${esc(usd(p.today.cost))}` : ""}.</p>`;
    body += useSpark(p.series, p.series_unit, rep.first_day, rep);
    body += useReported(p);
  }
  body += `<p class="small muted use-price"><b>Free:</b> ${esc(p.free)}.${p.price ? ` <b>Price:</b> ${esc(p.price)}.` : ""}</p>`;
  if (p.configured && p.pausable) {
    const isUsd = p.key === "flightaware";
    const ceil = L ? L.ceiling : null;
    const field = isUsd ? "flightaware_budget_usd" : "aerodatabox_max_units";
    const hint = isUsd ? `Up to ${usd(ceil)}, the ceiling in the .env file. $0 stops it.`
      : ceil != null ? `Up to ${ceil} units, the ceiling in the .env file. 0 stops it.` : "The .env file sets no ceiling. 0 stops it; empty means no cap.";
    const val = L && L.cap != null ? (isUsd ? L.cap.toFixed(2) : String(L.cap)) : "";
    body += `<div class="set-group use-ctl">
      <div class="set-row"><div><label class="t1" for="lim-${p.key}">Monthly limit</label><div class="t2" id="lim-${p.key}-hint">${esc(hint)}</div></div>
        <span class="unit">${isUsd ? `<em class="pre">$</em>` : ""}<input class="in sm" type="number" inputmode="${isUsd ? "decimal" : "numeric"}" id="lim-${p.key}" aria-describedby="lim-${p.key}-hint" min="0" ${ceil != null ? `max="${ceil}"` : ""} step="${isUsd ? "0.01" : "1"}" value="${esc(val)}">${isUsd ? "" : "<em>units</em>"}</span></div>
      <div class="actions"><button class="btn tonal" type="button" data-lim-reset="${field}" data-key="${p.key}" ${L && L.own && ceil != null ? "" : "hidden"}>Back to the .env ceiling</button>
        <button class="btn" type="button" data-lim-save="${p.key}" data-field="${field}">Save limit</button></div>
      <div class="set-row"><div><div class="t1" id="pause-${p.key}-t">Pause</div><div class="t2">No calls at all until you switch it back on. The free sources carry on.</div></div>
        <label class="switch"><input type="checkbox" data-pause="${p.key}" ${p.paused ? "checked" : ""} aria-label="Pause ${esc(p.name)}"><span></span></label></div></div>`;
  }
  const portal = p.key === "flightaware" ? "FlightAware has no API for your spend, so the official figure is only on its portal." : "";
  if (p.dashboard) body += `<p class="small use-link">${portal ? `<span class="muted">${esc(portal)}</span> ` : ""}<a href="${esc(p.dashboard)}" target="_blank" rel="noopener noreferrer">${p.key === "flightaware" ? "AeroAPI portal" : p.via === "apimarket" ? "API.Market dashboard" : "RapidAPI usage and billing"} ${ic("open", "sm")}</a></p>`;
  return `<section class="card use-card" id="use-${p.key}"><h2><span class="grow">${esc(p.name)}</span>${useChip(p)}</h2>${body}</section>`;
}
function useFree(p, rep) {
  const L = p.limit;
  const bits = [];
  if (!p.configured) bits.push("Not set up");
  else {
    bits.push(`${p.month.calls} ${p.month.calls === 1 ? "call" : "calls"} this month`);
    if (!useNew(rep)) bits.push(`${p.today.calls} today`);
    if (L && L.per === "day") bits.push(`${L.used} of ${L.cap} route plans today (NaspiFly's own cap)`);
    if (p.key === "tfl") bits.push(p.app_key ? "with an app key" : "no app key");
  }
  const tone = TONE[p.status] || "";
  return `<li class="use-free ${tone}"><span class="dot ${p.configured ? "on" : ""}"></span><div class="grow">
    <div class="t1">${esc(p.name)}${p.kind === "own" ? ' <span class="chip neutral">your server</span>' : ""}</div>
    <div class="t2 small muted">${esc(p.use)}</div>
    <div class="t2 small use-n">${esc(bits.join(", "))}</div>
    ${L && L.per === "day" && p.configured ? useMeter(L.used, L.cap, `${L.used} of ${L.cap} today`, p.status) : ""}
    ${p.configured ? useSpark(p.series, p.series_unit, rep.first_day, rep) : ""}
    ${useReported(p)}
    <div class="t2 small muted">${esc(p.free)}.${p.dashboard ? ` <a href="${esc(p.dashboard)}" target="_blank" rel="noopener noreferrer">Account ${ic("open", "sm")}</a>` : ""}</div></div></li>`;
}

async function viewUsage() {
  document.title = "Usage and limits | NaspiFly";
  app.innerHTML = bar("Usage and limits") + `<main id="use"><div class="sk tall"></div><div class="sk"></div></main>`;
  bindBar();
  const here = stillHere();
  let rep;
  try { rep = await api("/usage"); } catch (e) { if (here()) $("#use").innerHTML = errorCard(e); return; }
  if (here()) renderUsage(rep, here);
}

/* focus: the control to put the keyboard back on after drawing (the one just used), as a selector */
function renderUsage(rep, here, focus) {
  const box = $("#use");
  if (!box || !here()) return;
  const paid = rep.providers.filter((p) => p.kind === "paid");
  const rest = rep.providers.filter((p) => p.kind !== "paid");
  const old = fromCopy(rep) ? `<p class="note use-old">${ic("refresh", "sm")} No signal: these are the numbers as last seen, ${esc(agoText(rep.at))}.</p>` : "";
  box.innerHTML = `${old}
    <p class="muted use-intro">NaspiFly counts every call it makes. The paid sources stop at their monthly limit, so nothing is charged past it.
      Counts start again on ${esc(resetDay(rep.resets_on))} (UTC).</p>
    <h2 class="section-title">Paid</h2>${paid.map((p) => usePaid(p, rep)).join("")}
    <h2 class="section-title">Free</h2>
    <div class="card"><ul class="list use-list">${rest.map((p) => useFree(p, rep)).join("")}</ul>
      <p class="note">Free sources can still turn you away if asked too often. NaspiFly keeps answers for a while and asks at most once a minute while you watch a trip.</p></div>
    <p class="note">Keys live in the .env file on the Pi, never in the app. Daily counts started when this page was added.</p>`;
  if (focus) { const f = $(focus, box); if (f) f.focus({ preventScroll: true }); }
  const controls = () => $$(".use-ctl input, .use-ctl button, [data-recheck]", box);
  // One change at a time: the controls wait for the answer, so two quick taps can't undo each other.
  const send = async (body, done, again, typed) => {
    controls().forEach((c) => { c.disabled = true; });
    let r;
    try { r = await api("/usage/limits", { method: "PUT", body }); }
    catch (e) {
      toast(`Not saved: ${e.message}`, 6000);  // wherever you are by now
      if (!here()) return;
      controls().forEach((c) => { c.disabled = false; });
      if (typed) { const t = $(typed, box); if (t) t.focus(); }  // what was typed stays, to correct
      else { const g = $(again, box); if (g && g.type === "checkbox") g.checked = !g.checked; }  // the switch goes back
      return;
    }
    if (!here()) return;
    renderUsage(r, here, again);
    if (done) toast(done);
  };
  $$("[data-lim-save]", box).forEach((b) => b.addEventListener("click", () => {
    const key = b.dataset.limSave, input = $(`#lim-${key}`, box);
    if (input.validity.badInput) { toast(key === "aerodatabox" ? "Enter a whole number of units." : "Enter an amount in dollars."); input.focus(); return; }
    const raw = input.value.trim();
    if (raw === "" && key === "aerodatabox" && !input.max) { send({ reset: [b.dataset.field] }, "No cap", `[data-lim-save="${key}"]`); return; }
    const v = raw === "" ? NaN : Number(raw);
    if (!Number.isFinite(v) || v < 0) { toast("Enter a limit, 0 or more."); input.focus(); return; }
    if (key === "aerodatabox" && !Number.isInteger(v)) { toast("Whole units only."); input.focus(); return; }
    if (input.max && v > Number(input.max)) { toast(`At most ${input.max}: the ceiling in the .env file.`); input.focus(); return; }
    send({ [b.dataset.field]: v }, v === 0 ? "Limit saved: nothing will be called" : "Limit saved", `[data-lim-save="${key}"]`, `#lim-${key}`);
  }));
  $$("[data-lim-reset]", box).forEach((b) => b.addEventListener("click", () =>
    send({ reset: [b.dataset.limReset] }, "Back to the .env ceiling", `[data-lim-save="${b.dataset.key}"]`)));
  $$("[data-recheck]", box).forEach((b) => b.addEventListener("click", () =>
    send({ recheck: [b.dataset.recheck] }, "It will be asked again on the next lookup", `[data-lim-save="${b.dataset.recheck}"]`)));
  $$("[data-pause]", box).forEach((t) => t.addEventListener("change", () =>
    send({ pause: { [t.dataset.pause]: t.checked } }, t.checked ? "Paused" : "Back on", `[data-pause="${t.dataset.pause}"]`)));
}

/* At home: a paid source near or at a limit, NaspiFly's or its own plan's. */
function useNudge(cfg) {
  const w = (cfg && cfg.usage_warn) || [];
  if (!w.length) return "";
  const x = w.find((y) => y.status === "stop") || w[0];
  const why = x.why || {};
  let title, sub;
  if (why.reason === "provider") {
    title = x.status === "stop" ? `${x.name}: your plan is used up` : `${x.name}: your plan is running low`;
    sub = `${saidLeft(x, why)}. ${x.status === "stop" ? "NaspiFly doesn't call it until the plan renews." : "Tap to see usage, set a lower limit or pause it."}`;
  } else if (x.status === "stop") {
    title = `${x.name} has reached this month's limit`;
    sub = `NaspiFly has stopped calling it until ${resetDay(nextReset())}. The free sources carry on.`;
  } else {
    title = x.pct != null ? `${x.name}: ${x.pct}% of this month's limit used` : `${x.name} is near this month's limit`;
    sub = "NaspiFly stops at the limit, so nothing is charged past it. Tap to see usage or set a lower limit.";
  }
  return `<a class="nudge" href="#/usage">${ic("bell", "lg")}<span><b>${esc(title)}</b><span>${esc(sub)}</span></span></a>`;
}

/* ---------------------------------------------------------------- router & boot */
function route() {
  viewNo++;
  clearTimers();
  if (state.onScroll) { window.removeEventListener("scroll", state.onScroll); state.onScroll = null; }
  document.body.classList.remove("scrolled");
  window.scrollTo(0, 0);
  document.title = "NaspiFly";
  const h = location.hash || "#/";
  state.prevHash = state.hash; state.hash = h;  // the year in travel closes back to the archive it was opened from
  const m = h.match(/^#\/trip\/(\d+)/);
  if (m) return viewTrip(+m[1]);
  const w = h.match(/^#\/wrapped\/(\d{4})$/);
  if (w) return viewWrapped(+w[1]);
  if (h.startsWith("#/archive")) return viewArchive();
  if (h.startsWith("#/add")) return viewAdd();
  if (h.startsWith("#/settings")) return viewSettings();
  if (h.startsWith("#/usage")) return viewUsage();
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
