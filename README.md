# DiscordBot

**yuushi-labs** のオールインワン Discord Bot（Python）。

## コンセプト

> これひとつで全て事足りる。

管理（モデレーション・ログ・権限管理）と荒らし対策（アンチスパム・レイド対策・自動処置）を柱に、サーバー運営に必要な機能をひとつの Bot にまとめることを目指します。Python 製で、Raspberry Pi 4B 上での常時稼働を想定しています。

## 特徴（決定済みの方針）

- **ハイブリッドコマンド** — スラッシュコマンドを基本に、`.!`（ドット＋エクスクラメーションマークの 2 文字）のプレフィックスコマンドとしても同じコマンドが使える（`hybrid_command` / `hybrid_group`）。例えば `.!help`、`.!cog reload <name>` のように打つ。
- **見やすく使いやすい UI** — `Embed` + `Button` + `Modal` を活用し、視認性と操作性を高める。
- **永続 UI** — Bot が再起動してもボタンが反応し続ける設計（Persistent Views）を必須とする。
- **オーナー専用コマンド** — Cogs の個別ロード・アンロード・リロード、コマンド同期など。
- **Cogs 構成の可視化** — どのファイルにどの機能があり、どのコマンドがどのファイルに属するかを [`cogs/README.md`](cogs/README.md) に常に明記する。
- **レイヤー分離（Web ダッシュボードを見据える）** — `cogs/` は Discord の UI（コマンド・View・Embed）だけ、判定・処置・設定・DB 操作は `services/` に分離し、将来 `web/` に追加する Web ダッシュボードからも同じロジックを使えるようにする。

## 動作環境

| 項目 | 内容 |
| --- | --- |
| 言語 | Python 3.11 以上（想定） |
| ライブラリ | `discord.py` 2.x 系 |
| 稼働先 | Raspberry Pi 4B（常時稼働） |
| データ永続化 | SQLite（`.db` ファイルを `data/` ディレクトリ配下に保存。WAL モードで複数プロセスからの読み書きに対応） |

## ドキュメント

| ドキュメント | 内容 |
| --- | --- |
| [`SPEC.md`](SPEC.md) | 仕様書。決定事項と未決定事項をまとめた正本 |
| [`AGENTS.md`](AGENTS.md) | 開発・実装ルール（AI エージェント・コントリビューター向け） |
| [`cogs/README.md`](cogs/README.md) | Cogs 機能・コマンド一覧カタログ（ファイル別の機能とコマンド所属） |
| [`services/README.md`](services/README.md) | ビジネスロジック・DB 操作層の一覧（Discord / Web 共通） |
| [`web/README.md`](web/README.md) | Web ダッシュボード（将来実装）の方針と未決定事項 |
| [`.agents/skills/discord-bot-dev/SKILL.md`](.agents/skills/discord-bot-dev/SKILL.md) | 実装スキル（OpenHands 向け: 規約・実装パターン・テスト・第 1 弾の受け入れ条件） |
| [`LICENSE`](LICENSE) | ライセンス（All Rights Reserved） |

## ライセンス

**All Rights Reserved（無断利用禁止）**

Copyright (c) 2026 yuushi-labs. All rights reserved.

本リポジトリは公開されていますが、許可されているのは**コードの閲覧のみ**です。著作権者の事前の明示的な許可なく、利用・複製・改変・再配布・商用利用することを一切禁止します。詳細は [`LICENSE`](LICENSE) を参照してください。

## セットアップ（クイックスタート）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # DISCORD_TOKEN と必要なら DEV_GUILD_ID を設定
python main.py
```

- 開発用のテスト: `pip install -r requirements-dev.txt && python -m pytest -q`
- Lint / 整形: `python -m ruff check . && python -m ruff format --check .`
- スラッシュコマンドは `DEV_GUILD_ID` を設定した場合だけ起動時に即時同期します。設定しない新規環境では起動時に同期されないため、**Bot オーナーが初回に `.!sync` を実行**してコマンドを登録してください（以降の変更は `/sync` で同期）。開発中は `DEV_GUILD_ID` を使うと反映が速くなります。

## ステータス

第 1 弾（コア土台・オーナー Cog・`/setup` 日本語ウィザード・管理コマンド・Heat 式アンチスパム / JoinGate / `/panic` / Anti-Nuke・pytest 一式）と、第 2 弾の実用コマンド群を実装済みです。

### 第 2 弾の実用コマンド

| 機能 | コマンド | 永続 UI |
| --- | --- | --- |
| ジャンル別ページ制ヘルプ | `/help [genre]`（`.!help`） | 前へ / 目次 / 次へ Button＋ジャンル Select |
| ロールパネル | `/rolepanel create` `/rolepanel add` `/rolepanel remove` `/rolepanel list` | ロール Select・表示更新 Button |
| ウェルカム＆自動ロール | `/welcome setup` `/welcome status` | テスト送信・ON/OFF Button |
| チケット | `/ticket panel` `/ticket add` `/ticket close` `/ticket status` | 作成 Button・閉じる確認 Button |
| 投票・アンケート | `/poll` | 選択肢 5 つ＋締切 Button（リアルタイム集計） |
| リマインダー | `/remind set` `/remind list` `/remind cancel` | （`tasks.loop` で通知） |
| カスタムタグ | `/tag set` `/tag get` `/tag list` `/tag delete` | — |
| AFK | `/afk [理由]` | — |
| 抽選 | `/giveaway start` `/giveaway list` `/giveaway end` `/giveaway reroll` | 参加 Button（期限で自動抽選） |
| サイコロ・選択・コイントス | `/dice` `/choose` `/coinflip` | — |
| Embed 作成 | `/embed` | Modal（入力フォーム） |
| 情報・統計 | `/userinfo` `/serverinfo` `/avatar` `/ping` | — |

すべて `/` と `.!` の両方で動き、状態は SQLite（スキーマ v3）に保存するため再起動後もボタン・リマインダー・抽選がそのまま動きます。実装の詳細とコマンド一覧は [`cogs/README.md`](cogs/README.md)、サービスとテーブルの対応は [`services/README.md`](services/README.md) を参照してください。数値の暫定値は [`services/tuning.py`](services/tuning.py) に集約しており、SPEC 第 11 章の決定後に更新します。

