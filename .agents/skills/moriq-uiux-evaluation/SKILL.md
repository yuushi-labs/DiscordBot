---
name: moriq-uiux-evaluation
description: Evaluate Moriq's Web dashboard (yuushi-labs/DiscordBot) on a strict 1,000-point UI/UX rubric combining Vercel Web Interface Guidelines, WCAG 2.1/2.2 AA accessibility, human-crafted frontend design, mobile UX, Japanese copy, performance, security UX, and maintainability. Writes a detailed report to docs/UI_UX_EVALUATION.md with deductions, file:line evidence, and prioritized improvement plans.
metadata:
  repository: "yuushi-labs/DiscordBot"
  scale: "1000 points"
triggers:
  - moriq
  - moriq-uiux
  - ui/ux評価
  - 1000点
  - ダッシュボード評価
  - UI評価
---

# Moriq Web Dashboard UI/UX Evaluation (1,000-Point Rubric)

`yuushi-labs/DiscordBot`（表示名: **Moriq**）の Web ダッシュボードを、**1,000 点満点**で厳格・具体的に評価し、減点理由と改善計画を `docs/UI_UX_EVALUATION.md` に出力するための専用スキル。

併用スキル（すべて参照して採点に反映すること）:
- `web-design-guidelines`（Vercel Web Interface Guidelines）
- `accessibility-review`（WCAG 2.1 / 2.2 AA）
- `frontend-design`（人間味・ブランドらしさ・テンプレ感回避）

## 1. 評価対象

- `web/templates/*.html`（全テンプレート: `base.html`, `login.html`, `overview.html`, `settings.html`, `_feature_tabs.html`, `_role_multiselect.html`, `radar.html`, `rolepanel.html`, `tickets.html`, `welcome.html`, `analytics.html`, `logs.html`, `backup.html`, `error.html` ほか）
- `web/static/style.css`
- `web/static/app.js`
- `web/static/theme-init.js`
- `web/routes/*.py`（エラー文言、バリデーション、フラッシュメッセージ、リダイレクト先、テンプレートへのデータ渡し、空状態）
- `web/README.md` および `SPEC.md`（設計方針・コマンドとのパリティ確認）

※ Bot 側の `cogs/`・`services/` は **UI/UX 導線・文言・コマンドとのパリティ確認** に必要な範囲だけ参照し、スコア対象の中心は Web ダッシュボードに置く。

## 2. 厳守ルール（根拠と誠実さ）

1. **未確認のことを確認済みと書かない**
   - 実際にローカルサーバー＋ヘッドレスブラウザ/Playwright等でレンダリング・スクリーンショット確認した項目と、HTML/CSS/JS の静的解析のみで確認した項目を明確に分けて記載する。
   - 実行できなかった確認（例: 実機 OPPO/Android Chrome のタップ感、実 Discord OAuth2 ログイン後の遷移）は「未確認」と明記する。
2. **減点には必ず根拠を付ける**
   - すべての減点に **重大度（P0 / P1 / P2 / P3）**、**該当 `file:line`**、**減点幅（-N 点）**、**ユーザー視点の影響**、**具体的な修正案** を書く。
3. **既存の良い点も短く認めたうえで、辛口かつ公平に採点する**
   - 甘い採点で水増ししない。実際に運用している管理者が「毎日使いたくなるか」「スマホから迷わず設定できるか」を基準にする。
4. **この評価タスクではプロダクションコードを変更しない**
   - 成果物は `docs/UI_UX_EVALUATION.md`（必要ならスクリーンショットや補助データも `docs/ui-ux-eval/` 配下へ）。
   - コード修正はユーザーの判断・別 PR に委ねる。

## 3. 配点表（合計 1,000 点）

| # | カテゴリ | 配点 | 主な評価観点 |
| --- | --- | ---: | --- |
| 1 | 情報設計・ナビゲーション・導線 | 150 | 7 タブ＋`_feature_tabs.html` の階層と迷わなさ、サーバー切替の操作性、URL 状態保持、コマンドとのパリティ（「コマンドでできることはダッシュボードでも」）、現在地の分かりやすさ |
| 2 | 視覚デザイン・ブランドらしさ・人間味 | 150 | Moriq らしさ（温かみ・落ち着き・統一感）、AI テンプレ感（画一カード並び等）の回避、CSS 変数徹底（直書き色なし）、ライト／ダーク／端末追従テーマの完成度、タイポグラフィと余白 |
| 3 | レスポンシブ・モバイル体験・タッチ操作 | 120 | 320 / 375 / 768 / 1280px での崩れ・横スクロール、テーブル/長文/長いサーバー名の折返し、タップ領域（44px 推奨 / 24px 必須。ただし WCAG 2.2 SC 2.5.8 の例外＝インラインテキスト・十分な間隔・同等コントロール・UA 既定・本質的表現に該当しないか必ず確認）、`safe-area-inset`、`touch-action` |
| 4 | フォーム・入力体験・状態フィードバック | 140 | ラベル紐づけ、入力補助・プレースホルダー、インラインバリデーション、保存中/成功/失敗のフィードバック、未保存変更の警告、空状態（Empty State）、破壊的操作の確認、`_role_multiselect.html` 等の操作性 |
| 5 | アクセシビリティ（WCAG 2.1 / 2.2 AA） | 130 | コントラスト比（ライト／ダーク両方 4.5:1 / 3:1）、`:focus-visible`、スキップリンク、ランドマーク、`aria-label`/`aria-live`/`aria-current`、キーボード完結、`prefers-reduced-motion` |
| 6 | 日本語コピー・理解しやすさ | 90 | 自然な日本語、専門用語/内部概念の噛み砕き、具体的なボタン名、エラー文言に「原因＋次の操作」があるか、旧名称の残存なし、表記揺れ（`…` / `...`、句読点、全半角） |
| 7 | パフォーマンス・技術的 UX | 80 | CSS/JS サイズ、静的ファイル `?v=<hash>`、`<img>` の `width`/`height`/`loading`、大量ログ/ロール/チャンネル時の描画性能、`theme-color`・白フラッシュ防止 |
| 8 | セキュリティ UX・安心感 | 80 | 403/セッション切れ/CSRF 失敗時の分かりやすい案内、OAuth 失敗理由別メッセージ、権限確認・危険設定の警告、秘密情報非露出、`localStorage` 利用の妥当性 |
| 9 | UI 保守性・テスト・仕様整合 | 60 | `web/README.md` との整合、テンプレート部品化（重複マークアップ削減）、CSS 設計/死にルール、UI/アクセシビリティ回帰テストの有無 |
| | **合計** | **1,000** | |

