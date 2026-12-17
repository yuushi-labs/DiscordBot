// 画面のテーマ（端末に合わせる / ダーク / ライト）。
// 「端末に合わせる」では prefers-color-scheme に従い、選んだテーマだけ localStorage に保存する。
(function () {
  "use strict";

  var STORAGE_KEY = "pickle-theme";
  var root = document.documentElement;
  var select = document.querySelector("[data-theme-select]");
  var meta = document.querySelector("meta[data-theme-color]");
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  var COLORS = { light: "#f5f2ec", dark: "#17140f" };

  function saved() {
    try {
      var value = localStorage.getItem(STORAGE_KEY);
      return value === "dark" || value === "light" ? value : "auto";
    } catch (error) {
      return "auto";
    }
  }

  function prefersDark() {
    return Boolean(media && media.matches);
  }

  function effective() {
    var explicit = root.getAttribute("data-theme");
    if (explicit === "dark" || explicit === "light") {
      return explicit;
    }
    return prefersDark() ? "dark" : "light";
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
    select.value = saved();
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

  if (media) {
    var onChange = function () {
      // 明示的に選んでいないときだけ、端末の切り替えに追従する。
      if (saved() === "auto") {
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

  apply(saved());
})();

// サーバー切り替えの検索（上部の折りたたみメニュー）。
(function () {
  "use strict";

  document.querySelectorAll("[data-server-switcher]").forEach(function (switcher) {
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
    // メニューを開いたらすぐ検索できるようにする。
    switcher.addEventListener("toggle", function () {
      if (switcher.open) {
        window.setTimeout(function () {
          input.focus();
        }, 30);
      }
    });
    filter();
  });
})();

// 概要ページのサーバー検索と「導入済み / 未導入」フィルタ。
(function () {
  "use strict";

  var toolbar = document.querySelector("[data-guild-toolbar]");
  var cards = Array.prototype.slice.call(document.querySelectorAll("[data-guild-card]"));
  if (!toolbar || !cards.length) {
    return;
  }
  var search = toolbar.querySelector("[data-guild-filter-search]");
  var buttons = Array.prototype.slice.call(toolbar.querySelectorAll("[data-guild-filter]"));
  var empty = document.querySelector("[data-guild-filter-empty]");
  var mode = "all";

  function update() {
    var needle = search ? search.value.trim().toLowerCase() : "";
    var shown = 0;
    cards.forEach(function (card) {
      var name = (card.getAttribute("data-name") || "") + " " + card.textContent.toLowerCase();
      var present = card.getAttribute("data-present") === "1";
      var matchName = !needle || name.indexOf(needle) !== -1;
      var matchMode = mode === "all" || (mode === "present" && present) || (mode === "absent" && !present);
      var visible = matchName && matchMode;
      card.hidden = !visible;
      if (visible) {
        shown += 1;
      }
    });
    if (empty) {
      empty.hidden = shown !== 0;
    }
  }

  if (search) {
    search.addEventListener("input", update);
  }
  buttons.forEach(function (button) {
    button.addEventListener("click", function () {
      mode = button.getAttribute("data-guild-filter") || "all";
      buttons.forEach(function (other) {
        var active = other === button;
        other.classList.toggle("active", active);
        other.setAttribute("aria-pressed", active ? "true" : "false");
      });
      update();
    });
  });
  update();
})();

// 誤操作防止の確認ダイアログと、ウェルカムのプレビュー（外部ライブラリなし）
(function () {
  "use strict";

  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      var message = form.getAttribute("data-confirm") || "この内容で保存しますか？";
      if (!window.confirm(message)) {
        event.preventDefault();
      }
    });
  });

  var titleInput = document.getElementById("embed_title");
  var messageInput = document.getElementById("join_message");
  var colorInput = document.querySelector('input[name="embed_color"]');
  var previewTitle = document.getElementById("preview_title");
  var previewBody = document.getElementById("preview_body");
  var previewEmbed = document.getElementById("preview_embed");
  if (!messageInput || !previewBody) {
    return;
  }

  var sample = {
    user: "サンプルユーザー",
    mention: "@サンプルユーザー",
    server: "サンプルサーバー",
    count: "128",
  };

  function render(text) {
    var output = text || "";
    Object.keys(sample).forEach(function (key) {
      output = output.split("{" + key + "}").join(sample[key]);
    });
    return output;
  }

  function update() {
    if (titleInput && previewTitle) {
      previewTitle.textContent = render(titleInput.value) || "（タイトルなし）";
    }
    previewBody.textContent = render(messageInput.value);
    if (colorInput && previewEmbed) {
      previewEmbed.style.borderLeftColor = colorInput.value;
    }
  }

  [titleInput, messageInput, colorInput].forEach(function (element) {
    if (element) {
      element.addEventListener("input", update);
      element.addEventListener("change", update);
    }
  });
  update();
})();

