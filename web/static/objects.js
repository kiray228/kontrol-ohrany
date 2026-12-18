/* Карточка объекта: карта, выбор координат кликом (объект, новая точка, существующая точка). */
(function () {
  "use strict";
  var el = document.getElementById("obj-map");
  if (!el) return;

  var hint = document.getElementById("pick-hint");
  var latIn = document.getElementById("obj-lat");
  var lonIn = document.getElementById("obj-lon");
  var radiusIn = document.getElementById("obj-radius");
  var cps = window.OBJ_CPS || [];
  var cpRadius = parseFloat(el.getAttribute("data-radius-cp")) || 100;
  var center = JSON.parse(el.getAttribute("data-center") || "[43.238, 76.945]");

  // Всё, что уходит в HTML Leaflet (подсказки, иконки), экранируем: названия точек вводят люди.
  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  // Куда пишет клик по карте. По умолчанию — координаты объекта.
  var target = { key: "obj", label: "объекта" };

  function inputs(key) {
    return { lat: document.getElementById(key + "-lat"), lon: document.getElementById(key + "-lon") };
  }
  function num(input) {
    if (!input || input.value.trim() === "") return null;
    var v = parseFloat(input.value.replace(",", "."));
    return isNaN(v) ? null : v;
  }
  function setHint() {
    if (hint) {
      var b = document.createElement("b");
      b.textContent = target.label;
      hint.textContent = "Клик по карте задаёт координаты ";
      hint.appendChild(b);
    }
    document.querySelectorAll("[data-pick]").forEach(function (b) {
      b.classList.toggle("picking", b.getAttribute("data-pick") === target.key);
    });
  }

  // Несохранённые изменения точки: подсвечиваем её кнопку «Сохранить»
  document.querySelectorAll("input[form^='cpf-']").forEach(function (input) {
    input.addEventListener("input", function () { markDirty(input.getAttribute("form")); });
  });
  function markDirty(formId) {
    var btn = document.querySelector("button[form='" + formId + "']");
    if (btn) btn.classList.add("dirty");
  }

  document.querySelectorAll("[data-pick]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      target = { key: btn.getAttribute("data-pick"), label: btn.getAttribute("data-label") || "точки" };
      setHint();
      var r = el.getBoundingClientRect();
      if (r.top < 0 || r.bottom > window.innerHeight) el.scrollIntoView({ behavior: "smooth", block: "center" });
    });
  });
  setHint();

  if (typeof L === "undefined") {
    el.hidden = true;
    var fb = document.getElementById("map-fallback");
    if (fb) fb.hidden = false;
    return;
  }

  var map = L.map(el).setView(center, 12);
  OxMap.base(map);

  var objIcon = L.divIcon({
    className: "pin-wrap", iconSize: [30, 30], iconAnchor: [15, 15],
    html: '<span class="pin-obj"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><rect x="5" y="4" width="14" height="16" rx="1"/><path d="M10 20v-4h4v4"/></svg></span>'
  });
  var objMarker = null, objCircle = null;
  var cpLayers = {};
  var newMarker = null;

  function drawObject() {
    var lat = num(latIn), lon = num(lonIn);
    var radius = parseFloat(radiusIn && radiusIn.value) || 300;
    if (lat == null || lon == null) {
      if (objMarker) { map.removeLayer(objMarker); map.removeLayer(objCircle); objMarker = objCircle = null; }
      return;
    }
    if (!objMarker) {
      objCircle = L.circle([lat, lon], { radius: radius, color: "#2459d6", weight: 1.5, fillOpacity: 0.07 }).addTo(map);
      objMarker = L.marker([lat, lon], { icon: objIcon, draggable: true, title: "Объект" }).addTo(map);
      objMarker.bindTooltip("Объект (можно перетащить)");
      objMarker.on("dragend", function () {
        var p = objMarker.getLatLng();
        write({ lat: latIn, lon: lonIn }, p.lat, p.lng);
        drawObject();
      });
    } else {
      objMarker.setLatLng([lat, lon]);
      objCircle.setLatLng([lat, lon]).setRadius(radius);
    }
  }

  function cpIcon(n) {
    return L.divIcon({ className: "pin-wrap", html: '<span class="pin-cp">' + esc(n) + "</span>", iconSize: [24, 24], iconAnchor: [12, 12] });
  }

  function drawCheckpoints() {
    var n = 0;
    cps.forEach(function (c) {
      if (!c.active) return;
      n += 1;
      var io = inputs("cp" + c.id);
      var lat = num(io.lat), lon = num(io.lon);
      var layer = cpLayers[c.id];
      if (lat == null || lon == null) {
        if (layer) { map.removeLayer(layer.m); map.removeLayer(layer.c); delete cpLayers[c.id]; }
        return;
      }
      if (!layer) {
        var m = L.marker([lat, lon], { icon: cpIcon(n), title: c.name }).addTo(map);
        m.bindTooltip(esc(n + ". " + c.name));
        var circle = L.circle([lat, lon], { radius: cpRadius, color: "#2459d6", weight: 1, opacity: 0.35, dashArray: "3 5", fillOpacity: 0.02, interactive: false }).addTo(map);
        cpLayers[c.id] = { m: m, c: circle };
      } else {
        layer.m.setLatLng([lat, lon]);
        layer.c.setLatLng([lat, lon]);
      }
    });
  }

  function drawNew() {
    var io = inputs("new");
    var lat = num(io.lat), lon = num(io.lon);
    if (lat == null || lon == null) { if (newMarker) { map.removeLayer(newMarker); newMarker = null; } return; }
    if (!newMarker) {
      newMarker = L.marker([lat, lon], { icon: cpIcon("+"), title: "Новая точка" }).addTo(map);
      newMarker.bindTooltip("Новая точка");
    } else newMarker.setLatLng([lat, lon]);
  }

  function write(io, lat, lon) {
    if (!io.lat || !io.lon) return;
    io.lat.value = lat.toFixed(6);
    io.lon.value = lon.toFixed(6);
    [io.lat, io.lon].forEach(function (i) { i.classList.add("changed"); });
    if (io.lat.getAttribute("form")) markDirty(io.lat.getAttribute("form"));
    // Для общей проверки «есть несохранённые изменения» (app.js): координаты с карты — тоже правка.
    if (io.lat.form && io.lat.form.hasAttribute("data-unsaved")) {
      io.lat.form.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }

  map.on("click", function (e) {
    var io = target.key === "obj" ? { lat: latIn, lon: lonIn } : inputs(target.key);
    write(io, e.latlng.lat, e.latlng.lng);
    drawObject(); drawCheckpoints(); drawNew();
  });

  [latIn, lonIn, radiusIn].forEach(function (i) { if (i) i.addEventListener("input", drawObject); });
  document.querySelectorAll(".input-coord").forEach(function (i) {
    i.addEventListener("input", function () { drawCheckpoints(); drawNew(); });
  });

  drawObject(); drawCheckpoints(); drawNew();

  // Подгоняем карту под объект и точки
  var pts = [];
  if (objMarker) pts.push(objMarker.getLatLng());
  Object.keys(cpLayers).forEach(function (k) { pts.push(cpLayers[k].m.getLatLng()); });
  if (pts.length === 1) map.setView(pts[0], 16);
  else if (pts.length > 1) map.fitBounds(L.latLngBounds(pts), { padding: [40, 40], maxZoom: 17 });
  else map.setView(center, 12);
})();
