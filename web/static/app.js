/* Общее для всех страниц панели: тема оформления, меню на телефоне, просмотр фото, окно
   подтверждения опасных действий, копирование ссылок, сообщения, защита от двойной отправки форм,
   предупреждение о несохранённых изменениях, быстрый поиск по спискам и счётчик тревог в меню. */
(function () {
  "use strict";
  var root = document.documentElement;
  window.OX = window.OX || {};

  // ---------- тема: светлая, тёмная или как в системе ----------
  var THEME_KEY = "oxrana.theme";
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  function themePref() {
    var p = null;
    try { p = localStorage.getItem(THEME_KEY); } catch (e) { /* приватный режим */ }
    return p === "light" || p === "dark" ? p : "auto";
  }
  function applyTheme(pref) {
    var dark = pref === "dark" || (pref === "auto" && media && media.matches);
    root.setAttribute("data-theme", dark ? "dark" : "light");
    root.setAttribute("data-theme-pref", pref);
    document.querySelectorAll("[data-theme-set]").forEach(function (b) {
      b.setAttribute("aria-pressed", b.getAttribute("data-theme-set") === pref ? "true" : "false");
    });
  }
  applyTheme(themePref());
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("[data-theme-set]");
    if (!b) return;
    var pref = b.getAttribute("data-theme-set");
    try {
      if (pref === "auto") localStorage.removeItem(THEME_KEY); else localStorage.setItem(THEME_KEY, pref);
    } catch (err) { /* не запомним, но переключим */ }
    applyTheme(pref);
  });
  if (media) {
    var onSystem = function () { if (themePref() === "auto") applyTheme("auto"); };
    if (media.addEventListener) media.addEventListener("change", onSystem); else if (media.addListener) media.addListener(onSystem);
  }
  window.addEventListener("storage", function (e) { if (e.key === THEME_KEY) applyTheme(themePref()); });

  // ---------- всплывающее уведомление ----------
  var toasts = document.getElementById("toasts");
  window.OX.toast = function (text) {
    if (!toasts) return;
    var t = document.createElement("div");
    t.className = "toast";
    t.innerHTML = '<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>';
    var span = document.createElement("span");
    span.textContent = text;
    t.appendChild(span);
    toasts.appendChild(t);
    setTimeout(function () { t.remove(); }, 2600);
  };

  // ---------- меню на телефоне ----------
  var side = document.getElementById("side");
  var burger = document.getElementById("burger");
  var scrim = document.getElementById("nav-scrim");
  function setMenu(open) {
    if (!side || !burger) return;
    side.classList.toggle("open", open);
    burger.setAttribute("aria-expanded", open ? "true" : "false");
    burger.setAttribute("aria-label", open ? "Закрыть меню" : "Открыть меню");
    if (scrim) scrim.hidden = !open;
    if (open) {
      var first = side.querySelector(".nav a");
      if (first) first.focus();
    }
  }
  if (burger && side) {
    burger.addEventListener("click", function () { setMenu(!side.classList.contains("open")); });
    if (scrim) scrim.addEventListener("click", function () { setMenu(false); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && side.classList.contains("open")) { setMenu(false); burger.focus(); }
    });
  }

  // ---------- просмотр фото крупно ----------
  var box = document.getElementById("lightbox");
  if (box) {
    var img = box.querySelector("img");
    var opener = null;
    document.addEventListener("click", function (e) {
      var a = e.target.closest && e.target.closest("a[data-lightbox]");
      if (!a) return;
      e.preventDefault();
      opener = a;
      img.src = a.getAttribute("href");
      box.hidden = false;
      box.querySelector(".lightbox-close").focus();
    });
    var close = function () {
      box.hidden = true;
      img.removeAttribute("src");
      if (opener) opener.focus();
    };
    box.addEventListener("click", close);
    document.addEventListener("keydown", function (e) { if (e.key === "Escape" && !box.hidden) close(); });
  }

  // ---------- подтверждение опасных действий: data-confirm на форме ----------
  // Необязательно: data-confirm-ok (текст кнопки), data-confirm-title, data-confirm-tone (danger | warn | info).
  var dlg = document.getElementById("confirm-dialog");
  var pending = null;
  function askConfirm(form) {
    var msg = form.getAttribute("data-confirm");
    if (!dlg || typeof dlg.showModal !== "function") return Promise.resolve(window.confirm(msg));
    document.getElementById("confirm-title").textContent = form.getAttribute("data-confirm-title") || "Подтвердите действие";
    document.getElementById("confirm-text").textContent = msg;
    var tone = form.getAttribute("data-confirm-tone") || "danger";
    var ok = document.getElementById("confirm-ok");
    ok.textContent = form.getAttribute("data-confirm-ok") || "Продолжить";
    ok.className = "btn " + (tone === "danger" ? "btn-danger-solid" : "btn-primary");
    dlg.querySelector(".modal-box").className = "modal-box tone-" + tone;
    dlg.returnValue = "";
    dlg.showModal();
    (tone === "danger" ? document.getElementById("confirm-cancel") : ok).focus();
    return new Promise(function (resolve) {
      dlg.addEventListener("close", function onClose() {
        dlg.removeEventListener("close", onClose);
        resolve(dlg.returnValue === "ok");
      });
    });
  }
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form.getAttribute || !form.getAttribute("data-confirm")) return;
    if (form._oxConfirmed) { form._oxConfirmed = false; return; }
    e.preventDefault();
    e.stopPropagation();
    if (pending) return;
    pending = form;
    var submitter = e.submitter || null;
    askConfirm(form).then(function (yes) {
      pending = null;
      if (!yes) return;
      form._oxConfirmed = true;
      if (typeof form.requestSubmit !== "function") { form._oxConfirmed = false; form.submit(); return; }
      if (submitter && submitter.form === form) form.requestSubmit(submitter); else form.requestSubmit();
    });
  }, true);

  // ---------- защита от двойного нажатия «Сохранить» ----------
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (e.defaultPrevented || !form.getAttribute || form.hasAttribute("data-js") || form.getAttribute("method") === "dialog") return;
    if (form._oxSending) { e.preventDefault(); return; }
    form._oxSending = true;
    form._oxSubmitted = true;
    var btn = e.submitter || form.querySelector("button[type=submit], button:not([type])");
    // Блокируем после отправки: заблокированная кнопка не попала бы в данные формы.
    setTimeout(function () { if (btn) btn.classList.add("is-busy"); }, 0);
    setTimeout(function () {  // скачивание PDF не уводит со страницы — возвращаем кнопку
      form._oxSending = false;
      if (btn) btn.classList.remove("is-busy");
    }, 8000);
  });
  // Ссылка-скачивание (PDF рейтинга): показываем, что файл собирается, и не даём нажать дважды.
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("a[data-busy-link]");
    if (!a || e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
    if (a.classList.contains("is-busy")) { e.preventDefault(); return; }
    setTimeout(function () { a.classList.add("is-busy"); }, 0);
    setTimeout(function () { a.classList.remove("is-busy"); }, 8000);
  });
  window.addEventListener("pageshow", function () {
    document.querySelectorAll(".is-busy").forEach(function (b) { b.classList.remove("is-busy"); });
    document.querySelectorAll("form").forEach(function (f) { f._oxSending = false; f._oxSubmitted = false; });
  });

  // ---------- несохранённые изменения: формы с data-unsaved ----------
  var dirty = false;
  document.addEventListener("input", function (e) {
    var el = e.target;
    var form = el.form || (el.closest && el.closest("form"));
    if (form && form.hasAttribute("data-unsaved")) dirty = true;
  });
  window.addEventListener("beforeunload", function (e) {
    var submitting = Array.prototype.some.call(document.forms, function (f) { return f._oxSubmitted; });
    var changed = dirty || document.querySelector(".icon-save.dirty");
    if (changed && !submitting) { e.preventDefault(); e.returnValue = ""; }
  });

  // ---------- сообщения: закрыть; первая ошибка формы — в фокус ----------
  document.addEventListener("click", function (e) {
    var x = e.target.closest && e.target.closest("[data-dismiss]");
    if (x && x.parentElement) x.parentElement.remove();
    var back = e.target.closest && e.target.closest("[data-history-back]");
    if (back) { if (history.length > 1) history.back(); else location.href = "/"; }
  });
  var invalid = document.querySelector("form [aria-invalid='true']");
  if (invalid) { invalid.focus(); }

  // ---------- меню «⋯»: закрывать по клику мимо и по Esc ----------
  document.addEventListener("click", function (e) {
    document.querySelectorAll("details.menu[open]").forEach(function (d) {
      if (!d.contains(e.target)) d.removeAttribute("open");
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    document.querySelectorAll("details.menu[open]").forEach(function (d) {
      d.removeAttribute("open");
      var s = d.querySelector("summary");
      if (s) s.focus();
    });
  });

  // ---------- копирование ссылки ----------
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest("[data-copy]");
    if (!btn) return;
    var input = document.querySelector(btn.getAttribute("data-copy"));
    if (!input) return;
    var done = function () {
      window.OX.toast("Ссылка скопирована");
      var label = btn.querySelector("span");
      if (!label) return;
      var old = label.textContent;
      label.textContent = "Скопировано";
      setTimeout(function () { label.textContent = old; }, 1600);
    };
    var fallback = function () { input.select(); try { document.execCommand("copy"); } catch (err) { /* выделено — можно Ctrl+C */ } done(); };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(input.value).then(done, fallback);
    else fallback();
  });

  // ---------- «Поделиться» на телефоне (иначе — обычная ссылка, например в Telegram) ----------
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("[data-share-url]");
    if (!a || !navigator.share) return;
    e.preventDefault();
    navigator.share({ title: a.getAttribute("data-share-title") || document.title, text: a.getAttribute("data-share-text") || "", url: a.getAttribute("data-share-url") })
      .catch(function () { /* пользователь закрыл окно */ });
  });

  // ---------- быстрый поиск и фильтр по списку: data-list-search / data-list-filter ----------
  document.querySelectorAll("[data-list]").forEach(function (tools) {
    var target = document.querySelector(tools.getAttribute("data-list"));
    if (!target) return;
    var rows = Array.prototype.slice.call(target.querySelectorAll("[data-row]"));
    var search = tools.querySelector("[data-list-search]");
    var count = tools.querySelector("[data-list-count]");
    var empty = document.querySelector(tools.getAttribute("data-list-empty") || "#none");
    var tag = "";
    function norm(s) { return (s || "").toLowerCase().replace(/ё/g, "е"); }
    rows.forEach(function (r) { r._text = norm(r.textContent); });
    function apply() {
      var q = norm(search ? search.value.trim() : "");
      var shown = 0;
      rows.forEach(function (r) {
        var tags = " " + (r.getAttribute("data-tags") || "") + " ";
        var ok = (!q || r._text.indexOf(q) !== -1) && (!tag || tags.indexOf(" " + tag + " ") !== -1);
        r.hidden = !ok;
        if (ok) shown += 1;
      });
      if (count) count.textContent = shown === rows.length ? "" : "Показано " + shown + " из " + rows.length;
      if (empty) empty.hidden = shown !== 0;
    }
    if (search) {
      search.addEventListener("input", apply);
      search.addEventListener("keydown", function (e) { if (e.key === "Escape") { search.value = ""; apply(); } });
    }
    tools.querySelectorAll("[data-list-filter]").forEach(function (b) {
      b.addEventListener("click", function () {
        var t = b.getAttribute("data-list-filter");
        tag = tag === t ? "" : t;
        tools.querySelectorAll("[data-list-filter]").forEach(function (o) {
          o.setAttribute("aria-pressed", o.getAttribute("data-list-filter") === tag ? "true" : "false");
        });
        apply();
      });
    });
  });

  // ---------- строка таблицы целиком открывает запись (tr[data-href]) ----------
  document.addEventListener("click", function (e) {
    var tr = e.target.closest && e.target.closest("tr[data-href]");
    if (!tr || e.target.closest("a, button, input, select, textarea, label, summary, details")) return;
    if (window.getSelection && String(window.getSelection())) return;  // выделяли текст — не уходим
    var href = tr.getAttribute("data-href");
    if (e.ctrlKey || e.metaKey) window.open(href, "_blank"); else location.href = href;
  });

  // ---------- быстрый выбор периода в фильтрах: «Сегодня», «7 дней», «Прошлый месяц» ----------
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function iso(d) { return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()); }
  function quickRange(q) {
    var today = new Date();
    if (q.hasAttribute("data-quick-month")) {
      return [iso(new Date(today.getFullYear(), today.getMonth() - 1, 1)), iso(new Date(today.getFullYear(), today.getMonth(), 0))];
    }
    var start = new Date(today);
    start.setDate(today.getDate() - (parseInt(q.getAttribute("data-quick-days"), 10) - 1));
    return [iso(start), iso(today)];
  }
  document.querySelectorAll("[data-quick-days], [data-quick-month]").forEach(function (q) {
    var form = q.closest("form");
    if (!form) return;
    var from = form.querySelector("[name=date_from]"), to = form.querySelector("[name=date_to]");
    if (!from || !to) return;
    var r = quickRange(q);
    if (from.value === r[0] && to.value === r[1]) { q.classList.add("on"); q.setAttribute("aria-current", "true"); }
    q.setAttribute("role", "button");
    q.addEventListener("click", function (e) {
      e.preventDefault();
      var range = quickRange(q);
      from.value = range[0];
      to.value = range[1];
      var show = form.querySelector("button[name=show]");
      if (typeof form.requestSubmit === "function") { if (show) form.requestSubmit(show); else form.requestSubmit(); }
      else form.submit();
    });
  });

  // ---------- фильтры на телефоне свёрнуты, на компьютере открыты ----------
  if (window.matchMedia) {
    var narrow = window.matchMedia("(max-width: 900px)");
    var foldable = document.querySelectorAll("details[data-collapse-mobile]");
    if (narrow.matches) foldable.forEach(function (d) { d.open = false; });
    var unfold = function () { if (!narrow.matches) foldable.forEach(function (d) { d.open = true; }); };
    if (narrow.addEventListener) narrow.addEventListener("change", unfold); else if (narrow.addListener) narrow.addListener(unfold);
  }

  // ---------- отчёт во фрейме: лист A4 уменьшается до ширины экрана (телефон) ----------
  var frames = document.querySelectorAll("iframe.report-frame");
  var fitFrame = function (f) {
    try {
      var root = f.contentDocument && f.contentDocument.documentElement;
      if (!root) return;
      root.style.zoom = "";
      var w = root.scrollWidth, avail = f.clientWidth;
      if (w > avail + 4) root.style.zoom = Math.max(0.3, avail / w).toFixed(3);
    } catch (err) { /* чужой источник — оставляем как есть */ }
  };
  frames.forEach(function (f) {
    f.addEventListener("load", function () { fitFrame(f); });
    try { if (f.contentDocument && f.contentDocument.readyState === "complete") fitFrame(f); } catch (err) {}
  });
  if (frames.length) {
    var fitTimer = null;
    window.addEventListener("resize", function () {
      clearTimeout(fitTimer);
      fitTimer = setTimeout(function () { frames.forEach(fitFrame); }, 200);
    });
  }

  // ---------- счётчик тревог в навигации (на всех страницах) ----------
  var badge = document.getElementById("nav-unseen");
  var baseTitle = document.title;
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
        .then(function (r) {
          if (r.status === 401) { location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search); return null; }
          return r.ok ? r.json() : null;
        })
        .then(function (d) { if (d) window.OX.setUnseen(d.unseen_important || 0); })
        .catch(function () {});
    }, 30000);
  }
})();
