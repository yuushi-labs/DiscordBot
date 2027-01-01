---
name: ux-audit-heuristics
description: Moriq（Web ダッシュボード＋Discord コマンド）の 1 画面・1 導線を、Path-First 手順 → Nielsen の 10 ヒューリスティック → Shneiderman の 8 黄金律 → WCAG 2.2 AA の要点（2.4.11 フォーカス非隠蔽・2.5.8 タップ領域 24×24・3.3.8 認証・コントラスト 4.5:1 / 3:1）→ Web の 6 状態（Loading / Empty / Error / Refused / Saving / Busy）で監査し、P0〜P3 の台帳にまとめる統合スキル。moriq-uiux-evaluation（1,000 点の網羅評価）や moriq-usability-eval（シナリオ実測）の前段・単画面レビューに使う。finding には file:line と根拠の種類（ソース / 実描画 / 未確認）を必ず付ける。
metadata:
  repository: "yuushi-labs/DiscordBot"
  adapted-from:
    - "https://github.com/Kaivian/ui-ux-agent-skills (ux-audit-heuristics, MIT, Copyright (c) 2026 Kaivian)"
    - "https://github.com/mthines/agent-skills (skills/design/ux, MIT, Copyright (c) 2026 Mads Thines)"
    - "https://github.com/oleg-koval/agent-skills (ux-ui-audit-loop, MIT, Copyright (c) 2026 Oleg Koval)"
  pairs-with: "moriq-uiux-evaluation, moriq-usability-eval, accessibility-review, web-design-guidelines, discord-ui-design"
triggers:
  - ux-audit
  - ヒューリスティック
  - nielsen
  - shneiderman
  - path-first
  - wcag
  - 監査
  - レポート
---

# UX ヒューリスティック監査（Moriq 統合版）

1 つの画面・導線・コマンドを、**ユーザーの道筋（Path-First）→ 原則（Nielsen / Shneiderman）→ アクセシビリティ（WCAG 2.2 AA）→ 状態（6 状態）** の順で点検し、
証拠付きの **P0〜P3 台帳** に落とす。網羅採点（`moriq-uiux-evaluation` / `moriq-usability-eval`）の下書きや、PR 前の単画面レビューに使う。

**根拠の原則:** 読んだコードと測った値だけを書く。コードで証明できないことは「未確認」と明記し、確認方法を書く。
既存の良い点（壊さないもの）も短く残す。見た目の好みは欠陥にしない。

## 0. 手順（順番どおり）

1. **対象と仕事を決める** — 対象の画面・コマンドと、ユーザーが達成したいことを 1 文で書く（例: 「管理者がスマホから警告ルールを 1 つ追加して保存する」）。
2. **Path-First（下の 1）** — 入口から成功後の次の一歩までコードを歩き、各操作のハンドラが画面の約束どおり動くかを照合する。
3. **原則チェック（下の 2・3）** — Nielsen 10 と Shneiderman 8 を、タスクに効くものだけ当てる。
4. **WCAG 2.2 AA の要点（下の 4）** — 色は実際のトークン値から計算し、フォーカス・タップ領域・認証を確認する。
5. **状態チェック（下の 5・6）** — Web は 6 状態、Discord は `discord-ui-design` の 6 状態。
6. **台帳化（下の 7）** — 重複を 1 件にまとめ、重大度 P0〜P3 と `file:line`・根拠・影響・修正案・規模を付ける。
7. **報告（下の 8）** — 影響の大きい順に最大 10 件。良かった点と、再確認の手順も書く。

## 1. Path-First（まず道筋、次にチェックリスト）

- 画面の仕事と、主タスクをそれぞれ 1 文で書く。
- 入口 → 操作 → 成功 → 次の一歩まで、**実際のルート・ハンドラ・状態変化のコードを読んで**歩く。
- 画面上のボタン・リンク・ラベルの約束と、ハンドラが本当にすることを 1 つずつ比べる（ラベルと逆のことをする・行き止まり・死んだリンクがないか）。
- 空・読み込み中・古い表示・エラー・初回の 5 状況を通す。
- 成功後に「次にやること」が実際にできるか（リンク先・コマンドが存在するか）を確認する。
- 動くもの・良い作りは残す（レポートの「良い点」へ）。

