/* Maker records (1.26.464): fills the .mrec slots a page left empty. One maker at a time from POAScan's own
   /api/v1/swaps/maker/<address> (cached 10 min server side), at most 20 makers a page view, nothing on a 429 or 503. */
(function () {
  "use strict";
  var NONE = "No resolved takes", DOT = "\u00b7\u00b7\u00b7";
  var els = [].slice.call(document.querySelectorAll('.mrec[data-ready="0"]'));
  if (!els.length || !window.fetch) return;
  var by = {}, q = [];
  els.forEach(function (e) { var a = e.getAttribute("data-maker"); if (!a) return; if (!by[a]) { by[a] = []; q.push(a); } by[a].push(e); });
  q = q.slice(0, 20);
  function num(v) { return typeof v === "number" && v >= 0 ? v.toLocaleString("en-US") : DOT; }
  function pct(r) { if (typeof r !== "number") return NONE; var v = r <= 1 ? r * 100 : r; return Math.floor(v + 0.5) + "%"; }
  function text(f, d, kv) {
    if (f === "rate") return pct(d.release_rate_10c);
    var n = num(d[f]);
    if (kv) return n;
    if (n === DOT) return "";
    return n + (f === "released" ? " released" : f === "lapsed_unsigned" ? " lapsed unsigned" : " unreceipted");
  }
  function fill(a, d) {
    by[a].forEach(function (e) {
      var kv = e.getAttribute("data-mode") === "kv";
      [].forEach.call(e.querySelectorAll("[data-mf]"), function (s) { s.textContent = text(s.getAttribute("data-mf"), d, kv); });
      e.setAttribute("data-ready", "1");
    });
  }
  function next() {
    var a = q.shift(); if (!a) return;
    fetch("/api/v1/swaps/maker/" + encodeURIComponent(a), { headers: { accept: "application/json" } })
      .then(function (r) { if (r.status === 429 || r.status === 503) { q = []; return null; } return r.ok ? r.json() : null; })
      .then(function (d) { if (d && typeof d === "object") fill(a, d); setTimeout(next, 300); })
      .catch(function () { q = []; });
  }
  next();
})();
