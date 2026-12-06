---
name: discord-bot-dev
description: "`discord.py` 2.x を用いたオールインワン Discord Bot（`.!` ハイブリッドコマンド、永続 View、Embed+Button+Modal、SQLite WAL、`services/` 層分離）の実装・テストスキル。yuushi-labs/DiscordBot で Cog・サービス・コマンド・DB・テストを書き、レビューするときに使う。"
license: Proprietary. LICENSE を参照（All Rights Reserved）
compatibility: Python 3.11+ / discord.py 2.x / aiosqlite / pytest + pytest-asyncio（2026-12-06 に discord.py 2.7.1 / Python 3.12 で動作確認）
metadata:
  repository: "yuushi-labs/DiscordBot"
  verified-with: "discord.py 2.7.1, Python 3.12, aiosqlite 0.21, pytest-asyncio 1.x"
triggers:
  - discord
  - discord.py
  - cog
  - cogs
  - setup
  - antiraid
  - moderation
  - DiscordBot
---

# discord-bot-dev — このリポジトリの実装手順

`yuushi-labs/DiscordBot`（オールインワン Discord Bot）で、Cog・`services/`・コマンド・DB・テストを実装するためのスキル。
**仕様の正本は [`SPEC.md`](../../../SPEC.md)、開発ルールの正本は [`AGENTS.md`](../../../AGENTS.md)。** このスキルは「どう実装するか」を補うもので、SPEC の決定事項を変えるものではない。矛盾したら SPEC.md → AGENTS.md → このスキルの順で優先する。

## 1. 実装前に読むもの（この順で）

1. `SPEC.md` 第 2〜7 章（技術スタック・構成・コマンド方式・UI・永続 UI・オーナーコマンド）と、対象機能の章（管理は第 9.2、荒らし対策は第 9.3、`/setup` は第 9.5）
2. `SPEC.md` 第 11 章「未決定事項」— ここに載っている値・仕様は**勝手に決めない**
3. `AGENTS.md`（レイヤー分離・カタログ同期・セキュリティ・コーディング規約）
4. `cogs/README.md` と `services/README.md`（既存のコマンド・`custom_id`・テーブルの衝突確認）
5. [`references/first-implementation.md`](references/first-implementation.md)（第 1 弾の範囲と受け入れ条件）
6. [`references/discord-py-patterns.md`](references/discord-py-patterns.md)（動作確認済みのコードの型）

## 2. 破ってはいけない規約（早見表）

| 項目 | 規約 | よくある違反 |
| --- | --- | --- |
| コマンド | ユーザー向けは `@commands.hybrid_command()` / `@commands.hybrid_group()` のみ | `app_commands.command` 単独、`commands.command` 単独 |
| プレフィックス | `commands.when_mentioned_or(".!")`。`.!ban` と打つ（`.` 単独・`!` 単独は不可） | `when_mentioned_or(".")`、`("!")` |
| レイヤー | `cogs/` = Discord UI・コマンド・権限チェックだけ。判定・処置・設定・履歴・Heat・バックアップは `services/` | Cog の中で SQL を書く、`services/` で Embed を作る |
| `services/` の純度 | `services/` は `discord` を import しない（Web ダッシュボードと共有するため） | `import discord`、`discord.Interaction` を引数に取る |
| DB | `data/discordbot.db`。接続時に `PRAGMA journal_mode=WAL;` `PRAGMA busy_timeout=5000;` `PRAGMA foreign_keys=ON;`、`aiosqlite` で非同期アクセス | 同期 `sqlite3` をイベントループ内で直接呼ぶ、PRAGMA 忘れ |
| UI | 結果・状態・エラーは `discord.Embed`。破壊的操作は確認 Button、自由入力は Modal | プレーンテキスト返し、確認なしの BAN |
| 永続 View | `timeout=None` ＋ 固定 `custom_id`（`機能:操作[:識別子]`）＋ `add_view` 登録 ＋ 押下ごとの権限検証。状態は `message.id` をキーに SQLite | 動的な値を `custom_id` に埋める、`timeout=60`、メモリに状態を持つ |
| オーナー専用 | `@commands.is_owner()` | `has_permissions(administrator=True)` で代用 |
| カタログ | `cogs/` を変えたら `cogs/README.md`、`services/` を変えたら `services/README.md` を**同一コミット**で更新 | 「あとで README を更新」 |
| 秘密情報 | トークンは環境変数 / `.env` のみ。`.env` はコミットしない。`.env.example` に名前だけ | トークンの直書き、例外全文をチャンネルへ |
| 表記 | description・引数説明・エラーメッセージは日本語。`logging`（`print` 禁止）。公開関数に型ヒント | 英語の description、`print` デバッグ |

