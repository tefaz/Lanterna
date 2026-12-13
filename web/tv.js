/* Lanterna TV display: renders the shared reading session, live via server-sent events. */
(function () {
  "use strict";

  var params = new URLSearchParams(location.search);
  var isCast = params.has("cast");
  var isPreview = params.has("preview");
  if (!isCast && !params.has("lowfx")) document.documentElement.classList.add("fx");

  var $ = function (id) { return document.getElementById(id); };
  var stage = $("stage"), panel = $("panel"), content = $("content"), hud = $("hud");
  var bgs = [$("bgA"), $("bgB")];
  var LABELS = { en: "English", da: "Dansk" };

  /* ---------- scale the 1920x1080 stage to the window ---------- */
  /* Some TV browsers (e.g. the Chromecast receiver on NVIDIA SHIELD) report the window size late or
     inconsistently, so measure several ways and keep re-checking. */
  var lastSize = "";
  function viewport() {
    var de = document.documentElement;
    var w = (window.visualViewport && window.visualViewport.width) || de.clientWidth || window.innerWidth || screen.width;
    var h = (window.visualViewport && window.visualViewport.height) || de.clientHeight || window.innerHeight || screen.height;
    return [w, h];
  }
  function scaleStage() {
    var v = viewport(), w = v[0], h = v[1];
    if (!w || !h) return;
    var key = w + "x" + h;
    if (key === lastSize) return;
    lastSize = key;
    var s = Math.min(w / 1920, h / 1080);
    var x = (w - 1920 * s) / 2;
    var y = (h - 1080 * s) / 2;
    stage.style.transform = "translate(" + x + "px," + y + "px) scale(" + s + ")";
    if (isCast) {
      fetch("/api/client-log", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ msg: "tv size " + key + " inner " + window.innerWidth + "x" + window.innerHeight +
          " client " + document.documentElement.clientWidth + "x" + document.documentElement.clientHeight +
          " screen " + screen.width + "x" + screen.height + " dpr " + window.devicePixelRatio + " scale " + s.toFixed(3) }) });
    }
  }
  window.addEventListener("resize", scaleStage);
  window.addEventListener("load", scaleStage);
  if (window.visualViewport) window.visualViewport.addEventListener("resize", scaleStage);
  setInterval(scaleStage, 1000);
  scaleStage();

  /* ---------- background art with cross-fade ---------- */
  var activeBg = 0, currentBg = null, bgBook = null;
  function setBg(url, isCover, bookId) {
    if (!url || url === currentBg) return;
    currentBg = url;
    bgBook = bookId;
    var img = new Image();
    img.onload = function () {
      if (currentBg !== url) return;
      var next = bgs[1 - activeBg];
      next.style.backgroundImage = 'url("' + url + '")';
      next.classList.toggle("cover", !!isCover);
      next.classList.add("on");
      bgs[activeBg].classList.remove("on");
      activeBg = 1 - activeBg;
    };
    img.src = url;
  }

  /* ---------- text ---------- */
  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  function paragraphs(sents, get) {
    var out = [], cur = [];
    sents.forEach(function (x) {
      if (x.para_start && cur.length) { out.push(cur.join(" ")); cur = []; }
      cur.push(get(x));
    });
    if (cur.length) out.push(cur.join(" "));
    return out.map(function (p) { return "<p>" + p + "</p>"; }).join("");
  }

  function build(view) {
    var s = view.settings, sents = view.sentences;
    var langs = view.langs.filter(function (l) { return s["show_" + l]; });
    var showOrig = s.show_original || !langs.length;
    var html = "";
    if (s.layout === "interleaved") {
      sents.forEach(function (x) {
        html += '<div class="pair">';
        if (showOrig) html += '<p class="orig">' + esc(x.text) + "</p>";
        langs.forEach(function (l) {
          var t = x.tr[l];
          html += '<p class="line ' + l + (t ? "" : " pending") + '">' + (t ? esc(t) : "…") + "</p>";
        });
        html += "</div>";
      });
      return html;
    }
    if (showOrig) html += '<div class="orig">' + paragraphs(sents, function (x) { return esc(x.text); }) + "</div>";
    langs.forEach(function (l) {
      html += '<div class="tr tr-' + l + '"><div class="label">' + (LABELS[l] || l) + "</div>" +
        paragraphs(sents, function (x) {
          return x.tr[l] ? esc(x.tr[l]) : '<span class="pending">…</span>';
        }) + "</div>";
    });
    return html;
  }

  var fontScale = 1;
  function search(lo, hi, limit) {
    var best = 0;
    while (lo <= hi) {
      var mid = (lo + hi) >> 1;
      content.style.setProperty("--fs", mid + "px");
      if (content.scrollHeight <= limit) { best = mid; lo = mid + 1; } else { hi = mid - 1; }
    }
    return best;
  }

  /* Biggest text that fits. Prefer leaving the top ~40% of the picture visible while the text
     stays comfortably large; otherwise use the full panel height with smaller text. */
  function fit() {
    var cs = getComputedStyle(panel);
    var pad = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
    var maxH = parseFloat(cs.maxHeight) - pad;
    var comfy = Math.round(38 * fontScale);
    var size = search(comfy, Math.round(54 * fontScale), 1080 * 0.6 - pad) || search(18, comfy, maxH) || 18;
    content.style.setProperty("--fs", size + "px");
  }

  /* ---------- render a view ---------- */
  var last = null, lastHtml = "", swapTimer = null;

  function render(view) {
    var hasBook = !!view.book;
    $("idle").hidden = hasBook;
    panel.hidden = !hasBook;
    hud.hidden = !hasBook;
    $("progress").hidden = !hasBook;
    if (!hasBook) {
      $("idle-text").textContent = view.loading ? "Opening book…" :
        (view.error || "Open the remote on your phone or computer to choose a book.");
      var local = /^(localhost|127\.)/.test(location.hostname);
      $("idle-url").textContent = local ? "" : location.origin + "/";
      last = null;
      return;
    }

    $("hud-left").innerHTML = esc(view.book.title) + '<span class="sep">·</span>' + esc(view.chapter.title);
    $("hud-page").textContent = "Page " + (view.page.index + 1) + " / " + view.page.count +
      " · " + Math.round(view.progress * 100) + "%";
    $("progress-fill").style.width = (view.progress * 100).toFixed(2) + "%";

    var st = view.page.status;
    var busy = st === "generating" || st === "queued" || st === "loading-model";
    $("art-chip").hidden = !busy || !!view.page.url;
    $("art-chip").textContent = st === "loading-model" ? "Loading art model…" : "Painting page art…";

    if (view.page.url) {
      setBg(view.page.url, false, view.book.id);
    } else if ((!currentBg || bgBook !== view.book.id) && view.fallback_image) {
      var isCoverBg = view.fallback_image.indexOf("/cover") !== -1;
      setBg(isCoverBg ? view.fallback_image + "?blur=1" : view.fallback_image, isCoverBg, view.book.id);
    }

    stage.classList.toggle("hide-text", !!view.settings.hide_text);
    fontScale = view.settings.font_scale || 1;
    var html = build(view) + "|" + fontScale;
    var navChanged = !last || last.nav !== view.nav || last.book.id !== view.book.id;
    last = view;
    if (html === lastHtml) return;
    lastHtml = html;
    var markup = html.slice(0, html.lastIndexOf("|"));
    if (swapTimer) { clearTimeout(swapTimer); swapTimer = null; }
    if (navChanged && content.innerHTML) {
      content.classList.add("swap");
      swapTimer = setTimeout(function () {
        swapTimer = null;
        content.innerHTML = markup;
        fit();
        content.classList.remove("swap");
      }, 220);
    } else {
      content.innerHTML = markup;
      fit();
    }
  }

  /* ---------- live connection ---------- */
  function connect() {
    var es = new EventSource("/api/events");
    es.onmessage = function (e) {
      $("conn").hidden = true;
      try { render(JSON.parse(e.data)); } catch (err) { console.error(err); }
    };
    es.onerror = function () { $("conn").hidden = false; };
  }
  connect();
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { if (last) fit(); });

  /* ---------- optional control from the display itself (smart-TV browser, tablet) ---------- */
  function nav(action) {
    fetch("/api/nav", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: action })
    });
  }
  function setHideText(v) {
    fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ hide_text: v }) });
  }
  if (!isPreview) {
    window.addEventListener("keydown", function (e) {
      var k = e.key;
      if (k === "ArrowRight" || k === "PageDown" || k === " " || k === "Enter" || k === "MediaTrackNext") {
        e.preventDefault(); nav("next");
      } else if (k === "ArrowLeft" || k === "PageUp" || k === "MediaTrackPrevious") {
        e.preventDefault(); nav("prev");
      } else if (k === "h") {
        if (last) setHideText(!last.settings.hide_text);
      } else if (k === "ArrowDown") {
        // Remote down: push the text away, show only the picture
        e.preventDefault(); if (last && !last.settings.hide_text) setHideText(true);
      } else if (k === "ArrowUp") {
        // Remote up: bring the text back
        e.preventDefault(); if (last && last.settings.hide_text) setHideText(false);
      } else if (k === "f") {
        if (document.documentElement.requestFullscreen) document.documentElement.requestFullscreen();
      }
    });
    stage.addEventListener("click", function (e) {
      var x = e.clientX / window.innerWidth;
      if (x > 0.62) nav("next"); else if (x < 0.38) nav("prev");
    });
    stage.addEventListener("dblclick", function () {
      if (document.documentElement.requestFullscreen) document.documentElement.requestFullscreen();
    });
  }
})();
