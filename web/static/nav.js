// ハンバーガーメニュー内のページ移動を、先読み＋部分差し替えでなめらかにする。
// - メニューを開いたとき・リンクに触れたときに、同じオリジンのページを先読みして Map へ貯める。
// - 通常の左クリックは <main> と <title> だけを差し替え、history.pushState / popstate に対応する。
// - 修飾キー付きクリック・別オリジン・POST・エラー時は、そのまま通常の画面遷移に任せる。
(function () {
  "use strict";

  var CACHE_LIMIT = 12;
  var CACHE_TTL_MS = 15000;
  // 取得がこの時間内に終わらないときは待ち続けず、通常の画面遷移へ切り替える。
  var FETCH_TIMEOUT_MS = 8000;
  var cache = new Map();
  var inflight = new Map();
  var navSeq = 0;
  var currentPath = window.location.pathname + window.location.search;
  var ignoreNextPopstate = false;
  var historyIdx = 0;
  if (window.history && window.history.replaceState) {
    var initState = window.history.state;
    if (initState && typeof initState.moriqIdx === "number") {
      historyIdx = initState.moriqIdx;
    } else {
      window.history.replaceState(Object.assign({}, initState, { moriqNav: true, moriqIdx: 0 }), "", currentPath);
    }
  }
  var drawer = document.querySelector(".nav-drawer");
  // 差し替え後に再実行する共通スクリプト（ページ固有スクリプトは取得した HTML から拾う）。
  var CORE_PATHS = ["/static/theme-init.js", "/static/ui.js", "/static/forms.js", "/static/nav.js"];
  var coreScripts = {};
  document.querySelectorAll("script[src]").forEach(function (script) {
    var src = script.getAttribute("src");
    var path;
    try {
      path = new URL(src, window.location.origin).pathname;
    } catch (error) {
      return;
    }
    if (path === "/static/ui.js" || path === "/static/forms.js") {
      coreScripts[path] = src;
    }
  });

  function canHandle(href) {
    if (!href) {
      return false;
    }
    var url;
    try {
      url = new URL(href, window.location.origin);
    } catch (error) {
      return false;
    }
    if (url.origin !== window.location.origin) {
      return false;
    }
    if (url.pathname.indexOf("/auth/logout") === 0) {
      return false;
    }
    if (url.pathname.indexOf("/guilds/") !== 0) {
      return false;
    }
    return true;
  }

  function remember(url, page) {
    if (cache.size >= CACHE_LIMIT && !cache.has(url)) {
      var oldest = cache.keys().next().value;
      cache.delete(oldest);
    }
    cache.set(url, { page: page, at: Date.now() });
  }

  function takeFresh(key) {
    var entry = cache.get(key);
    if (!entry) {
      return null;
    }
    cache.delete(key);
    if (Date.now() - entry.at > CACHE_TTL_MS) {
      return null;
    }
    return entry.page;
  }

  function getFresh(key) {
    var entry = cache.get(key);
    if (!entry) {
      return null;
    }
    if (Date.now() - entry.at > CACHE_TTL_MS) {
      cache.delete(key);
      return null;
    }
    return entry.page;
  }

  function confirmLeaveIfDirty() {
    if (!document.querySelector('form[data-dirty-form][data-dirty="1"]')) {
      return Promise.resolve(true);
    }
    var message = "保存していない変更があります。このページを離れてもよろしいですか？";
    // フォーム送信と同じ共通の確認ダイアログを使う（forms.js が読み込まれていないときだけそのまま進む）。
    if (typeof window.__moriqConfirm === "function") {
      return window.__moriqConfirm(message, { title: "ページを離れますか？", okLabel: "移動する" });
    }
    return Promise.resolve(true);
  }

  function parsePage(html, url) {
    var doc = new DOMParser().parseFromString(html, "text/html");
    var main = doc.getElementById("main-content");
    if (!main) {
      throw new Error("main-content が見つかりません");
    }
    var scripts = [];
    doc.querySelectorAll("script[src]").forEach(function (script) {
      var src = script.getAttribute("src");
      if (!src) {
        return;
      }
      try {
        var path = new URL(src, window.location.origin).pathname;
        if (CORE_PATHS.indexOf(path) === -1) {
          scripts.push(src);
        }
      } catch (error) {
        /* 解決できない src は無視する */
      }
    });
    return {
      url: url,
      title: doc.title,
      mainHTML: main.innerHTML,
      mainClass: main.getAttribute("class") || "",
      scripts: scripts
    };
  }

  function loadScript(src) {
    return new Promise(function (resolve) {
      var script = document.createElement("script");
      script.src = src;
      script.async = false;
      script.addEventListener("load", resolve, { once: true });
      script.addEventListener("error", resolve, { once: true });
      document.body.appendChild(script);
    });
  }

  function reloadScripts(page) {
    // 新しく差し込んだフォームへ確認ダイアログ・未保存警告・ツールバーを付け直す。
    var sequence = [];
    if (coreScripts["/static/forms.js"]) {
      sequence.push(coreScripts["/static/forms.js"]);
    }
    if (coreScripts["/static/ui.js"]) {
      sequence.push(coreScripts["/static/ui.js"]);
    }
    (page.scripts || []).forEach(function (src) {
      sequence.push(src);
    });
    sequence.reduce(function (previous, src) {
      return previous.then(function () {
        return loadScript(src);
      });
    }, Promise.resolve());
  }

  function fetchWithTimeout(url, options) {
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var timer = null;
    var timeout = new Promise(function (_, reject) {
      timer = setTimeout(function () {
        if (controller) {
          controller.abort();
        }
        reject(new Error("timeout"));
      }, FETCH_TIMEOUT_MS);
    });
    var request = fetch(url, controller ? Object.assign({}, options, { signal: controller.signal }) : options);
    return Promise.race([request, timeout]).finally(function () {
      clearTimeout(timer);
    });
  }

  function prefetch(href) {
    if (!canHandle(href)) {
      return Promise.resolve(null);
    }
    var url = new URL(href, window.location.origin);
    var key = url.pathname + url.search;
    if (getFresh(key)) {
      return Promise.resolve(getFresh(key));
    }
    if (inflight.has(key)) {
      return inflight.get(key);
    }
    var request = fetchWithTimeout(url.href, {
      credentials: "same-origin",
      headers: { Accept: "text/html" },
      redirect: "follow"
    })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("HTTP " + response.status);
        }
        if (response.redirected) {
          throw new Error("リダイレクトされました");
        }
        var finalUrl = new URL(response.url || url.href, window.location.origin);
        if (finalUrl.origin !== url.origin || finalUrl.pathname !== url.pathname) {
          throw new Error("別のページへ遷移しました");
        }
        var type = response.headers.get("content-type") || "";
        if (type.indexOf("text/html") === -1) {
          throw new Error("HTML ではありません");
        }
        return response.text();
      })
      .then(function (html) {
        var page = parsePage(html, url.pathname + url.search);
        remember(key, page);
        return page;
      })
      .catch(function () {
        return null;
      })
      .finally(function () {
        inflight.delete(key);
      });
    inflight.set(key, request);
    return request;
  }

  function prefetchAllInDrawer() {
    if (!drawer) {
      return;
    }
    var links = drawer.querySelectorAll(".nav-drawer-links a[href]");
    for (var i = 0; i < links.length; i += 1) {
      prefetch(links[i].getAttribute("href"));
    }
  }

  function updateActiveLinks(pathname) {
    var links = document.querySelectorAll(".nav-drawer-links a[href]");
    for (var i = 0; i < links.length; i += 1) {
      var link = links[i];
      var url;
      try {
        url = new URL(link.getAttribute("href"), window.location.origin);
      } catch (error) {
        continue;
      }
      var active = url.pathname === pathname;
      link.classList.toggle("active", active);
      link.setAttribute("aria-current", active ? "page" : "false");
    }
  }

  // 差し替え後もサーバー切替が今のセクション（settings / analytics など）を保つよう、
  // 切替先リンクのパスの末尾を今開いているセクションへ付け替える。
  var SERVER_SECTION_RE = /^\/guilds\/([^/]+)\/([^/]+)\/?$/;

  function updateServerSwitcher(pathname) {
    var current = SERVER_SECTION_RE.exec(pathname);
    if (!current) {
      return;
    }
    var section = current[2];
    var links = document.querySelectorAll(".server-list a[href]");
    for (var i = 0; i < links.length; i += 1) {
      var link = links[i];
      var url;
      try {
        url = new URL(link.getAttribute("href"), window.location.origin);
      } catch (error) {
        continue;
      }
      var target = SERVER_SECTION_RE.exec(url.pathname);
      if (!target) {
        continue;
      }
      url.pathname = "/guilds/" + target[1] + "/" + section;
      link.setAttribute("href", url.pathname + url.search);
    }
  }

  function setBusy(busy) {
    var main = document.getElementById("main-content");
    if (main) {
      if (busy) {
        main.setAttribute("aria-busy", "true");
        main.classList.add("nav-busy");
      } else {
        main.removeAttribute("aria-busy");
        main.classList.remove("nav-busy");
      }
    }
    var indicator = document.querySelector("[data-nav-progress]");
    if (indicator) {
      indicator.hidden = !busy;
    }
  }

  function applyPage(page, push) {
    if (!page) {
      return false;
    }
    var main = document.getElementById("main-content");
    if (!main) {
      return false;
    }
    main.innerHTML = page.mainHTML;
    if (page.mainClass) {
      main.setAttribute("class", page.mainClass);
    }
    if (page.title) {
      document.title = page.title;
    }
    var pathname = page.url.split("?")[0];
    updateActiveLinks(pathname);
    updateServerSwitcher(pathname);
    setBusy(false);
    currentPath = page.url;
    if (push) {
      historyIdx += 1;
      window.history.pushState({ moriqNav: true, moriqIdx: historyIdx }, "", page.url);
    }
    if (drawer) {
      drawer.open = false;
    }
    reloadScripts(page);
    main.focus({ preventScroll: true });
    window.scrollTo(0, 0);
    return true;
  }

  function navigate(href, push) {
    var seq = ++navSeq;
    return confirmLeaveIfDirty().then(function (allowed) {
      if (seq !== navSeq) {
        return "stale";
      }
      if (!allowed) {
        return "cancelled";
      }
      var url = new URL(href, window.location.origin);
      var key = url.pathname + url.search;
      var cached = takeFresh(key);
      if (cached) {
        return applyPage(cached, push) ? "ok" : "full";
      }
      setBusy(true);
      return prefetch(url.href).then(function (page) {
        if (seq !== navSeq) {
          return "stale";
        }
        if (!page) {
          // タイムアウト・通信エラー・リダイレクトのときは、通常の画面遷移へ戻す。
          setBusy(false);
          window.location.href = url.href;
          return "full";
        }
        if (!applyPage(page, push)) {
          setBusy(false);
          window.location.href = url.href;
          return "full";
        }
        return "ok";
      });
    });
  }

  if (drawer) {
    drawer.addEventListener("toggle", function () {
      if (drawer.open) {
        prefetchAllInDrawer();
      }
    });
    drawer.addEventListener(
      "pointerover",
      function (event) {
        var link = event.target && event.target.closest ? event.target.closest(".nav-drawer-links a[href]") : null;
        if (link) {
          prefetch(link.getAttribute("href"));
        }
      },
      { passive: true }
    );
    drawer.addEventListener("focusin", function (event) {
      var link = event.target && event.target.closest ? event.target.closest(".nav-drawer-links a[href]") : null;
      if (link) {
        prefetch(link.getAttribute("href"));
      }
    });
    drawer.addEventListener("click", function (event) {
      if (event.defaultPrevented || event.button !== 0) {
        return;
      }
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
      }
      var link = event.target && event.target.closest ? event.target.closest(".nav-drawer-links a[href]") : null;
      if (!link || link.target === "_blank" || link.hasAttribute("download")) {
        return;
      }
      var href = link.getAttribute("href");
      if (!canHandle(href)) {
        return;
      }
      event.preventDefault();
      navigate(href, true);
    });
  }

  document.addEventListener("submit", function () {
    cache.clear();
  });
  window.addEventListener("pageshow", function () {
    cache.clear();
  });

  window.addEventListener("popstate", function (event) {
    if (ignoreNextPopstate) {
      ignoreNextPopstate = false;
      return;
    }
    if (!canHandle(window.location.pathname)) {
      window.location.href = window.location.href;
      return;
    }
    var prevIdx = historyIdx;
    var nextIdx = event && event.state && typeof event.state.moriqIdx === "number" ? event.state.moriqIdx : null;
    var target = window.location.pathname + window.location.search;
    navigate(target, false).then(function (result) {
      if (result === "ok") {
        if (nextIdx !== null) {
          historyIdx = nextIdx;
        }
        return;
      }
      // 未保存の確認をキャンセルしたときだけ履歴を元へ戻す（進み履歴を壊さない）。
      if (result === "cancelled" && currentPath !== target && window.history) {
        if (nextIdx !== null && nextIdx !== prevIdx && window.history.go) {
          ignoreNextPopstate = true;
          window.history.go(prevIdx - nextIdx);
        } else if (window.history.replaceState) {
          window.history.replaceState({ moriqNav: true, moriqIdx: prevIdx }, "", currentPath);
        }
      }
    });
  });
})();