## 2. Nielsen の 10 ヒューリスティック（Moriq の見方）

| # | 原則 | Moriq で見る場所 |
| --- | --- | --- |
| 1 | システム状態の可視化 | 保存中・成功・失敗の表示、`aria-live`、`data-submitting`、Discord の `defer` → `followup`、`ステータスが古い` の明示 |
| 2 | 実世界との一致 | 内部名（権限名・引数名・ID）を出さない。`/setup`・「管理設定」など利用者の言葉と画面名を一致 |
| 3 | ユーザーの自由と制御 | 取り消し・戻る・キャンセル、やり直し、編集の破棄、`/help` からの復帰 |
| 4 | 一貫性と標準 | 同じ操作の色・文言・配置（破壊的は赤＋右）、Discord と Web の用語統一、`ctx.send` と `ephemeral` の統一 |
| 5 | エラーを防ぐ | 破壊的操作の確認と対象・件数の明記、入力制約（`min`/`max`/`pattern`）、二重送信の防止 |
| 6 | 記憶より認識 | 選択肢を出して選ばせる（ロール・チャンネル一覧）、現在地（`aria-current`、パンくず）、例示 |
| 7 | 柔軟性と効率 | 検索・絞り込み・ページ送り・ショートカット、既定値の賢さ、コマンドと Web の相互移動 |
| 8 | 美しく最小限 | 主ボタン 1 つ、情報過多の Embed、重複した同じ行き先の CTA を置かない |
| 9 | エラーから回復する手助け | 何が起きたか＋どうすればよいか＋原因（日本語）。入力保持（CSRF 再送・Modal 再入力不要）、具体例 |
| 10 | ヘルプと文書 | `/help` の網羅性と検索性、空状態の次アクション、用語集・ヒント、Discord から Web への導線 |

## 3. Shneiderman の 8 黄金律（Moriq への当てはめ）

1. **一貫性を保つ** — 同じ意味の操作は同じ色・言葉・位置。エラー返信の公開範囲（ephemeral）もそろえる。
2. **頻繁な操作にショートカットを** — `/help` のキーワード検索、autocomplete、Web の検索・区画切替、`.!` プレフィックス。
3. **有益なフィードバックを与える** — 変更前→変更後を示す（「OFF → ON」）、完了したことを目に見える形で残す。
4. **完了の合図がある対話** — 手順もの（`/setup` ウィザード、セットアップ画面）は現在ステップ・残り・完了を明示。
5. **エラーを避ける設計** — 誤タップしやすい並び・確認なしの破壊的操作・緩すぎる検証・曖昧なラベルをなくす。
6. **取り消しを簡単に** — 「元に戻す」手段（解除コマンド・再設定・バックアップ）を結果と同じ場所に書く。
7. **操作の主導権をユーザーに** — 意図しない画面遷移・勝手な送信・強制モーダルをしない。`details` は閉じた状態を既定に。
8. **記憶負荷を減らす** — ID の手打ちより選択。長い番号はコピーできる形（コード表記）に。入力例をその場に置く。

## 4. WCAG 2.2 AA の要点（Web）

