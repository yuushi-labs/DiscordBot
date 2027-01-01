"""エントリポイント。起動・Cog 列挙・setup_hook・Web ダッシュボードの同時起動を担う。"""

from __future__ import annotations

import asyncio
import difflib
import logging
import math
import os
import sys
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Any, cast

import discord
import uvicorn
from discord import app_commands
from discord.ext import commands, tasks

from cogs.help import (
    Viewer,
    command_example,
    command_visible,
    is_guild_only,
    is_prefix_only,
    resolve_viewer,
    usage_lines,
)
from cogs.ui import (
    argument_label,
    error_embed,
    guild_validation_snapshot,
    permission_label,
    private_log_channel_problem,
    snapshot_payload,
    tempvoice_room_ids,
)
from config.settings import Settings, load_settings
from services import backup as backup_service
from services import bot_bridge, command_stats
from services import update as update_service
from services.database import Database
from web.config import WebSettings

if TYPE_CHECKING:
    from cogs.announce import Announce
    from cogs.antiraid import AntiRaid
    from cogs.counters import Counters
    from cogs.event import Event
    from cogs.giveaway import Giveaway
    from cogs.invites import Invites
    from cogs.levels import Levels
    from cogs.starboard import Starboard
    from cogs.sticky import Sticky
    from cogs.tickets import Tickets
    from cogs.verify import Verify

logger = logging.getLogger(__name__)

INITIAL_COGS: tuple[str, ...] = (
    "cogs.owner",
    "cogs.help",
    "cogs.setup",
    "cogs.admin",
    "cogs.logging",
    "cogs.levels",
    "cogs.sticky",
    "cogs.starboard",
    "cogs.backup",
    "cogs.antiraid",
    "cogs.rolepanel",
    "cogs.verify",
    "cogs.tempvoice",
    "cogs.welcome",
    "cogs.sticky_roles",
    "cogs.temp_roles",
    "cogs.counters",
    "cogs.invites",
    "cogs.perm_audit",
    "cogs.tickets",
    "cogs.polls",
    "cogs.reminders",
    "cogs.tags",
    "cogs.autorespond",
    "cogs.afk",
    "cogs.giveaway",
    "cogs.event",
    "cogs.announce",
    "cogs.tools",
    "cogs.info",
    "cogs.radar",
    "cogs.suggestions",
)

# systemd（`Restart=on-failure`）に「異常終了 → 再起動」と伝えるための終了コード。
RESTART_EXIT_CODE = 42
# 再起動時に Web サーバーが止まるのを待つ上限（秒）。
WEB_SHUTDOWN_TIMEOUT = 10.0


def restart_process(
    *,
    env: Mapping[str, str] | None = None,
    argv: Sequence[str] | None = None,
    executable: str | None = None,
    exit_func: Any = None,
    exec_func: Any = None,
) -> str:
    """プロセスを確実に再起動する（戻り値は選んだ方法。テスト用に差し替え可能）。

    - systemd 配下（`INVOCATION_ID` / `JOURNAL_STREAM` あり）: `Restart=on-failure` で
      再起動されるよう、正常終了ではないコード（`RESTART_EXIT_CODE`）で終了する。
      `Restart=always` にしている場合はどのコードでも再起動される。
    - それ以外（`python main.py` の直実行など）: `os.execv` で同じプロセスを置き換える。
      ポートを閉じたあとに呼ぶ前提なので、待ち受けの競合は起きない。
    """
    environment = os.environ if env is None else env
    arguments = list(sys.argv if argv is None else argv)
    program = executable or sys.executable
    leave = exit_func or sys.exit
    replace = exec_func or os.execv
    if environment.get("INVOCATION_ID") or environment.get("JOURNAL_STREAM"):
        leave(RESTART_EXIT_CODE)
        return "systemd"
    replace(program, [program, *arguments])
    return "exec"


def _permission_list(names: Sequence[str] | None) -> str:
    """権限名の一覧を日本語ラベルにする（内部名を利用者に見せない）。"""
    return "、".join(permission_label(name) for name in (names or ())) or "不明"


UNEXPECTED_ERROR_GUIDANCE = (
    "1) まず同じコマンドを 1 回だけ実行し直してください。\n"
    "2) 直らないときは `/help コマンド名` で引数を確認してください。\n"
    "3) それでも解決しないときは「コマンド名・実行した時刻・表示されたメッセージ」をサーバー管理者へ伝えてください。"
)

# 案内に出す標準のプレフィックス（`when_mentioned_or(".!")` と合わせる）。
COMMAND_PREFIX = ".!"
# 打ち間違い候補（`difflib.get_close_matches`）のしきい値と件数。
TYPO_SUGGESTION_CUTOFF = 0.65
TYPO_SUGGESTION_MAX_CANDIDATES = 3
# 候補に含めるコマンド階層の最大トークン数（`role temp add` の 3 段まで）。
TYPO_SUGGESTION_MAX_DEPTH = 3
# 同じ人が同じチャンネルで打ち間違い候補を連投しないためのクールダウン（秒）。
TYPO_SUGGESTION_COOLDOWN_SECONDS = 20.0
# 候補比較から除く、入力の前後につきがちな記号。
_TYPO_TRIM_CHARS = "!！?？。、.,~〜…・:;：；\"'“”‘’()（）[]【】{}<>＜＞"


