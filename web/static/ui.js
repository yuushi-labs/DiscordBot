// 全ページ共通の UI（テーマ・サーバー切替・概要の絞り込み）。
// フォームの補助（確認ダイアログ・入力エラーなど）は forms.js、
// ページ固有の処理は charts.js / settings.js / welcome.js に分ける。
(function () {
  "use strict";

  // 画面のテーマ（端末に合わせる / ダーク / ライト）。
  // 旧キー `pickle-theme` から `moriq-theme` へ移行する（保存済みの選択を失わない）。
  var STORAGE_KEY = "moriq-theme";
  var LEGACY_KEY = "pickle-theme";
  var root = document.documentElement;
  var select = document.querySelector("[data-theme-select]");
  var meta = document.querySelector("meta[data-theme-color]");
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  var COLORS = { light: "#f5f2ec", dark: "#17140f" };

  function readSaved() {
    try {
      var value = localStorage.getItem(STORAGE_KEY);
      if (value === null) {
        value = localStorage.getItem(LEGACY_KEY);
        if (value === "dark" || value === "light") {
          localStorage.setItem(STORAGE_KEY, value);
        }
        localStorage.removeItem(LEGACY_KEY);
      }
      return value === "dark" || value === "light" ? value : "auto";
    } catch (error) {
      return "auto";
    }
  }

  function effective() {
    var explicit = root.getAttribute("data-theme");
    if (explicit === "dark" || explicit === "light") {
      return explicit;
    }
    return media && media.matches ? "dark" : "light";
  }

  function apply(choice) {
    if (choice === "dark" || choice === "light") {
      root.setAttribute("data-theme", choice);
    } else {
      root.removeAttribute("data-theme");
    }
    if (meta) {
      meta.setAttribute("content", COLORS[effective()] || COLORS.light);
    }
    if (select && select.value !== choice) {
      select.value = choice;
    }
  }

  if (select) {
    select.value = readSaved();
    if (!select.hasAttribute("data-ui-theme-bound")) {
      select.setAttribute("data-ui-theme-bound", "1");
      select.addEventListener("change", function () {
        var choice = select.value === "dark" || select.value === "light" ? select.value : "auto";
        try {
          if (choice === "auto") {
            localStorage.removeItem(STORAGE_KEY);
          } else {
            localStorage.setItem(STORAGE_KEY, choice);
          }
        } catch (error) {
          /* 保存できない場合はこのページだけ適用する */
        }
        apply(choice);
      });
    }
  }

  if (media) {
    var onChange = function () {
      if (readSaved() === "auto") {
        apply("auto");
      } else if (meta) {
        meta.setAttribute("content", COLORS[effective()] || COLORS.light);
      }
    };
    if (media.addEventListener) {
      media.addEventListener("change", onChange);
    } else if (media.addListener) {
      media.addListener(onChange);
    }
  }

  apply(readSaved());

  // サーバー切り替えの検索。開いたら現在のサーバーが見える位置までスクロールする。
  document.querySelectorAll("[data-server-switcher]").forEach(function (switcher) {
    if (switcher.hasAttribute("data-ui-switcher-bound")) {
      return;
    }
    switcher.setAttribute("data-ui-switcher-bound", "1");
    var input = switcher.querySelector("[data-guild-search]");
    var list = switcher.querySelector("[data-guild-list]");
    var empty = switcher.querySelector("[data-guild-empty]");
    if (!input || !list) {
      return;
    }
    var items = Array.prototype.slice.call(list.querySelectorAll("li[data-guild-name]"));
    function filter() {
      var needle = input.value.trim().toLowerCase();
      var shown = 0;
      items.forEach(function (item) {
        var name = (item.getAttribute("data-guild-name") || "") + " " + item.textContent.toLowerCase();
        var match = !needle || name.indexOf(needle) !== -1;
        item.hidden = !match;
        if (match) {
          shown += 1;
        }
      });
      if (empty) {
        empty.hidden = shown !== 0;
      }
    }
    input.addEventListener("input", filter);
    switcher.addEventListener("toggle", function () {
      if (!switcher.open) {
        return;
      }
      var current = switcher.querySelector("[data-current-server]");
      if (current && current.scrollIntoView) {
        current.scrollIntoView({ block: "nearest" });
      }
      window.setTimeout(function () {
        input.focus();
      }, 30);
    });
    filter();
  });

  // 追従する機能タブがトップバーの下に隠れないよう、実際の高さを CSS 変数へ渡す。
  (function () {
    var topbar = document.querySelector(".topbar");
    if (!topbar || topbar.hasAttribute("data-ui-height-bound")) {
      return;
    }
    topbar.setAttribute("data-ui-height-bound", "1");
    function sync() {
      document.documentElement.style.setProperty("--topbar-h", topbar.offsetHeight + "px");
    }
    sync();
    window.addEventListener("resize", sync);
  })();

  // 概要ページのサーバー検索と「導入済み / 未導入」フィルタ。状態は URL（?q=&mode=）に残す。
  (function () {
    var toolbar = document.querySelector("[data-guild-toolbar]");
    var cards = Array.prototype.slice.call(document.querySelectorAll("[data-guild-card]"));
    if (!toolbar || !cards.length) {
      return;
    }
    var search = toolbar.querySelector("[data-guild-filter-search]");
    var buttons = Array.prototype.slice.call(toolbar.querySelectorAll("[data-guild-filter]"));
    var clearButton = toolbar.querySelector("[data-guild-filter-clear]");
    var countNode = toolbar.querySelector("[data-guild-filter-count]");
    var empty = document.querySelector("[data-guild-filter-empty]");
    var uninstalled = document.querySelector("[data-uninstalled-details]");
    var params = new URLSearchParams(window.location.search);
    // 既定は「導入済み」だけを表示する（未導入は折りたたみの中）。
    var mode =
      params.get("mode") === "all" || params.get("mode") === "absent" ? params.get("mode") : "present";

    function syncUrl() {
      if (!window.history || !window.history.replaceState) {
        return;
      }
      var next = new URLSearchParams(window.location.search);
      var needle = search ? search.value.trim() : "";
      if (needle) {
        next.set("q", needle);
      } else {
        next.delete("q");
      }
      if (mode !== "present") {
        next.set("mode", mode);
      } else {
        next.delete("mode");
      }
      var query = next.toString();
      window.history.replaceState(
        null,
        "",
        window.location.pathname + (query ? "?" + query : "") + window.location.hash
      );
    }

    function matches(card, needle, ignoreMode) {
      var name = (card.getAttribute("data-name") || "") + " " + card.textContent.toLowerCase();
      var present = card.getAttribute("data-present") === "1";
      var matchName = !needle || name.indexOf(needle) !== -1;
      var matchMode = ignoreMode || mode === "all" || (mode === "present" && present) || (mode === "absent" && !present);
      return matchName && matchMode;
    }

    // 未導入の一覧を自動で開いているか（利用者が自分で開いた・閉じた状態は尊重する）。
    var autoOpen = false;
    if (uninstalled) {
      uninstalled.addEventListener("toggle", function () {
        if (!uninstalled.open) {
          autoOpen = false;
        }
        update({ skipAutoOpen: true });
      });
    }

    function update(options) {
      var skipAutoOpen = !!(options && options.skipAutoOpen);
      var needle = search ? search.value.trim().toLowerCase() : "";
      // 未導入の一覧は、すべて表示・未導入だけ・検索で該当するところが開くときだけ開く。
      // ただし利用者が自分で開閉（toggle）したときは強制で開き直さない。
      if (!skipAutoOpen) {
        var wantOpen = mode === "all" || mode === "absent";
        if (needle && !wantOpen) {
          cards.forEach(function (card) {
            if (card.getAttribute("data-present") !== "1" && matches(card, needle, true)) {
              wantOpen = true;
            }
          });
        }
        if (uninstalled) {
          if (wantOpen) {
            uninstalled.open = true;
            autoOpen = true;
          } else if (autoOpen) {
            uninstalled.open = false;
            autoOpen = false;
          }
        }
      }
      var shown = 0;
      cards.forEach(function (card) {
        // 未導入カードは折りたたみの中。モード（導入済み etc.）ではなく検索語だけで絞る
        // （折りたたみを開いたときに中身が空にならないように）。
        var inUninstalled = !!(uninstalled && uninstalled.contains(card));
        var visible = matches(card, needle, inUninstalled || !!needle);
        card.hidden = !visible;
        var inClosedDetails = !!(uninstalled && !uninstalled.open && inUninstalled);
        if (visible && !inClosedDetails) {
          shown += 1;
        }
      });
      if (empty) {
        empty.hidden = shown !== 0;
      }
      if (countNode) {
        countNode.textContent = shown + " 件";
      }
      if (clearButton) {
        clearButton.hidden = !(needle || mode !== "present");
      }
      buttons.forEach(function (button) {
        var active = button.getAttribute("data-guild-filter") === mode;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", active ? "true" : "false");
      });
    }

    if (search) {
      search.value = params.get("q") || "";
      search.addEventListener("input", function () {
        update();
        syncUrl();
      });
    }
    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        mode = button.getAttribute("data-guild-filter") || "all";
        update();
        syncUrl();
      });
    });
    if (clearButton) {
      clearButton.addEventListener("click", function () {
        if (search) {
          search.value = "";
        }
        mode = "present";
        update();
        syncUrl();
        if (search) {
          search.focus();
        }
      });
    }
    update();
  })();

  // ロールパネル一覧の検索・状態フィルタ（パネルが多いとき目的の 1 件を探しやすくする）。
  (function () {
    var toolbar = document.querySelector("[data-panel-toolbar]");
    var cards = Array.prototype.slice.call(document.querySelectorAll("[data-panel-card]"));
    if (!toolbar || !cards.length) {
      return;
    }
    var search = toolbar.querySelector("[data-panel-search]");
    var buttons = Array.prototype.slice.call(toolbar.querySelectorAll("[data-panel-filter]"));
    var sort = toolbar.querySelector("[data-panel-sort]");
    var empty = document.querySelector("[data-panel-empty]");
    var count = toolbar.querySelector("[data-panel-count]");
    var mode = "all";
    var originalOrder = new Map();
    cards.forEach(function (card, index) {
      originalOrder.set(card, index);
    });

    function applySort() {
      if (!sort) {
        return;
      }
      var order = sort.value;
      var sorted = cards.slice().sort(function (left, right) {
        if (order === "title") {
          return (left.getAttribute("data-panel-title") || "").localeCompare(right.getAttribute("data-panel-title") || "", "ja");
        }
        if (order === "problem") {
          var leftProblem = left.getAttribute("data-panel-status") === "problem" ? 0 : 1;
          var rightProblem = right.getAttribute("data-panel-status") === "problem" ? 0 : 1;
          if (leftProblem !== rightProblem) {
            return leftProblem - rightProblem;
          }
        }
        return originalOrder.get(left) - originalOrder.get(right);
      });
      var parent = cards[0].parentNode;
      sorted.forEach(function (card) {
        parent.appendChild(card);
      });
    }

    function update() {
      var needle = search ? search.value.trim().toLowerCase() : "";
      var shown = 0;
      cards.forEach(function (card) {
        var name = card.getAttribute("data-panel-name") || "";
        var status = card.getAttribute("data-panel-status") || "normal";
        var matchName = !needle || name.indexOf(needle) !== -1;
        var matchMode = mode === "all" || status === mode;
        var visible = matchName && matchMode;
        card.hidden = !visible;
        if (visible) {
          shown += 1;
        }
      });
      if (empty) {
        empty.hidden = shown !== 0;
      }
      if (count) {
        count.textContent = shown + " 件";
      }
      buttons.forEach(function (button) {
        var active = button.getAttribute("data-panel-filter") === mode;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", active ? "true" : "false");
      });
    }

    if (search) {
      search.addEventListener("input", update);
    }
    buttons.forEach(function (button) {
      button.addEventListener("click", function () {
        mode = button.getAttribute("data-panel-filter") || "all";
        update();
      });
    });
    if (sort) {
      sort.addEventListener("change", function () {
        applySort();
        update();
      });
    }
    update();
  })();
})();
