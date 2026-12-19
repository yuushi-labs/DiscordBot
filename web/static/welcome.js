// ウェルカムページ：入力に合わせて Discord 風プレビューを更新する（外部ライブラリなし）。
(function () {
  "use strict";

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
    count: "128"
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
