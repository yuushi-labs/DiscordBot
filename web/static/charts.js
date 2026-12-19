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
