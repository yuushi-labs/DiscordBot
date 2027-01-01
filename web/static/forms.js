// フォームの補助（確認ダイアログ・未保存警告・フィールド単位のエラー・共有リンクのコピー）。
(function () {
  "use strict";

  // 破壊的操作の確認は共通の <dialog> で行う（<dialog> が使えない環境だけ window.confirm に落とす）。
  (function () {
    var dialog = document.querySelector("[data-confirm-dialog]");
    var titleNode = dialog ? dialog.querySelector("#confirm-title") : null;
    var messageNode = dialog ? dialog.querySelector("[data-confirm-message]") : null;
    var targetNode = dialog ? dialog.querySelector("[data-confirm-target]") : null;
    var okButton = dialog ? dialog.querySelector("[data-confirm-ok]") : null;
    var cancelButton = dialog ? dialog.querySelector("[data-confirm-cancel]") : null;
    // 部分ナビゲーションでこのファイルが再実行されても、ダイアログの状態と
    // リスナーを共有する（ナビの先読み差し替え後も確認ダイアログが 1 回だけ動く）。
    var state = dialog
      ? dialog.confirmState || (dialog.confirmState = { pending: null, opener: null, bound: false })
      : { pending: null, opener: null, bound: false };

    function legacyConfirm(fallback) {
      if (typeof window.confirm !== "function") {
        return false;
      }
      return window.confirm(fallback);
    }

    function close() {
      if (dialog && dialog.open) {
        dialog.close();
      }
      state.pending = null;
    }

    function targetSummary(form) {
      var explicit = form.getAttribute("data-confirm-target");
      if (explicit) {
        return explicit;
      }
      var card = form.closest(".card, section");
      var heading = card ? card.querySelector("h2, h3, h4") : null;
      return heading ? "対象: " + heading.textContent.trim() : "";
    }

    // 権限昇格につながる項目だけ確認する（通常の設定保存は確認なしで進める）。
    function sensitiveChanged(form) {
      var selector = form.getAttribute("data-confirm-sensitive");
      if (!selector) {
        return true;
      }
      var nodes = form.querySelectorAll(selector);
      for (var i = 0; i < nodes.length; i += 1) {
        var node = nodes[i];
        if (node.tagName === "SELECT") {
          // single/multiple とも defaultValue は無い。初期選択（defaultSelected）と比べる。
          for (var j = 0; j < node.options.length; j += 1) {
            if (node.options[j].selected !== node.options[j].defaultSelected) {
              return true;
            }
          }
        } else if (node.type === "checkbox" || node.type === "radio") {
          if (node.checked !== node.defaultChecked) {
            return true;
          }
        } else if (node.value !== node.defaultValue) {
          return true;
        }
      }
      return false;
    }

    function ask(form, submitter) {
      if (!sensitiveChanged(form)) {
        return true;
      }
      if (!dialog || typeof dialog.showModal !== "function") {
        // <dialog> が使えない環境でも、破壊的操作は必ず確認する。
        var fallback = (form.getAttribute("data-confirm") || "この内容で実行しますか？") + "\n" + targetSummary(form);
        return legacyConfirm(fallback);
      }
      state.prompt = null;
      if (titleNode) {
        titleNode.textContent = "実行しますか？";
      }
      state.pending = { form: form, submitter: submitter };
      state.opener = submitter || form.querySelector('button[type="submit"]');
      if (messageNode) {
        messageNode.textContent = form.getAttribute("data-confirm") || "この内容で実行しますか？";
      }
      if (targetNode) {
        var targetText = targetSummary(form);
        targetNode.textContent = targetText;
        targetNode.hidden = !targetText;
      }
      var danger = form.hasAttribute("data-confirm-danger") || /delete/.test(form.getAttribute("action") || "");
      if (okButton) {
        okButton.textContent = danger ? "削除する" : "実行する";
        okButton.className = danger ? "button button-danger" : "button button-primary";
      }
      dialog.showModal();
      if (cancelButton) {
        cancelButton.focus();
      }
      return false;
    }

    document.querySelectorAll("form[data-confirm]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        if (form.dataset.confirmed === "1") {
          delete form.dataset.confirmed;
          return;
        }
        event.preventDefault();
        if (ask(form, event.submitter) === true) {
          form.dataset.confirmed = "1";
          form.requestSubmit(event.submitter);
        }
      });
    });

    // ページ移動（未保存の変更があるときの確認）など、フォーム送信以外からも同じダイアログを使う。
    // OK で true、キャンセル / Esc で false を返す Promise。
    window.__moriqConfirm = function (message, options) {
      options = options || {};
      if (!dialog || typeof dialog.showModal !== "function") {
        return Promise.resolve(legacyConfirm(message || "実行しますか？"));
      }
      if (state.prompt) {
        var previous = state.prompt;
        state.prompt = null;
        previous(false);
      }
      state.pending = null;
      if (titleNode) {
        titleNode.textContent = options.title || "実行しますか？";
      }
      if (messageNode) {
        messageNode.textContent = message || "実行しますか？";
      }
      if (targetNode) {
        targetNode.textContent = options.target || "";
        targetNode.hidden = !options.target;
      }
      if (okButton) {
        okButton.textContent = options.okLabel || "続ける";
        okButton.className = "button button-primary";
      }
      if (cancelButton) {
        cancelButton.textContent = options.cancelLabel || "キャンセル";
      }
      if (dialog.open) {
        dialog.close();
      }
      return new Promise(function (resolve) {
        state.prompt = resolve;
        dialog.showModal();
        if (cancelButton) {
          cancelButton.focus();
        }
      });
    };

    if (state.bound) {
      return;
    }
    state.bound = true;
    if (okButton) {
      okButton.addEventListener("click", function () {
        if (state.prompt) {
          var resolve = state.prompt;
          state.prompt = null;
          dialog.close();
          resolve(true);
          return;
        }
        if (!state.pending) {
          close();
          return;
        }
        var form = state.pending.form;
        var submitter = state.pending.submitter;
        close();
        form.dataset.confirmed = "1";
        if (form.requestSubmit) {
          form.requestSubmit(submitter);
        } else {
          form.submit();
        }
      });
    }
    if (cancelButton) {
      cancelButton.addEventListener("click", function () {
        if (state.prompt) {
          var resolve = state.prompt;
          state.prompt = null;
          dialog.close();
          resolve(false);
          return;
        }
        close();
        if (state.opener) {
          state.opener.focus();
        }
      });
    }
    if (dialog) {
      dialog.addEventListener("cancel", function () {
        if (state.prompt) {
          var resolve = state.prompt;
          state.prompt = null;
          resolve(false);
        }
        state.pending = null;
      });
    }
  })();

  // 未保存の変更の表示と離脱警告（共有リスナーで切り離されたフォームの警告残りを防ぐ）、送信ボタンの二重押し防止。
  // 送信の二重押し防止は未保存追跡の無いフォーム（検索・解除ボタンなど）にも共通でかける。
  function submitButtons(form) {
    return Array.prototype.slice.call(form.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]'));
  }

  // 送信済みのフォームのボタンを無効にする。すでに無効化中のフォームなら false（2 回目の送信を止める）。
  function lockSubmit(form, submitter) {
    if (form.dataset.submitting === "1") {
      return false;
    }
    var buttons = submitButtons(form);
    var primary = submitter || null;
    if (!primary) {
      // Enter による暗黙送信などで submitter が取れないときは、最初の有効な送信ボタンを押された扱いにする。
      for (var i = 0; i < buttons.length; i += 1) {
        if (!buttons[i].disabled) {
          primary = buttons[i];
          break;
        }
      }
    }
    // 送信ボタンが無いフォームでも、form の印で 2 回目の submit を止める。
    form.dataset.submitting = "1";
    buttons.forEach(function (button) {
      // もともと無効（権限が無い等）のボタンは触らない。戻すときも自分で無効にしたものだけを戻す。
      if (button.disabled || button.dataset.submitting === "1") {
        return;
      }
      button.dataset.submitting = "1";
      if (button === primary && form.hasAttribute("data-dirty-form")) {
        if (button.tagName === "INPUT") {
          button.dataset.submittingLabel = button.value;
          button.value = "保存しています…";
        } else {
          button.dataset.submittingLabel = button.textContent;
          button.textContent = "保存しています…";
        }
      }
      button.disabled = true;
    });
    return true;
  }

  // ブラウザの「戻る」（bfcache から復元されたときも pageshow が飛ぶ）で、無効にしたボタンと文言を必ず元へ戻す。
  function unlockSubmit(root) {
    var scope = root || document;
    scope.querySelectorAll('[data-submitting="1"]').forEach(function (node) {
      if (node.tagName === "FORM") {
        delete node.dataset.submitting;
        return;
      }
      node.disabled = false;
      var label = node.dataset.submittingLabel;
      if (label !== undefined && label !== null) {
        if (node.tagName === "INPUT") {
          node.value = label;
        } else {
          node.textContent = label;
        }
        delete node.dataset.submittingLabel;
      }
      delete node.dataset.submitting;
    });
  }
  if (!window.__moriqSubmitRestoreBound) {
    window.__moriqSubmitRestoreBound = true;
    window.addEventListener("pageshow", function () {
      unlockSubmit(document);
    });
  }

  if (!window.__moriqBeforeUnloadBound) {
    window.__moriqBeforeUnloadBound = true;
    window.addEventListener("beforeunload", function (event) {
      if (document.querySelector('form[data-dirty-form][data-dirty="1"]')) {
        event.preventDefault();
        event.returnValue = "";
      }
    });
  }
  document.querySelectorAll("form[data-dirty-form]").forEach(function (form) {
    if (form.dataset.dirtyBound === "1") {
      return;
    }
    form.dataset.dirtyBound = "1";
    var indicator = form.querySelector("[data-dirty-indicator]");
    function markDirty() {
      if (form.dataset.dirty === "1") {
        return;
      }
      form.dataset.dirty = "1";
      if (indicator) {
        indicator.hidden = false;
      }
    }
    function isSearchOnly(target) {
      return !!(target && target.matches && target.matches("[data-multi-search]"));
    }
    form.addEventListener("input", function (event) {
      if (!isSearchOnly(event.target)) {
        markDirty();
      }
    });
    form.addEventListener("change", function (event) {
      if (!isSearchOnly(event.target)) {
        markDirty();
      }
    });
    form.addEventListener("submit", function (event) {
      if (event.defaultPrevented) {
        return;
      }
      if (!lockSubmit(form, event.submitter || null)) {
        event.preventDefault();
        return;
      }
      delete form.dataset.dirty;
      if (indicator) {
        indicator.hidden = true;
      }
    });
  });

  // 未保存の変更を追跡しないフォーム（検索フォーム・誤検知解除など）の二重送信も同様に止める。
  // 確認ダイアログ付きのフォームは 1 回目の submit が preventDefault されるので、ここでは何もしない（OK 後の再送信で止める）。
  document.querySelectorAll("form:not([data-dirty-form])").forEach(function (form) {
    if (form.dataset.submitBound === "1") {
      return;
    }
    form.dataset.submitBound = "1";
    form.addEventListener("submit", function (event) {
      if (event.defaultPrevented) {
        return;
      }
      if (!lockSubmit(form, event.submitter || null)) {
        event.preventDefault();
      }
    });
  });

  // 入力エラーの表示（フィールド単位）。折りたたみの中なら開き、その項目へフォーカスする。
  (function () {
    function messageFor(input) {
      if (input.validity && input.validity.valueMissing) {
        return "この項目は必須です。";
      }
      if (input.validity && (input.validity.rangeUnderflow || input.validity.rangeOverflow || input.validity.stepMismatch)) {
        return "入力できる値の範囲を確認してください。";
      }
      if (input.validity && input.validity.patternMismatch) {
        return "入力できる形式と違います。";
      }
      return "入力内容を確認してください。";
    }

    function mark(input) {
      if (!input || !input.setAttribute) {
        return;
      }
      input.setAttribute("aria-invalid", "true");
      var holder = input.closest(".field") || input.parentElement;
      if (!holder) {
        return;
      }
      var error = holder.querySelector(".field-error");
      if (!error) {
        error = document.createElement("span");
        error.className = "field-error";
        holder.appendChild(error);
      }
      error.textContent = messageFor(input);
      if (input.id) {
        error.id = input.id + "-error";
        input.setAttribute("aria-describedby", error.id);
      }
    }

    function clear(input) {
      if (!input || !input.removeAttribute) {
        return;
      }
      input.removeAttribute("aria-invalid");
      var holder = input.closest(".field") || input.parentElement;
      var error = holder ? holder.querySelector(".field-error") : null;
      if (error) {
        error.remove();
      }
    }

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
          mark(event.target);
        },
        true
      );
      form.addEventListener("input", function (event) {
        if (event.target && event.target.getAttribute && event.target.getAttribute("aria-invalid")) {
          clear(event.target);
        }
      });
      form.addEventListener("change", function (event) {
        if (event.target && event.target.getAttribute && event.target.getAttribute("aria-invalid")) {
          clear(event.target);
        }
      });
    });

    // サーバーが返したフィールド単位のエラー（aria-invalid）へフォーカスする。
    // 複数選択は <details> 自体に aria-invalid が付くため、中のフォーカス可能な要素へ移す。
    var invalid = document.querySelector('[aria-invalid="true"]');
    if (invalid) {
      var details = invalid.closest("details");
      if (details) {
        details.open = true;
      }
      var focusTarget = invalid;
      var focusable = invalid.matches("input, select, textarea, button, a[href], summary, [tabindex]");
      if (!focusable) {
        focusTarget =
          invalid.querySelector('summary, input:not([disabled]), select:not([disabled]), textarea:not([disabled]), button:not([disabled]), a[href], [tabindex]') ||
          invalid;
        if (focusTarget === invalid) {
          invalid.setAttribute("tabindex", "-1");
        }
      }
      focusTarget.focus({ preventScroll: false });
      return;
    }
    var firstAlert = document.querySelector(".alert-error, .alert-ok");
    if (firstAlert) {
      firstAlert.setAttribute("tabindex", "-1");
      firstAlert.focus({ preventScroll: true });
    }
  })();

  // 長いフォームの上部にある「保存」ボタン（ページ内の保存バーへ移動する）。
  document.querySelectorAll("[data-scroll-save]").forEach(function (button) {
    button.addEventListener("click", function () {
      var target = document.querySelector(button.getAttribute("data-scroll-save") || ".sticky-actions");
      if (!target) {
        return;
      }
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      var submit = target.querySelector('button[type="submit"]');
      if (submit) {
        submit.focus();
      }
    });
  });

  // パネルの共有 URL や Discord のコマンドをコピーする。
  document.querySelectorAll("[data-copy-link], [data-copy-text]").forEach(function (button) {
    button.addEventListener("click", function () {
      var text = button.getAttribute("data-copy-text");
      var value = text || button.getAttribute("data-copy-link") || window.location.href;
      var status = button.parentElement ? button.parentElement.querySelector("[data-copy-status]") : null;
      function done(ok) {
        if (status) {
          var what = text ? "コマンド" : "リンク";
          status.textContent = ok ? what + "をコピーしました。" : "コピーできませんでした。" + what + "を選択してコピーしてください。";
        }
      }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(value).then(
          function () {
            done(true);
          },
          function () {
            done(false);
          }
        );
        return;
      }
      var area = document.createElement("textarea");
      area.value = value;
      area.setAttribute("readonly", "readonly");
      area.style.position = "absolute";
      area.style.left = "-9999px";
      document.body.appendChild(area);
      area.select();
      var ok = false;
      try {
        ok = document.execCommand("copy");
      } catch (error) {
        ok = false;
      }
      document.body.removeChild(area);
      done(ok);
    });
  });
})();

