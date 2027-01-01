# AGENTS.md — 開発・実装ルール

このリポジトリで開発する人・AI エージェント（OpenHands、Codex、Claude など）が必ず従うルール。
仕様の正本は [`SPEC.md`](SPEC.md)。判断に迷ったら SPEC.md を優先し、SPEC.md に無い事項は勝手に決めず、未決定事項として扱う。

---

## 0. 作業前に読むもの

1. [`SPEC.md`](SPEC.md) — 決定事項と未決定事項
2. [`cogs/README.md`](cogs/README.md) — 現在の Cogs 構成とコマンド所属
3. `services/` — ビジネスロジック・DB 操作層（実装済みのサービスがあれば `services/README.md` も）
4. 本ファイル
5. [`.agents/skills/discord-bot-dev/SKILL.md`](.agents/skills/discord-bot-dev/SKILL.md) — 実装手順・定石・落とし穴・テストのガードレール（エージェント向け。第 1 弾の受け入れ条件は `references/first-implementation.md`）
6. `graphify-out/GRAPH_REPORT.md` — 編集前に影響範囲を確認する（生成元の SHA が `HEAD` と違う場合は参考扱いとし、最終確認は実コードで行う。`graph.json` が必要な場合は Actions の Artifact を取得するか `graphify extract . --code-only` で再生成）
7. [`.agents/skills/discord-ui-design/SKILL.md`](.agents/skills/discord-ui-design/SKILL.md)（UI/UX を触るとき） — Discord の Embed / Button / Modal の設計ルール（表示階層・6 状態・破壊的操作・日本語文言）
8. [`.agents/skills/ux-audit-heuristics/SKILL.md`](.agents/skills/ux-audit-heuristics/SKILL.md)（UI/UX を触るとき） — UI/UX 監査の統合チェック（Nielsen / Shneiderman / Path-First / WCAG 2.2 AA / 6 状態 / P0–P3 台帳）

---

## 1. アーキテクチャ方針の遵守

- **機能は `cogs/` 配下の Cog として実装する。** `main.py` に機能ロジックを書かない（起動・Cog 列挙・`setup_hook()` のみ）。
- **ロジックと DB 操作は `services/` 層へ分離する（Web ダッシュボードを見据えた必須ルール）。**
  - `cogs/` に置くのは Discord 側の「見せ方と操作」だけにする：コマンド定義（`hybrid_command` / `hybrid_group`）、`View` / `Button` / `Select` / `Modal`、Embed の組み立て、押した人の権限チェック。
  - **DB 操作やコアロジックを `cogs/` 内に直接書かない。** 判定・処置・設定の読み書き・履歴/統計の取得は `services/` に実装し、Cog からはそれを呼ぶ。将来の Web ダッシュボード（`web/`）からも同じ `services/` を再利用するため、`services/` には discord.py の UI（`discord.Interaction` を受け取る処理・Embed 生成）を持ち込まない。
  - 新規のテーブル・まとまったビジネスロジックを追加するときは、対応するサービスを `services/` に作り、`cogs/README.md` の「依存」欄から参照する。
  - SQLite 接続では `PRAGMA journal_mode=WAL;` と `PRAGMA busy_timeout=5000;` を設定し、Bot と将来の Web ダッシュボードが同じ `.db` を同時に読み書きしても壊れないようにする（[`SPEC.md`](SPEC.md) 第 2 章・第 11 章 #5＝決定済み）。
- **ハイブリッドコマンド必須。** ユーザー向けコマンドは `hybrid_command` / `hybrid_group` で実装し、`/`・`.!` のすべてで動作すること。`app_commands.command` だけの実装は不可。
  - プレフィックスは **`.!` の 2 文字**（ドット＋エクスクラメーションマーク）。`.ban` / `!ban` のような 1 文字プレフィックスは受け付けない。Bot 側は `commands.when_mentioned_or(".!")` で設定する。
