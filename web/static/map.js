/* Общая подложка карт панели: схема OpenStreetMap и спутник, переключатель слоёв, полноэкранный режим.

   Почему не просто L.tileLayer: панель отдаёт Referrer-Policy: same-origin, чтобы адреса страниц
   (номера смен, охранников) не уходили на чужие сайты. Без заголовка Referer серверы OpenStreetMap
   вместо карты отдают картинку «Access blocked» (правила osm.wiki/Tile_usage_policy). Поэтому
   у картинок карты своя политика: отправлять только адрес сайта, без пути страницы.
   Выбор слоя запоминается в браузере. */
(function () {
  "use strict";
  var KEY = "oxrana.map.layer";
  var REFERRER = "strict-origin-when-cross-origin";

  function layers() {
    return {
      "Схема": L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19, referrerPolicy: REFERRER,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">участники OpenStreetMap</a>'
      }),
      "Спутник": L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
        maxZoom: 19, maxNativeZoom: 18, referrerPolicy: REFERRER,
        attribution: "Снимки &copy; Esri, Maxar, Earthstar Geographics"
      })
    };
  }

  function saved() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }
  function save(name) {
    try { localStorage.setItem(KEY, name); } catch (e) { /* приватный режим — не запоминаем */ }
  }

  var FullScreen = L.Control.extend({
    options: { position: "topleft" },
    onAdd: function (map) {
      var box = L.DomUtil.create("div", "leaflet-bar ox-map-fs");
      var a = L.DomUtil.create("a", "", box);
      a.href = "#";
      a.setAttribute("role", "button");
      a.title = "Развернуть карту";
      a.setAttribute("aria-label", a.title);
      a.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>';
      L.DomEvent.disableClickPropagation(box);
      L.DomEvent.on(a, "click", function (e) {
        L.DomEvent.preventDefault(e);
        var c = map.getContainer();
        var on = !c.classList.contains("ox-map-full");
        c.classList.toggle("ox-map-full", on);
        document.documentElement.classList.toggle("ox-map-lock", on);
        a.title = on ? "Свернуть карту (Esc)" : "Развернуть карту";
        a.setAttribute("aria-label", a.title);
        if (on) map.scrollWheelZoom.enable();
        setTimeout(function () { map.invalidateSize(); }, 50);
      });
      L.DomEvent.on(document, "keydown", function (e) {
        if (e.key === "Escape" && map.getContainer().classList.contains("ox-map-full")) a.click();
      });
      return box;
    }
  });

  /* Подложка для карты map: слой по умолчанию — последний выбранный пользователем. */
  function base(map) {
    var all = layers();
    var name = saved();
    if (!all[name]) name = "Схема";
    all[name].addTo(map);
    if (map.zoomControl) {  // подписи кнопок по-русски
      map.zoomControl.remove();
      map.zoomControl = L.control.zoom({ zoomInTitle: "Приблизить", zoomOutTitle: "Отдалить" }).addTo(map);
    }
    var ctl = L.control.layers(all, null, { position: "topright", collapsed: true }).addTo(map);
    var toggle = ctl.getContainer().querySelector(".leaflet-control-layers-toggle");
    if (toggle) { toggle.title = "Схема или спутник"; toggle.setAttribute("aria-label", toggle.title); }
    map.on("baselayerchange", function (e) { save(e.name); });
    new FullScreen().addTo(map);
    L.control.scale({ imperial: false, position: "bottomleft" }).addTo(map);
    map.attributionControl.setPrefix('<a href="https://leafletjs.com" target="_blank" rel="noopener">Leaflet</a>');
    return map;
  }

  window.OxMap = { base: base };
})();
