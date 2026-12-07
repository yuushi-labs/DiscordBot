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