| 基準 | 合格ライン | 確認方法 |
| --- | --- | --- |
| 1.4.3 コントラスト（文字） | 通常文字 **4.5:1** 以上、大きい文字（18pt 以上 / 太字 14pt 以上）**3:1** 以上。ライト・ダーク両方 | CSS 変数の hex を相対輝度式で計算。直書き色も対象。実描画なら computed style |
| 1.4.11 非テキストのコントラスト | 入力枠・フォーカスリング・アイコン・選択中の印は **3:1** 以上。**枠は両側の色（外側の背景と内側の背景）に対して**確認 | 例: ダークの `--field-line #6f6656` は `--input-bg #1b1813` に 3.13、`--surface #211d17` に 2.96 |
| 2.4.7 フォーカスの可視化 | すべての操作要素に `:focus-visible` の見える印 | `style.css` の共通 `:focus-visible` と個別上書きを確認 |
| 2.4.11 フォーカス非隠蔽（最小） | キーボードでフォーカスした要素が、固定ヘッダ・sticky バー・`<dialog>` に**完全に隠れない** | 上下の sticky（`.topbar`・`.sticky-actions`）とスクロール anchor を確認 |
| 2.5.8 ターゲットサイズ（最小） | 操作要素は **24×24 CSS px** 以上（44×44 推奨） | 例外を先に確認: インライン文中のリンク／24px 円が他の的と重ならない間隔／同じ動作の別の 24px 以上の的がある／ブラウザ既定の部品／本質的に小さい表現。例外に当たらなければ違反 |
| 3.3.8 アクセシブルな認証（最小） | ログインで記憶・計算・パズルを要求しない。**パスワードマネージャーの貼り付け可**（`paste` 禁止・自動入力禁止・パズルなし） | `login.html` と `web/routes/auth.py`、入力の `autocomplete` |
| 1.4.10 リフロー | 320 CSS px で横スクロールなし（表は自前のラッパー内スクロール可） | 実描画で `scrollWidth > clientWidth` を比較 |
| 1.3.1 / 4.1.2 構造と名前 | ランドマーク、`th scope`、`label`／`aria-label`、`aria-expanded`／`aria-current`／`aria-pressed` | テンプレートを読む＋可能ならアクセシビリティツリー |
| 2.4.1 / 2.4.3 | スキップリンク、論理的なフォーカス順 | `base.html` の `skip-link` と DOM 順 |
| 2.2.2 / 動き | 動きは `prefers-reduced-motion` で抑制 | `style.css` の media query |

追加で 1.4.12 テキスト間隔（高さ 1.5 倍など）で崩れないこと、2.5.5（AAA）44px は推奨として別枠で扱う。

## 5. Web ダッシュボードの 6 状態

各画面・各フォームについて、6 状態のどれが実装されているかを点検する。

| 状態 | 問い | 合格の目安（Moriq の実装箇所） |
| --- | --- | --- |
| **Loading** | 待っている間、何が起きているか分かるか | ボタンの送信中表示・`aria-busy`、サーバー描画なら二重送信防止（`forms.js` の `data-submitting`） |
| **Empty** | 0 件でも次に何をすべきか分かるか | `.card.empty`＋見出し＋説明＋次アクションのリンク／コマンド（例: `overview.html` の未導入・未セットアップ） |
| **Error** | 何が起きたか・どう直すか・入力は残るか | 赤の `alert alert-error`（`role="alert"`）、フィールド単位は `aria-invalid`＋`aria-describedby`、CSRF 再送フォーム（`error.html` の `csrf_retry`） |
| **Refused** | 権限不足・ログイン切れが区別でき、次の一手があるか | 403/セッション切れの専用ページ（`error.html`、`login_required`、`retry_after`）。「管理者に頼む」「ログインし直す」の具体策 |
| **Saving** | 保存中と保存済みが区別できるか、二度押しで二重保存しないか | `data-submitting` でボタン無効化、成功後のフラッシュ（`role="status"`）、未保存変更の警告（`data-dirty-form`） |
| **Busy** | 長い処理・大量データで固まらず、進捗か結果が分かるか | 検索・ページ送りの応答、処理中表示、結果件数（`aria-live`）、タイムアウト時の案内 |
| （Stale） | 表示が古い可能性を伝えているか | 概要の「状態が古い」、削除済み対象への操作結果の再表示 |

## 6. Discord 側の 6 状態

Discord のメッセージ・永続 View は `discord-ui-design` の表（Ready / Working / Success / Failure / Stale / Disabled）で点検する。
監査では「`defer` があるか」「結果でボタンを外したか」「二重押し・終了済みのときの返し方」「押せない理由を文で書いているか」を確認する。

## 7. 台帳フォーマットと重大度

1 回の監査に 1 つの台帳。ID は `UX-01` から固定で振る。

