"use strict";
/* Puntuale maps: drawn on the phone from land and country borders it keeps offline (/geo/world.json, Natural
   Earth 1:50m), so a map opens and moves in the air with no signal. Drag to move, pinch or double-tap to zoom;
   tap an airport or a plane for what it is. No tiles, no third-party code. */
const PMap = (() => {
  let geo = null, geoWait = null;
  const PLANE = new Path2D("M21 16v-2l-8-5V3.5c0-.83-.67-1.5-1.5-1.5S10 2.67 10 3.5V9l-8 5v2l8-2.5V19l-2 1.5V22l3.5-1 3.5 1v-1.5L13 19v-5.5l8 2.5z");
  const MAXLAT = 85;

  /* ---- projection: Web Mercator, the world 1 unit wide ---- */
  const X = (lon) => (lon + 180) / 360;
  const Y = (lat) => {
    const s = Math.sin((Math.max(-MAXLAT, Math.min(MAXLAT, lat)) * Math.PI) / 180);
    return 0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI);
  };
  const LAT = (y) => (Math.atan(Math.sinh(Math.PI * (1 - 2 * y))) * 180) / Math.PI;

  function loadGeo() {
    if (geo) return Promise.resolve(geo);
    if (!geoWait) {
      geoWait = fetch("/geo/world.json").then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then((g) => (geo = build(g))).catch((e) => { geoWait = null; throw e; });
    }
    return geoWait;
  }

  function build(g) {
    const q = g.q || 100;
    const toPath = (lines, close) => {
      const p = new Path2D();
      for (const a of lines) {
        let lon = 0, lat = 0;
        for (let i = 0; i < a.length; i += 2) {
          lon += a[i]; lat += a[i + 1];
          const x = X(lon / q), y = Y(lat / q);
          if (i) p.lineTo(x, y); else p.moveTo(x, y);
        }
        if (close) p.closePath();
      }
      return p;
    };
    return { land: toPath(g.land, true), borders: toPath(g.borders, false) };
  }

  /* ---- great circles, in projected units with longitudes kept continuous (across 180°) ---- */
  function gc(a, b, n = 64) {
    const r = Math.PI / 180, v = (p) => [Math.cos(p[0] * r) * Math.cos(p[1] * r), Math.cos(p[0] * r) * Math.sin(p[1] * r), Math.sin(p[0] * r)];
    const va = v(a), vb = v(b);
    const dot = Math.max(-1, Math.min(1, va[0] * vb[0] + va[1] * vb[1] + va[2] * vb[2])), om = Math.acos(dot);
    const pts = [];
    for (let i = 0; i <= n; i++) {
      const t = i / n;
      let p;
      if (om < 1e-9) p = [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
      else {
        const s1 = Math.sin((1 - t) * om) / Math.sin(om), s2 = Math.sin(t * om) / Math.sin(om);
        const x = s1 * va[0] + s2 * vb[0], y = s1 * va[1] + s2 * vb[1], z = s1 * va[2] + s2 * vb[2];
        p = [Math.atan2(z, Math.hypot(x, y)) / r, Math.atan2(y, x) / r];
      }
      pts.push(p);
    }
    return pts;
  }
  function along(a, b, f) {
    const pts = gc(a, b, 200);
    return pts[Math.max(0, Math.min(pts.length - 1, Math.round(f * (pts.length - 1))))];
  }
  function project(pts) {
    const out = [];
    let prev = null;
    for (const [lat, lon] of pts) {
      let L = lon;
      if (prev != null) { while (L - prev > 180) L -= 360; while (L - prev < -180) L += 360; }
      prev = L;
      out.push([X(L), Y(lat)]);
    }
    return out;
  }
  /* Compass bearing from a to b (0 = north): the way a plane there points. */
  const bearing = (a, b) => {
    const r = Math.PI / 180, dl = (b[1] - a[1]) * r;
    const y = Math.sin(dl) * Math.cos(b[0] * r), x = Math.cos(a[0] * r) * Math.sin(b[0] * r) - Math.sin(a[0] * r) * Math.cos(b[0] * r) * Math.cos(dl);
    return ((Math.atan2(y, x) / r) + 360) % 360;
  };
  const kmBetween = (a, b) => {
    const r = Math.PI / 180, dlat = (b[0] - a[0]) * r, dlon = (b[1] - a[1]) * r;
    const h = Math.sin(dlat / 2) ** 2 + Math.cos(a[0] * r) * Math.cos(b[0] * r) * Math.sin(dlon / 2) ** 2;
    return 2 * 6371 * Math.asin(Math.min(1, Math.sqrt(h)));
  };

  /* ---- one map ---- */
  function create(box, opts = {}) {
    box.classList.add("pmap");
    box.innerHTML = `<canvas aria-hidden="true"></canvas>
      <div class="pmap-tools"><button type="button" class="pmap-b" data-z="1" aria-label="Zoom in">+</button><button type="button" class="pmap-b" data-z="-1" aria-label="Zoom out">−</button>
        <button type="button" class="pmap-b" data-fit aria-label="Show the whole route">⤢</button>${opts.expand === false ? "" : `<button type="button" class="pmap-b" data-full aria-label="Full screen">⛶</button>`}</div>
      <div class="pmap-tip" hidden></div>${opts.attribution === false ? "" : `<div class="pmap-attr">Natural Earth</div>`}`;
    const cv = box.querySelector("canvas"), tip = box.querySelector(".pmap-tip");
    const ctx = cv.getContext("2d");
    let W = 0, H = 0, dpr = 1, view = null, data = { airports: [], routes: [], planes: [], fit: [] }, raf = 0, alive = true;
    const css = {};
    const readColours = () => {
      const s = getComputedStyle(box);
      for (const k of ["map-sea", "map-land", "map-coast", "ink", "muted", "blue", "surface", "late", "warn", "good", "line"]) css[k] = s.getPropertyValue(`--${k}`).trim() || "#888";
    };
    const minScale = () => Math.max(W, H) / 1.05;
    const clampView = () => {
      view.s = Math.max(minScale(), Math.min(1 << 22, view.s));
      const halfH = H / 2 / view.s;
      view.y = Math.max(Math.min(halfH, 0.5), Math.min(Math.max(1 - halfH, 0.5), view.y));
    };
    const toScreen = (x, y) => [(x - view.x) * view.s + W / 2, (y - view.y) * view.s + H / 2];
    const toWorld = (sx, sy) => [(sx - W / 2) / view.s + view.x, (sy - H / 2) / view.s + view.y];

    function fit(points = data.fit, pad = 0.25) {
      if (!W) return;
      const pr = project(points.length ? points : [[45, 10]]);
      let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
      for (const [x, y] of pr) { x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y); }
      const bw = Math.max(x1 - x0, 0.004), bh = Math.max(y1 - y0, 0.004);
      view = { x: (x0 + x1) / 2, y: (y0 + y1) / 2, s: Math.min(W / (bw * (1 + 2 * pad)), H / (bh * (1 + 2 * pad))) };
      clampView();
      draw();
    }

    function resize() {
      const r = box.getBoundingClientRect();
      const w = Math.round(r.width), h = Math.round(opts.height && !box.classList.contains("full") ? opts.height : r.height || opts.height || 240);
      if (!w || !h) return;
      dpr = Math.min(3, window.devicePixelRatio || 1);
      W = w; H = h;
      cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
      cv.style.width = w + "px"; cv.style.height = h + "px";
      if (!view) fit(); else { clampView(); draw(); }
    }

    function draw() {
      if (raf || !alive) return;
      raf = requestAnimationFrame(paint);
    }

    function paint() {
      raf = 0;
      if (!W || !view) return;
      readColours();
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.fillStyle = css["map-sea"]; ctx.fillRect(0, 0, W, H);
      const [wx0] = toWorld(0, 0), [wx1] = toWorld(W, 0);
      const copies = [];
      for (let k = Math.floor(wx0); k <= Math.floor(wx1); k++) copies.push(k);
      if (geo) {
        for (const k of copies) {
          ctx.setTransform(dpr * view.s, 0, 0, dpr * view.s, dpr * ((k - view.x) * view.s + W / 2), dpr * (-view.y * view.s + H / 2));
          ctx.fillStyle = css["map-land"]; ctx.fill(geo.land, "evenodd");
          ctx.lineWidth = 0.8 / view.s; ctx.strokeStyle = css["map-coast"]; ctx.stroke(geo.land);
          ctx.setLineDash([3 / view.s, 2.5 / view.s]); ctx.lineWidth = 0.9 / view.s; ctx.strokeStyle = css.muted;
          ctx.globalAlpha = 0.55; ctx.stroke(geo.borders); ctx.globalAlpha = 1; ctx.setLineDash([]);
        }
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.lineCap = "round"; ctx.lineJoin = "round";
      for (const r of data.routes) {
        const pr = project(r.pts || gc(r.a, r.b));
        for (const k of copies) {
          ctx.beginPath();
          pr.forEach(([x, y], i) => { const [sx, sy] = toScreen(x + k, y); if (i) ctx.lineTo(sx, sy); else ctx.moveTo(sx, sy); });
          ctx.setLineDash(r.dash ? [5, 6] : []);
          ctx.lineWidth = r.width || 1.6; ctx.strokeStyle = css[r.colour] || r.colour || css.muted; ctx.globalAlpha = r.alpha ?? 1;
          ctx.stroke();
        }
      }
      ctx.setLineDash([]); ctx.globalAlpha = 1;
      const labels = [];
      for (const a of data.airports) {
        for (const k of copies) {
          const [sx, sy] = toScreen(X(a.lon) + k, Y(a.lat));
          if (sx < -40 || sx > W + 40 || sy < -40 || sy > H + 40) continue;
          const r = a.r || 4.5;
          ctx.beginPath(); ctx.arc(sx, sy, r, 0, 2 * Math.PI);
          ctx.fillStyle = css.surface; ctx.fill(); ctx.lineWidth = 2; ctx.strokeStyle = css[a.colour] || css.ink; ctx.stroke();
          if (a.code && a.label !== false) labels.push([a, sx, sy, r]);
        }
      }
      ctx.font = `700 15px ${getComputedStyle(box).getPropertyValue("--display") || "sans-serif"}`;
      ctx.textBaseline = "middle";
      const placed = [];
      for (const [a, sx, sy, r] of labels) {
        const w = ctx.measureText(a.code).width;
        let lx = sx + r + 5, align = "left";
        if (lx + w > W - 4) { lx = sx - r - 5; align = "right"; }
        const box2 = align === "left" ? [lx, sy - 9, lx + w, sy + 9] : [lx - w, sy - 9, lx, sy + 9];
        if (placed.some((b) => !(box2[2] < b[0] || box2[0] > b[2] || box2[3] < b[1] || box2[1] > b[3]))) continue;
        placed.push(box2);
        ctx.textAlign = align; ctx.lineWidth = 3.5; ctx.strokeStyle = css["map-land"]; ctx.strokeText(a.code, lx, sy);
        ctx.fillStyle = css.ink; ctx.fillText(a.code, lx, sy);
      }
      for (const p of data.planes) {
        for (const k of copies) {
          const [sx, sy] = toScreen(X(p.lon) + k, Y(p.lat));
          if (sx < -30 || sx > W + 30 || sy < -30 || sy > H + 30) continue;
          ctx.save(); ctx.translate(sx, sy);
          if (p.ghost) { ctx.beginPath(); ctx.arc(0, 0, 17, 0, 2 * Math.PI); ctx.setLineDash([3, 3]); ctx.lineWidth = 1.5; ctx.strokeStyle = css[p.colour] || css.blue; ctx.stroke(); ctx.setLineDash([]); }
          ctx.rotate(((Number(p.heading) || 0) * Math.PI) / 180);
          ctx.scale(26 / 24, 26 / 24); ctx.translate(-12, -12);
          ctx.globalAlpha = p.ghost ? 0.75 : 1;
          ctx.lineWidth = 1.6; ctx.strokeStyle = css.surface; ctx.stroke(PLANE);
          ctx.fillStyle = css[p.colour] || css.blue; ctx.fill(PLANE);
          ctx.restore(); ctx.globalAlpha = 1;
          if (p.label) {
            ctx.font = `600 13px ${getComputedStyle(box).getPropertyValue("--ui") || "sans-serif"}`;
            ctx.textAlign = sx > W - 90 ? "right" : "left";
            const lx = sx + (ctx.textAlign === "left" ? 17 : -17), ly = sy - 14;
            ctx.lineWidth = 3.5; ctx.strokeStyle = css["map-land"]; ctx.strokeText(p.label, lx, ly);
            ctx.fillStyle = css[p.colour] || css.ink; ctx.fillText(p.label, lx, ly);
          }
        }
      }
    }

    /* ---- gestures ---- */
    const ptrs = new Map();
    let moved = 0, last = null, lastTap = 0;
    function zoomAt(f, sx, sy) {
      const [wx, wy] = toWorld(sx, sy);
      view.s *= f; clampView();
      const [nx, ny] = toWorld(sx, sy);
      view.x += wx - nx; view.y += wy - ny; clampView(); draw();
    }
    const local = (e) => { const r = cv.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
    cv.addEventListener("pointerdown", (e) => {
      if (!view) return;
      cv.setPointerCapture(e.pointerId);
      ptrs.set(e.pointerId, local(e));
      moved = 0; last = null;
    });
    cv.addEventListener("pointermove", (e) => {
      if (!ptrs.has(e.pointerId) || !view) return;
      const prev = ptrs.get(e.pointerId), cur = local(e);
      ptrs.set(e.pointerId, cur);
      if (ptrs.size === 1) {
        view.x -= (cur[0] - prev[0]) / view.s; view.y -= (cur[1] - prev[1]) / view.s;
        moved += Math.abs(cur[0] - prev[0]) + Math.abs(cur[1] - prev[1]);
        clampView(); draw();
      } else if (ptrs.size === 2) {
        const [a, b] = [...ptrs.values()];
        const d = Math.hypot(a[0] - b[0], a[1] - b[1]), mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
        if (last) {
          view.x -= (mid[0] - last.mid[0]) / view.s; view.y -= (mid[1] - last.mid[1]) / view.s;
          if (last.d > 0) zoomAt(d / last.d, mid[0], mid[1]);
        }
        last = { d, mid }; moved += 10;
      }
    });
    const up = (e) => {
      if (!ptrs.has(e.pointerId)) return;
      const at = ptrs.get(e.pointerId);
      ptrs.delete(e.pointerId);
      last = null;
      if (e.type === "pointerup" && moved < 8 && !ptrs.size) {
        const now = Date.now();
        if (now - lastTap < 300) { zoomAt(2, at[0], at[1]); lastTap = 0; hideTip(); return; }
        lastTap = now;
        pick(at[0], at[1]);
      }
    };
    cv.addEventListener("pointerup", up);
    cv.addEventListener("pointercancel", up);
    cv.addEventListener("wheel", (e) => { if (!view) return; e.preventDefault(); const [sx, sy] = local(e); zoomAt(Math.exp(-e.deltaY * 0.0022), sx, sy); }, { passive: false });
    box.querySelectorAll("[data-z]").forEach((b) => b.addEventListener("click", () => view && zoomAt(+b.dataset.z > 0 ? 2 : 0.5, W / 2, H / 2)));
    box.querySelector("[data-fit]").addEventListener("click", () => { hideTip(); fit(); });
    const full = box.querySelector("[data-full]");
    if (full) full.addEventListener("click", () => setFull(!box.classList.contains("full")));
    function setFull(on) {
      box.classList.toggle("full", on);
      document.body.classList.toggle("pmap-open", on);
      full.setAttribute("aria-label", on ? "Close full screen" : "Full screen");
      full.textContent = on ? "✕" : "⛶";
      requestAnimationFrame(() => { resize(); fit(); });
    }
    const onKey = (e) => { if (e.key === "Escape" && box.classList.contains("full")) setFull(false); };
    document.addEventListener("keydown", onKey);

    function hideTip() { tip.hidden = true; }
    function pick(sx, sy) {
      let best = null, bd = 24;
      const consider = (f, x, y) => { const d = Math.hypot(x - sx, y - sy); if (d < bd && f.info) { bd = d; best = [f, x, y]; } };
      const [wx0] = toWorld(0, 0), [wx1] = toWorld(W, 0);
      for (let k = Math.floor(wx0); k <= Math.floor(wx1); k++) {
        for (const p of data.planes) consider(p, ...toScreen(X(p.lon) + k, Y(p.lat)));
        for (const a of data.airports) consider(a, ...toScreen(X(a.lon) + k, Y(a.lat)));
      }
      if (!best && data.onRoute) {  // a route under the finger (the map of past flights)
        for (const r of data.routes) {
          if (!r.info) continue;
          for (const [x, y] of project(r.pts || gc(r.a, r.b, 32))) {
            const [px, py] = toScreen(x, y);
            const d = Math.hypot(px - sx, py - sy);
            if (d < bd) { bd = d; best = [r, sx, sy]; }
          }
        }
      }
      if (!best) { hideTip(); return; }
      const [f, x, y] = best;
      tip.innerHTML = f.info;
      tip.hidden = false;
      const tw = tip.offsetWidth, th = tip.offsetHeight;
      tip.style.left = Math.max(6, Math.min(W - tw - 6, x - tw / 2)) + "px";
      tip.style.top = (y - th - 16 < 4 ? y + 18 : y - th - 16) + "px";
    }

    const ro = new ResizeObserver(() => resize());
    ro.observe(box);
    loadGeo().then(draw).catch(() => { const a = box.querySelector(".pmap-attr"); if (a) a.textContent = "Map outlines unavailable offline until loaded once"; });
    const themeWatch = new MutationObserver(draw);
    themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

    return {
      set(d, refit) { data = { airports: [], routes: [], planes: [], fit: [], ...d }; hideTip(); if (refit || !view) fit(); else draw(); },
      fit: (pts) => fit(pts || data.fit),
      destroy() { alive = false; ro.disconnect(); themeWatch.disconnect(); document.removeEventListener("keydown", onKey); document.body.classList.remove("pmap-open"); },
      get alive() { return alive && box.isConnected; },
    };
  }

  return { create, loadGeo, gc, along, kmBetween, bearing };
})();