### 重大度タグ
- **P0（致命的）**: 主要操作ができない、設定が保存/消失する、重大な視認不能・セキュリティ誤誘導
- **P1（高）**: 日常運用で迷う・詰まる・モバイルで崩れる・WCAG AA 明確違反
- **P2（中）**: 使いやすさ・統一感・フィードバック・保守性の目立つ弱点
- **P3（低）**: 細かい磨き込み（タイポグラフィ、余白、文言の微調整）

## 4. 評価手順

1. **全量把握**: `web/templates/*.html`・`web/static/*`・`web/routes/*.py` を通読し、全画面・共通部品・CSS 変数・JS インタラクションを一覧化する。
2. **可能なら実描画確認（一時 DB 必須）**: `create_app()` を既定設定のまま起動すると `data/discordbot.db` や設定済み `DB_PATH` を開いてマイグレーション・セッション書き込みが発生するため、**アプリ起動や `TestClient` の lifespan 開始前に必ず `/tmp` 配下の一時 DB パスを明示指定し、解決後のパスが本番・既定 DB でないことを `assert` 検証してから** 実行する（終了後は `try ... finally` で確実に削除し、本番 DB・本番 `.env` には一切触れない）。

   ```python
   import os
   import tempfile
   from pathlib import Path
   from web.app import WebSettings, create_app

   with tempfile.TemporaryDirectory(prefix="moriq-uiux-") as tmp:
       db_path = Path(tmp).resolve() / "audit.db"
       assert db_path.is_relative_to(Path(tempfile.gettempdir()).resolve())
       assert db_path != (Path("data") / "discordbot.db").resolve()
       os.environ["DB_PATH"] = str(db_path)
       app = create_app(WebSettings(db_path=db_path, dev_token="audit-dev-token"))
   ```

   可能ならヘッドレスブラウザで 1280px / 375px・ライト/ダーク両方を描画して確認する。
3. **3 基準クロス監査**:
   - `web-design-guidelines` の各ルールに照らして機械的・網羅的にチェック
   - `accessibility-review` で WCAG 2.1 / 2.2 AA（特にコントラスト比の数値計算・キーボード操作・`aria-*`）をチェック
   - `frontend-design` でデザインの一貫性・人間味・余白・情報密度をチェック
4. **Moriq 固有観点のチェック**:
   - 7 つのメインタブと `_feature_tabs.html`（12 機能）の往来が直感的か
   - サーバー切替ドロワーの検索・長名対応・キーボード開閉
   - `style.css` のテーマ変数と直書き色の有無
   - コマンド（`cogs/README.md`）でできる設定と Web ダッシュボードのギャップ
5. **採点と集計**: 9 カテゴリごとに「満点 − 減点合計 ＝ 得点」が **1 円の狂いもなく一致** するように検算する。
6. **レポート出力**: 下記フォーマットで `docs/UI_UX_EVALUATION.md` を作成する。

## 5. 出力フォーマット（`docs/UI_UX_EVALUATION.md`）

1. **サマリー**（評価日・対象コミット・確認方法の区別・総合スコア `/ 1,000`・ランク・一言総評）
2. **カテゴリ別スコア表**（`#`, `カテゴリ`, `配点`, `得点`, `減点`, `主な理由`）
3. **良い点（強み）**（壊さないように残すべき設計 5〜8 点）
4. **減点理由一覧（全件）**（カテゴリ別または重大度別に、`ID` / `重大度` / `減点` / `箇所 (file:line)` / `問題` / `ユーザー影響` / `改善方法`）
5. **画面別チェック結果**（ログイン・概要・管理設定・機能設定 12 画面・ウェルカム・ロールパネル・チケット・統計・ログ・エラーの各画面メモ）
6. **優先改善ロードマップ**
   - Phase 1（クイックウィン・即効性高 / +◯点見込み）
   - Phase 2（中期改善・体験が大きく変わる / +◯点見込み）
   - Phase 3（磨き込み・950点以上を目指す / +◯点見込み）
7. **未確認事項と次回再評価チェックリスト**
