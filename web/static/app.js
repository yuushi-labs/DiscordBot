// 画面のテーマ（ライト / ダーク）切り替え。
// 未保存のときは OS の設定（prefers-color-scheme）に従い、ボタンを押すと保存する。
(function () {
  "use strict";

  var STORAGE_KEY = "pickle-theme";
  var root = document.documentElement;
  var button = document.querySelector("[data-theme-toggle]");
  var icon = document.querySelector("[data-theme-toggle-icon]");
  var label = document.querySelector("[data-theme-toggle-label]");
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function saved() {
    try {
      var value = localStorage.getItem(STORAGE_KEY);
      return value === "dark" || value === "light" ? value : null;
    } catch (error) {
      return null;
    }
  }

  function effective() {
    var explicit = root.getAttribute("data-theme");
    if (explicit === "dark" || explicit === "light") {
      return explicit;
    }
    return media && media.matches ? "dark" : "light";
  }

  function render() {
    var current = effective();
    if (icon) {
      icon.textContent = current === "dark" ? "☀️" : "🌙";
    }
    if (label) {
      label.textContent = current === "dark" ? "ライト" : "ダーク";
    }
    if (button) {
      button.setAttribute("aria-pressed", current === "dark" ? "true" : "false");
    }
  }

  if (button) {
    button.addEventListener("click", function () {
      var next = effective() === "dark" ? "light" : "dark";
      root.setAttribute("data-theme", next);
      try {
        localStorage.setItem(STORAGE_KEY, next);
      } catch (error) {
        /* 保存できない場合はこのページだけ切り替える */
      }
      render();
    });
  }

  if (media) {
    var onChange = function () {
      // 明示的に選んでいないときだけ、OS の切り替えに追従する。
      if (!saved()) {
        render();
      }
    };
    if (media.addEventListener) {
      media.addEventListener("change", onChange);
    } else if (media.addListener) {
      media.addListener(onChange);
    }
  }

  render();
})();

// 誤操作防止の確認ダイアログと、ウェルカムのライブプレビュー（外部ライブラリなし）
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

// 未保存の変更があるときの離脱警告と、送信ボタンの二重押し防止
(function () {
  "use strict";

  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    var dirty = false;
    form.addEventListener("input", function () {
      dirty = true;
    });
    form.addEventListener("change", function () {
      dirty = true;
    });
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
    });
    window.addEventListener("beforeunload", function (event) {
      if (dirty) {
        event.preventDefault();
        event.returnValue = "";
      }
    });
  });
})();