```text
ID: UX-01
重大度: P0 | P1 | P2 | P3
対象: Web / Discord / 共通
場所: file:line（複数可）
根拠: ソース読解 / 実描画（条件: viewport・テーマ・状態） / 実測値（コントラスト比など） / 未確認
問題: 起きていること（1〜2 文）
ユーザー影響: 誰が・どの場面で・どう困るか
修正案: 最小で確実な変更（必要ならコード片）
規模: S（〜20 行）/ M（〜100 行）/ L（構造変更）
再確認: 直ったことを示す再現手順か確認項目
状態: open | fixed | accepted | blocked | not-reproduced
```

**重大度の目安（Moriq 共通）**

- **P0（致命的）**: 主タスクが完了できない・データ消失・誤爆・重大な情報露出・鍵盤操作で完全に詰まる。マージ前に直す。
- **P1（高）**: 日常操作で迷う・詰まる・モバイルで崩れる・WCAG AA の明確な違反（コントラスト 4.5:1 未満、24px 未満で例外なし等）・エラーから戻れない。
- **P2（中）**: 効率・一貫性・フィードバック・文言の目立つ弱点（同じ操作の表示範囲がまちまち、曖昧なボタン名、状態表示の不足）。
- **P3（低）**: 磨き込み（微妙な余白・語の揺れ・絵文字の統一）。

**まとめ方のルール**

- 同じ原因の症状は 1 件にまとめる。主タスクへの影響が大きい順に並べ、細部の指摘で本物の欠陥を押し出さない。最大 10 件。
- 未確認のことは未確認と書き、確認方法（例: 「375×812 で開き、フォーカス順を Tab で確認」）を添える。
- 既存の評価レポート（`docs/UI_UX_EVALUATION.md` / `docs/USABILITY_EVALUATION.md`）と重なるものは `関連: C3-01` のように ID を添える。

## 8. 出力テンプレート

```markdown
## 監査サマリー
- 対象: （画面・コマンド・コミット SHA）
- 主タスク: （1 文）／結果: 完了できる / 途中で詰まる
- P0: n 件 / P1: n 件 / P2: n 件 / P3: n 件
- 確認方法: ソース（file:line）・実描画（viewport / テーマ）・未確認の区別

## 良い点（残すもの）
- …

## 台帳（影響の大きい順）
| ID | 重大度 | 対象 | 場所 | 問題 | ユーザー影響 | 修正案 | 規模 |
| --- | --- | --- | --- | --- | --- | --- | --- |

## トップ改善（次の一手）
1. UX-0x …（PR 1 本で出せる単位に切る）
2. …

## 再確認
- 手順・コマンド（`pytest` / ローカル起動の条件）・見るべき状態
```

## 9. 安全ルール（既存評価スキルと共通）

- Web を起動・テストするときは `/tmp` の一時 `DB_PATH` を明示し、本番 `data/discordbot.db` と本番 `.env` に触れない（`moriq-uiux-evaluation` 第 4 節の `assert` 付きスクリプトに従う）。
- Discord の本番サーバーに送信しない。Embed・View・文言はソースとテストで監査する。
- この監査ではプロダクションコードを変えない（修正は別 PR）。

## 出典

次の MIT ライセンスの公開スキルから着想を得て、Moriq 用に再構成しました。

- Kaivian/ui-ux-agent-skills `ux-audit-heuristics` — https://github.com/Kaivian/ui-ux-agent-skills （MIT, Copyright (c) 2026 Kaivian）: ゴール起点の監査・P0〜P3 重大度・証拠と仮説の区別
- mthines/agent-skills `skills/design/ux` — https://github.com/mthines/agent-skills （MIT, Copyright (c) 2026 Mads Thines）: Path-First・WCAG 2.2・推測で書かない規律
- oleg-koval/agent-skills `ux-ui-audit-loop` — https://github.com/oleg-koval/agent-skills （MIT, Copyright (c) 2026 Oleg Koval）: 台帳フォーマット・修正バッチ・再確認のループ
- 原則そのものは Nielsen Norman Group（10 ヒューリスティック）と Ben Shneiderman（8 黄金律）、基準は W3C WCAG 2.2。
