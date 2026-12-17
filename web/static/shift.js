/* Карточка смены: объект с радиусом, точки обхода, места отметок, заступления и сдачи. */
(function () {
  "use strict";
  var el = document.getElementById("shift-map");
  var d = window.SHIFT_MAP;
  if (!el || !d) return;
  if (typeof L === "undefined") {
    el.hidden = true;
    var fb = document.getElementById("map-fallback");
    if (fb) fb.hidden = false;
    return;
  }
  var map = L.map(el, { scrollWheelZoom: false }).setView(d.object || d.center, 15);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19, attribution: "&copy; участники OpenStreetMap"
  }).addTo(map);
  map.on("click", function () { map.scrollWheelZoom.enable(); });

  var pts = [];
  function esc(s) { return String(s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }

  if (d.object) {
    L.circle(d.object, { radius: d.radius || 300, color: "#2459d6", weight: 1.5, fillOpacity: 0.06 }).addTo(map);
    L.circleMarker(d.object, { radius: 7, color: "#fff", weight: 2, fillColor: "#2459d6", fillOpacity: 1 })
      .addTo(map).bindTooltip("Объект");
    pts.push(d.object);
  }
  (d.checkpoints || []).forEach(function (c) {
    L.circleMarker([c.lat, c.lon], { radius: 5, color: "#2459d6", weight: 1.5, fillColor: "#fff", fillOpacity: 1 })
      .addTo(map).bindTooltip("Точка: " + esc(c.name));
  });
  (d.scans || []).forEach(function (s) {
    L.circleMarker([s.lat, s.lon], { radius: 6, color: "#fff", weight: 1.5, fillColor: s.ok ? "#1aa156" : "#e9a100", fillOpacity: 0.95 })
      .addTo(map).bindTooltip(esc(s.at) + " · " + esc(s.name) + (s.ok ? "" : " (не подтверждена)"));
    pts.push([s.lat, s.lon]);
  });
  function violet(p, label) {
    L.circleMarker(p, { radius: 8, color: "#fff", weight: 2, fillColor: "#7c4ddb", fillOpacity: 1 }).addTo(map).bindTooltip(label);
    pts.push(p);
  }
  if (d.start) violet(d.start, "Заступление на смену");
  if (d.end) violet(d.end, "Сдача смены");
  if (pts.length > 1) map.fitBounds(pts, { padding: [30, 30], maxZoom: 17 });
})();
