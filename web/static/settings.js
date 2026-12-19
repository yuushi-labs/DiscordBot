// 設定ページの入力補助（厳しさ設定のしきい値連動・警告ルールの処置別の可否）。
(function () {
  "use strict";

  // 厳しさ設定を変えたら、しきい値を設定の倍率に合わせて切り替える
  // （標準の値を基準に、ゆるめ=1.5倍・厳格=0.65倍。基準の値と倍率はテンプレートが
  // `data-base` / `data-multiplier` で渡す。数値を JS 側にも書くとサーバーの定義とずれる）。
  // サーバー側も、この JS が届かない送信では同じ規則でしきい値をそろえる。
  (function () {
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
  (function () {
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
})();
