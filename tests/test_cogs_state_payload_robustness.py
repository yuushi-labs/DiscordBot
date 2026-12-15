"""永続 View が読む `view_states` の payload が壊れていても、ボタンが無応答で落ちないことを確かめる。

`view_states` の payload は SQLite の JSON 文字列なので、古い形式の行・手で書き換えられた行・
別バージョンが書いた行では、数値のはずの項目が文字列や欠落になり得る。永続ボタンは
`timeout=None` で誰でも押せるため、ここで `int()` が例外を投げると、押した人には
「インタラクションに失敗しました」だけが出て、何も案内が返らない。

対象:
- `cogs/antiraid.py` 検知ログの「誤検知として解除」ボタン
- `cogs/tools.py` `/embed` の編集フォームを開くボタン・編集可否の判定
- `cogs/backup.py` バックアップ削除の確認ボタン
- `cogs/levels.py` XP リセットの確認ボタン
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import antiraid as antiraid_cog
from cogs import levels as levels_cog
from cogs import tools as tools_cog
from cogs.backup import BackupDeleteView
from services import levels as levels_service
from services import view_state

GUILD = 99
MESSAGE = 9001


def _member(*, permissions: discord.Permissions, member_id: int = 42) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.bot = False
    member.guild_permissions = permissions
    member.roles: list[discord.Role] = []
    member.mention = f"<@{member_id}>"
    return member


def _interaction(bot, *, user, guild=None, message=None, channel=None):
    return SimpleNamespace(
        client=bot,
        user=user,
        guild=guild if guild is not None else SimpleNamespace(id=GUILD),
        guild_id=GUILD,
        message=message if message is not None else SimpleNamespace(id=MESSAGE, edit=AsyncMock()),
        channel=channel,
        data={},
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            edit_message=AsyncMock(),
            is_done=lambda: False,
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _sent_embed(interaction: SimpleNamespace) -> discord.Embed:
    """最初の応答（response か followup）で送った Embed を取り出す。"""
    if interaction.response.send_message.await_args is not None:
        return interaction.response.send_message.await_args.kwargs["embed"]
    return interaction.followup.send.await_args.kwargs["embed"]


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# 荒らし対策: 検知ログの解除ボタン
# --------------------------------------------------------------------------- #
class _FakeAntiRaidCog:
    def __init__(self, bot) -> None:
        self.bot = bot
        self.forgotten: list[tuple[int, int]] = []

    def forget_stage(self, guild_id: int, user_id: int) -> None:
        self.forgotten.append((guild_id, user_id))


@pytest.mark.parametrize(
    "payload",
    [
        {},  # 項目が無い
        {"detection_id": "abc", "user_id": 7},  # 数値でない
        {"detection_id": 5},  # user_id が無い
        {"detection_id": None, "user_id": None},
        # `int()` が黙って変換してしまう値（別の対象を解除してしまうため読めない扱い）
        {"detection_id": True, "user_id": 7},
        {"detection_id": 5.9, "user_id": 7},
        {"detection_id": 0, "user_id": 7},
        {"detection_id": float("inf"), "user_id": 7},
        {"detection_id": "\u00b2", "user_id": 7},  # isdigit() は真だが int() が失敗する
        {"detection_id": "--5", "user_id": 7},
        {"detection_id": "9" * 5000, "user_id": 7},  # 変換上限を超える数字列
    ],
)
async def test_antiraid_release_with_broken_payload_answers_in_japanese(bot, db, payload):
    await view_state.save(db, message_id=MESSAGE, guild_id=GUILD, kind="detection_alert", payload=payload)
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(administrator=True)),
        message=SimpleNamespace(id=MESSAGE),
    )
    view = antiraid_cog.DetectionReleaseView(_FakeAntiRaidCog(bot))

    await view.release.callback(interaction)  # 例外を投げないこと

    embed = _sent_embed(interaction)
    assert embed.color == discord.Color.red()
    assert "解除できません" in (embed.title or "")
    assert "`/antiraid status`" in _text(embed)
    # 応答は実行者だけに見える
    assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    # 状態を書き換えていない（解除もしていない）
    state = await view_state.get(db, MESSAGE)
    assert state is not None and state.kind == "detection_alert"
    assert not state.payload.get("released")


async def test_antiraid_status_formats_broken_created_at_without_failing(bot, db):
    """検知の時刻が壊れていても `/antiraid status` の一覧が組み立てられる。"""
    from services import detections

    detection_id = await detections.record(
        db, guild_id=GUILD, user_id=7, rule="spam", heat=1.0, action="delete", dry_run=False
    )
    assert detection_id > 0
    cursor = await db.conn.execute("UPDATE detections SET created_at = ? WHERE id = ?", ("not-a-date", detection_id))
    await cursor.close()
    await db.conn.commit()

    recent = await detections.recent(db, GUILD, limit=5)
    assert recent
    assert antiraid_cog._format_detected_at(recent[0].created_at) == "時刻不明"
    assert antiraid_cog._format_detected_at(None) == "時刻不明"
    # 正常な値は相対時刻になる
    assert antiraid_cog._format_detected_at("2026-12-15T00:00:00+00:00").startswith("<t:")


# --------------------------------------------------------------------------- #
# ツール: `/embed` の編集フォーム
# --------------------------------------------------------------------------- #
async def test_embed_editability_rejects_broken_payload(db):
    await view_state.save(
        db,
        message_id=MESSAGE,
        guild_id=GUILD,
        kind="tools_embed_post",
        payload={"channel_id": "abc"},
    )
    allowed, reason = await tools_cog._editable_message(db, 555, MESSAGE)
    assert allowed is False
    assert "編集できません" in reason


@pytest.mark.parametrize("stored", [True, 555.9, float("inf"), [555], {"id": 555}, "\u00b2", "--555", "9" * 5000])
async def test_embed_editability_rejects_non_integral_channel_records(db, stored):
    """`True`・小数・`Infinity` を黙って整数にしない（編集を許可しない）。"""
    await view_state.save(
        db,
        message_id=MESSAGE,
        guild_id=GUILD,
        kind="tools_embed_post",
        payload={"channel_id": stored},
    )
    allowed, _reason = await tools_cog._editable_message(db, 555, MESSAGE)
    assert allowed is False


async def test_embed_editability_accepts_same_channel(bot, db):
    await view_state.save(
        db,
        message_id=MESSAGE,
        guild_id=GUILD,
        kind="tools_embed_post",
        payload={"channel_id": 555},
    )
    assert await tools_cog._editable_message(db, 555, MESSAGE) == (True, "")
    # 別のチャンネルの同じ番号は編集させない
    allowed, _reason = await tools_cog._editable_message(db, 556, MESSAGE)
    assert allowed is False


@pytest.mark.parametrize("payload", [{"channel_id": "abc", "message_id": "xyz"}, {"message_id": None}, {}])
async def test_embed_edit_open_with_broken_payload_answers_in_japanese(bot, db, payload):
    await view_state.save(db, message_id=MESSAGE, guild_id=GUILD, kind="tools_embed_edit", payload=payload)
    guild = SimpleNamespace(id=GUILD, get_channel=lambda channel_id: None)
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(manage_messages=True)),
        guild=guild,
        message=SimpleNamespace(id=MESSAGE),
    )
    view = tools_cog.EmbedEditOpenView()

    await view.open_modal(interaction)

    embed = _sent_embed(interaction)
    assert embed.color == discord.Color.red()
    assert "`/embed edit" in _text(embed)


# --------------------------------------------------------------------------- #
# バックアップ: 削除の確認ボタン
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("stored", ["not-a-number", True, float("inf"), 12.9, "\u00b2", "--700", "9" * 5000])
async def test_backup_delete_confirm_with_broken_guild_id_refuses(bot, db, stored):
    await view_state.save(
        db,
        message_id=MESSAGE,
        guild_id=GUILD,
        kind="backup_delete",
        payload={"guild_id": stored, "backup_id": 3},
    )
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(administrator=True), member_id=4242),
        guild=SimpleNamespace(id=GUILD, owner_id=4242),
        message=SimpleNamespace(id=MESSAGE),
    )
    view = BackupDeleteView()

    await view.confirm.callback(interaction)

    embed = _sent_embed(interaction)
    assert embed.color == discord.Color.red()
    # 読めない値は「このサーバーのものではない」として扱い、削除は実行しない
    assert "別のサーバー" in _text(embed)
    state = await view_state.get(db, MESSAGE)
    assert state is not None


# --------------------------------------------------------------------------- #
# レベル: XP リセットの確認ボタン
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "stored",
    ["everyone?", True, 12.9, float("inf"), 0, -3, [1], "MISSING", "\u00b2", "--7", "9" * 5000],
)
async def test_levels_reset_with_broken_member_id_does_not_reset_everyone(bot, db, stored):
    await levels_service.add_xp(db, GUILD, 7, 100)
    await levels_service.add_xp(db, GUILD, 8, 100)
    payload: dict = {} if stored == "MISSING" else {"member_id": stored}
    await view_state.save(
        db,
        message_id=MESSAGE,
        guild_id=GUILD,
        kind=levels_cog.RESET_KIND,
        payload=payload,
    )
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(administrator=True)),
        message=SimpleNamespace(id=MESSAGE),
    )
    cog = levels_cog.Levels(bot)
    view = levels_cog.LevelsResetView(cog)

    await view.confirm.callback(interaction)

    embed = _sent_embed(interaction)
    assert embed.color == discord.Color.red()
    assert "もう一度 `/levels reset`" in _text(embed)
    # 全員の XP を消していない
    assert (await levels_service.get_user(db, GUILD, 7)).xp == 100
    assert (await levels_service.get_user(db, GUILD, 8)).xp == 100
    # 確認は取り下げられ、やり直せる（確保が残ったままにならない）
    state = await view_state.get(db, MESSAGE)
    assert state is None or view_state.status_of(state) == view_state.STATUS_PENDING


async def test_levels_reset_with_a_valid_member_id_resets_only_that_member(bot, db):
    """正常な payload では、指定した 1 人だけをリセットする（回帰）。"""
    await levels_service.add_xp(db, GUILD, 7, 100)
    await levels_service.add_xp(db, GUILD, 8, 100)
    await view_state.save(
        db,
        message_id=MESSAGE,
        guild_id=GUILD,
        kind=levels_cog.RESET_KIND,
        payload={"member_id": "7"},
    )
    interaction = _interaction(
        bot,
        user=_member(permissions=discord.Permissions(administrator=True)),
        message=SimpleNamespace(id=MESSAGE),
    )
    cog = levels_cog.Levels(bot)
    view = levels_cog.LevelsResetView(cog)

    await view.confirm.callback(interaction)

    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert embed.color == discord.Color.green()
    assert (await levels_service.get_user(db, GUILD, 7)).xp == 0
    assert (await levels_service.get_user(db, GUILD, 8)).xp == 100