class TypoSuggestionCooldown:
    """打ち間違い候補の返信を (ギルド, チャンネル, ユーザー) ごとに間引く軽量クールダウン。"""

    def __init__(
        self,
        seconds: float = TYPO_SUGGESTION_COOLDOWN_SECONDS,
        *,
        max_entries: int = 1024,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.seconds = seconds
        self.max_entries = max_entries
        self._clock = clock or time.monotonic
        self._last_sent: dict[tuple[Any, Any, Any], float] = {}

    def allow(self, key: tuple[Any, Any, Any]) -> bool:
        """まだクールダウン中でなければ True を返し、送信済みとして時刻を記録する。"""
        now = self._clock()
        last = self._last_sent.get(key)
        if last is not None and now - last < self.seconds:
            return False
        self._last_sent[key] = now
        if len(self._last_sent) > self.max_entries:
            self._prune(now)
        return True

    def _prune(self, now: float) -> None:
        expire_before = now - self.seconds
        for key, sent_at in list(self._last_sent.items()):
            if sent_at <= expire_before:
                del self._last_sent[key]
        while len(self._last_sent) > self.max_entries:
            oldest = min(self._last_sent, key=lambda item: self._last_sent[item])
            del self._last_sent[oldest]


def _display_prefix(prefix: str | None) -> str:
    """使い方案内に出すプレフィックス（メンション呼び出しは `.!` に寄せる）。"""
    if not prefix or prefix.startswith("<@"):
        return COMMAND_PREFIX
    return prefix


def _argument_usage_lines(command: commands.Command[Any, Any, Any] | None, prefix: str | None) -> list[str]:
    """引数エラーの案内へ添える「使い方」と「例」の行（コマンドが分からなければ空）。"""
    if command is None:
        return []
    display = _display_prefix(prefix)
    if display == "/":
        # スラッシュ実行は `/help` と同じ表記（fallback 付きグループも揃う）を使う。
        usage = usage_lines(command)
    else:
        signature = f" {command.signature}" if command.signature else ""
        usage = f"`{display}{command.qualified_name}{signature}`"
    lines = [f"使い方: {usage}"]
    example = command_example(command)
    if example:
        if display != "/" and example.startswith("/"):
            example = f"{display}{example[1:]}"
        lines.append(f"例: `{example}`")
    return lines


def _argument_error_description(base: str, command: commands.Command[Any, Any, Any] | None, prefix: str | None) -> str:
    """引数エラーの説明文に、そのコマンドの使い方・実行例・`/help` の案内を添える。"""
    usage = _argument_usage_lines(command, prefix)
    if not usage:
        return f"{base}使い方は `/help` で確認できます。"
    return "\n".join([base, *usage, "使い方は `/help` で確認できます。"])


def _literal_choices_text(literals: Sequence[Any]) -> str:
    """`BadLiteralArgument` の選択肢を、画面に出しても安全な短い一覧にする。"""
    values: list[str] = []
    for literal in list(literals)[:6]:
        text = str(literal).replace("`", "").replace("\n", " ").strip()
        if text:
            values.append(f"`{text}`")
    if len(literals) > 6:
        values.append("…")
    return " / ".join(values)


def command_error_embed(
    error: commands.CommandError,
    *,
    command: commands.Command[Any, Any, Any] | None = None,
    prefix: str | None = None,
) -> discord.Embed:
    if isinstance(error, commands.NotOwner):
        return error_embed("オーナー専用です", "このコマンドは Bot オーナーだけが実行できます。")
    if isinstance(error, commands.BotMissingPermissions):
        return error_embed(
            "Bot の権限が不足しています",
            f"Bot に必要な権限: {_permission_list(error.missing_permissions)}\n"
            "サーバー設定 → ロール で Bot のロールに権限を付けてから、もう一度実行してください。",
        )
    if isinstance(error, commands.MissingPermissions):
        return error_embed(
            "権限がありません",
            f"必要な権限: {_permission_list(error.missing_permissions)}\n"
            "権限を持つ人に実行を依頼するか、サーバー設定 → ロール で権限を付けてから、もう一度実行してください。",
        )
    if isinstance(error, commands.CheckFailure):
        # 独自のチェック（バックアップ削除のサーバーオーナー限定など）だけが `user_message` を持つ。
        # discord.py の既定メッセージは英語の内部名を含むため、それ以外は日本語の定型文にする。
        message = getattr(error, "user_message", None) or (
            "このコマンドを実行する権限がありません。サーバー管理者に確認してください。"
        )
        return error_embed("権限がありません", message)
    if isinstance(error, commands.MemberNotFound):
        return error_embed(
            "メンバーが見つかりません",
            "対象のメンバーを指定し直してください（退出済み・ID の誤りの可能性があります）。",
        )
    if isinstance(error, commands.MissingRequiredArgument):
        label = argument_label(error.param.name)
        return error_embed(
            "引数が足りません",
            _argument_error_description(f"「{label}」を指定してください。", command, prefix),
        )
    if isinstance(error, commands.BadLiteralArgument):
        label = argument_label(getattr(error.param, "name", "引数"))
        choices = _literal_choices_text(error.literals)
        base = (
            f"「{label}」は {choices} のいずれかを指定してください。"
            if choices
            else "指定した値の形式や対象を確認して、もう一度実行してください。"
        )
        return error_embed("引数が正しくありません", _argument_error_description(base, command, prefix))
    if isinstance(error, commands.BadArgument):
        # 例外全文（内部の型名など）は出さず、固定の案内にする。
        return error_embed(
            "引数が正しくありません",
            _argument_error_description(
                "指定した値の形式や対象を確認して、もう一度実行してください。", command, prefix
            ),
        )
    if isinstance(error, commands.UserInputError):
        # BadUnionArgument や TooManyArguments など、引数の指定まちがい全般。
        return error_embed(
            "引数が正しくありません",
            _argument_error_description(
                "指定した値の形式や対象を確認して、もう一度実行してください。", command, prefix
            ),
        )
    if isinstance(error, commands.CommandOnCooldown):
        return error_embed("少し待ってください", f"あと {error.retry_after:.1f} 秒で再実行できます。")
    if isinstance(error, commands.CommandInvokeError):
        if isinstance(error.original, discord.Forbidden):
            return error_embed(
                "Discord に拒否されました",
                "Bot の権限やロールの位置を確認してください（サーバー設定 → ロール）。"
                "直らないときはサーバー管理者に連絡してください。",
            )
        if isinstance(error.original, discord.NotFound):
            return error_embed(
                "対象が見つかりません",
                "すでに削除・退出している可能性があります。画面を更新してから、もう一度お試しください。",
            )
    return error_embed("エラーが発生しました", UNEXPECTED_ERROR_GUIDANCE)


def _normalize_for_typo(text: str) -> str:
    """打ち間違い比較用に、全角英数を半角に・英字を小文字に・前後の記号を落とす。"""
    normalized = unicodedata.normalize("NFKC", text).strip().lower()
    return normalized.strip(_TYPO_TRIM_CHARS)


def _suggestable_tokens(raw_input: str) -> list[str]:
    """打ち間違い候補の比較に使うトークン。明らかにコマンドでない入力は空を返す。"""
    normalized = _normalize_for_typo(raw_input)
    if not normalized:
        return []
    tokens = normalized.split()
    first = tokens[0]
    if len(first) < 2 and len(tokens) == 1:
        # `.!a` のような 1 文字だけの入力
        return []
    if not any(char.isalpha() for char in first):
        # `...`・`!!!`・`123` のように記号や数字だけ
        return []
    if len(first) > 1 and len(set(first)) <= 1:
        # `aaaa` のように同じ文字の繰り返しだけ
        return []
    return tokens


def _invocation_variants(command: commands.Command[Any, Any, Any]) -> list[str]:
    """コマンドのプレフィックス呼び出し名（親のエイリアスも含めた全パターン）。"""
    names = [name for name in [command.name, *getattr(command, "aliases", ())] if name]
    parent = getattr(command, "parent", None)
    if parent is None:
        return names
    parent_variants = _invocation_variants(parent)
    return [f"{parent_variant} {name}" for parent_variant in parent_variants for name in names]


def visible_prefix_invocations(bot: commands.Bot, viewer: Viewer) -> list[str]:
    """実行者が見てよいプレフィックスコマンドの呼び出し名（権限・隠しコマンドを考慮）。"""
    invocations: list[str] = []

    def visit(command: commands.Command[Any, Any, Any], *, parents_visible: bool) -> None:
        if not isinstance(command, (commands.HybridCommand, commands.HybridGroup)):
            return
        if not getattr(command, "enabled", True) or is_prefix_only(command):
            # 後方互換の隠しコマンド（スラッシュに同期されないもの）は候補にしない。
            return
        visible = parents_visible and command_visible(command, viewer)
        if not visible:
            return
        if not viewer.in_guild and is_guild_only(command):
            # DM ではサーバー専用コマンドを実行できない。
            return
        is_group = isinstance(command, commands.Group)
        runs_alone = (
            not is_group
            or bool(getattr(command, "invoke_without_command", False))
            or bool(getattr(command, "fallback", None))
        )
        if runs_alone:
            invocations.extend(variant.lower() for variant in _invocation_variants(command))
        children = getattr(command, "commands", None)
        child_commands = children.values() if isinstance(children, Mapping) else children or ()
        for child in child_commands:
            visit(child, parents_visible=visible)

    for top_level in getattr(bot, "commands", ()):
        visit(top_level, parents_visible=True)

    unique: list[str] = []
    seen: set[str] = set()
    for invocation in invocations:
        if invocation not in seen:
            seen.add(invocation)
            unique.append(invocation)
    return unique


def _token_similarity(left: str, right: str) -> float:
    return difflib.SequenceMatcher(None, left, right).ratio()


def prefix_command_suggestions(
    bot: commands.Bot,
    viewer: Viewer,
    raw_input: str,
    *,
    max_candidates: int = TYPO_SUGGESTION_MAX_CANDIDATES,
    cutoff: float = TYPO_SUGGESTION_CUTOFF,
) -> list[str]:
    """打ち間違いに近いプレフィックスコマンドを最大 max_candidates 件返す（近いものが無ければ空）。"""
    tokens = _suggestable_tokens(raw_input)
    if not tokens:
        return []
    invocations = visible_prefix_invocations(bot, viewer)
    if not invocations:
        return []
    # 入力の先頭（〜最大 3 語）を、同じ語数のコマンド呼び出し名と 1 語ずつ比べる。
    # 長い部分一致（`ticket panle` と `ticket close` の `ticket` など）で誤爆しないよう、
    # どの語も cutoff 以上似ていることを条件にし、語数の多い（具体的な）候補から探す。
    for token_count in range(min(len(tokens), TYPO_SUGGESTION_MAX_DEPTH), 0, -1):
        phrase_tokens = tokens[:token_count]
        if token_count == 1 and len(phrase_tokens[0]) < 2:
            break
        scored: list[tuple[float, str]] = []
        for invocation in invocations:
            candidate_tokens = invocation.split()
            if len(candidate_tokens) != token_count:
                continue
            ratios = [
                _token_similarity(left, right) for left, right in zip(phrase_tokens, candidate_tokens, strict=True)
            ]
            if ratios[0] < cutoff or min(ratios) < cutoff:
                continue
            scored.append((sum(ratios) / len(ratios), invocation))
        if scored:
            scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
            return [invocation for _, invocation in scored[:max_candidates]]
    return []


def build_typo_suggestion_text(candidates: Sequence[str]) -> str:
    """打ち間違い候補の返信文（例: 「もしかして `.!help` ですか？」）。"""
    listed = " / ".join(f"`{COMMAND_PREFIX}{candidate}`" for candidate in candidates)
    return f"もしかして {listed} ですか？ コマンド一覧は `/help` で確認できます。"


def _content_after_prefix(ctx: commands.Context[Any]) -> str:
    """メッセージ本文から、プレフィックス（またはメンション）より後ろの入力を取り出す。"""
    content = getattr(getattr(ctx, "message", None), "content", "") or ""
    prefix = getattr(ctx, "prefix", None) or ""
    if prefix and content.startswith(prefix):
        return content[len(prefix) :].strip()
    invoked = getattr(ctx, "invoked_with", None) or ""
    if invoked:
        index = content.find(invoked)
        if index >= 0:
            return content[index:].strip()
    return content.strip()


async def _suggestion_viewer(bot: DiscordBot, ctx: commands.Context[Any]) -> Viewer:
    author = getattr(ctx, "author", None)
    guild = getattr(ctx, "guild", None)
    viewer = await resolve_viewer(bot, author, guild)
    if guild is None:
        # DM は権限を判定できない。ヘルプの参照表示と違い、候補は実行できるものだけに絞る。
        viewer = Viewer(is_bot_owner=viewer.is_bot_owner, is_guild_owner=False, is_admin=False, in_guild=False)
    return viewer


async def reply_command_suggestion(
    bot: DiscordBot,
    ctx: commands.Context[Any],
    *,
    cooldown: TypoSuggestionCooldown | None = None,
) -> str | None:
    """`CommandNotFound` のとき、打ち間違い候補を返信する（返信しなければ・候補が無ければ None）。"""
    raw_input = _content_after_prefix(ctx)
    if not _suggestable_tokens(raw_input):
        return None
    viewer = await _suggestion_viewer(bot, ctx)
    candidates = prefix_command_suggestions(bot, viewer, raw_input)
    if not candidates:
        return None
    key = (
        getattr(getattr(ctx, "guild", None), "id", None) or 0,
        getattr(getattr(ctx, "channel", None), "id", None) or 0,
        getattr(getattr(ctx, "author", None), "id", None) or 0,
    )
    if cooldown is not None and not cooldown.allow(key):
        return None
    text = build_typo_suggestion_text(candidates)
    try:
        await ctx.reply(text, mention_author=False)
    except discord.HTTPException:
        logger.exception("打ち間違い候補の返信に失敗しました")
        return None
    return text


def bridge_snapshot(bot: commands.Bot) -> dict[str, Any]:
    """Web ダッシュボードへ渡す Bot の状態（`services/` は discord に依存しない）。

    統計カウンターの現在値（`counter_stats`）は、カウンターを使っているギルドで更新ループが
    集めてキャッシュした値だけを載せる（20 秒ごとのスナップショットで全ギルドのメンバーを
    数え直さない）。
    """
    latency = bot.latency
    get_cog = getattr(bot, "get_cog", None)
    counters_cog = get_cog("Counters") if callable(get_cog) else None
    guilds: list[dict[str, Any]] = []
    for guild in bot.guilds:
        item = guild_validation_snapshot(guild)
        if counters_cog is not None:
            cached = counters_cog.web_stats(int(guild.id))
            if cached is not None:
                item["counter_stats"] = cached
        guilds.append(item)
    return {
        "ready": bot.is_ready(),
        # ゲートウェイ接続は on_ready / on_resumed / on_disconnect が更新するライブ状態を
        # 使う（ws.open だけでは再接続の RESUME 完了前を接続済みと誤認するため）。
        "gateway_connected": bot_bridge.gateway_connected(),
        "user": str(bot.user) if bot.user else None,
        "guilds": guilds,
        "latency_ms": round(latency * 1000) if math.isfinite(latency) else None,
    }


def build_web_server(
    web_settings: WebSettings,
    *,
    ready_event: asyncio.Event | None = None,
    forwarded_allow_ips: str | None = None,
) -> uvicorn.Server | None:
    """`WEB_ENABLED=false` なら `None`。テストからも組み立てを確認できるよう関数に切り出す。

    リバースプロキシ（Cloudflare Tunnel など）配下では `X-Forwarded-Proto` を信頼しないと
    リクエストが `http` と判定され、Cookie の `Secure` / OAuth2 の戻り先の判定が
    環境によって変わってしまう。そのため接続元の許可を明示する。
    """
    if not web_settings.enabled:
        return None
    from web.app import create_app

    config = uvicorn.Config(
        create_app(settings=web_settings, ready_event=ready_event),
        host=web_settings.host,
        port=web_settings.port,
        log_level="warning",
        lifespan="on",
        proxy_headers=True,
        forwarded_allow_ips=forwarded_allow_ips or web_settings.forwarded_allow_ips,
    )
    return uvicorn.Server(config)


def _get_cog(bot: commands.Bot, name: str) -> Any:
    """Web 連携用に Cog を Any として返す（Cog ごとの独自メソッドを呼ぶため）。"""
    return bot.get_cog(name)


def _cog_for_web_action(bot: commands.Bot, module: str) -> Any:
    """Web から設定を変えたあとに、その機能の Bot 側キャッシュを捨てる Cog を返す。"""
    names = {"levels": "Levels", "sticky": "Sticky"}
    name = names.get(module)
    return bot.get_cog(name) if name else None


async def web_action(bot: DiscordBot, name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Web ダッシュボードから Bot 側の処理を呼ぶ（同じイベントループ上で実行する）。

    `services/bot_bridge.py` の操作ランナーとして登録する。Web は Discord の
    オブジェクトを持たないため、ライブ状態が必要な操作（構成バックアップの作成）と、
    メモリ上の設定キャッシュの破棄だけをここで受ける。
    失敗は呼び出し側（Web）へ例外で返し、画面に理由を出す。
    """
    guild_id = int(payload.get("guild_id") or 0)
    if name == "perm_audit.member_counts":
        # 権限監査（Web の `/guilds/{id}/audit`）用に、管理者権限を持つ人間と Bot の実人数を数える。
        guild = bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        from cogs.perm_audit import count_admin_members

        admin_members, admin_bots = count_admin_members(guild)
        if admin_members is None or admin_bots is None:
            return {
                "ok": False,
                "reason": "メンバー一覧の読み込みが完了していないため、管理者権限の人数を確認できません。",
            }
        return {"ok": True, "admin_members": admin_members, "admin_bots": admin_bots}

    if name == "invites.refresh_cache":
        guild = bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        invites = cast("Invites", bot.get_cog("Invites"))
        if invites is None:
            return {"ok": False, "reason": "招待トラッカーの Cog が読み込まれていません。"}
        ok, problem = await invites.refresh_cache(guild)
        return {"ok": ok, "reason": problem}

    if name == "levels.set_enabled":
        loaded = bot.get_cog("Levels")
        if loaded is None:
            raise RuntimeError("レベル機能の Cog が読み込まれていません。")
        levels = cast("Levels", loaded)
        # コマンドと同じロック・キャッシュ・OFF 時のバッファ破棄を通す（未確定 XP を捨てる）。
        before, after = await levels.apply_enabled_change(
            guild_id,
            enabled=None if payload.get("enabled") is None else bool(payload.get("enabled")),
            actor_id=payload.get("actor_id"),
            actor_name=payload.get("actor_name"),
        )
        return {"before": bool(before), "after": bool(after)}

    if name in {
        "channel.check_private",
        "channel.check_send",
        "starboard.check_source",
        "sticky.check_channel",
        "counters.check_channel",
    }:
        guild = bot.get_guild(guild_id)
        if guild is None:
            return {"checked": False, "problem": "Bot がこのサーバーに参加していません。"}
        channel_id = int(payload.get("channel_id") or 0)
        # 公開範囲・NSFW・権限は変わり得るため、キャッシュを使わず REST で取り直す。
        try:
            channel = await guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden):
            return {"checked": True, "problem": "このサーバーのチャンネルが見つかりません（権限を確認できません）。"}
        except discord.HTTPException:
            return {"checked": False, "problem": None}
        if name == "channel.check_private":
            return {
                "checked": True,
                "problem": private_log_channel_problem(channel, guild, guild.me, label="ログ送信先"),
            }
        if name == "channel.check_send":
            member = guild.me
            if member is None:
                return {"checked": True, "problem": "Bot のメンバー情報を取得できません。"}
            if not isinstance(channel, discord.TextChannel):
                return {"checked": True, "problem": "投稿先にはテキストチャンネルを指定してください。"}
            permissions = channel.permissions_for(member)
            if not permissions.send_messages:
                return {"checked": True, "problem": f"{channel.mention} にメッセージを送る権限がありません。"}
            if not permissions.embed_links:
                return {
                    "checked": True,
                    "problem": f"{channel.mention} に埋め込みリンクを貼る権限がありません（Embed で投稿します）。",
                }
            return {"checked": True, "problem": None}

        if name == "starboard.check_source":
            starboard = cast("Starboard", bot.get_cog("Starboard"))
            if starboard is None:
                return {"checked": False, "problem": "スターボードの Cog が読み込まれていません。"}
            return {"checked": True, "problem": starboard._target_problem(channel, guild)}
        if name == "counters.check_channel":
            counters = cast("Counters", bot.get_cog("Counters"))
            if counters is None:
                return {"checked": False, "problem": None}
            return {"checked": True, "problem": counters.web_channel_problem(guild, channel)}
        sticky = cast("Sticky", bot.get_cog("Sticky"))
        if sticky is None:
            return {"checked": False, "problem": "固定メッセージの Cog が読み込まれていません。"}
        return {"checked": True, "problem": sticky.web_channel_problem(guild_id, channel_id)}

    if name == "sticky.sync":
        sticky = cast("Sticky", bot.get_cog("Sticky"))
        if sticky is None:
            return {"ok": False, "reason": "固定メッセージの Cog が読み込まれていません。"}
        raw_channel_id = payload.get("channel_id")
        return await sticky.web_sync(guild_id, channel_id=int(raw_channel_id) if raw_channel_id else None)

    if name == "sticky.delete":
        sticky = cast("Sticky", bot.get_cog("Sticky"))
        if sticky is None:
            return {"ok": False, "reason": "固定メッセージの Cog が読み込まれていません。"}
        return await sticky.web_delete(
            guild_id,
            int(payload.get("channel_id") or 0),
            actor_id=payload.get("actor_id"),
            actor_name=payload.get("actor_name"),
            expected_created_at=payload.get("expected_created_at") or None,
        )

    if name in {
        "verify.publish",
        "verify.delete",
        "verify.web_complete",
        "verify.bulk_approve",
        "verify.bulk_reject",
        "verify.pending_names",
    }:
        verify = cast("Verify", bot.get_cog("Verify"))
        if verify is None:
            raise RuntimeError("認証パネルの Cog が読み込まれていません。")
        if name == "verify.publish":
            return await verify.web_publish(
                guild_id,
                actor_id=payload.get("actor_id"),
                actor_name=payload.get("actor_name"),
            )
        if name == "verify.delete":
            return await verify.web_delete(guild_id, actor_id=payload.get("actor_id"))
        if name == "verify.web_complete":
            return await verify.web_complete(
                guild_id,
                int(payload.get("user_id") or 0),
                expected_version=str(payload.get("expected_version") or "") or None,
                token_hash=str(payload.get("token_hash") or "") or None,
                actor_name=payload.get("actor_name"),
            )
        if name == "verify.bulk_approve":
            expected_text = str(payload.get("expected_count") or "").strip()
            expected_count = int(expected_text) if expected_text.isdigit() else None
            cutoff = str(payload.get("cutoff") or "").strip() or None
            return await verify.web_bulk_approve(
                guild_id,
                actor_id=payload.get("actor_id"),
                actor_name=payload.get("actor_name"),
                limit=int(payload.get("limit") or 25),
                expected_count=expected_count,
                cutoff=cutoff,
            )
        if name == "verify.bulk_reject":
            expected_text = str(payload.get("expected_count") or "").strip()
            expected_count = int(expected_text) if expected_text.isdigit() else None
            cutoff = str(payload.get("cutoff") or "").strip() or None
            return await verify.web_bulk_reject(
                guild_id,
                actor_id=payload.get("actor_id"),
                actor_name=payload.get("actor_name"),
                expected_count=expected_count,
                cutoff=cutoff,
            )
        return await verify.web_pending_names(guild_id, payload.get("user_ids") or [])

    if name in {"giveaway.create", "giveaway.edit", "giveaway.end", "giveaway.reroll"}:
        giveaway = cast("Giveaway", bot.get_cog("Giveaway"))
        if giveaway is None:
            raise RuntimeError("抽選の Cog が読み込まれていません。")
        actor_id = payload.get("actor_id")
        actor_name = payload.get("actor_name")
        if name == "giveaway.create":
            return await giveaway.web_create(
                guild_id,
                channel_id=int(payload.get("channel_id") or 0),
                prize=str(payload.get("prize") or ""),
                winners=int(payload.get("winners") or 1),
                seconds=int(payload.get("seconds") or 0),
                required_role_id=int(payload["required_role_id"]) if payload.get("required_role_id") else None,
                actor_id=actor_id,
                actor_name=actor_name,
            )
        message_id = int(payload.get("message_id") or 0)
        if not message_id:
            return {"ok": False, "reason": "抽選のメッセージ ID が正しくありません。"}
        if name == "giveaway.edit":
            return await giveaway.web_edit(
                guild_id,
                message_id,
                prize=payload.get("prize") or None,
                winners=int(payload["winners"]) if payload.get("winners") not in (None, "") else None,
                extend_seconds=int(payload["extend_seconds"])
                if payload.get("extend_seconds") not in (None, "")
                else None,
                actor_id=actor_id,
                actor_name=actor_name,
            )
        if name == "giveaway.end":
            return await giveaway.web_end(guild_id, message_id, actor_id=actor_id, actor_name=actor_name)
        return await giveaway.web_reroll(guild_id, message_id, actor_id=actor_id, actor_name=actor_name)

    if name in {"event.create", "event.close", "event.cancel", "event.remind"}:
        event_cog = cast("Event", bot.get_cog("Event"))
        if event_cog is None:
            raise RuntimeError("イベント募集の Cog が読み込まれていません。")
        actor_id = payload.get("actor_id")
        actor_name = payload.get("actor_name")
        if name == "event.create":
            reminder_value = payload.get("reminder_minutes")
            return await event_cog.web_create(
                guild_id,
                channel_id=int(payload.get("channel_id") or 0),
                title=str(payload.get("title") or ""),
                starts_at=str(payload.get("starts_at") or ""),
                capacity=int(payload.get("capacity") or 0),
                reminder_minutes=int(reminder_value) if reminder_value not in (None, "") else None,
                description=str(payload.get("description") or ""),
                actor_id=actor_id,
                actor_name=actor_name,
            )
        event_id = int(payload.get("event_id") or 0)
        if not event_id:
            return {"ok": False, "reason": "イベント ID が正しくありません。"}
        if name == "event.close":
            revision = payload.get("expected_revision")
            return await event_cog.web_close(
                guild_id,
                event_id,
                actor_id=actor_id,
                actor_name=actor_name,
                expected_revision=int(revision) if revision not in (None, "") else None,
            )
        if name == "event.cancel":
            revision = payload.get("expected_revision")
            return await event_cog.web_cancel(
                guild_id,
                event_id,
                actor_id=actor_id,
                actor_name=actor_name,
                expected_revision=int(revision) if revision not in (None, "") else None,
            )
        return await event_cog.web_remind(guild_id, event_id, actor_id=actor_id, actor_name=actor_name)

    if name == "announce.test":
        announce = cast("Announce", bot.get_cog("Announce"))
        if announce is None:
            raise RuntimeError("定期アナウンスの Cog が読み込まれていません。")
        return await announce.send_now(
            guild_id,
            int(payload.get("announcement_id") or 0),
            actor_id=payload.get("actor_id"),
            actor_name=payload.get("actor_name"),
            source="Web ダッシュボード",
        )

    if name == "ticket.web_reply":
        # Web ダッシュボードからのスタッフ返信。送信の直前に Cog 側で設定・チケット状態・
        # チャンネルの存在・Bot の送信権限を再検証する（fail-closed）。
        tickets_cog = cast("Tickets", bot.get_cog("Tickets"))
        if tickets_cog is None:
            return {"ok": False, "reason": "チケットの機能が読み込まれていません。"}
        return await tickets_cog.web_reply(
            guild_id,
            int(payload.get("ticket_id") or 0),
            body=payload.get("body") or "",
            actor_id=payload.get("actor_id"),
            actor_name=payload.get("actor_name") or "スタッフ",
        )

    if name == "ticket.visible_channels":
        # Web の対応中チケット一覧に出す前に、実行者が各チケットチャンネルを閲覧できるかを
        # Discord の権限で確かめる（「サーバーを管理」だけの人に非公開チケットを見せない）。
        tickets_cog = cast("Tickets", bot.get_cog("Tickets"))
        if tickets_cog is None:
            return {"ok": False, "visible": [], "reason": "チケットの機能が読み込まれていません。"}
        return await tickets_cog.actor_visible_channels(
            guild_id, payload.get("actor_id"), payload.get("channel_ids") or []
        )

    if name == "config.changed":
        module = str(payload.get("module") or "")
        cog = _cog_for_web_action(bot, module)
        if cog is None:
            return {"changed": False}
        # Levels は `forget_config`、Sticky は `forget_guild`（どちらも引数はギルド ID）。
        forget = getattr(cog, "forget_config", None) or getattr(cog, "forget_guild", None)
        if forget is None:
            return {"changed": False}
        forget(guild_id)
        logger.info("Web からの変更に合わせて %s の設定キャッシュを破棄しました guild=%s", module, guild_id)
        return {"changed": True}

    if name == "backup.create":
        if not bot.is_ready():
            # 起動直後・再接続中はギルドのキャッシュがまだ無い（「参加していない」と誤解させない）。
            raise bot_bridge.BotUnavailable(
                "Bot の接続がまだ完了していません。数秒待ってから、もう一度お試しください。"
            )
        guild = bot.get_guild(guild_id)
        if guild is None:
            raise RuntimeError("Bot がこのサーバーに参加していないため、バックアップを作成できません。")
        snapshot = await backup_service.create_snapshot(
            bot.db,
            guild_id=guild_id,
            payload=snapshot_payload(guild, exclude_channel_ids=await tempvoice_room_ids(bot.db, guild_id)),
            kind=backup_service.KIND_MANUAL,
            created_by=payload.get("actor_id"),
        )
        # 保存できた時点で監査記録を残す（`/backup create` と同じ経路）。
        await backup_service.record_created(
            bot.db,
            guild_id,
            snapshot,
            actor_id=payload.get("actor_id"),
            actor_name=payload.get("actor_name"),
        )
        return {
            "id": snapshot.id,
            "kind": snapshot.kind,
            "role_count": snapshot.role_count,
            "channel_count": snapshot.channel_count,
            "size_bytes": snapshot.size_bytes,
            "created_at": snapshot.created_at,
        }

    if name in {"ngword.automod_sync", "ngword.automod_remove"}:
        # Web からの NGワード → Discord 純正 AutoMod 同期（`/filter automod sync|remove` と同じ処理）。
        anti_raid = cast("AntiRaid", bot.get_cog("AntiRaid"))
        if anti_raid is None:
            return {"ok": False, "reason": "荒らし対策の Cog が読み込まれていません。"}
        if not bot.is_ready():
            return {"ok": False, "reason": "Bot の接続がまだ完了していません。数秒待ってからお試しください。"}
        guild = bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        raw_actor = payload.get("actor_id")
        try:
            actor_id = int(raw_actor) if raw_actor not in (None, "") else None
        except (TypeError, ValueError):
            actor_id = None
        actor_name = str(payload.get("actor_name") or "Web ダッシュボード")
        if name == "ngword.automod_remove":
            report = await anti_raid.automod_remove(guild, actor_id=actor_id, actor_name=actor_name)
        else:
            report = await anti_raid.automod_sync(guild, actor_id=actor_id, actor_name=actor_name)
        # `reason` は失敗理由（成功時は None）。画面がそのまま使える形で返す。
        return report.to_dict()

    if name == "antiraid.panic":
        # Web からの緊急ロックダウン。Discord の `/panic` と同じく全テキストチャンネルの
        # `@everyone` の送信権限を止め、復旧情報を `lockdown` に保存する。
        # ギルドが opt-in していれば、あわせて Discord 純正の Incident Actions
        # （招待の一時停止・DM 制限）も設定する（失敗してもチャンネルのロックは止めない）。
        from cogs.antiraid import _apply_panic_incident_actions
        from services import guild_settings
        from services import lockdown as lockdown_service

        guild = bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        if not bot.is_ready():
            return {"ok": False, "reason": "Bot の接続がまだ完了していません。数秒待ってからお試しください。"}
        if not guild.me.guild_permissions.manage_channels:
            return {"ok": False, "reason": "Bot に「チャンネルの管理」権限がないためロックダウンを開始できません。"}
        raw_actor = payload.get("actor_id")
        try:
            actor_id = int(raw_actor) if raw_actor not in (None, "") else None
        except (TypeError, ValueError):
            actor_id = None
        incident_applied = False
        incident_until: str | None = None
        incident_error: str | None = None
        incident_attempted: list[str] = []
        async with lockdown_service.guild_lock(guild.id):
            if await lockdown_service.get_active(bot.db, guild.id) is not None:
                return {"ok": False, "reason": "すでに緊急ロックダウンが実行中です。"}
            channels = list(guild.text_channels)
            previous: dict[str, Any] = {}
            for channel in channels:
                previous[str(channel.id)] = channel.overwrites_for(guild.default_role).send_messages
            started = await lockdown_service.begin(bot.db, guild.id, previous)
            if started is None:
                return {"ok": False, "reason": "すでに緊急ロックダウンが実行中です。"}
            locked = 0
            for channel in channels:
                try:
                    overwrite = channel.overwrites_for(guild.default_role)
                    cast(Any, overwrite).send_messages = False
                    await channel.set_permissions(guild.default_role, overwrite=overwrite, reason="緊急ロックダウン")
                    locked += 1
                except discord.HTTPException:
                    logger.warning("チャンネルのロックに失敗しました channel=%s", channel.id)
            if previous and locked == 0:
                await lockdown_service.finish(bot.db, guild.id)
                return {"ok": False, "reason": "どのチャンネルもロックできませんでした。Bot の権限を確認してください。"}
            settings = await guild_settings.get_settings(bot.db, guild.id)
            if getattr(settings, "panic_incident_actions_enabled", False):
                try:
                    record, incident_error, incident_attempted = await _apply_panic_incident_actions(
                        bot.db, guild, settings, started_at=started.started_at, actor_id=actor_id
                    )
                except Exception:  # noqa: BLE001 - フェイルセーフ: チャンネルのロックは完了させる
                    logger.exception("緊急ロックダウンの Incident Actions の適用で予期しない失敗 guild=%s", guild.id)
                    record, incident_error = None, "Discord への通信に失敗しました"
                    incident_attempted = list(lockdown_service.INCIDENT_ACTION_KEYS)
                if record is not None:
                    incident_applied = True
                    incident_until = record.until
        return {
            "ok": True,
            "locked": locked,
            "total": len(previous),
            "incident_applied": incident_applied,
            "incident_until": incident_until,
            "incident_error": incident_error,
            "incident_attempted": incident_attempted,
            "incident_skipped": bool(
                getattr(settings, "panic_incident_actions_enabled", False)
                and not incident_applied
                and not incident_error
            ),
        }

    if name == "antiraid.unpanic":
        # Web からの解除。`/panic off` と同じ復元処理を通す（失敗したチャンネルは残す）。
        # Moriq が設定した Incident Actions（招待の一時停止・DM 制限）もここで戻す。
        from cogs.antiraid import _incident_labels, _release_lockdown_with_result
        from services import lockdown as lockdown_service

        guild = bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        active_before = await lockdown_service.get_active(bot.db, guild.id)
        before_pending = list(active_before.incident_actions.pending) if active_before is not None else []
        had_incident = bool(before_pending)
        (
            restored,
            remaining,
            finished,
            panel_message_id,
            incident_pending,
            incident_error,
            incident_skipped,
        ) = await _release_lockdown_with_result(bot, guild)
        if not finished:
            return {"ok": False, "reason": "緊急ロックダウンは実行されていません。"}
        incident_cleared_keys = [
            key for key in before_pending if key not in incident_pending and key not in incident_skipped
        ]
        if remaining or incident_pending:
            reasons: list[str] = []
            if remaining:
                reasons.append(
                    f"{restored} 件を復元しましたが、{len(remaining)} 件のチャンネルを復元できませんでした。"
                )
            if incident_pending:
                reasons.append(
                    f"{_incident_labels(incident_pending)} を解除できませんでした: {incident_error or '理由不明'}。"
                )
            if incident_skipped:
                reasons.append(
                    f"{_incident_labels(incident_skipped)}は外部で変更/解除されていたため未解除（スキップ）しました。"
                )
            reasons.append("もう一度お試しください。")
            return {
                "ok": False,
                "partial": True,
                "restored": restored,
                "remaining": len(remaining),
                "incident_pending": incident_pending,
                "incident_cleared_keys": incident_cleared_keys,
                "incident_skipped": incident_skipped,
                "reason": "".join(reasons),
            }
        if panel_message_id is not None:
            from services import view_state

            await view_state.delete(bot.db, panel_message_id)
        return {
            "ok": True,
            "restored": restored,
            "incident_cleared": bool(had_incident),
            "incident_cleared_keys": incident_cleared_keys,
            "incident_skipped": incident_skipped,
        }

    if name == "antiraid.incident_status":
        # Web の荒らし対策画面に表示する、Discord 側の一時停止・DM 制限の現在値。
        from cogs.antiraid import _discord_time_iso

        guild = bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        if not bot.is_ready():
            return {"ok": False, "reason": "Bot の接続がまだ完了していません。数秒待ってからお試しください。"}
        return {
            "ok": True,
            "invites_paused_until": _discord_time_iso(getattr(guild, "invites_paused_until", None)),
            "dms_paused_until": _discord_time_iso(getattr(guild, "dms_paused_until", None)),
            "raid_detected_at": _discord_time_iso(getattr(guild, "raid_detected_at", None)),
            "dm_spam_detected_at": _discord_time_iso(getattr(guild, "dm_spam_detected_at", None)),
        }

    if name == "antiraid.incident_clear":
        # Web からの手動解除。Moriq が設定した招待停止・DM 制限だけを戻す。
        from cogs.antiraid import _clear_incident_actions_for_guild

        guild = bot.get_guild(guild_id)
        if guild is None:
            return {"ok": False, "reason": "Bot がこのサーバーに参加していません。"}
        if not bot.is_ready():
            return {"ok": False, "reason": "Bot の接続がまだ完了していません。数秒待ってからお試しください。"}
        return await _clear_incident_actions_for_guild(bot, guild)

    raise ValueError(f"未対応の操作です: {name}")


class DiscordBot(commands.Bot):
    def __init__(self, *, settings: Settings, db: Database) -> None:
        intents = discord.Intents.default()
        # 特権インテント。Discord Developer Portal 側でも ON にしないと届かない。
        intents.members = True
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(".!"),
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            help_command=None,  # 既定 help はハイブリッドでないため無効化
        )
        self.settings = settings
        self.db = db
        # Web ダッシュボードが同じ DB に接続する前に、マイグレーション完了を伝える。
        self.db_ready = asyncio.Event()
        # `/restart` `/update` 用: 併走している Web サーバーの実体と、再起動の要求フラグ。
        self.web_server: uvicorn.Server | None = None
        self.restart_requested: bool = False
        # コマンドの打ち間違い候補の連投を抑えるクールダウン。
        self.typo_cooldown = TypoSuggestionCooldown()

    async def setup_hook(self) -> None:
        self.tree.on_error = self.on_tree_error  # type: ignore[method-assign]
        await self.db.connect()
        self.db_ready.set()
        for extension in INITIAL_COGS:
            await self.load_extension(extension)
            logger.info("Cog をロードしました: %s", extension)
        if self.settings.dev_guild_id is not None:
            guild = discord.Object(id=self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info("開発ギルドへ即時同期しました: %s (%d 件)", self.settings.dev_guild_id, len(synced))

    async def on_ready(self) -> None:
        logger.info("ログインしました: %s (id=%s)", self.user, getattr(self.user, "id", None))
        # READY 後のキャッシュ準備中に切断した場合、遅れて届いた on_ready で再接続完了と
        # 誤認しないよう、いま WebSocket が開いているときだけ接続済みにする。
        ws = getattr(self, "ws", None)
        if not self.is_closed() and ws is not None and getattr(ws, "open", False):
            bot_bridge.set_gateway_connected(True)
        if not self.bridge_loop.is_running():
            self.bridge_loop.start()

    async def on_resumed(self) -> None:
        """ゲートウェイの RESUME が完了した（再接続中は `on_disconnect` で false にしておく）。"""
        bot_bridge.set_gateway_connected(True)

    async def on_disconnect(self) -> None:
        """ゲートウェイの接続が切れた（次のスナップショット更新を待たずに反映する）。"""
        bot_bridge.set_gateway_connected(False)

    @tasks.loop(seconds=bot_bridge.SNAPSHOT_REFRESH_SECONDS)
    async def bridge_loop(self) -> None:
        """Web ダッシュボード向けの状態スナップショットを定期的に更新する。"""
        bot_bridge.set_snapshot(bridge_snapshot(self))

    @bridge_loop.before_loop
    async def before_bridge_loop(self) -> None:
        await self.wait_until_ready()

    async def close(self) -> None:
        bot_bridge.set_gateway_connected(False)
        if self.bridge_loop.is_running():
            self.bridge_loop.cancel()
        # 先に Cog を外す（`cog_unload()` が未確定の XP などを DB へ書き出すため）。
        await super().close()
        await self.db.close()

    async def restart(self, *, delay: float = 1.0) -> None:
        """Bot と Web サーバーを閉じてからプロセスを再起動する（`/restart` `/update` 用）。

        先に `should_exit` を立てて uvicorn を正常終了させ（待ち受けポートを解放）、
        `close()` で Bot の接続・DB を閉じる。実際の再起動は `main()` が
        `restart_process()`（systemd は `Restart=on-failure`、直実行は `os.execv`）で行う。
        """
        self.restart_requested = True
        if delay > 0:
            # 応答の Embed を送り切ってから落とす。
            await asyncio.sleep(delay)
        if self.web_server is not None:
            self.web_server.should_exit = True
        await self.close()

    async def _record_command(self, command_name: str | None, guild_id: int | None, *, success: bool) -> None:
        if not command_name or not self.db.connected:
            return
        try:
            await command_stats.record(self.db, guild_id=guild_id, command=command_name, success=success)
        except Exception:
            logger.exception("コマンド実行統計の記録に失敗しました: %s", command_name)

    async def on_command_completion(self, ctx: commands.Context) -> None:
        # スラッシュ実行は `on_app_command_completion` でも通知されるため、二重計上を避ける。
        if ctx.interaction is not None:
            return
        await self._record_command(
            ctx.command.qualified_name if ctx.command else None,
            ctx.guild.id if ctx.guild else None,
            success=True,
        )

    async def on_app_command_completion(
        self, interaction: discord.Interaction, command: app_commands.Command | app_commands.ContextMenu
    ) -> None:
        await self._record_command(command.qualified_name, interaction.guild_id, success=True)

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        """スラッシュ実行のチェック失敗・引数エラーはここに来る。"""
        await self._record_command(
            interaction.command.qualified_name if interaction.command else None,
            interaction.guild_id,
            success=False,
        )
        if isinstance(error, app_commands.CommandInvokeError):
            original = error.original
            if isinstance(original, commands.CommandError):
                embed = command_error_embed(
                    original,
                    command=self._command_for_interaction(interaction),
                    prefix="/",
                )
            elif isinstance(original, discord.Forbidden):
                embed = error_embed(
                    "Discord に拒否されました",
                    "Bot の権限やロールの位置を確認してください（サーバー設定 → ロール）。"
                    "直らないときはサーバー管理者に連絡してください。",
                )
            else:
                logger.exception("スラッシュコマンドで例外が発生しました", exc_info=original)
                embed = error_embed("エラーが発生しました", UNEXPECTED_ERROR_GUIDANCE)
        elif isinstance(error, app_commands.BotMissingPermissions):
            embed = error_embed(
                "Bot の権限が不足しています",
                f"Bot に必要な権限: {_permission_list(error.missing_permissions)}\n"
                "サーバー設定 → ロール で Bot のロールに権限を付けてから、もう一度実行してください。",
            )
        elif isinstance(error, app_commands.MissingPermissions):
            embed = error_embed(
                "権限がありません",
                f"必要な権限: {_permission_list(error.missing_permissions)}\n"
                "権限を持つ人に実行を依頼するか、サーバー設定 → ロール で権限を付けてから、もう一度実行してください。",
            )
        elif isinstance(error, app_commands.CheckFailure):
            embed = error_embed(
                "権限がありません",
                "このコマンドを実行する権限がありません。サーバー管理者に確認してください。",
            )
        elif isinstance(error, app_commands.CommandOnCooldown):
            embed = error_embed("少し待ってください", f"あと {error.retry_after:.1f} 秒で再実行できます。")
        else:
            logger.error("スラッシュコマンドのエラー: %r", error)
            embed = error_embed("エラーが発生しました", UNEXPECTED_ERROR_GUIDANCE)

        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    def _command_for_interaction(self, interaction: discord.Interaction) -> commands.Command[Any, Any, Any] | None:
        """スラッシュ実行されたコマンドに対応するハイブリッドコマンドを返す（引数案内用）。"""
        qualified_name = getattr(interaction.command, "qualified_name", None)
        if not qualified_name:
            return None
        get_command = getattr(self, "get_command", None)
        if not callable(get_command):
            return None
        command = get_command(qualified_name)
        return command if isinstance(command, commands.Command) else None

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        """プレフィックス実行と、ハイブリッドコマンドの実行時例外はここに来る。"""
        if isinstance(error, commands.CommandNotFound):
            # 打ち間違いには、実行できる（見てよい）コマンドの中から近い候補だけを返す。
            await reply_command_suggestion(self, ctx, cooldown=getattr(self, "typo_cooldown", None))
            return
        await self._record_command(
            ctx.command.qualified_name if ctx.command else None,
            ctx.guild.id if ctx.guild else None,
            success=False,
        )
        embed = command_error_embed(error, command=ctx.command, prefix=ctx.prefix)
        if isinstance(error, commands.CommandInvokeError):
            logger.exception("コマンド内で例外が発生しました", exc_info=error.original)
        else:
            logger.info("コマンドエラー: %r", error)
        try:
            if ctx.interaction is not None:
                # スラッシュ／ハイブリッド実行のエラーは、実行した本人だけに見せる
                # （チャンネルに内部エラーを晒さない）。
                if ctx.interaction.response.is_done():
                    await ctx.interaction.followup.send(embed=embed, ephemeral=True)
                else:
                    await ctx.interaction.response.send_message(embed=embed, ephemeral=True)
            else:
                await ctx.reply(embed=embed, mention_author=False)
        except discord.HTTPException:
            logger.exception("エラー Embed の送信に失敗しました")


async def run_bot_and_web(bot: DiscordBot, settings: Settings) -> None:
    """Bot と Web ダッシュボードを同じイベントループで並行起動する。

    どちらかが終わったら、もう一方も **正常終了** させてから戻る（`/restart` で
    Web の待ち受けポートを確実に閉じてからプロセスを入れ替えるため）。
    """
    web_server = build_web_server(
        WebSettings.from_settings(settings),
        ready_event=bot.db_ready,
        forwarded_allow_ips=settings.web_forwarded_allow_ips,
    )
    # `/restart` から Web サーバーを止められるように持たせる。
    bot.web_server = web_server
    # Web からライブ状態が要る操作（バックアップ作成・設定キャッシュの破棄）を呼べるようにする。
    bot_bridge.set_action_runner(lambda name, payload: web_action(bot, name, payload))
    bot_task: asyncio.Task[Any] = asyncio.create_task(bot.start(settings.token), name="discord-bot")
    tasks_set: set[asyncio.Task[Any]] = {bot_task}
    if web_server is not None:
        tasks_set.add(asyncio.create_task(web_server.serve(), name="web-dashboard"))
        logger.info("Web ダッシュボードを起動しました: http://%s:%s", settings.web_host, settings.web_port)
    else:
        logger.info("WEB_ENABLED=false のため Web ダッシュボードは起動しません。")
    try:
        done, pending = await asyncio.wait(tasks_set, return_when=asyncio.FIRST_COMPLETED)
        if web_server is not None and not getattr(web_server, "should_exit", False):
            # uvicorn に正常終了を指示し、待ち受けポートを閉じさせる。
            web_server.should_exit = True
        if pending:
            finished, still_pending = await asyncio.wait(pending, timeout=WEB_SHUTDOWN_TIMEOUT)
            for task in still_pending:
                task.cancel()
            for task in still_pending:
                with suppress(asyncio.CancelledError):
                    await task
            done |= finished
        for task in done:
            exception = task.exception()
            if exception is not None:
                raise exception
    finally:
        bot_bridge.set_action_runner(None)
        for task in tasks_set:
            if not task.done():
                task.cancel()


def sync_env_at_startup() -> None:
    """起動時に `.env.example` との差分だけを `.env` に追記する（値はログに出さない）。

    失敗しても起動は止めない（今の設定のまま動かし、警告だけ残す）。
    """
    try:
        result = update_service.sync_env_from_example()
    except Exception:
        logger.exception("`.env` の自動補完で予期しないエラーが発生しました")
        return
    if result.added_keys:
        logger.warning("`.env` に不足していた項目を追加しました（値は表示しません）: %s", ", ".join(result.added_keys))
    elif not result.ok:
        logger.warning("`.env` の自動補完に失敗しました: %s", result.summary)
    elif result.skipped:
        logger.warning("`.env` の自動補完: %s", result.summary)
    if result.malformed_keys:
        logger.warning(
            "`.env.example` の値が正しく閉じていないため追加しなかった項目（値は表示しません）: %s",
            ", ".join(result.malformed_keys),
        )


async def main() -> None:
    # 新しいバージョンで増えた設定項目を、起動前に `.env` へ補っておく（既存の値は変えない）。
    sync_env_at_startup()
    settings = load_settings()
    level = logging.getLevelName(settings.log_level.upper())
    if not isinstance(level, int):
        raise ValueError(f"LOG_LEVEL が不正です: {settings.log_level}")
    discord.utils.setup_logging(level=level)
    bot = DiscordBot(settings=settings, db=Database(settings.db_path))
    async with bot:
        await run_bot_and_web(bot, settings)
    if bot.restart_requested:
        # Bot・Web（ポート 8080）は閉じた状態なので、そのままプロセスを入れ替える。
        logger.info("再起動します（Web サーバーは停止済み）")
        restart_process()


if __name__ == "__main__":
    asyncio.run(main())
