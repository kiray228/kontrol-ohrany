/* Главная «Сейчас»: карта объектов, автообновление KPI, смен и ленты тревог. */
(function () {
  "use strict";
  var REFRESH_MS = 25000;
  var data = window.NOW_DATA || { objects: [], center: [43.238, 76.945] };
  var map = null;
  var markers = {};
  var fitted = false;

  var STATUS_TEXT = { green: "В норме", yellow: "Обход просрочен", red: "Тревога", grey: "Нет охраны" };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function safeStatus(st) { return STATUS_TEXT.hasOwnProperty(st) ? st : "grey"; }

  function popupHtml(o) {
    var guards = o.guards && o.guards.length ? esc(o.guards.join(", ")) : "никого";
    return '<div class="map-popup"><b>' + esc(o.name) + "</b>" +
      (o.address ? '<div class="muted">' + esc(o.address) + "</div>" : "") +
      '<div class="st status-' + safeStatus(o.status) + '">' + esc(o.status_text || STATUS_TEXT[safeStatus(o.status)]) + "</div>" +
      "<div>На смене: " + guards + "</div>" +
      '<div style="margin-top:6px"><a href="/objects/' + (parseInt(o.id, 10) || 0) + '">Карточка объекта →</a></div></div>';
  }

  function iconFor(status) {
    return L.divIcon({ className: "pin-wrap", html: '<span class="pin pin-' + safeStatus(status) + '"></span>', iconSize: [22, 22], iconAnchor: [11, 11], popupAnchor: [0, -10] });
  }

  function initMap() {
    var el = document.getElementById("now-map");
    if (!el) return;
    if (typeof L === "undefined") {
      el.hidden = true;
      var fb = document.getElementById("map-fallback");
      if (fb) fb.hidden = false;
      return;
    }
    map = L.map(el, { scrollWheelZoom: false }).setView(data.center, 12);
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19, attribution: "&copy; участники OpenStreetMap"
    }).addTo(map);
    map.on("click", function () { map.scrollWheelZoom.enable(); });
    updateMap(data.objects);
  }

  function updateMap(objects) {
    if (!map) return;
    var seen = {};
    var bounds = [];
    objects.forEach(function (o) {
      if (o.lat == null || o.lon == null) return;
      seen[o.id] = true;
      bounds.push([o.lat, o.lon]);
      var m = markers[o.id];
      if (!m) {
        m = L.marker([o.lat, o.lon], { icon: iconFor(o.status), title: o.name, riseOnHover: true }).addTo(map);
        markers[o.id] = m;
        m._status = o.status;
        m.bindPopup(popupHtml(o));
        m.bindTooltip(esc(o.name), { direction: "top", offset: [0, -10] });
      } else {
        m.setLatLng([o.lat, o.lon]);
        if (m._status !== o.status) { m.setIcon(iconFor(o.status)); m._status = o.status; }
        m.setPopupContent(popupHtml(o));
      }
      m.setZIndexOffset(o.status === "red" ? 1000 : o.status === "yellow" ? 500 : 0);
    });
    Object.keys(markers).forEach(function (id) {
      if (!seen[id]) { map.removeLayer(markers[id]); delete markers[id]; }
    });
    if (!fitted && bounds.length) {
      fitted = true;
      if (bounds.length === 1) map.setView(bounds[0], 15);
      else map.fitBounds(bounds, { padding: [30, 30], maxZoom: 15 });
    }
  }

  function getJSON(url, opts) {
    opts = opts || {};
    opts.headers = { Accept: "application/json" };
    opts.credentials = "same-origin";
    return fetch(url, opts).then(function (r) {
      if (r.status === 401) { location.href = "/login"; throw new Error("auth"); }
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    });
  }

  function setUpdated(text) {
    var el = document.getElementById("updated-at");
    if (el) el.textContent = text;
  }

  // Лента: все события или только важные (warning + critical). Выбор запоминается.
  var feedMode = "all";
  try { feedMode = localStorage.getItem("ox-feed") || "all"; } catch (e) {}
  function alertsUrl() { return "/api/alerts" + (feedMode === "important" ? "?important=1" : ""); }
  function markFeedButtons() {
    document.querySelectorAll("[data-feed]").forEach(function (a) {
      a.classList.toggle("on", a.getAttribute("data-feed") === feedMode);
    });
  }
  document.querySelectorAll("[data-feed]").forEach(function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      feedMode = a.getAttribute("data-feed");
      try { localStorage.setItem("ox-feed", feedMode); } catch (err) {}
      markFeedButtons();
      getJSON(alertsUrl()).then(applyAlerts).catch(function () {});
    });
  });
  markFeedButtons();
  if (feedMode !== "all") getJSON(alertsUrl()).then(applyAlerts).catch(function () {});

  function applyAlerts(d) {
    document.getElementById("alerts-feed").innerHTML = d.html;
    var pill = document.getElementById("alerts-unseen");
    pill.textContent = d.unseen_important;
    pill.hidden = !d.unseen_important;
    if (window.OX) window.OX.setUnseen(d.unseen_important || 0);
  }

  function refresh() {
    getJSON("/api/now").then(function (d) {
      document.getElementById("kpi").innerHTML = d.html.kpi;
      document.getElementById("now-shifts").innerHTML = d.html.shifts;
      updateMap(d.objects);
      setUpdated((d.generated_at || "").slice(11, 19));
    }).catch(function (e) { if (e.message !== "auth") setUpdated("— нет связи с сервером"); });
    getJSON(alertsUrl()).then(applyAlerts).catch(function () {});
  }

  // «Просмотрено» и «Отметить все» без перезагрузки страницы
  document.addEventListener("submit", function (e) {
    var form = e.target;
    var kind = form.getAttribute("data-js");
    if (kind !== "seen" && kind !== "seen-all") return;
    e.preventDefault();
    var url = kind === "seen" ? "/api" + form.getAttribute("action") : "/api/alerts/seen-all";
    var opts = { method: "POST" };
    if (kind === "seen-all") {
      // Отмечаем только то, что диспетчер видит в ленте: новые тревоги (id больше) не трогаем.
      var maxId = 0;
      document.querySelectorAll("#alerts-feed .alert-item[data-id]").forEach(function (el) {
        maxId = Math.max(maxId, parseInt(el.getAttribute("data-id"), 10) || 0);
      });
      opts.body = new URLSearchParams({ max_id: String(maxId), important: feedMode === "important" ? "1" : "0" });
      form.querySelector("[name=max_id]").value = String(maxId);
      form.querySelector("[name=important]").value = feedMode === "important" ? "1" : "0";
    }
    var item = form.closest(".alert-item");
    if (item) item.classList.remove("unseen");
    form.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
    getJSON(url, opts).then(function () {
      return getJSON(alertsUrl()).then(applyAlerts);
    }).then(function () {
      return getJSON("/api/now").then(function (d) {
        document.getElementById("kpi").innerHTML = d.html.kpi;
        document.getElementById("now-shifts").innerHTML = d.html.shifts;
        updateMap(d.objects);
      });
    }).then(function () {
      form.querySelectorAll("button").forEach(function (b) { b.disabled = false; });
    }).catch(function () { form.submit(); });
  });

  var btn = document.getElementById("refresh-now");
  if (btn) btn.addEventListener("click", refresh);

  initMap();
  if (window.OX) {
    var badge = document.getElementById("nav-unseen");
    window.OX.setUnseen(badge ? parseInt(badge.textContent, 10) || 0 : 0);
  }
  setInterval(function () { if (!document.hidden) refresh(); }, REFRESH_MS);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });
})();
