/* Главная «Сейчас»: карта объектов, автообновление KPI, смен, статусов объектов и ленты тревог.
   Состояние связи видно в шапке: «Обновлено в …», «Обновляем…» или «Нет связи» с баннером. */
(function () {
  "use strict";
  var REFRESH_MS = 25000;
  var data = window.NOW_DATA || { objects: [], center: [43.238, 76.945] };
  var map = null;
  var markers = {};
  var fitted = false;
  var loading = false;
  var lastOk = null;  // время последнего удачного обновления, строка ЧЧ:ММ

  var STATUS_TEXT = { green: "В норме", yellow: "Обход просрочен", red: "Тревога", grey: "Нет охраны" };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function $(id) { return document.getElementById(id); }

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
    var el = $("now-map");
    if (!el) return;
    if (typeof L === "undefined") {
      el.hidden = true;
      var fb = $("map-fallback");
      if (fb) fb.hidden = false;
      return;
    }
    map = L.map(el, { scrollWheelZoom: false }).setView(data.center, 12);
    OxMap.base(map);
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

  function toLogin() {
    location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search);
  }

  function getJSON(url, opts) {
    opts = opts || {};
    opts.headers = { Accept: "application/json" };
    opts.credentials = "same-origin";
    return fetch(url, opts).then(function (r) {
      if (r.status === 401) { toLogin(); throw new Error("auth"); }
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    });
  }

  // --- состояние связи: шапка страницы и баннер ---
  function setLive(state, text) {
    var live = $("live"), label = $("live-text");
    if (live) live.setAttribute("data-state", state);
    if (label && text != null) label.textContent = text;
  }
  function setUpdated(hms) {
    var label = $("live-text");
    if (!label) return;
    label.textContent = "Обновлено в ";
    var t = document.createElement("span");
    t.id = "updated-at";
    t.textContent = hms;
    label.appendChild(t);
    setLive("ok");
  }
  function connOk(generatedAt) {
    lastOk = (generatedAt || "").slice(11, 16) || lastOk;
    var banner = $("conn-banner");
    if (banner) banner.hidden = true;
    setUpdated((generatedAt || "").slice(11, 19));
  }
  function connFail() {
    setLive("error", "Нет связи с сервером");
    var banner = $("conn-banner");
    if (!banner) return;
    if (lastOk && $("conn-since")) $("conn-since").textContent = lastOk;
    banner.hidden = false;
  }
  var initial = $("updated-at");
  lastOk = initial ? initial.textContent.slice(0, 5) : null;

  function busy(on) {
    loading = on;
    var btn = $("refresh-now");
    if (btn) {
      btn.disabled = on;
      var ic = btn.querySelector(".ic");
      if (ic) ic.classList.toggle("spin", on);
    }
    if (on && $("live") && $("live").getAttribute("data-state") !== "error") setLive("loading", "Обновляем…");
  }

  // Лента: все события или только важные (warning + critical). Выбор запоминается.
  var feedMode = "all";
  try { feedMode = localStorage.getItem("ox-feed") || "all"; } catch (e) {}
  function alertsUrl() { return "/api/alerts" + (feedMode === "important" ? "?important=1" : ""); }
  function markFeedButtons() {
    document.querySelectorAll("[data-feed]").forEach(function (a) {
      var on = a.getAttribute("data-feed") === feedMode;
      a.classList.toggle("on", on);
      a.setAttribute("aria-pressed", on ? "true" : "false");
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
    var feed = $("alerts-feed");
    var scroll = feed.scrollTop;
    feed.innerHTML = d.html;
    feed.scrollTop = scroll;  // автообновление не сбрасывает прокрутку ленты
    var pill = $("alerts-unseen");
    pill.textContent = d.unseen_important;
    pill.hidden = !d.unseen_important;
    if (window.OX) window.OX.setUnseen(d.unseen_important || 0);
  }

  function applyNow(d) {
    $("kpi").innerHTML = d.html.kpi;
    $("now-shifts").innerHTML = d.html.shifts;
    if (d.html.objects != null && $("now-objects")) $("now-objects").innerHTML = d.html.objects;
    updateMap(d.objects);
  }

  function refresh() {
    if (loading) return;
    busy(true);
    var now = getJSON("/api/now").then(function (d) {
      applyNow(d);
      connOk(d.generated_at);
    });
    var alerts = getJSON(alertsUrl()).then(applyAlerts);
    Promise.all([now, alerts]).catch(function (e) {
      if (e && e.message !== "auth") connFail();
    }).then(function () { busy(false); });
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
      return getJSON("/api/now").then(function (d) { applyNow(d); connOk(d.generated_at); });
    }).then(function () {
      form.querySelectorAll("button").forEach(function (b) { b.disabled = false; });
      if (kind === "seen-all" && window.OX && window.OX.toast) window.OX.toast("Тревоги отмечены просмотренными");
    }).catch(function (err) { if (!err || err.message !== "auth") form.submit(); });
  });

  var btn = $("refresh-now");
  if (btn) btn.addEventListener("click", refresh);
  var retry = $("conn-retry");
  if (retry) retry.addEventListener("click", refresh);

  initMap();
  if (window.OX) {
    var badge = $("nav-unseen");
    window.OX.setUnseen(badge ? parseInt(badge.textContent, 10) || 0 : 0);
  }
  setInterval(function () { if (!document.hidden) refresh(); }, REFRESH_MS);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });
  window.addEventListener("online", refresh);
  window.addEventListener("offline", connFail);
})();