- **UI は `Embed` + `Button` + `Modal` を活用する。** 結果・状態・エラーは Embed で返す。破壊的操作は確認 Button、自由入力は Modal。
- **永続 View の実装ルール（必須）**
  - `timeout=None` で View を生成する。
  - すべての `Button`・`Select` に、機能名を接頭辞にした一意で固定の `custom_id` を付ける。動的な値は `custom_id` に埋め込まない。
  - 永続 View は `main.py` の `setup_hook()`（Cog 内なら `cog_load()`）で `bot.add_view(...)` して登録する。`cog_unload()` ではタスク停止・状態の保存を行う（discord.py に View 登録解除の公開 API はない。同じ `custom_id` の再登録は上書きされるため、リロードしても二重登録にはならない）。
  - ボタンの動作に必要な状態（対象メッセージ ID、対象ユーザー、進行状態など）は SQLite（`data/` 配下の `.db` ファイル）に永続化して保存し、再起動後も同じ動作になること。
  - ハンドラ内で、操作者がその操作を行う権限を持つかを毎回検証する。
- **オーナー専用コマンドには `@commands.is_owner()` を付ける。** `has_permissions` での代用は不可。

```python
# ハイブリッドコマンドの例
import discord
from discord.ext import commands


class Moderation(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="ping", description="Bot の応答速度を確認します。")
    async def ping(self, ctx: commands.Context) -> None:
        embed = discord.Embed(title="Pong!", description=f"レイテンシ: {round(self.bot.latency * 1000)}ms", color=discord.Color.green())
        await ctx.reply(embed=embed, mention_author=False)


# main.py 側でプレフィックスを設定する（`.!ping` / `/ping` / `@Bot ping` で動く）
bot = commands.Bot(
    command_prefix=commands.when_mentioned_or(".!"),
    intents=intents,
)
```

```python
# 永続 View の例
class ConfirmView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="実行", style=discord.ButtonStyle.danger, custom_id="moderation:confirm:execute")
    async def execute(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        ...

class Moderation(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(ConfirmView())

    async def cog_unload(self) -> None:
        # 登録した View の後始末（必要な場合）
        ...
```

### Web ダッシュボード（`web/`）

- `web/` は Bot と同じ `services/` と SQLite（WAL）を使う。**Web 側に SQL や判定ロジックを書かない。**
- `web/app.py` は FastAPI のルート・認証・認可・CSRF だけを持つ。集計は `services/analytics.py`、監査は `services/dashboard.py`、設定は `services/guild_settings.py` / `services/welcome.py` を呼ぶ。
- 認証は Discord OAuth2。操作できるのは `ADMINISTRATOR` / `MANAGE_GUILD` を持つギルドだけ（URL の `guild_id` を毎回照合する）。`DASHBOARD_DEV_TOKEN` は明示時だけ有効。
- 秘密情報（`DISCORD_TOKEN` / `DISCORD_CLIENT_SECRET` / `SESSION_SECRET`）をテンプレート・API・ログに出さない。変更系は CSRF 必須・設定変更は `dashboard_audit_logs` に記録する。
- `services/bot_bridge.py` は `discord` を import しない（Bot 側が dict を渡す）。

---

## 2. Cogs カタログ同期ルール（厳守）

- `cogs/` 配下のファイルやコマンドを**追加・変更・削除**したときは、**必ず同一コミット / PR 内で** [`cogs/README.md`](cogs/README.md) を更新すること。
  - ファイルを追加 → 一覧表に行を追加し、詳細セクションを作る
  - コマンドを追加・改名・削除 → 該当 Cog の「所属コマンド」欄と詳細セクションを更新
  - 永続 View を追加・削除 → 「永続View」欄を更新
  - ファイルを削除 → 一覧表の行と詳細セクションを削除（履歴は Git に残る）
- `cogs/README.md` とコードの不一致を見つけたら、コードを直すのではなくまず実装に合わせて README を直し、その差分を同じ PR に含める。
- 「あとで README を更新する」は禁止。同期されていない PR はマージしない。
- `services/` 配下のサービスを追加・変更・削除したときも、同じコミット / PR 内で `services/README.md`（サービスとテーブルの対応）を更新すること。

---

## 3. セキュリティルール

- **Token・API キー・Webhook URL・個人情報をハードコードしない。** 秘密情報は環境変数（`.env`）から読み、`.env` はコミットしない。必要な変数は `.env.example` に名前だけ載せる。
- **権限チェックを徹底する。**
  - Bot オーナー専用: `@commands.is_owner()`
  - サーバー権限が必要な操作: `@commands.has_permissions(...)` に加え、Bot 自身の権限も `ctx.guild.me.guild_permissions` で確認する
  - UI（Button・Modal）経由の操作: 押したユーザーの権限をハンドラ内で検証する