// 複数選択（検索・選択件数・すべて解除）。
(function () {
  "use strict";
  document.querySelectorAll("[data-multi-select]").forEach(function (box) {
    var options = Array.prototype.slice.call(box.querySelectorAll("[data-multi-option]"));
    var inputs = options
      .map(function (option) {
        return option.querySelector('input[type="checkbox"]');
      })
      .filter(Boolean);
    var search = box.querySelector("[data-multi-search]");
    var clear = box.querySelector("[data-multi-clear]");
    var empty = box.querySelector("[data-multi-empty]");
    var counts = Array.prototype.slice.call(box.querySelectorAll("[data-multi-count]"));

    function syncCount() {
      var selected = inputs.filter(function (input) {
        return input.checked;
      }).length;
      counts.forEach(function (node) {
        node.textContent = String(selected);
      });
    }

    function filter() {
      var needle = search ? search.value.trim().toLowerCase() : "";
      var shown = 0;
      options.forEach(function (option) {
        var label = (option.getAttribute("data-label") || "") + " " + option.textContent.toLowerCase();
        var match = !needle || label.indexOf(needle) !== -1;
        option.hidden = !match;
        if (match) {
          shown += 1;
        }
      });
      if (empty) {
        empty.hidden = shown !== 0;
      }
    }

    inputs.forEach(function (input) {
      input.addEventListener("change", syncCount);
    });
    if (search) {
      search.addEventListener("input", filter);
    }
    if (clear) {
      var clearArmed = false;
      var clearTimer = null;
      var clearLabel = clear.textContent;
      clear.addEventListener("click", function () {
        if (!clearArmed) {
          // 誤タップで選択が消えないよう、2 回押しで解除する（window.confirm は使わない）。
          clearArmed = true;
          clear.textContent = "もう一度押すと解除";
          clearTimer = window.setTimeout(function () {
            clearArmed = false;
            clear.textContent = clearLabel;
          }, 3000);
          return;
        }
        window.clearTimeout(clearTimer);
        clearArmed = false;
        clear.textContent = clearLabel;
        inputs.forEach(function (input) {
          if (!input.checked) {
            return;
          }
          input.checked = false;
          // 未保存表示・離脱警告・件数更新を、利用者の操作と同じ経路で反映する。
          input.dispatchEvent(new Event("change", { bubbles: true }));
        });
        syncCount();
        filter();
      });
    }
    syncCount();
    filter();
  });
})();
