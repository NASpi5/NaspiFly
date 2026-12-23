// Offline shell + last-known trip data, so a trip you have opened before still opens at the gate with no signal.
const SHELL = "naspifly-shell-v10";
const DATA = "naspifly-data-v1";
const OLD_DATA = "puntuale-data-v1";  // the trips kept offline before the app was renamed: moved over once
const ASSETS = ["/", "/styles.css", "/app.js", "/map.js", "/geo/world.json", "/theme.js", "/manifest.webmanifest", "/icons/favicon.svg", "/icons/icon-192.png",
  "/fonts/barlow-latin-400-normal.woff2", "/fonts/barlow-latin-500-normal.woff2", "/fonts/barlow-latin-600-normal.woff2",
  "/fonts/barlow-condensed-latin-600-normal.woff2", "/fonts/barlow-condensed-latin-700-normal.woff2"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});

/* The trips kept for offline use under the app's old name come along, so none is lost at the gate. */
async function takeOldData() {
  if (!(await caches.has(OLD_DATA))) return;
  const old = await caches.open(OLD_DATA), now = await caches.open(DATA);
  for (const req of await old.keys()) {
    if (await now.match(req)) continue;
    const resp = await old.match(req);
    if (resp) await now.put(req, resp);
  }
}

self.addEventListener("activate", (e) => {
  // The old trips stay where they are if they couldn't all be moved (a phone out of space): the page reads both
  e.waitUntil(takeOldData().then(() => true, () => false)
    .then((moved) => caches.keys().then((keys) => Promise.all(keys.filter((k) => ![SHELL, DATA].includes(k) && (moved || k !== OLD_DATA))
      .map((k) => caches.delete(k)))))
    .then(() => self.clients.claim()));
});

/* The copy kept under the new name first: the old name's, if it is still there, is older */
const lastSeen = (req) => caches.match(req, { cacheName: DATA }).then((hit) => hit || caches.match(req));

/* A kept answer handed over because the network failed: marked, so the page shows it as what was last seen and
   never takes it for fresh news (a plane's position from an hour ago drawn as live). */
function kept(resp) {
  const headers = new Headers(resp.headers);
  headers.set("X-NaspiFly-Offline", "1");
  headers.set("X-Puntuale-Offline", "1");  // for a page still open from before the rename, until it reloads
  return new Response(resp.body, { status: resp.status, statusText: resp.statusText, headers });
}

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.startsWith("/geo/")) {
    // Land and borders for the maps: kept with the app (a new version comes with a new SHELL), so a map opens
    // in the air without asking the network, even on a plane's Wi-Fi that answers slowly or not at all.
    e.respondWith(caches.match(e.request).then((hit) => hit || fetch(e.request).then((resp) => {
      if (resp.ok) { const copy = resp.clone(); caches.open(SHELL).then((c) => c.put(e.request, copy)); }
      return resp;
    })));
    return;
  }
  if (url.pathname.startsWith("/api/photos/")) {
    // Destination photos never change: keep them, so the trip opens with its picture at the gate.
    e.respondWith(caches.match(e.request).then((hit) => hit || fetch(e.request).then((resp) => {
      if (resp.ok) { const copy = resp.clone(); caches.open(DATA).then((c) => c.put(e.request, copy)); }
      return resp;
    })));
    return;
  }
  if (url.pathname.startsWith("/api/")) {
    // /api/kit: Kit's bags as last seen, so the packing list still shows them with no signal; the archive, its map
    // and the year in travel open in the air as they were last seen, and so does what each API has cost
    const cacheable = /^\/api\/(trips(\/\d+(\/(stats|routes|photo|live|map))?)?|config|settings|kit|usage|archive(\/map)?|wrapped\/\d{4})$/.test(url.pathname) && !url.search.includes("refresh");
    if (!cacheable) return;
    e.respondWith(fetch(e.request).then((resp) => {
      if (resp.ok) {
        const copy = resp.clone();
        // Kit being down is answered 200 with an error: the bags last seen stay kept instead
        const keep = url.pathname === "/api/kit" ? resp.clone().json().then((d) => !(d && d.error), () => false) : Promise.resolve(true);
        keep.then((ok) => { if (ok) caches.open(DATA).then((c) => c.put(e.request, copy)); });
      }
      return resp;
    }).catch(() => lastSeen(e.request).then((hit) => (hit ? kept(hit)
      : new Response(JSON.stringify({ detail: "Offline" }), { status: 503, headers: { "Content-Type": "application/json", "X-NaspiFly-Offline": "1", "X-Puntuale-Offline": "1" } })))));
    return;
  }
  // "no-cache": ask the server every time, so the browser's own cache can't pair a new page with an old app.js
  e.respondWith(fetch(e.request, { cache: "no-cache" }).then((resp) => {
    if (resp.ok) { const copy = resp.clone(); caches.open(SHELL).then((c) => c.put(e.request, copy)); }
    return resp;
  }).catch(() => caches.match(e.request).then((hit) => hit || caches.match("/"))));
});