## 3. 実装の進め方

1. **仕様を確認する。** SPEC の該当章を読み、決まっていること／未決定を分ける。未決定の数値（Heat 配点・しきい値・段階条件など）は、値を 1 か所（例: `services/heat.py` のプリセット表）にまとめて「暫定」と明記し、PR で決定を求める。SPEC 本文を勝手に書き換えない。
2. **`services/` を先に書く。** 純粋関数（判定・計算）と DB リポジトリ関数に分ける。公開関数は型ヒント付きで、戻り値は `dataclass` か素の `dict`。
3. **`services/` のテストを書いて通す。** 一時 `.db`（`tmp_path`）を使い、WAL・マイグレーション・CRUD・境界値を確認する。
4. **`cogs/` を書く。** コマンド → Embed → View の順。ハンドラ冒頭で権限を検証する。
5. **`cogs/README.md` / `services/README.md` を同じコミットで更新する。** コマンド・`custom_id`・テーブルの対応を追記する。
6. **構造テストと `pytest` を通す。** 下の「4. テスト」のガードレールを含める。
7. **チェックリスト（第 6 節）を確認し、日本語 1 行のコミットメッセージでコミットする。** PR には変更内容・追加/削除コマンド・カタログ更新・確認方法を書く。

## 4. テスト（必須）

- `pytest` ＋ `pytest-asyncio`。`pyproject.toml` に `asyncio_mode = "auto"` と `asyncio_default_fixture_loop_scope = "function"` を設定する。
- DB のテストは `tmp_path / "test.db"` を使う。**`:memory:` では WAL にならない**ため、WAL の確認には使えない。
- `services/` の単体テストは必ず書く。Discord へ接続するテストは書かない（CI / Raspberry Pi 以外でも動くこと）。
- 次の**ガードレールテスト**を `tests/test_structure.py` に置き、規約違反を機械的に落とす（実装例は [`references/discord-py-patterns.md`](references/discord-py-patterns.md) 第 10 節）:
  - 全コマンドが `HybridCommand` / `HybridGroup` である（`help` の既定コマンドを含めないよう `help_command=None`）
  - description と引数 description が日本語で埋まっている
  - `cogs/` の `custom_id` が一意・固定（数字の埋め込みなし）・命名規則どおり
  - 永続 View が `add_view` され、`timeout is None` である
  - `services/` が `discord` を import していない
  - トークンらしき文字列がコミットされていない

実行コマンド:

```bash
python -m pytest -q
ruff check . && ruff format --check .
```

## 5. 実装パターン（要点）

完全なコードは [`references/discord-py-patterns.md`](references/discord-py-patterns.md) にある。以下は判断に迷ったときの要点だけ。

### 5.1 起動（`main.py`）

`commands.Bot` を継承し、`setup_hook()` で DB 接続 → Cog ロード → 開発ギルドへの同期を行う。`main.py` に機能ロジックを書かない。
特権インテント（`members` / `message_content`）はコードで有効化するだけでなく、**Discord Developer Portal 側でも ON** にする（`message_content` が無いと `.!` プレフィックスコマンドは一切反応しない）。

```python
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
super().__init__(
    command_prefix=commands.when_mentioned_or(".!"),
    intents=intents,
    allowed_mentions=discord.AllowedMentions.none(),
    help_command=None,  # 既定 help はハイブリッドでないため無効化し、必要なら自前の /help を作る
)
```

### 5.2 Cog とコマンド

```python
class Admin(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="warn", description="メンバーに警告を記録します。")
    @app_commands.describe(member="対象メンバー", reason="警告の理由")
    @commands.guild_only()
    @moderator_only()
    async def warn(self, ctx: commands.Context, member: discord.Member, reason: str | None = None) -> None:
        ...
```