- **入力バリデーションを行う。**
  - 数値・文字列長・列挙値（理由の長さ、期間の上限、対象の存在確認など）を検証する
  - ユーザー入力をそのまま Embed に埋め込まない（メンション・マークダウン・改行の暴発を防ぐ。必要なら `discord.utils.escape_markdown` 等を使う）
  - `@everyone` / `@here` やロールメンションを意図せず飛ばさない（`allowed_mentions` を明示）
- **危険な操作には確認を挟む。** BAN・一括削除・ロール一括剥奪などは確認 Button を出し、実行内容と対象を Embed に明記する。
- **ログに秘密情報を出さない。** 例外をそのままチャンネルに貼らない。

---

## 4. コーディング規約

- **型ヒントを付ける。** 公開関数・メソッドの引数と戻り値には型を書く（`async def ban(self, ctx: commands.Context, member: discord.Member, reason: str | None = None) -> None`）。
- **エラーメッセージは日本語で分かりやすく。** ユーザーに返すエラーは Embed（赤）で、何が起きたか・どうすればよいかを書く。スタックトレースはユーザーに見せない。
- **ログ出力を統一する。** `logging` を使い、`print` は使わない。ロガー名はモジュール名（`logging.getLogger(__name__)`）とし、レベル（DEBUG / INFO / WARNING / ERROR）を使い分ける。
- **コマンドの説明は日本語で書く。** `description` と各引数の `description` を必ず埋める。
- **1 ファイル 1 機能領域。** Cog が肥大化したら機能単位で分割し、`cogs/README.md` を同時に更新する。
- **整形を保つ。** 生成したコードもそのまま貼らず、改行・インデントを整えた状態でコミットする（ruff format 等の利用を推奨）。
- **依存を増やしすぎない。** Raspberry Pi で動かすため、標準ライブラリ（データ保存は標準の `sqlite3` を含む）と `discord.py` で足りる範囲を優先する。

---

## 5. やってはいけないこと

- `SPEC.md` の決定事項を、相談なく変更する（変更するときは SPEC.md と `cogs/README.md` を同じ PR で更新する）
- `cogs/` の中に DB 操作・コアロジックを直接書く（`services/` 層へ分離する。第 1 章）
- `services/` に Discord の UI（`discord.Interaction` 前提の処理・Embed 生成・View）を持ち込む（将来の Web ダッシュボードから再利用できなくなる）
- 秘密情報のコミット、`.env` の追加
- `cogs/README.md` を更新しないままの Cog 変更
- プレフィックスコマンド専用（`commands.command` のみ）の実装
- `timeout` 付き（＝再起動で死ぬ）View を、後から押される UI に使うこと
- 既存の永続 View の `custom_id` を、稼働中のメッセージを壊す形で変更すること（変更時は移行手順を PR に書く）

---

## 6. コミット・PR

- コミットメッセージは「何をしたか」が分かる日本語 1 行＋必要なら本文（例: `モデレーションCogのBANコマンドを追加`）。
- PR には次を書く: 変更内容 / 追加・削除したコマンド / 対応する `cogs/README.md` の更新 / 動作確認したこと（実機・テスト）。
- 仕様に関わる判断をしたら、PR 本文に理由を残し、必要なら `SPEC.md` の決定履歴にも追記する。

---

## 7. 完了前チェックリスト

- [ ] コマンドは `/`・`.!` すべてで動く（ハイブリッド）
- [ ] 結果・エラーは Embed で返している
- [ ] 破壊的操作に確認 Button / 入力に Modal を使っている
- [ ] 後から押される UI は `timeout=None` ＋固定 `custom_id` ＋ `add_view` 登録済み
- [ ] 再起動後もボタンが動くことを確認した（またはその手順を PR に書いた）
- [ ] 権限チェック（`is_owner` / `has_permissions` / ハンドラ内検証）がある
- [ ] 秘密情報のハードコードがない
- [ ] `cogs/README.md` を同じコミットで更新した
- [ ] DB 操作・コアロジックは `cogs/` ではなく `services/` に置いた（`services/README.md` も更新した）
- [ ] SQLite 接続で WAL モード（`PRAGMA journal_mode=WAL;`）と `busy_timeout` を設定した
- [ ] 型ヒント・日本語の説明・logging を整えた
