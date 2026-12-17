/* Общие мелочи для всех страниц панели: меню на телефоне, просмотр фото, копирование,
   подтверждение действий и счётчик непросмотренных тревог в навигации. */
(function () {
  "use strict";

  // --- меню на телефоне ---
  var side = document.getElementById("side");
  var burger = document.getElementById("burger");
  if (burger && side) {
    burger.addEventListener("click", function () {
      var open = side.classList.toggle("open");
      burger.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  // --- просмотр фото крупно ---
  var box = document.getElementById("lightbox");
  if (box) {
    var img = box.querySelector("img");
    document.addEventListener("click", function (e) {
      var a = e.target.closest && e.target.closest("a[data-lightbox]");
      if (!a) return;
      e.preventDefault();
      img.src = a.getAttribute("href");
      box.hidden = false;
    });
    var close = function () { box.hidden = true; img.removeAttribute("src"); };
    box.addEventListener("click", close);
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !box.hidden) close(); });
  }

  // --- подтверждение опасных действий ---
  document.addEventListener("submit", function (e) {
    var form = e.target;
    var msg = form.getAttribute && form.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) e.preventDefault();
  }, true);

  // --- копирование ссылки ---
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest("[data-copy]");
    if (!btn) return;
    var input = document.querySelector(btn.getAttribute("data-copy"));
    if (!input) return;
    var done = function () {
      var label = btn.querySelector("span");
      if (!label) return;
      var old = label.textContent;
      label.textContent = "Скопировано";
      setTimeout(function () { label.textContent = old; }, 1600);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(input.value).then(done, function () { input.select(); document.execCommand("copy"); done(); });
    } else {
      input.select();
      document.execCommand("copy");
      done();
    }
  });

  // --- счётчик тревог в навигации (на всех страницах) ---
  var badge = document.getElementById("nav-unseen");
  var baseTitle = document.title;
  window.OX = window.OX || {};
  window.OX.setUnseen = function (n) {
    if (!badge) return;
    badge.textContent = n;
    badge.hidden = !n;
    if (burger) burger.classList.toggle("has-alerts", !!n);
    document.title = n ? "(" + n + ") " + baseTitle : baseTitle;
  };
  if (badge && !document.body.hasAttribute("data-no-poll") && !window.NOW_DATA) {
    window.OX.setUnseen(parseInt(badge.textContent, 10) || 0);
    setInterval(function () {
      if (document.hidden) return;
      fetch("/api/alerts?limit=0", { headers: { Accept: "application/json" }, credentials: "same-origin" })
        .then(function (r) { if (r.status === 401) { location.href = "/login"; } return r.json(); })
        .then(function (d) { if (d) window.OX.setUnseen(d.unseen_important || 0); })
        .catch(function () {});
    }, 30000);
  }
})();