- **メソッド名を `cog_` / `bot_` で始めない。** discord.py が `TypeError: Commands or listeners must not start with cog_ or bot_` で Cog のロードに失敗する（`cog_list` ではなく `list_cogs`）。
- 破壊的操作は `@commands.has_guild_permissions(...)` に加えて `@commands.bot_has_guild_permissions(...)` も付ける。
- 破壊的操作の前に `member.top_role >= ctx.guild.me.top_role` を確認する（Bot より上位のロールは操作できない）。
- サブコマンドは `hybrid_group` ＋ `@group.command(...)`。グループ側に `invoke_without_command=True` を付け、引数なし実行時の案内を書く。

### 5.3 `services/` 層

- DB 接続は `Database` クラス 1 つに集約し、`PRAGMA` とマイグレーションを `connect()` で行う。
- トランザクションは `async with db.transaction() as conn:` で明示する。
- `services/` の関数は `discord` の型を受け取らない・返さない。Cog 側で `discord.Member` → `int`（ID）に変換して渡す。
- 日時は `datetime.now(UTC)`（`datetime.utcnow()` は使わない）で ISO 8601 文字列として保存する。

### 5.4 永続 View

```python
class BanConfirmView(discord.ui.View):
    def __init__(self, bot: DiscordBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="BAN を実行", style=discord.ButtonStyle.danger, custom_id="admin:ban:execute")
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await ensure_moderator(interaction):  # 毎回検証（応答もここで返す）
            return
        state = await view_state.get(self.bot.db, interaction.message.id)
        ...
```

- 状態（対象ユーザー ID・理由・検知 ID など）は `view_states` テーブルへ `message.id` キーで保存する。
- 登録は Cog の `cog_load()` で `self.bot.add_view(...)`。`cog_unload()` はタスク停止・状態保存用（discord.py に View 登録解除の公開 API はない。再登録は同じ `custom_id` を上書きするので reload で重複しない）。
- 押されたときの応答は最初の 1 回だけ `interaction.response.*`。2 回目以降は `interaction.followup.send(...)`。

### 5.5 エラー処理

- プレフィックス実行と、スラッシュ実行の**実行時例外**は `on_command_error` に届く。
- スラッシュ実行の**チェック失敗**（`is_owner` など）は `bot.tree.on_error` に届く。両方を実装し、同じ Embed ビルダーを共有する（`main.py` の `command_error_embed`）。
- ユーザーには日本語の赤 Embed を返し、スタックトレースは見せない。詳細は `logger.exception` でサーバーログへ。
- 主な捕捉対象: `commands.NotOwner` / `MissingPermissions` / `BotMissingPermissions` / `MemberNotFound` / `BadArgument` / `CommandOnCooldown` / `discord.Forbidden` / `discord.NotFound` / `discord.HTTPException`。429 はライブラリが自動処理するので、自前のリトライループを書かない。

### 5.6 3 秒ルールとメンション

- DB 集計・Discord API の複数呼び出しなど時間がかかる処理の前に `await ctx.defer()`（スラッシュなら `await interaction.response.defer()`）。`defer` 後は `ctx.send` / `interaction.followup` を使う。
- Bot 全体で `allowed_mentions=discord.AllowedMentions.none()`。意図して通知するときだけ `allowed_mentions=discord.AllowedMentions(users=True)` を明示する。
- ユーザー入力を Embed に入れる前に `discord.utils.escape_markdown` と長さ制限（description 4096 / field value 1024 / title 256 / field 25 個）をかける。

## 6. 完了前チェックリスト

- [ ] コマンドが `/`・`.!`・`@Bot` のすべてで動く（ハイブリッド）
- [ ] 結果・エラーは Embed（成功 = 緑 / 注意 = 黄 / エラー = 赤 / 情報 = 青）
- [ ] 破壊的操作に確認 Button、自由入力に Modal
- [ ] 後から押される UI は `timeout=None` ＋ 固定 `custom_id` ＋ `add_view` 済み
- [ ] 永続 View の状態を SQLite（`message.id` キー）に保存している
- [ ] 永続 View のハンドラ冒頭で権限を毎回検証している
- [ ] `services/` に DB 操作・判定・処置・履歴・Heat・バックアップがある（Cog に SQL がない）
- [ ] `services/` が `discord` を import していない
- [ ] SQLite 接続で WAL・`busy_timeout=5000`・`foreign_keys=ON` を設定している
- [ ] 秘密情報の直書きがない（`.env.example` のみ更新）
- [ ] `cogs/README.md` と `services/README.md` を同一コミットで更新した
- [ ] `python -m pytest -q` が全パス、`ruff check .` がクリーン
- [ ] SPEC 第 11 章の未決定事項を勝手に確定していない（暫定値は 1 か所にまとめ、PR で確認を求めている）

