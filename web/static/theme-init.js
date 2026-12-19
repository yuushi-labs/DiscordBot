// 保存済みのテーマを描画前に適用する（読み込み時の白いフラッシュを防ぐ）。
// 未保存（auto）のときは端末の light / dark 設定にそのまま従う。
// <head> 内で defer なしの同期読み込みにして、style.css の適用前に実行する。
// 保存キーは `moriq-theme`（旧 `pickle-theme` は読み取り時に移行する）。
(function () {
  "use strict";
  var root = document.documentElement;
  var saved = null;
  try {
    saved = localStorage.getItem("moriq-theme");
    if (saved === null) {
      saved = localStorage.getItem("pickle-theme");
      if (saved === "dark" || saved === "light") {
        localStorage.setItem("moriq-theme", saved);
      }
      localStorage.removeItem("pickle-theme");
    }
  } catch (error) {
    saved = null;
  }
  if (saved === "dark" || saved === "light") {
    root.setAttribute("data-theme", saved);
  }
  var meta = document.querySelector("meta[data-theme-color]");
  var dark =
    saved === "dark" ||
    (saved !== "light" && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  if (meta) {
    meta.setAttribute("content", dark ? "#17140f" : "#f5f2ec");
  }
})();