// 未保存の変更の表示と離脱警告、送信ボタンの二重押し防止。
(function () {
  "use strict";

  document.querySelectorAll("form[data-dirty-form]").forEach(function (form) {
    var dirty = false;
    var indicator = form.querySelector("[data-dirty-indicator]");
    function markDirty() {
      if (dirty) {
        return;
      }
      dirty = true;
      if (indicator) {
        indicator.hidden = false;
      }
    }
    form.addEventListener("input", markDirty);
    form.addEventListener("change", markDirty);
    form.addEventListener("submit", function (event) {
      if (event.defaultPrevented) {
        // 確認ダイアログで取り消された場合は送信状態にしない。
        return;
      }
      var button = form.querySelector('button[type="submit"]');
      if (button && button.dataset.submitting === "1") {
        event.preventDefault();
        return;
      }
      if (button) {
        button.dataset.submitting = "1";
        button.disabled = true;
        button.textContent = "保存しています…";
      }
      dirty = false;
      if (indicator) {
        indicator.hidden = true;
      }
    });
    window.addEventListener("beforeunload", function (event) {
      if (dirty) {
        event.preventDefault();
        event.returnValue = "";
      }
    });
  });
})();

// 折りたたんだ「詳細設定」の中に不正な入力があると、ブラウザは送信を止めるが、
// 閉じたままではどこを直せばよいか見えない。エラーになった入力を含む <details> を開く。
(function () {
  "use strict";

  document.querySelectorAll("form").forEach(function (form) {
    form.addEventListener(
      "invalid",
      function (event) {
        var node = event.target;
        while (node && node !== form) {
          if (node.tagName === "DETAILS") {
            node.open = true;
          }
          node = node.parentElement;
        }
      },
      true
    );
  });
})();

// 設定ページ：厳しさ設定を変えたら、しきい値を設定の倍率に合わせて切り替える
// （標準の値を基準に、ゆるめ=1.5倍・厳格=0.65倍。基準の値と倍率はテンプレートが
// `data-base` / `data-multiplier` で渡す。数値を JS 側にも書くとサーバーの定義とずれる）。
// サーバー側（`web/app.py` の `normalize_preset_thresholds`）も、この JS が届かない
// 送信では同じ規則でしきい値をそろえる（二重に持たないための表示だけの処理）。
// 対象の入力がないページでは何もしない。
(function () {
  "use strict";

  var inputs = Array.prototype.slice.call(document.querySelectorAll("input[data-preset-threshold]"));
  var radios = Array.prototype.slice.call(document.querySelectorAll("input[data-preset-radio]"));
  if (!inputs.length || !radios.length) {
    return;
  }
  // 利用者が編集した入力は、厳しさ設定を変えても上書きしない。
  var edited = {};
  inputs.forEach(function (input) {
    var key = input.getAttribute("data-stage");
    if (!key) {
      return;
    }
    input.addEventListener("input", function () {
      edited[key] = true;
    });
  });
  radios.forEach(function (radio) {
    radio.addEventListener("change", function () {
      if (!radio.checked) {
        return;
      }
      var factor = Number(radio.getAttribute("data-multiplier"));
      if (!Number.isFinite(factor) || factor <= 0) {
        return;
      }
      inputs.forEach(function (input) {
        var key = input.getAttribute("data-stage");
        var base = Number(input.getAttribute("data-base"));
        if (key && Number.isFinite(base) && base >= 0 && !edited[key]) {
          input.value = String(Math.round(base * factor * 100) / 100);
        }
      });
    });
  });
})();

// 警告ページ：処置を選ぶフォーム（追加・1 件ごとの編集）では、選んだ処置に必要な権限がないときは
// 送信ボタンを押せないようにする（サーバー側でも同じ権限を確かめる。ここは押したあとに
// 拒否されるのを避けるための表示）。初期表示の `disabled` はサーバー側で正しく出している。
// 編集フォームは今の処置が未許可でも入力欄とセレクトを有効にして、権限のある処置へ
// 変更（ダウングレード等）できるようにする。未許可の処置は `<option>` で無効にしているため、
// 初期状態（今の処置＝未許可）ではセレクトが有効でも送信ボタンは無効になる。
(function () {
  "use strict";

  document.querySelectorAll("form[data-warn-action-form]").forEach(function (form) {
    var select = form.querySelector("select[data-warn-action]");
    var button = form.querySelector("button[data-warn-submit]");
    if (!select || !button) {
      return;
    }
    var verb = form.getAttribute("data-warn-verb") || "保存";
    function sync() {
      var option = select.options[select.selectedIndex];
      var allowed = !select.disabled && !!option && option.getAttribute("data-allowed") === "1";
      button.disabled = !allowed;
      button.setAttribute("title", allowed ? "" : "この処置に必要な権限がないため、" + verb + "できません。");
    }
    select.addEventListener("change", sync);
    sync();
  });
})();

// 統計ページ：テンプレートの data-bar-* を検証・範囲クランプしてから CSSOM で反映する
// （CSP でインライン style 属性を使わないため）。対象が無いページでは何もしない。
(function () {
  "use strict";

  function finiteNumber(raw) {
    if (raw === null || raw === undefined || raw === "") {
      return null;
    }
    var parsed = Number(raw);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function percent(raw) {
    var value = finiteNumber(raw);
    if (value === null) {
      return null;
    }
    return Math.min(100, Math.max(0, value));
  }

  function applyPercent(attribute, prop) {
    document.querySelectorAll("[" + attribute + "]").forEach(function (element) {
      var value = percent(element.getAttribute(attribute));
      if (value !== null) {
        element.style[prop] = value + "%";
      }
    });
  }

  applyPercent("data-bar-width", "width");
  applyPercent("data-bar-height", "height");
  applyPercent("data-bar-left", "left");

  document.querySelectorAll("[data-chart-min-width]").forEach(function (element) {
    var value = finiteNumber(element.getAttribute("data-chart-min-width"));
    if (value !== null && value >= 0) {
      element.style.minWidth = value + "px";
    }
  });
})();