## 7. よくある落とし穴（重要度順）

1. **`message_content` インテント無効** → スラッシュは動くが `.!` が無反応。コードと Developer Portal の両方を確認する。
2. **メソッド名の接頭辞** → `cog_*` / `bot_*` で始まるコマンド／リスナーはロード時に例外。`list_cogs` などに変える。
3. **既定の `help` コマンド** → `_HelpCommandImpl` はハイブリッドではない。`help_command=None` にし、必要なら `cogs/help.py` に `/help` を作る。
4. **`HybridGroup` は `HybridCommand` のサブクラスではない** → 構造テストは `(commands.HybridCommand, commands.HybridGroup)` で判定する。
5. **チェック失敗の届き先** → スラッシュは `tree.on_error`、プレフィックスは `on_command_error`。片方だけ実装すると「無反応」に見える。
6. **`defer` の二重呼び出し／`response` の二重送信** → `interaction.response.is_done()` を確認し、2 回目以降は `followup`。
7. **`timeout` 付き View** → 再起動・時間経過で死ぬ。後から押される UI は必ず `timeout=None`。
8. **`custom_id` に動的値** → 事前登録できず、再起動後に反応しない。動的値は DB に持たせ、`message.id` から引く。
9. **`custom_id` の重複** → 後から登録した View が優先され、別のボタンが誤動作する。`cogs/README.md` とテストで防ぐ。
10. **`:memory:` で WAL をテスト** → `:memory:` は WAL にならない。`tmp_path` のファイル DB を使う。
11. **`datetime.utcnow()`** → naive で非推奨。`datetime.now(UTC)` を使い、`astimezone` 前提で保存する。
12. **`discord.Forbidden` の見落とし** → DM 拒否・権限不足・ロール位置で頻発。BAN / timeout / DM は必ず捕捉して日本語 Embed にする。
13. **メンションの暴発** → ユーザー入力をそのまま `content` に入れると `@everyone` が飛ぶ。`allowed_mentions` と `escape_mentions` を併用する。
14. **Embed の上限超過** → 長い理由・履歴で `HTTPException(400)`。`cogs/ui.py` の `_clip` のような切り詰めを必ず通す。
15. **グローバル同期の遅さ** → 反映に最大 1 時間程度かかる。開発中は `DEV_GUILD_ID` に `copy_global_to` ＋ ギルド同期で即時確認する。
16. **pytest の `filterwarnings`** → `DeprecationWarning` を error にすると、discord.py の `audioop` 警告（Python 3.12）で import 自体が落ちる。`filterwarnings = ["error::DeprecationWarning"]` は使わない。Python 3.13 では `audioop` が削除されるが、discord.py が `audioop-lts` を自動で入れる（Raspberry Pi は 3.11 / 3.12 を推奨）。
17. **監査ログ（Anti-Nuke）** → `guild.audit_logs()` のポーリングは遅延・取りこぼしがある。`on_audit_log_entry_create` イベント（`intents.moderation` は `Intents.default()` に含まれる。`view_audit_log` 権限が必要）を使い、起動直後は猶予を置く。
18. **`purge`** → 100 件超・14 日超のメッセージは一括削除できない。`limit` と `check` を明示し、`manage_messages` を確認する。
19. **タイムアウト上限** → 最大 28 日。期間指定をそのまま渡すと `HTTPException` になるのでクランプする。
20. **`interaction.message` が `None`** → 文脈によっては取得できない。`assert` か事前チェックを入れ、クラッシュさせない。

## 8. 参照ファイル

- [`references/discord-py-patterns.md`](references/discord-py-patterns.md) — 起動・DB・サービス・Cog・永続 View・エラー処理・テストの動作確認済みコード
- [`references/first-implementation.md`](references/first-implementation.md) — 第 1 弾（コア土台＋オーナー Cog＋`/setup`＋管理＋荒らし対策＋pytest）の受け入れ条件と、実装前に決めるべき未決定事項
