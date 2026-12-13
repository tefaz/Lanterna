/* Lanterna remote control. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var view = null;
  var tocBook = null;
  var autoOpenedLibrary = false;
  var draggingProgress = false;

  /* ---------- helpers ---------- */
  function api(path, body) {
    var opts = body === undefined ? {} : {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    };
    return fetch(path, opts).then(function (r) {
      if (r.ok) return r.json();
      return r.json().catch(function () { return {}; }).then(function (j) {
        throw new Error(j.detail || r.statusText);
      });
    });
  }

  var toastTimer = null;
  function toast(msg) {
    var t = $("toast");
    t.textContent = msg;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.hidden = true; }, 3500);
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  function nav(action, value) {
    api("/api/nav", { action: action, value: value }).catch(function (e) { toast(e.message); });
  }
  function setting(obj) {
    api("/api/settings", obj).catch(function (e) { toast(e.message); });
  }

  /* ---------- live state ---------- */
  function connect() {
    var es = new EventSource("/api/events");
    es.onmessage = function (e) {
      try { update(JSON.parse(e.data)); } catch (err) { console.error(err); }
    };
  }

  function update(v) {
    view = v;
    var s = v.settings;

    // Header
    if (!v.book) {
      $("now-title").textContent = "Lanterna";
      $("now-sub").textContent = v.loading ? "Opening book…" : (v.error || "No book open – pick one in the Library");
      if (!v.loading && !autoOpenedLibrary) { autoOpenedLibrary = true; openLibrary(); }
    } else {
      autoOpenedLibrary = true;
      $("now-title").textContent = v.book.title;
      $("now-sub").textContent = v.chapter.title + (v.book.author ? " · " + v.book.author : "");
      document.title = v.book.title + " – Lanterna";
    }
    if (v.error && v.book) toast(v.error);

    // Sentences per screen
    Array.prototype.forEach.call(document.querySelectorAll("#seg-n button"), function (b) {
      b.classList.toggle("on", +b.dataset.n === s.sentences_per_view);
    });

    // Language toggles
    var src = v.book ? v.book.language : "";
    $("chip-orig").textContent = v.book ? "Original (" + v.book.language_name + ")" : "Original";
    $("chip-orig").classList.toggle("on", s.show_original);
    $("chip-en").classList.toggle("on", s.show_en && src !== "en");
    $("chip-da").classList.toggle("on", s.show_da && src !== "da");
    $("chip-en").disabled = src === "en";
    $("chip-da").disabled = src === "da";
    Array.prototype.forEach.call(document.querySelectorAll("#seg-layout button"), function (b) {
      b.classList.toggle("on", b.dataset.layout === s.layout);
    });

    // Picture-only mode
    $("hide-text").classList.toggle("on", !!s.hide_text);
    $("hide-text").textContent = s.hide_text ? "📖 Show the text again" : "🖼 Show only the picture";

    // Translation
    $("provider").value = s.translation_provider;
    $("tr-error").hidden = !v.translation_error;
    $("tr-error").textContent = v.translation_error || "";

    // Page art
    $("images-enabled").checked = s.images_enabled;
    updateArt(v);

    // Position
    if (v.book) {
      if (!draggingProgress) $("progress").value = Math.round(v.progress * 1000);
      $("where-page").textContent = "Page " + (v.page.index + 1) + " / " + v.page.count;
      $("where-pct").textContent = Math.round(v.progress * 100) + "%";
      if (tocBook !== v.book.id) loadToc(v.book.id);
      else $("chapter-select").value = String(v.chapter.index);
    } else {
      $("where-page").textContent = "–";
      $("where-pct").textContent = "";
    }

    updateCast(v.cast, s.cast_mode);
  }

  function updateArt(v) {
    var status = $("art-status"), prompt = $("art-prompt"), thumb = $("art-thumb");
    status.classList.remove("busy");
    if (!v.book) { status.textContent = "–"; prompt.textContent = ""; thumb.style.backgroundImage = ""; return; }
    var p = v.page, b = v.image_backend || {};
    var text = {
      off: "Page art is off",
      ready: "Ready" + (v.image_seconds ? " · painted in " + v.image_seconds + " s" : ""),
      generating: "Painting this page…",
      "loading-model": "Loading the image model (the first time downloads several GB)…",
      queued: "Queued…",
      error: "Failed: " + (p.error || v.image_error || "unknown error"),
      none: "Waiting…"
    }[p.status] || p.status;
    status.textContent = text;
    if (p.status === "generating" || p.status === "loading-model" || p.status === "queued") status.classList.add("busy");
    var who = b.model ? " (" + b.model + (v.prompt_mode ? ", prompt by " + v.prompt_mode : "") + ")" : "";
    prompt.textContent = p.prompt ? "“" + p.prompt + "”" + who : (p.status === "off" ? "" : who.trim());
    thumb.style.backgroundImage = p.url ? 'url("' + p.url + '")' : (v.fallback_image ? 'url("' + v.fallback_image + '")' : "");
    $("regen").disabled = p.status === "off";
  }

  function loadToc(bookId) {
    tocBook = bookId;
    api("/api/toc").then(function (r) {
      var sel = $("chapter-select");
      sel.innerHTML = r.chapters.map(function (c) {
        return '<option value="' + c.index + '">' + esc(c.title) + "</option>";
      }).join("");
      if (view && view.chapter) sel.value = String(view.chapter.index);
    });
  }

  /* ---------- controls ---------- */
  $("hide-text").addEventListener("click", function () { if (view) setting({ hide_text: !view.settings.hide_text }); });
  $("prev").addEventListener("click", function () { nav("prev"); });
  $("next").addEventListener("click", function () { nav("next"); });

  document.querySelectorAll("[data-nav]").forEach(function (b) {
    b.addEventListener("click", function () { nav(b.dataset.nav); });
  });

  $("seg-n").addEventListener("click", function (e) {
    var b = e.target.closest("button");
    if (b) setting({ sentences_per_view: +b.dataset.n });
  });

  document.querySelectorAll("[data-toggle]").forEach(function (b) {
    b.addEventListener("click", function () {
      if (!view) return;
      var key = b.dataset.toggle, o = {};
      o[key] = !view.settings[key];
      setting(o);
    });
  });

  $("seg-layout").addEventListener("click", function (e) {
    var b = e.target.closest("button");
    if (b) setting({ layout: b.dataset.layout });
  });

  $("seg-size").addEventListener("click", function (e) {
    var b = e.target.closest("button");
    if (!b || !view) return;
    var next = Math.round((view.settings.font_scale + 0.1 * +b.dataset.size) * 10) / 10;
    setting({ font_scale: Math.max(0.6, Math.min(1.6, next)) });
  });

  $("chapter-select").addEventListener("change", function (e) { nav("chapter", +e.target.value); });

  var progress = $("progress");
  progress.addEventListener("input", function () {
    draggingProgress = true;
    $("where-pct").textContent = Math.round(progress.value / 10) + "%";
  });
  progress.addEventListener("change", function () {
    draggingProgress = false;
    nav("progress", progress.value / 1000);
  });

  $("provider").addEventListener("change", function (e) { setting({ translation_provider: e.target.value }); });
  $("images-enabled").addEventListener("change", function (e) { setting({ images_enabled: e.target.checked }); });
  $("regen").addEventListener("click", function () {
    api("/api/image/regenerate", {}).then(function () { toast("Painting a new picture…"); });
  });

  // Preview: click left/right half or swipe.
  var hit = $("preview-hit"), touchX = null;
  hit.addEventListener("touchstart", function (e) { touchX = e.touches[0].clientX; }, { passive: true });
  hit.addEventListener("touchend", function (e) {
    if (touchX === null) return;
    var dx = e.changedTouches[0].clientX - touchX;
    touchX = null;
    if (Math.abs(dx) > 40) { nav(dx < 0 ? "next" : "prev"); e.preventDefault(); }
  });
  hit.addEventListener("click", function (e) {
    var r = hit.getBoundingClientRect();
    nav(e.clientX - r.left > r.width / 2 ? "next" : "prev");
  });

  // Keyboard
  document.addEventListener("keydown", function (e) {
    if (document.querySelector("dialog[open]")) return;
    var tag = (e.target.tagName || "").toLowerCase();
    if (tag === "select" || tag === "input" || tag === "textarea" || e.ctrlKey || e.metaKey || e.altKey) return;
    var k = e.key;
    if (k === "ArrowRight" || k === "PageDown" || k === " ") { e.preventDefault(); nav("next"); }
    else if (k === "ArrowLeft" || k === "PageUp") { e.preventDefault(); nav("prev"); }
    else if (k >= "1" && k <= "6") setting({ sentences_per_view: +k });
    else if (k === "h") { if (view) setting({ hide_text: !view.settings.hide_text }); }
    else if (k === "l") openLibrary();
    else if (k === "c") openCast();
  });

  /* ---------- dialogs ---------- */
  document.querySelectorAll("[data-close]").forEach(function (b) {
    b.addEventListener("click", function () { b.closest("dialog").close(); });
  });
  document.querySelectorAll("dialog").forEach(function (d) {
    d.addEventListener("click", function (e) { if (e.target === d) d.close(); });
  });

  /* ---------- library ---------- */
  function openLibrary() {
    var d = $("library-dialog");
    if (!d.open) d.showModal();
    $("books").innerHTML = '<p class="note">Loading…</p>';
    api("/api/library").then(renderBooks).catch(function (e) { $("books").innerHTML = '<p class="note warn">' + esc(e.message) + "</p>"; });
  }
  $("btn-library").addEventListener("click", openLibrary);

  function renderBooks(r) {
    if (!r.books.length) {
      $("books").innerHTML = '<p class="note">No books yet – add an EPUB.</p>';
      return;
    }
    $("books").innerHTML = r.books.map(function (b) {
      var pct = Math.round((b.progress || 0) * 100);
      return '<button class="book' + (b.id === r.current ? " current" : "") + '" data-id="' + b.id + '" title="' + esc(b.path) + '">' +
        '<div class="cover">' + (b.language ? '<span class="lang">' + esc(b.language) + "</span>" : "") +
        (b.cover_url ? '<img loading="lazy" alt="" src="' + b.cover_url + '" onerror="this.remove()">' : "") +
        "<span>" + esc(b.title) + "</span>" +
        (pct ? '<div class="bar"><i style="width:' + pct + '%"></i></div>' : "") + "</div>" +
        '<div class="t">' + esc(b.title) + "</div>" +
        '<div class="a">' + esc(b.author || "") + (pct ? " · " + pct + "%" : "") + (b.error ? " · ⚠ unreadable" : "") + "</div>" +
        "</button>";
    }).join("");
  }

  $("books").addEventListener("click", function (e) {
    var b = e.target.closest(".book");
    if (!b) return;
    $("library-dialog").close();
    api("/api/open", { book_id: b.dataset.id }).then(function (r) {
      if (!r.ok) toast(r.error || "Could not open book");
    }).catch(function (err) { toast(err.message); });
  });

  function uploadFiles(files) {
    var list = Array.prototype.filter.call(files, function (f) { return /\.epub$/i.test(f.name); });
    if (!list.length) { toast("Only .epub files can be added"); return; }
    $("lib-note").textContent = "Uploading " + list.length + " file(s)…";
    Promise.all(list.map(function (f) {
      var fd = new FormData();
      fd.append("file", f);
      return fetch("/api/library/upload", { method: "POST", body: fd }).then(function (r) {
        if (!r.ok) throw new Error("Upload of " + f.name + " failed");
      });
    })).then(function () {
      $("lib-note").textContent = "Added. Drop more .epub files here any time.";
      openLibrary();
    }).catch(function (e) { $("lib-note").textContent = e.message; });
  }
  $("upload").addEventListener("change", function (e) { uploadFiles(e.target.files); e.target.value = ""; });
  var lib = $("library-dialog");
  lib.addEventListener("dragover", function (e) { e.preventDefault(); lib.classList.add("dragover"); });
  lib.addEventListener("dragleave", function () { lib.classList.remove("dragover"); });
  lib.addEventListener("drop", function (e) {
    e.preventDefault();
    lib.classList.remove("dragover");
    uploadFiles(e.dataTransfer.files);
  });

  /* ---------- casting ---------- */
  var devicePoll = null;
  var castMode = "image";

  function openCast() {
    var d = $("cast-dialog");
    if (!d.open) d.showModal();
    refreshDevices();
    clearInterval(devicePoll);
    devicePoll = setInterval(function () {
      if (!d.open) { clearInterval(devicePoll); return; }
      refreshDevices();
    }, 3000);
  }
  $("btn-cast").addEventListener("click", openCast);

  function refreshDevices() {
    api("/api/cast/devices").then(function (r) {
      var box = $("devices");
      if (!r.status.available) {
        box.innerHTML = '<p class="note warn">Chromecast support unavailable: ' + esc(r.status.error || "") + "</p>";
        return;
      }
      if (!r.devices.length) {
        box.innerHTML = '<p class="note">Searching… Make sure the TV/Chromecast is on and on the same Wi-Fi as this computer.</p>';
        return;
      }
      var current = r.status.device && r.status.state !== "idle" ? r.status.device.uuid : null;
      box.innerHTML = r.devices.map(function (d) {
        return '<button class="device" data-uuid="' + d.uuid + '"><span class="grow">' + esc(d.name) +
          "<small>" + esc(d.model || "") + " · " + esc(d.host) + "</small></span>" +
          "<b>" + (d.uuid === current ? "Casting" : "Cast") + "</b></button>";
      }).join("");
    }).catch(function () {});
  }

  $("devices").addEventListener("click", function (e) {
    var b = e.target.closest(".device");
    if (!b) return;
    api("/api/cast/start", { uuid: b.dataset.uuid, mode: castMode }).then(function (st) {
      if (st.state === "error") toast("Casting failed: " + st.error);
    }).catch(function (err) { toast(err.message); });
  });

  $("seg-mode").addEventListener("click", function (e) {
    var b = e.target.closest("button");
    if (b) setting({ cast_mode: b.dataset.mode });
  });

  function updateCast(c, mode) {
    castMode = mode || "image";
    Array.prototype.forEach.call(document.querySelectorAll("#seg-mode button"), function (b) {
      b.classList.toggle("on", b.dataset.mode === castMode);
    });
    var btn = $("btn-cast"), box = $("cast-status");
    btn.classList.remove("on", "busy");
    box.className = "cast-status";
    if (!c) { box.hidden = true; return; }
    var name = c.device ? c.device.name : "";
    var modeName = c.mode === "live" ? "live page" : "slides";
    if (c.state === "casting") {
      btn.classList.add("on");
      $("cast-label").textContent = name || "Casting";
      box.classList.add("on");
      box.innerHTML = '<span class="grow">Casting to <b>' + esc(name) + "</b> (" + modeName + ")" +
        (c.error ? '<br><small class="note warn">' + esc(c.error) + "</small>" : "") +
        '</span><button class="btn" id="cast-stop">Stop</button>';
    } else if (c.state === "connecting") {
      btn.classList.add("busy");
      $("cast-label").textContent = "Connecting…";
      box.innerHTML = '<span class="grow">Connecting to <b>' + esc(name || "TV") + "</b>…</span>";
    } else if (c.state === "error") {
      $("cast-label").textContent = "Cast";
      box.classList.add("err");
      box.innerHTML = '<span class="grow">Casting failed: ' + esc(c.error) + "</span>";
    } else {
      $("cast-label").textContent = "Cast";
      box.innerHTML = '<span class="grow">Not casting. Pick a TV below.</span>';
    }
    box.hidden = false;
    var stop = $("cast-stop");
    if (stop) stop.addEventListener("click", function () { api("/api/cast/stop", {}); });
  }

  // Chrome's own casting of a page (Presentation API) – only in Chrome on a secure origin (localhost).
  if (window.PresentationRequest && window.isSecureContext) {
    var pb = $("present-btn");
    pb.hidden = false;
    pb.addEventListener("click", function () {
      var req = new PresentationRequest([location.origin + "/tv?cast=1"]);
      req.start().then(function () { toast("Chrome is casting the TV view"); })
        .catch(function (e) { if (e.name !== "AbortError") toast("Chrome casting: " + e.message); });
    });
  }

  api("/api/info").then(function (info) {
    if (info.lan_url) $("tv-link").href = info.lan_url + "/tv";
    $("tv-link").textContent = "the TV view (" + (info.lan_url || location.origin) + "/tv)";
  }).catch(function () {});

  connect();
})();
