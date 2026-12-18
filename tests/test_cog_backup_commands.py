"""バックアップ Cog（`cogs/backup.py`）の表示・コマンド・確認ビュー・復元適用のエラー経路。

カバレッジ ratchet 第 4 弾。既存の `test_backup.py` / `test_backup_restore.py` が
サービス層中心に確認しているのに対し、ここでは Discord との境界にある
「失敗したときの振る舞いが変わる分岐」を固定する。

- 一覧・詳細・プレビュー・結果表示の Embed 整形（長すぎる名前・上限・剥離・スキップ）
- `/backup` 系コマンドの入力不正・検索失敗・保存失敗・権限・例外の扱い
- 削除確認ビュー・復元確認ビューの権限再確認・二重押し・期限切れ・取り消し
- `apply_restore_plan` の権限不足・階層制限・作成/更新失敗・対応保存失敗時の巻き戻し
- 定期自動保存ループの期限確認失敗・保存失敗・見送り通知

Discord のオブジェクトは API を呼ばない偽物で置き換え、DB は実物を使う。
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import backup as backup_cog
from services import backup as backup_service
from services import view_state

GUILD = 900
OWNER = 1
CHANNEL_ID = 555


def _cog_module():
    """いまロードされている `cogs.backup`。

    `load_extension()` はモジュールを作り直し、`bot.close()` で `sys.modules` から消える。
    収集時に import した `backup_cog` は古いモジュールを指すため、View / Modal のように
    `_patch_cog_module()` で差し替えた名前を使うものは、こちらから取り直す。
    """
    return sys.modules["cogs.backup"]


def _patch_cog_module(monkeypatch, name: str, value) -> None:
    """`cogs.backup` パッケージ内で `name` を持つモジュールすべてを差し替える。

    パッケージ分割後は関数が自分のモジュールのグローバルを見るため、呼び出し元の
    モジュールだけを差し替えると Cog まで届かない。
    """
    targets = [
        module
        for key, module in list(sys.modules.items())
        if (key == "cogs.backup" or key.startswith("cogs.backup.")) and hasattr(module, name)
    ]
    assert targets, name
    for module in targets:
        monkeypatch.setattr(module, name, value)


# --------------------------------------------------------------------------- #
# 共通の偽物
# --------------------------------------------------------------------------- #
class _Msg:
    def __init__(self, message_id: int = 100) -> None:
        self.id = message_id
        self.edits: list[dict] = []
        self.edit_error: Exception | None = None
        self.deleted = False

    async def edit(self, **kwargs) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append(kwargs)

    async def delete(self, reason: str | None = None) -> None:
        self.deleted = True


class _Ctx:
    def __init__(self, guild, author=None, *, channel=None, interaction=None, bot=None) -> None:
        self.guild = guild
        self.author = author or SimpleNamespace(id=OWNER, __str__=lambda _s: "オーナー")
        self.channel = channel
        self.interaction = interaction
        self.bot = bot
        self.replies: list[discord.Embed] = []
        self.sent: list[object] = []
        self.deferred: list[bool] = []
        self.next_message = _Msg(500)

    async def reply(self, content=None, *, embed=None, **kwargs) -> _Msg:
        self.replies.append(embed)
        return self.next_message

    async def send(self, content=None, *, embed=None, view=None, **kwargs) -> _Msg:
        self.sent.append(embed)
        return self.next_message

    async def defer(self, *args, **kwargs) -> None:
        self.deferred.append(bool(kwargs.get("ephemeral")))


def _guild(guild_id: int = GUILD, owner_id: int = OWNER, **kwargs) -> SimpleNamespace:
    base = dict(
        id=guild_id,
        owner_id=owner_id,
        name="テストサーバー",
        unavailable=False,
        get_channel=lambda _cid: None,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _ctx_of(num: int) -> SimpleNamespace:
    return SimpleNamespace(
        status=num,
        reason="error",
        text="error",
    )


def _forbidden() -> discord.Forbidden:
    return discord.Forbidden(_ctx_of(403), "no permission")


def _http_error() -> discord.HTTPException:
    return discord.HTTPException(_ctx_of(500), "boom")


def _text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    if embed.footer and embed.footer.text:
        parts.append(embed.footer.text)
    return "\n".join(parts)


def _backup(**overrides) -> backup_service.Backup:
    base = dict(
        id=10,
        guild_id=GUILD,
        created_at=datetime.now(UTC).isoformat(),
        kind=backup_service.KIND_MANUAL,
        created_by=OWNER,
        payload_hash="abcdef0123456789ffff",
        schema_version=2,
        role_count=2,
        channel_count=3,
        size_bytes=2048,
        payload={
            "roles": [{"id": 1, "name": "RoleA"}],
            "channels": [{"id": 10, "type": "text"}, {"id": 11, "type": "voice"}],
        },
    )
    base.update(overrides)
    return backup_service.Backup(**base)


def _preview(**overrides) -> backup_service.BackupPreview:
    base = dict(guild_id=GUILD)
    base.update(overrides)
    return backup_service.BackupPreview(**base)


def _item(kind: str, item_id: int, name: str) -> backup_service.PreviewItem:
    return backup_service.PreviewItem(kind=kind, id=item_id, name=name)


# --------------------------------------------------------------------------- #
# 整形ヘルパー
# --------------------------------------------------------------------------- #
def test_format_helpers_handle_missing_and_large_values():
    assert backup_cog._format_time(None) == "—"
    assert backup_cog._format_time("not-a-date") == "—"
    assert backup_cog._format_time(datetime.now(UTC).isoformat()).startswith("<t:")
    assert backup_cog._format_size(None) == "—"
    assert backup_cog._format_size(512) == "512 B"
    assert backup_cog._format_size(2048) == "2.0 KB"
    assert backup_cog._format_hash(None) == "—（旧形式）"
    assert "abcdef0123456789…" in backup_cog._format_hash("abcdef0123456789rest")
    assert backup_cog._kind_badge(backup_service.KIND_MANUAL) == "🖐️ 手動"
    assert backup_cog._kind_badge(backup_service.KIND_AUTO) == "🕒 自動"
    assert backup_cog._created_by(None) == "—（記録なし）"
    assert backup_cog._created_by(42) == "<@42>"


def test_channel_breakdown_counts_kinds_and_handles_broken_payloads():
    assert backup_cog._channel_breakdown({}) == "—"
    assert backup_cog._channel_breakdown({"channels": "x"}) == "—"
    assert backup_cog._channel_breakdown({"channels": []}) == "なし"
    assert backup_cog._channel_breakdown({"channels": [1, {"type": "text"}]}) == "テキスト 1"
    text = backup_cog._channel_breakdown(
        {
            "channels": [
                {"type": "text"},
                {"type": "voice"},
                {"type": "category"},
                {"type": "stage_voice"},
                {"type": "news"},
                {"type": "forum"},
                {"type": "weird"},
                {"type": None},
            ]
        }
    )
    for label in ("テキスト", "ボイス", "カテゴリ", "ステージ", "お知らせ", "フォーラム", "unknown"):
        assert label in text
    assert backup_cog._remaining_slots(1, 2) == f"手動 1 / 自動 2（合計 3/{backup_service.MAX_SLOTS}）"


def test_to_int_and_hidden_channel_ids_fail_closed():
    assert backup_cog._to_int_or_none(True) is None
    assert backup_cog._to_int_or_none("12") == 12
    assert backup_cog._to_int_or_none("x") is None
    assert backup_cog._to_int_or_none(object()) is None

    class Channel:
        def __init__(self, cid, permissions):
            self.id = cid
            self._permissions = permissions

        def permissions_for(self, _author):
            if isinstance(self._permissions, Exception):
                raise self._permissions
            return SimpleNamespace(view_channel=self._permissions)

    channels = [
        Channel(1, True),
        Channel(2, False),
        Channel(3, RuntimeError("broken")),
        SimpleNamespace(id=None, permissions_for=lambda _a: SimpleNamespace(view_channel=False)),
        SimpleNamespace(id=4, permissions_for=None),
    ]
    guild = SimpleNamespace(channels=channels)
    hidden = backup_cog._hidden_channel_ids(guild, SimpleNamespace(id=OWNER))
    assert hidden == {2, 3}
    assert backup_cog._hidden_channel_ids(SimpleNamespace(channels=None), object()) == set()


def test_joined_names_and_limited_lines_escape_and_truncate():
    assert backup_cog._joined_names([]) == "なし"
    assert backup_cog._joined_names(["**A**", "<@everyone>"]) == "\\*\\*A\\*\\*、<@\u200beveryone>"
    joined = backup_cog._joined_names([f"n{i}" for i in range(12)], limit=10)
    assert "…ほか 2 件" in joined
    assert backup_cog._named_list([SimpleNamespace(name="A"), SimpleNamespace(name="B")]) == "A、B"
    assert backup_cog._limited_lines([], 5) == "なし"
    assert backup_cog._limited_lines(["a", "b", "c"], 2) == "a\nb\n…ほか 1 件"


def test_embed_writer_respects_field_limit_budget_and_truncates():
    embed = discord.Embed(title="T", description="D")
    writer = backup_cog._EmbedWriter(embed, budget=100)
    assert writer.add("name", "あ" * 500) is True
    assert writer.dropped is True
    rendered = embed.fields[-1].value
    assert rendered.endswith("…")
    assert len(rendered) == 92
    assert writer.used <= writer.budget
    # 予算切れ
    assert writer.add("after", "x") is False
    # 25 フィールド上限
    embed2 = discord.Embed(title="T")
    writer2 = backup_cog._EmbedWriter(embed2, budget=100000)
    for index in range(25):
        assert writer2.add(f"f{index}", "v") is True
    assert writer2.add("over", "v") is False and writer2.dropped is True
    assert len(embed2.fields) == 25


# --------------------------------------------------------------------------- #
# preview_embed / restore_result_embed
# --------------------------------------------------------------------------- #
def test_preview_embed_covers_creates_updates_strips_skips_and_no_changes():
    snapshot = _backup()
    preview = _preview(
        creates=[
            _item(backup_service.PREVIEW_KIND_ROLE, 1, "新ロール"),
            _item(backup_service.PREVIEW_KIND_CATEGORY, 2, "新カテゴリ"),
            _item(backup_service.PREVIEW_KIND_CHANNEL, 3, "新チャンネル"),
        ],
        updates=[
            backup_service.PreviewChange(
                _item(backup_service.PREVIEW_KIND_ROLE, 4, "既存ロール"), ("名前を変更", "権限を変更")
            ),
            *[
                backup_service.PreviewChange(
                    _item(backup_service.PREVIEW_KIND_CHANNEL, 100 + index, f"既存チャンネル{index}"),
                    (f"変更{i}" for i in range(12)),
                )
                for index in range(10)
            ],
        ],
        stripped=[
            backup_service.StrippedPermission("role", 4, "既存ロール", ("administrator",)),
            backup_service.StrippedPermission(
                "channel", 5, "危ない上書き", ("manage_messages",), channel_id=9, channel_name="staff"
            ),
        ],
        skips=[
            backup_service.PreviewSkip(_item("role", 6, "スキップ対象"), reason="managed", detail="d"),
            backup_service.PreviewSkip(_item("channel", 7, "理由不明"), reason="unknown_reason"),
        ],
        notes=["注意1", "注意2"],
        unchanged=[_item("role", 8, "同じ")],
    )
    embed = backup_cog.preview_embed(snapshot, preview, title="確認", note="メモ")
    text = _text(embed)
    assert "確認" in text and "メモ" in text
    assert "作成（ロール）" in text and "作成（カテゴリ）" in text and "作成（チャンネル）" in text
    assert "更新（ロール）" in text and "更新（カテゴリ・チャンネル）" in text
    assert "剥離される危険権限" in text and "administrator" in text and "#staff → 危ない上書き" in text
    assert "スキップ" in text and "注意1" in text and "変更なし" in text and "対象外" in text
    assert "ほか" in text

    no_changes_with_skips = _preview(
        skips=[backup_service.PreviewSkip(_item("role", 1, "x"), reason=backup_service.SKIP_MANAGED)]
    )
    embed2 = backup_cog.preview_embed(snapshot, no_changes_with_skips)
    assert "復元してもサーバーは変わりません" in _text(embed2)

    unchanged = _preview()
    embed3 = backup_cog.preview_embed(snapshot, unchanged)
    assert "差分はありません" in _text(embed3)

    # writer の上限で省略された場合のフッター
    many_updates = [
        backup_service.PreviewChange(_item(backup_service.PREVIEW_KIND_ROLE, i, f"R{i}"), ("x" * 200,))
        for i in range(60)
    ]
    embed4 = backup_cog.preview_embed(snapshot, _preview(updates=many_updates))
    assert "一部の項目は表示を省略しました" in _text(embed4)


def test_restore_result_embed_reports_failures_notes_strips_skips_and_link_failures():
    snapshot = _backup()
    outcome = backup_cog.RestoreOutcome(
        created=1,
        updated=2,
        overwrites=3,
        positions=4,
        failed=1,
        link_failures=1,
        failures=["項目: 失敗"],
        notes=["注意"],
    )
    for index in range(10):
        outcome.add_failure(f"extra{index}", reason="理由")
    outcome.add_note("注意")  # 重複は追加しない
    for index in range(10):
        outcome.add_note(f"note{index}")
    assert len(outcome.failures) == backup_cog.RESTORE_FAILURE_LIMIT
    assert len(outcome.notes) == backup_cog.RESTORE_NOTE_LIMIT

    preview = _preview(
        stripped=[
            backup_service.StrippedPermission("role", 1, "R", ("administrator",)),
            backup_service.StrippedPermission("channel", 2, "C", ("manage_messages",), channel_name="staff"),
        ],
        skips=[backup_service.PreviewSkip(_item("role", 3, "managed"), reason=backup_service.SKIP_MANAGED)],
    )
    embed = backup_cog.restore_result_embed(snapshot, preview, outcome)
    text = _text(embed)
    assert "一部失敗" in text
    assert "失敗した項目" in text and "もう 1 つ作られる可能性" in text
    assert "注意（自動で調整したこと）" in text
    assert "付与しなかった危険権限" in text and "#staff → C" in text
    assert "スキップ（変更していません）" in text and "対象外" in text

    clean = backup_cog.RestoreOutcome(created=1)
    embed2 = backup_cog.restore_result_embed(_backup(), _preview(), clean)
    assert "安全モード復元を実行しました" in _text(embed2).splitlines()[0]
    assert "失敗した項目" not in _text(embed2)


def test_failure_reason_and_outcome_limits():
    assert backup_cog._failure_reason(None) == "理由不明"
    assert backup_cog._failure_reason(_forbidden()) == "Bot の権限が足りません"
    assert "見つかりません" in backup_cog._failure_reason(discord.NotFound(_ctx_of(404), "missing"))
    assert "Discord のエラー" in backup_cog._failure_reason(_http_error())
    assert "時間切れ" in backup_cog._failure_reason(TimeoutError())
    assert backup_cog._failure_reason(ValueError("x")) == "予期しないエラー"
    outcome = backup_cog.RestoreOutcome()
    outcome.add_failure("x", None)
    assert outcome.failed == 1 and outcome.failures == ["x: 理由不明"]


def test_payload_state_helpers_and_restore_expiry():
    assert backup_cog._payload_int(True) == 0
    assert backup_cog._payload_int(1.5) == 0
    assert backup_cog._payload_int(7) == 7
    assert backup_cog._payload_int(" 42 ") == 42
    assert backup_cog._payload_int("abc") == 0
    assert backup_cog._payload_int(None) == 0

    state = view_state.ViewState(
        message_id=1, guild_id=GUILD, kind=backup_cog.RESTORE_KIND, payload={"guild_id": GUILD, "backup_id": 10}
    )
    assert backup_cog._state_problem(None, GUILD, 10) is not None
    wrong_kind = view_state.ViewState(message_id=1, guild_id=GUILD, kind="other", payload={})
    assert "すでに処理" in backup_cog._state_problem(wrong_kind, GUILD, 10)
    assert backup_cog._state_problem(state, GUILD, 10) is None
    state.payload = {"guild_id": GUILD + 1, "backup_id": 10}
    assert "別のサーバー" in backup_cog._state_problem(state, GUILD, 10)
    state.payload = {"guild_id": GUILD, "backup_id": 11}
    assert "別のバックアップ" in backup_cog._state_problem(state, GUILD, 10)
    state.payload = {"guild_id": GUILD, "backup_id": 10, "status": view_state.STATUS_CANCELED}
    assert "すでに処理" in backup_cog._state_problem(state, GUILD, 10)

    assert backup_cog._restore_expired(view_state.ViewState(1, GUILD, "k", {})) is True
    assert backup_cog._restore_expired(view_state.ViewState(1, GUILD, "k", {"expires_at": "bad"})) is True
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    past = (datetime.now(UTC) - timedelta(minutes=5)).replace(tzinfo=None).isoformat()
    assert backup_cog._restore_expired(view_state.ViewState(1, GUILD, "k", {"expires_at": future})) is False
    assert backup_cog._restore_expired(view_state.ViewState(1, GUILD, "k", {"expires_at": past})) is True
    assert backup_cog._restore_expires_at()


def test_role_and_channel_kwargs_build_only_known_values():
    spec = backup_service.RestoreRole(
        backup_id=5, current_id=None, name=None, permissions=8, color=123, hoist=True, mentionable=False
    )
    create_kwargs = backup_cog._role_create_kwargs(spec)
    assert create_kwargs["name"] == "role-5"
    assert create_kwargs["permissions"] == discord.Permissions(8)
    assert create_kwargs["colour"] == discord.Colour(123)
    assert create_kwargs["hoist"] is True and create_kwargs["mentionable"] is False

    minimal = backup_service.RestoreRole(backup_id=6, current_id=None, name="X")
    assert "permissions" not in backup_cog._role_create_kwargs(minimal)
    assert backup_cog._role_edit_kwargs(minimal) == {"name": "X"}
    assert backup_cog._role_edit_kwargs(backup_service.RestoreRole(backup_id=7, current_id=1)) == {}
    edit_kwargs = backup_cog._role_edit_kwargs(spec)
    assert "name" not in edit_kwargs and edit_kwargs["permissions"] == discord.Permissions(8)

    channel = backup_service.RestoreChannel(
        backup_id=20,
        current_id=1,
        kind="text",
        name="general",
        topic_known=True,
        topic=None,
        slowmode_delay=5,
        nsfw=False,
        bitrate=64000,
        user_limit=10,
    )
    kwargs = backup_cog._channel_edit_kwargs(channel)
    assert kwargs == {"name": "general", "topic": "", "slowmode_delay": 5, "nsfw": False}
    voice = backup_service.RestoreChannel(
        backup_id=21,
        current_id=1,
        kind="voice",
        topic_known=True,
        topic="ignored",
        slowmode_delay=5,
        nsfw=True,
        bitrate=64000,
        user_limit=10,
    )
    assert backup_cog._channel_edit_kwargs(voice) == {"nsfw": True, "bitrate": 64000, "user_limit": 10}
    assert (
        backup_cog._channel_edit_kwargs(backup_service.RestoreChannel(backup_id=22, current_id=1, kind="category"))
        == {}
    )


def test_actor_top_position_and_channel_label_and_live_links():
    owner = SimpleNamespace(id=OWNER, guild_permissions=discord.Permissions(administrator=False))
    assert backup_cog._actor_top_position_for(owner, _guild()) is None
    admin = SimpleNamespace(id=5, guild_permissions=discord.Permissions(administrator=True))
    assert backup_cog._actor_top_position_for(admin, _guild()) is None
    member = SimpleNamespace(
        id=6, guild_permissions=discord.Permissions(administrator=False), top_role=SimpleNamespace(position=4)
    )
    assert backup_cog._actor_top_position_for(member, _guild()) == 4
    assert backup_cog._actor_top_position_for(None, _guild()) is None

    spec = backup_service.RestoreChannel(backup_id=3, current_id=None, kind="text", name="staff")
    assert backup_cog._channel_label(spec) == "#staff"
    assert backup_cog._channel_label(spec, masked=True) == "非公開チャンネル"
    assert backup_cog._channel_label(backup_service.RestoreChannel(backup_id=4, current_id=None, kind="text")) == "#4"

    guild = SimpleNamespace(
        roles=[SimpleNamespace(id=1), SimpleNamespace(id=2)],
        channels=[SimpleNamespace(id=10)],
    )
    links = {
        (backup_service.RESTORE_LINK_ROLE, 100): 1,
        (backup_service.RESTORE_LINK_ROLE, 101): 99,
        (backup_service.RESTORE_LINK_CHANNEL, 200): 10,
        (backup_service.RESTORE_LINK_CHANNEL, 201): 99,
    }
    assert backup_cog.live_restore_links(guild, None) == {}
    assert backup_cog.live_restore_links(guild, links) == {
        (backup_service.RESTORE_LINK_ROLE, 100): 1,
        (backup_service.RESTORE_LINK_CHANNEL, 200): 10,
    }


# --------------------------------------------------------------------------- #
# _create_channel
# --------------------------------------------------------------------------- #
class _ChannelFactoryGuild:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def _make(self, name: str):
        async def method(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return SimpleNamespace(id=100 + len(self.calls))

        return method

    def __getattr__(self, name: str):
        if name.startswith("create_"):
            return self._make(name)
        raise AttributeError(name)


async def test_create_channel_covers_every_kind_and_rejects_unknown():
    guild = _ChannelFactoryGuild()
    with pytest.raises(ValueError):
        await backup_cog._create_channel(
            guild, backup_service.RestoreChannel(backup_id=1, current_id=None, kind="unknown"), {}, None
        )

    role_stub = MagicMock()
    role_stub.id = 1
    overwrites = {role_stub: discord.PermissionOverwrite(view_channel=True)}
    category = await backup_cog._create_channel(
        guild,
        backup_service.RestoreChannel(backup_id=1, current_id=None, kind="category", name="cat"),
        overwrites,
        None,
    )
    assert guild.calls[-1][0] == "create_category"
    assert guild.calls[-1][2]["overwrites"] == overwrites

    news = await backup_cog._create_channel(
        guild,
        backup_service.RestoreChannel(
            backup_id=2,
            current_id=None,
            kind="news",
            name="news",
            topic_known=True,
            topic="topic",
            slowmode_delay=3,
            nsfw=True,
        ),
        {},
        category,
    )
    call = guild.calls[-1]
    assert call[0] == "create_text_channel" and call[2]["news"] is True and call[2]["category"] is category
    assert call[2]["topic"] == "topic" and call[2]["slowmode_delay"] == 3 and call[2]["nsfw"] is True
    assert news.id == 102

    voice = await backup_cog._create_channel(
        guild,
        backup_service.RestoreChannel(
            backup_id=3, current_id=None, kind="voice", name="v", bitrate=64000, user_limit=5, nsfw=True
        ),
        {},
        None,
    )
    assert guild.calls[-1][0] == "create_voice_channel"
    assert guild.calls[-1][2] == {"reason": backup_cog.RESTORE_REASON, "bitrate": 64000, "user_limit": 5, "nsfw": True}
    assert voice.id == 103

    await backup_cog._create_channel(
        guild,
        backup_service.RestoreChannel(
            backup_id=4, current_id=None, kind="stage_voice", name="s", topic_known=True, topic="stage topic"
        ),
        {},
        None,
    )
    assert guild.calls[-1][0] == "create_stage_channel" and guild.calls[-1][2]["topic"] == "stage topic"

    await backup_cog._create_channel(
        guild,
        backup_service.RestoreChannel(
            backup_id=5,
            current_id=None,
            kind="forum",
            name="f",
            topic_known=True,
            topic="ft",
            slowmode_delay=2,
            nsfw=False,
        ),
        {},
        None,
    )
    assert guild.calls[-1][0] == "create_forum"
    assert guild.calls[-1][2]["topic"] == "ft" and guild.calls[-1][2]["slowmode_delay"] == 2

    await backup_cog._create_channel(
        guild, backup_service.RestoreChannel(backup_id=6, current_id=None, kind="media", name="m"), {}, None
    )
    assert guild.calls[-1][0] == "create_forum"


# --------------------------------------------------------------------------- #
# apply_restore_plan
# --------------------------------------------------------------------------- #
class _PlanRole:
    def __init__(self, role_id: int, name: str = "R", *, position: int = 1, managed: bool = False) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = managed
        self.edits: list[dict] = []
        self.edit_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.deleted = False
        self.delete_calls = 0

    async def edit(self, **kwargs) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        if "position" in kwargs:
            self.position = kwargs["position"]
        self.edits.append(kwargs)

    async def delete(self, reason: str | None = None) -> None:
        self.delete_calls += 1
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True

    def __lt__(self, other: _PlanRole) -> bool:
        return self.position < other.position


class _PlanChannel:
    def __init__(
        self,
        channel_id: int,
        name: str = "ch",
        *,
        kind: discord.ChannelType = discord.ChannelType.text,
        position: int = 0,
        category_id: int | None = None,
        manage_channels: bool = True,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.type = kind
        self.position = position
        self.category_id = category_id
        self.manage_channels = manage_channels
        self.edits: list[dict] = []
        self.edit_error: Exception | None = None
        self.permission_calls: list[tuple] = []
        self.permission_error: Exception | None = None
        self.deleted = False
        self.delete_error: Exception | None = None
        self.delete_calls = 0

    def permissions_for(self, _me) -> SimpleNamespace:
        if isinstance(self.manage_channels, Exception):
            raise self.manage_channels
        return SimpleNamespace(manage_channels=bool(self.manage_channels))

    async def edit(self, **kwargs) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        if "position" in kwargs:
            self.position = kwargs["position"]
        self.edits.append(kwargs)

    async def set_permissions(self, role, *, overwrite=None, reason=None) -> None:
        if self.permission_error is not None:
            raise self.permission_error
        self.permission_calls.append((role, overwrite, reason))

    async def delete(self, reason: str | None = None) -> None:
        self.delete_calls += 1
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True


class _PlanGuild:
    def __init__(self, *, top: int = 10, manage_roles: bool = True, manage_channels: bool = True) -> None:
        self.id = GUILD
        self.owner_id = OWNER
        self.roles: list = []
        self.channels: list = []
        self.me = SimpleNamespace(
            top_role=SimpleNamespace(position=top),
            guild_permissions=discord.Permissions(manage_roles=manage_roles, manage_channels=manage_channels),
        )
        self.next_id = 1000
        self.role_create_error: Exception | None = None
        self.channel_create_errors: dict[str, Exception] = {}

    def _new_id(self) -> int:
        self.next_id += 1
        return self.next_id

    async def create_role(self, **kwargs):
        if self.role_create_error is not None:
            raise self.role_create_error
        role = _PlanRole(self._new_id(), kwargs.get("name", "R"))
        role.create_kwargs = kwargs  # type: ignore[attr-defined]
        self.roles.append(role)
        return role

    async def _create_channel(self, name: str, kind: discord.ChannelType, kwargs):
        requested_name = kwargs.get("name", name)
        if requested_name in self.channel_create_errors:
            raise self.channel_create_errors[requested_name]
        channel = _PlanChannel(
            self._new_id(),
            kwargs.get("name", name),
            kind=kind,
            category_id=getattr(kwargs.get("category"), "id", None),
        )
        channel.create_kwargs = kwargs  # type: ignore[attr-defined]
        self.channels.append(channel)
        return channel

    async def create_category(self, name, **kwargs):
        return await self._create_channel("category", discord.ChannelType.category, {"name": name, **kwargs})

    async def create_text_channel(self, name, **kwargs):
        return await self._create_channel("text", discord.ChannelType.text, {"name": name, **kwargs})

    async def create_voice_channel(self, name, **kwargs):
        return await self._create_channel("voice", discord.ChannelType.voice, {"name": name, **kwargs})

    async def create_stage_channel(self, name, **kwargs):
        return await self._create_channel("stage", discord.ChannelType.stage_voice, {"name": name, **kwargs})

    async def create_forum(self, name, **kwargs):
        return await self._create_channel("forum", discord.ChannelType.forum, {"name": name, **kwargs})


def _plan(*, roles=None, categories=None, channels=None) -> backup_service.RestorePlan:
    return backup_service.RestorePlan(
        guild_id=GUILD, roles=list(roles or []), categories=list(categories or []), channels=list(channels or [])
    )


async def test_apply_restore_plan_role_creation_rollback_and_edit_paths(db, monkeypatch):
    link_calls: list[tuple] = []

    async def fake_link(*args, **kwargs):
        link_calls.append((args, kwargs))

    monkeypatch.setattr(backup_service, "add_restore_link", fake_link)

    guild = _PlanGuild(top=10)
    existing_editable = _PlanRole(5, "編集可", position=1)
    existing_below_actor = _PlanRole(6, "実行者より上", position=9)
    existing_managed = _PlanRole(7, "管理", position=2, managed=True)
    existing_above_bot = _PlanRole(8, "ボットより上", position=20)
    existing_missing = _PlanRole(9, "失敗", position=3)
    existing_missing.edit_error = _forbidden()
    guild.roles = [existing_editable, existing_below_actor, existing_managed, existing_above_bot, existing_missing]
    actor = SimpleNamespace(
        id=50, guild_permissions=discord.Permissions(administrator=False), top_role=SimpleNamespace(position=5)
    )

    plan = _plan(
        roles=[
            backup_service.RestoreRole(backup_id=20, current_id=None, name="新規", permissions=8),
            backup_service.RestoreRole(backup_id=21, current_id=None, name="失敗する新規"),
            backup_service.RestoreRole(backup_id=5, current_id=5, name="改名", permissions=16),
            backup_service.RestoreRole(backup_id=6, current_id=6, name="触らない"),
            backup_service.RestoreRole(backup_id=7, current_id=7, name="触らない"),
            backup_service.RestoreRole(backup_id=8, current_id=8, name="触らない"),
            backup_service.RestoreRole(backup_id=9, current_id=9, name="編集失敗"),
            backup_service.RestoreRole(backup_id=99, current_id=99, name="存在しない"),
            backup_service.RestoreRole(backup_id=6, current_id=6),  # kwargs が空なら編集しない
        ]
    )
    # `create_role` の 2 回目だけ失敗させる
    original_create = guild.create_role
    count = 0

    async def flaky_create(**kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise _http_error()
        return await original_create(**kwargs)

    guild.create_role = flaky_create  # type: ignore[method-assign]
    outcome = await backup_cog.apply_restore_plan(db, guild, plan, backup_id=1, actor=actor)
    assert outcome.created == 1
    assert outcome.updated == 1
    assert outcome.failed >= 3
    assert "Bot の最上位ロール以上" in "\n".join(outcome.notes)
    assert "実行者より上" in "\n".join(outcome.notes)
    assert "Bot 管理・連携ロール" in "\n".join(outcome.notes)
    assert len(link_calls) == 1

    # ロール管理権限が無い場合
    guild2 = _PlanGuild(manage_roles=False)
    outcome2 = await backup_cog.apply_restore_plan(
        db,
        guild2,
        _plan(roles=[backup_service.RestoreRole(backup_id=30, current_id=None, name="新規")]),
        backup_id=1,
    )
    assert outcome2.failed == 1 and "ロールの管理権限" in outcome2.failures[0]


async def test_apply_restore_plan_rolls_back_when_link_cannot_be_saved(db, monkeypatch):
    async def broken_link(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(backup_service, "add_restore_link", broken_link)
    guild = _PlanGuild()
    outcome = await backup_cog.apply_restore_plan(
        db,
        guild,
        _plan(
            roles=[backup_service.RestoreRole(backup_id=30, current_id=None, name="新規")],
            channels=[backup_service.RestoreChannel(backup_id=40, current_id=None, kind="text", name="ch")],
        ),
        backup_id=1,
    )
    assert outcome.link_failures == 2
    assert outcome.created == 0
    created_roles = [role for role in guild.roles if getattr(role, "create_kwargs", None) is not None]
    created_channels = [ch for ch in guild.channels if getattr(ch, "create_kwargs", None) is not None]
    assert len(created_roles) == 1 and created_roles[0].deleted is True
    assert created_roles[0].delete_calls == 1
    assert len(created_channels) == 1 and created_channels[0].deleted is True
    assert created_channels[0].delete_calls == 1

    # チャンネル側の取り消し失敗も例外にしない
    class DeleteFailsGuild(_PlanGuild):
        async def create_text_channel(self, name, **kwargs):
            channel = await super().create_text_channel(name, **kwargs)
            channel.delete_error = _http_error()
            return channel

    failing_guild = DeleteFailsGuild()
    outcome2 = await backup_cog.apply_restore_plan(
        db,
        failing_guild,
        _plan(channels=[backup_service.RestoreChannel(backup_id=41, current_id=None, kind="text", name="ch2")]),
        backup_id=1,
    )
    assert outcome2.link_failures == 1
    assert "再実行で重複する可能性" in outcome2.failures[0]
    assert len(failing_guild.channels) == 1
    assert failing_guild.channels[0].delete_calls == 1
    assert failing_guild.channels[0].deleted is False


async def test_apply_restore_plan_channel_create_update_and_overwrites(db, monkeypatch):
    async def fake_link(*_args, **_kwargs):
        return None

    monkeypatch.setattr(backup_service, "add_restore_link", fake_link)
    guild = _PlanGuild()
    category = _PlanChannel(50, "cat", kind=discord.ChannelType.category, position=1)
    existing = _PlanChannel(51, "existing", position=0)
    existing_permission_fail = _PlanChannel(52, "existing2", position=2)
    existing_permission_fail.permission_error = _forbidden()
    no_perm = _PlanChannel(53, "locked", manage_channels=False)
    missing_edit = _PlanChannel(54, "edit fail")
    missing_edit.edit_error = _http_error()
    guild.channels = [category, existing, existing_permission_fail, no_perm, missing_edit]
    role = _PlanRole(60, "R")
    guild.roles = [role]

    overwrite = backup_service.RestoreOverwrite(role_id=60, allow=1024, deny=0)
    missing_role_overwrite = backup_service.RestoreOverwrite(role_id=999, allow=1, deny=0)
    plan = _plan(
        categories=[
            backup_service.RestoreChannel(backup_id=50, current_id=50, kind="category", name="cat", position=1)
        ],
        channels=[
            backup_service.RestoreChannel(
                backup_id=40,
                current_id=None,
                kind="text",
                name="new",
                topic_known=True,
                topic="T",
                overwrites=(overwrite, missing_role_overwrite),
                category_known=True,
                category_id=50,
                position=0,
            ),
            backup_service.RestoreChannel(
                backup_id=41, current_id=None, kind="text", name="bad-cat", category_known=True, category_id=999
            ),
            backup_service.RestoreChannel(
                backup_id=51, current_id=51, kind="text", name="renamed", overwrites=(overwrite,)
            ),
            backup_service.RestoreChannel(
                backup_id=52, current_id=52, kind="text", name="renamed2", overwrites=(overwrite,)
            ),
            backup_service.RestoreChannel(backup_id=53, current_id=53, kind="text", name="locked2"),
            backup_service.RestoreChannel(backup_id=54, current_id=54, kind="text", name="editfail"),
            backup_service.RestoreChannel(backup_id=55, current_id=55, kind="text", name="missing"),
            backup_service.RestoreChannel(
                backup_id=50, current_id=None, kind="text", name="catfail", category_known=True, category_id=50
            ),
        ],
    )
    guild.channel_create_errors["catfail"] = _http_error()
    outcome = await backup_cog.apply_restore_plan(db, guild, plan, backup_id=1)
    assert outcome.created == 1
    assert outcome.updated >= 2
    assert outcome.overwrites >= 1
    assert outcome.failed >= 5

    # チャンネル管理権限が無い場合は作成・更新とも失敗
    guild2 = _PlanGuild(manage_channels=False)
    guild2.channels = [_PlanChannel(60, "existing", manage_channels=False)]
    outcome2 = await backup_cog.apply_restore_plan(
        db,
        guild2,
        _plan(
            channels=[
                backup_service.RestoreChannel(backup_id=60, current_id=None, kind="text", name="new"),
                backup_service.RestoreChannel(backup_id=61, current_id=60, kind="text", name="renamed"),
            ]
        ),
        backup_id=1,
    )
    assert outcome2.failed == 2
    assert all("チャンネルの管理権限" in failure for failure in outcome2.failures)


async def test_apply_restore_plan_position_adjustments_and_notes(db, monkeypatch):
    async def fake_link(*_args, **_kwargs):
        return None

    monkeypatch.setattr(backup_service, "add_restore_link", fake_link)
    guild = _PlanGuild(top=10)
    role_ok = _PlanRole(1, "ok", position=0)
    role_above = _PlanRole(2, "above", position=11)
    role_same = _PlanRole(3, "same", position=4)
    role_fail = _PlanRole(4, "fail", position=1)
    role_fail.edit_error = _http_error()
    guild.roles = [role_ok, role_above, role_same, role_fail]
    ch1 = _PlanChannel(10, "c1", position=0, category_id=None)
    ch2 = _PlanChannel(11, "c2", position=0, category_id=None)
    ch3 = _PlanChannel(12, "c3", position=0, category_id=None)
    ch3.edit_error = _http_error()
    ch4 = _PlanChannel(13, "c4", position=0, category_id=None, manage_channels=False)
    ch5 = _PlanChannel(14, "c5", position=0, category_id=None)
    guild.channels = [ch1, ch2, ch3, ch4, ch5]
    plan = _plan(
        roles=[
            backup_service.RestoreRole(backup_id=1, current_id=1, position=2),
            backup_service.RestoreRole(backup_id=2, current_id=2, position=3),
            backup_service.RestoreRole(backup_id=3, current_id=3, position=4),
            backup_service.RestoreRole(backup_id=4, current_id=4, position=2),
            backup_service.RestoreRole(backup_id=5, current_id=5, position=99),
        ],
        channels=[
            backup_service.RestoreChannel(backup_id=10, current_id=10, kind="text", position=1),
            backup_service.RestoreChannel(backup_id=11, current_id=11, kind="text", position=0),
            backup_service.RestoreChannel(backup_id=12, current_id=12, kind="text", position=3),
            backup_service.RestoreChannel(backup_id=13, current_id=13, kind="text", position=2),
            backup_service.RestoreChannel(backup_id=14, current_id=14, kind="text", position=99),
            backup_service.RestoreChannel(backup_id=99, current_id=99, kind="text", position=2),
        ],
    )
    outcome = await backup_cog.apply_restore_plan(db, guild, plan, backup_id=1, mask_names=True)
    assert outcome.positions >= 2
    assert any("位置" in note and "置けません" in note for note in outcome.notes)
    assert any("非公開チャンネル" in failure or "位置" in failure for failure in outcome.failures)
    assert any("ロール fail の位置" in failure for failure in outcome.failures)
    assert role_ok.position == 2

    # 位置調整の対象が無い（同じ位置）場合は何もしない
    guild2 = _PlanGuild(top=10)
    same_role = _PlanRole(1, "same", position=4)
    same_channel = _PlanChannel(10, "same", position=3)
    guild2.roles = [same_role]
    guild2.channels = [same_channel]
    outcome2 = await backup_cog.apply_restore_plan(
        db,
        guild2,
        _plan(
            roles=[backup_service.RestoreRole(backup_id=1, current_id=1, position=4)],
            channels=[backup_service.RestoreChannel(backup_id=10, current_id=10, kind="text", position=3)],
        ),
        backup_id=1,
    )
    assert outcome2.positions == 0 and outcome2.failed == 0


# --------------------------------------------------------------------------- #
# 変換・プレビュー
# --------------------------------------------------------------------------- #
def _minimal_payload(guild_id: int = GUILD, channels: list[dict] | None = None) -> dict:
    return {
        "guild": {"id": str(guild_id), "name": "テスト"},
        "roles": [
            {
                "id": guild_id,
                "name": "@everyone",
                "position": 0,
                "permissions": 0,
                "color": 0,
                "hoist": False,
                "mentionable": False,
                "managed": False,
            }
        ],
        "channels": list(channels or []),
    }


def _channel_payload(channel_id: int, name: str) -> dict:
    return {
        "id": channel_id,
        "name": name,
        "type": "text",
        "position": 0,
        "category_id": None,
        "overwrites": [],
        "topic": None,
        "slowmode_delay": 0,
        "nsfw": False,
        "bitrate": None,
        "user_limit": None,
    }


def test_build_restore_preview_masks_channels_hidden_from_actor_or_all():
    visible_channel = SimpleNamespace(
        id=600, name="secret-room", permissions_for=lambda _a: SimpleNamespace(view_channel=True)
    )
    hidden_channel = SimpleNamespace(
        id=601, name="other-private", permissions_for=lambda _a: SimpleNamespace(view_channel=False)
    )
    guild = _guild(
        id=GUILD,
        me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
        roles=[],
        channels=[visible_channel, hidden_channel],
    )
    snapshot = _backup(
        payload=_minimal_payload(GUILD, [_channel_payload(600, "secret-room"), _channel_payload(601, "other-private")])
    )
    current = _minimal_payload(GUILD, [])
    author = SimpleNamespace(
        id=5, guild_permissions=discord.Permissions(administrator=False), top_role=SimpleNamespace(position=2)
    )

    # 実行者のみに見えないチャンネルは伏せられる
    preview = backup_cog.build_restore_preview(
        guild, snapshot, author, current_payload=current, mask_all_channels=False
    )
    names = {item.id: item.name for item in preview.creates if item.kind == backup_service.PREVIEW_KIND_CHANNEL}
    assert names[600] == "secret-room"
    assert names[601] == "非公開チャンネル"

    # 公開の返信（mask_all_channels=True）では見えるチャンネル名もすべて伏せる
    masked = backup_cog.build_restore_preview(guild, snapshot, author, current_payload=current, mask_all_channels=True)
    masked_names = {item.id: item.name for item in masked.creates if item.kind == backup_service.PREVIEW_KIND_CHANNEL}
    assert masked_names == {600: "非公開チャンネル", 601: "非公開チャンネル"}
    assert "secret-room" not in "\n".join(item.name for item in masked.creates)
    assert any("非公開" in note for note in masked.notes)
    # 通常の呼び出しは actor の最上位・Bot の最上位をプランに渡す
    assert masked.guild_id == GUILD


# --------------------------------------------------------------------------- #
# Cog のコマンド
# --------------------------------------------------------------------------- #
async def test_backup_group_and_auto_group_reject_unknown_subcommand(bot):
    cog = bot.get_cog("Backup")
    guild = _guild()
    ctx = _Ctx(guild)
    ctx.subcommand_passed = "ls"
    await cog.backup_group.callback(cog, ctx)
    assert "サブコマンドが正しくありません" in _text(ctx.replies[-1])
    assert "`ls`" in _text(ctx.replies[-1])

    ctx2 = _Ctx(guild)
    ctx2.subcommand_passed = "wat"
    await cog.auto_group.callback(cog, ctx2)
    assert "`wat`" in _text(ctx2.replies[-1])


async def test_create_command_handles_every_failure_and_success(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    _patch_cog_module(monkeypatch, "snapshot_payload", lambda *_a, **_kw: {"roles": [], "channels": []})
    _patch_cog_module(monkeypatch, "tempvoice_room_ids", AsyncMock(return_value=set()))
    record_created = AsyncMock()
    monkeypatch.setattr(backup_service, "record_created", record_created)

    ctx_empty = _Ctx(None)
    await cog.create_command.callback(cog, ctx_empty)
    assert ctx_empty.replies == []

    guild = _guild()
    for exc, expected in (
        (backup_service.BackupLimitReached("いっぱい"), "いっぱい"),
        (backup_service.PayloadTooLarge("大きすぎる"), "大きすぎる"),
        (RuntimeError("boom"), "時間をおいて"),
    ):

        async def create_fail(*_args, _exc=exc, **_kwargs):
            raise _exc

        monkeypatch.setattr(backup_service, "create_snapshot", create_fail)
        ctx = _Ctx(guild)
        await cog.create_command.callback(cog, ctx)
        assert expected in _text(ctx.replies[-1])
        record_created.assert_not_awaited()

    snapshot = _backup()
    monkeypatch.setattr(backup_service, "create_snapshot", AsyncMock(return_value=snapshot))
    # 枠の集計に失敗しても保存結果は返す
    monkeypatch.setattr(backup_service, "slot_counts", AsyncMock(side_effect=RuntimeError("db")))
    ctx_ok = _Ctx(guild)
    await cog.create_command.callback(cog, ctx_ok)
    text = _text(ctx_ok.replies[-1])
    assert "構成バックアップを保存しました" in text
    assert "手動 0 / 自動 0" in text
    record_created.assert_awaited_once()

    # 正常な枠集計
    monkeypatch.setattr(backup_service, "slot_counts", AsyncMock(return_value=(1, 2)))
    ctx_ok2 = _Ctx(guild)
    await cog.create_command.callback(cog, ctx_ok2)
    assert "手動 1 / 自動 2" in _text(ctx_ok2.replies[-1])


async def test_list_command_empty_pages_and_overflow_note(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    guild = _guild()
    monkeypatch.setattr(backup_service, "slot_counts", AsyncMock(return_value=(0, 0)))

    monkeypatch.setattr(backup_service, "count_snapshots", AsyncMock(return_value=0))
    monkeypatch.setattr(backup_service, "list_snapshots", AsyncMock(return_value=[]))
    ctx = _Ctx(guild)
    await cog.list_command.callback(cog, ctx, 1)
    text = _text(ctx.replies[-1])
    assert "まだバックアップはありません" in text
    assert "1/1 ページ" in text

    snapshots = [_backup(id=index) for index in range(1, 4)]
    monkeypatch.setattr(backup_service, "count_snapshots", AsyncMock(return_value=13))
    monkeypatch.setattr(backup_service, "list_snapshots", AsyncMock(return_value=snapshots))
    ctx2 = _Ctx(guild)
    await cog.list_command.callback(cog, ctx2, 99)
    text2 = _text(ctx2.replies[-1])
    assert "2/2 ページ" in text2
    assert "旧バージョンで保存した分" in text2
    assert "次のページ" in text2

    ctx3 = _Ctx(guild)
    await cog.list_command.callback(cog, ctx3, 1)
    assert "1/2 ページ" in _text(ctx3.replies[-1])

    # 一覧が長すぎて途中で打ち切る
    many = [_backup(id=index, created_by=index) for index in range(1, 11)]
    for item in many:
        item.created_at = None

    class HugeSnapshot:
        id = 1
        kind = backup_service.KIND_MANUAL
        created_at = None
        role_count = 2
        channel_count = 3
        size_bytes = 2048
        created_by = 1

    monkeypatch.setattr(backup_service, "count_snapshots", AsyncMock(return_value=10))
    monkeypatch.setattr(backup_service, "list_snapshots", AsyncMock(return_value=[HugeSnapshot() for _ in range(10)]))
    # 予算を小さくして途中切れの分岐を確実に通す
    _patch_cog_module(monkeypatch, "LIST_EMBED_BUDGET", 10)
    ctx4 = _Ctx(guild)
    await cog.list_command.callback(cog, ctx4, 1)
    assert "表示できません" in _text(ctx4.replies[-1])


async def test_list_command_uses_offset_for_later_pages_with_real_db(bot, db):
    cog = bot.get_cog("Backup")
    guild = _guild()
    payload = _minimal_payload(GUILD, [])
    created = []
    for _ in range(3):
        created.append(await backup_service.create_snapshot(db, guild_id=GUILD, payload=payload, created_by=OWNER))
    # 旧バージョンで 3 件を超えて保存された状況（同じ内容の行を 10 件追加して 13 件にする）
    for _ in range(10):
        await db.write(
            """
            INSERT INTO backups (
                guild_id, created_at, payload, kind, created_by, payload_hash, schema_version,
                role_count, channel_count, size_bytes
            )
            SELECT guild_id, created_at, payload, kind, created_by, payload_hash, schema_version,
                   role_count, channel_count, size_bytes
            FROM backups WHERE id = ?
            """,
            (created[-1].id,),
        )
    assert await backup_service.count_snapshots(db, GUILD) == 13

    ctx = _Ctx(guild)
    await cog.list_command.callback(cog, ctx, 99)
    text = _text(ctx.replies[-1])
    assert "2/2 ページ" in text
    assert "旧バージョンで保存した分" in text
    # offset=10 の末尾 3 件（ID 1..3）が表示され、1 ページ目の ID 13 は出ない
    assert "`#3`" in text and "`#2`" in text and "`#1`" in text
    assert "`#13`" not in text


async def test_show_command_not_found_and_role_name_truncation(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    guild = _guild()

    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=None))
    ctx_missing = _Ctx(guild)
    await cog.show_command.callback(cog, ctx_missing, 5)
    assert "見つかりません" in _text(ctx_missing.replies[-1])

    roles = [
        "not-a-dict",
        {"name": "", "position": 100},
        {"name": "**最上位**", "position": 50},
    ] + [{"name": "長い名前" * 30, "position": index} for index in range(1, 20)]
    snapshot = _backup(
        payload={"roles": roles, "channels": [{"type": "text"}]},
        created_by=None,
        payload_hash=None,
        schema_version=None,
    )
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=snapshot))
    ctx = _Ctx(guild)
    await cog.show_command.callback(cog, ctx, 10)
    text = _text(ctx.replies[-1])
    assert "—（旧形式）" in text
    assert "位置の高い順" in text
    assert "\\*\\*最上位\\*\\*" in text
    assert "旧形式" in text

    # ロールが list でない・空の場合もロール名欄は出さない
    empty = _backup(payload={"roles": "x"})
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=empty))
    ctx2 = _Ctx(guild)
    await cog.show_command.callback(cog, ctx2, 10)
    assert "ロール名" not in _text(ctx2.replies[-1])


async def test_show_preview_handles_missing_mismatch_and_exceptions(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    guild = _guild()
    ctx = _Ctx(guild)

    ctx_empty = _Ctx(None)
    await cog.preview_command.callback(cog, ctx_empty, 1)
    assert ctx_empty.replies == []

    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=None))
    await cog.preview_command.callback(cog, ctx, 1)
    assert "見つかりません" in _text(ctx.replies[-1])

    snapshot = _backup()
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        backup_service,
        "ensure_same_guild",
        MagicMock(side_effect=backup_service.PreviewGuildMismatch("別のサーバー")),
    )
    await cog.diff_command.callback(cog, ctx, 10)
    assert "別のサーバー" in _text(ctx.replies[-1])

    monkeypatch.setattr(backup_service, "ensure_same_guild", MagicMock())
    monkeypatch.setattr(
        backup_service, "get_restore_links", AsyncMock(side_effect=backup_service.BackupError("リンク失敗"))
    )
    await cog.preview_command.callback(cog, ctx, 10)
    assert "リンク失敗" in _text(ctx.replies[-1])

    monkeypatch.setattr(backup_service, "get_restore_links", AsyncMock(side_effect=RuntimeError("boom")))
    await cog.preview_command.callback(cog, ctx, 10)
    assert "時間をおいて" in _text(ctx.replies[-1])

    monkeypatch.setattr(backup_service, "get_restore_links", AsyncMock(return_value={}))
    _patch_cog_module(
        monkeypatch,
        "build_restore_preview",
        MagicMock(return_value=_preview(unchanged=[_item("role", 1, "x")])),
    )
    await cog.preview_command.callback(cog, ctx, 10)
    assert "差分はありません" in _text(ctx.replies[-1])


async def test_restore_command_guards_and_preview_failures(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    guild = _guild()
    owner_ctx = _Ctx(guild)

    await cog.restore_command.callback(cog, _Ctx(None), 10)

    not_owner = _Ctx(guild, author=SimpleNamespace(id=2, __str__=lambda _s: "他人"))
    await cog.restore_command.callback(cog, not_owner, 10)
    assert "サーバーオーナーだけ" in _text(not_owner.replies[-1])

    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=None))
    await cog.restore_command.callback(cog, owner_ctx, 10)
    assert "見つかりません" in _text(owner_ctx.replies[-1])

    snapshot = _backup()
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=snapshot))
    _patch_cog_module(monkeypatch, "snapshot_payload", lambda *_a, **_kw: {"roles": [], "channels": []})
    _patch_cog_module(monkeypatch, "tempvoice_room_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(backup_service, "get_restore_links", AsyncMock(return_value={}))

    monkeypatch.setattr(backup_service, "ensure_same_guild", MagicMock(side_effect=backup_service.BackupError("だめ")))
    await cog.restore_command.callback(cog, owner_ctx, 10)
    assert "だめ" in _text(owner_ctx.replies[-1])

    monkeypatch.setattr(backup_service, "ensure_same_guild", MagicMock())
    _patch_cog_module(monkeypatch, "build_restore_preview", MagicMock(side_effect=RuntimeError("boom")))
    await cog.restore_command.callback(cog, owner_ctx, 10)
    assert "時間をおいて" in _text(owner_ctx.replies[-1])


async def test_restore_command_success_prefix_and_slash_and_save_failure(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    visible_channel = SimpleNamespace(
        id=600, name="secret-room", permissions_for=lambda _a: SimpleNamespace(view_channel=True)
    )
    guild = _guild(
        channels=[visible_channel],
        roles=[],
        me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
    )
    snapshot = _backup(payload=_minimal_payload(GUILD, [_channel_payload(600, "secret-room")]))
    current_payload = _minimal_payload(GUILD, [])
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(backup_service, "ensure_same_guild", MagicMock())
    monkeypatch.setattr(backup_service, "get_restore_links", AsyncMock(return_value={}))
    _patch_cog_module(monkeypatch, "snapshot_payload", lambda *_a, **_kw: current_payload)
    _patch_cog_module(monkeypatch, "tempvoice_room_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(backup_service, "plan_digest", MagicMock(return_value="digest"))

    saved: list[dict] = []

    async def fake_save(*_args, **kwargs):
        saved.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(backup_cog.view_state, "save", fake_save)

    # プレフィックス実行: 公開チャンネルなので実行者に見えてもチャンネル名を隠す
    ctx = _Ctx(guild)
    await cog.restore_command.callback(cog, ctx, 10)
    assert ctx.deferred == [False]
    assert len(ctx.sent) == 1
    prefix_text = _text(ctx.sent[-1])
    assert "チャンネル名は伏せて表示" in prefix_text
    assert "非公開チャンネル" in prefix_text
    assert "secret-room" not in prefix_text
    assert saved[-1]["kind"] == backup_cog.RESTORE_KIND
    assert saved[-1]["payload"]["ephemeral"] is False
    assert saved[-1]["payload"]["plan_digest"] == "digest"

    # スラッシュ実行: 実行者だけに表示するのでチャンネル名を出す
    interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True))
    ctx_slash = _Ctx(guild, interaction=interaction, bot=bot)
    await cog.restore_command.callback(cog, ctx_slash, 10)
    slash_text = _text(ctx_slash.sent[-1])
    assert "チャンネル名は伏せて表示" not in slash_text
    assert "secret-room" in slash_text
    assert saved[-1]["payload"]["ephemeral"] is True

    # 確認メッセージを送れない
    ctx_send_fail = _Ctx(guild)
    ctx_send_fail.send = AsyncMock(side_effect=_forbidden())
    await cog.restore_command.callback(cog, ctx_send_fail, 10)
    assert "送れませんでした" in _text(ctx_send_fail.replies[-1])

    # 状態を保存できない場合: ボタンを外して案内（edit の失敗も許容）
    ctx_state_fail = _Ctx(guild)
    ctx_state_fail.next_message = _Msg(700)
    monkeypatch.setattr(backup_cog.view_state, "save", AsyncMock(side_effect=RuntimeError("db")))
    await cog.restore_command.callback(cog, ctx_state_fail, 10)
    assert ctx_state_fail.next_message.edits == [{"view": None}]
    assert "確認を作れませんでした" in _text(ctx_state_fail.replies[-1])

    ctx_state_fail2 = _Ctx(guild)
    message = _Msg(701)
    message.edit_error = _http_error()
    ctx_state_fail2.next_message = message
    await cog.restore_command.callback(cog, ctx_state_fail2, 10)
    assert "確認を作れませんでした" in _text(ctx_state_fail2.replies[-1])


async def test_delete_command_guards_and_state_save(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    guild = _guild()
    await cog.delete_command.callback(cog, _Ctx(None), 10)

    ctx = _Ctx(guild)
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=None))
    await cog.delete_command.callback(cog, ctx, 10)
    assert "見つかりません" in _text(ctx.replies[-1])

    snapshot = _backup()
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=snapshot))
    saved: list[dict] = []

    async def fake_save(*_args, **kwargs):
        saved.append(kwargs)

    monkeypatch.setattr(backup_cog.view_state, "save", fake_save)
    ctx2 = _Ctx(guild)
    await cog.delete_command.callback(cog, ctx2, 10)
    assert "バックアップを削除しますか" in _text(ctx2.sent[-1])
    assert saved[-1]["kind"] == backup_cog.DELETE_KIND
    assert saved[-1]["payload"] == {"backup_id": 10, "guild_id": GUILD, "owner_id": OWNER}


async def test_show_auto_and_toggle_commands(bot, db, monkeypatch):
    cog = bot.get_cog("Backup")
    guild = _guild()
    _patch_cog_module(monkeypatch, "ephemeral_public_enabled", AsyncMock(return_value=False))

    config = backup_service.BackupConfig(
        guild_id=GUILD,
        auto_enabled=True,
        interval_hours=12,
        last_auto_at=datetime.now(UTC).isoformat(),
        last_skip_at=datetime.now(UTC).isoformat(),
        last_skip_reason=backup_service.SKIP_MANUAL_FULL,
        updated_at=datetime.now(UTC).isoformat(),
        updated_by=OWNER,
    )
    monkeypatch.setattr(backup_service, "get_config", AsyncMock(return_value=config))
    monkeypatch.setattr(backup_service, "slot_counts", AsyncMock(return_value=(1, 0)))
    ctx = _Ctx(guild)
    await cog.auto_status.callback(cog, ctx)
    text = _text(ctx.replies[-1])
    assert "ON" in text and "12 時間" in text and "手動のバックアップで満杯" in text
    assert "最終変更" in text

    # 未知の見送り理由はそのまま出す
    config2 = backup_service.BackupConfig(
        guild_id=GUILD, last_skip_reason="custom_reason", last_skip_at="2026-01-01T00:00:00+00:00"
    )
    monkeypatch.setattr(backup_service, "get_config", AsyncMock(return_value=config2))
    ctx2 = _Ctx(guild)
    await cog._show_auto(ctx2)
    assert "custom_reason" in _text(ctx2.replies[-1])

    await cog._show_auto(_Ctx(None))

    # auto_group は引数なしで status を出す
    ctx_group = _Ctx(guild)
    ctx_group.subcommand_passed = None
    await cog.auto_group.callback(cog, ctx_group)
    assert "定期自動保存の設定" in _text(ctx_group.replies[-1])

    # toggle: 無効ギルド・不正な state・読み取り失敗・書き込み失敗・保存成功
    await cog.auto_toggle.callback(cog, _Ctx(None), "on")

    ctx_invalid = _Ctx(guild)
    await cog.auto_toggle.callback(cog, ctx_invalid, "maybe")
    assert "切り替えできません" in _text(ctx_invalid.replies[-1])

    interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: False))
    ctx_slash = _Ctx(guild, interaction=interaction, bot=bot)
    ctx_slash.defer = AsyncMock()
    monkeypatch.setattr(backup_service, "get_config", AsyncMock(side_effect=RuntimeError("db")))
    await cog.auto_toggle.callback(cog, ctx_slash, None)
    assert "設定を変更できませんでした" in _text(ctx_slash.replies[-1])

    _patch_cog_module(monkeypatch, "audit_event", AsyncMock())
    saved_config = backup_service.BackupConfig(guild_id=GUILD, auto_enabled=True, interval_hours=24)
    monkeypatch.setattr(
        backup_service,
        "save_config",
        AsyncMock(side_effect=ValueError("範囲外です")),
    )
    ctx_err = _Ctx(guild)
    ctx_err.defer = AsyncMock()
    await cog.auto_toggle.callback(cog, ctx_err, "on")
    assert "範囲外です" in _text(ctx_err.replies[-1])

    monkeypatch.setattr(
        backup_service,
        "save_config",
        AsyncMock(return_value=(saved_config, {"auto_enabled": {"old": False, "new": True}})),
    )
    ctx_ok = _Ctx(guild)
    ctx_ok.defer = AsyncMock()
    await cog.auto_toggle.callback(cog, ctx_ok, "on")
    assert "設定を変更しました" in _text(ctx_ok.replies[-1])

    # 変更なし
    monkeypatch.setattr(backup_service, "save_config", AsyncMock(return_value=(saved_config, {})))
    ctx_same = _Ctx(guild)
    ctx_same.defer = AsyncMock()
    await cog.auto_toggle.callback(cog, ctx_same, "on")
    assert "変更はありません" in _text(ctx_same.replies[-1])

    # 互換コマンド on / off と interval
    save_on = AsyncMock(return_value=(saved_config, {"auto_enabled": {"old": False, "new": True}}))
    monkeypatch.setattr(backup_service, "save_config", save_on)
    ctx_on = _Ctx(guild)
    ctx_on.defer = AsyncMock()
    await cog.auto_on.callback(cog, ctx_on)
    assert "設定を変更しました" in _text(ctx_on.replies[-1])
    assert save_on.await_args.kwargs["auto_enabled"] is True

    monkeypatch.setattr(backup_service, "save_config", AsyncMock(side_effect=RuntimeError("db")))
    ctx_off = _Ctx(guild)
    ctx_off.defer = AsyncMock()
    await cog.auto_off.callback(cog, ctx_off)
    assert "設定を変更できません" in _text(ctx_off.replies[-1])

    monkeypatch.setattr(
        backup_service, "save_config", AsyncMock(side_effect=ValueError("間隔は 6〜168 時間の範囲で指定してください。"))
    )
    ctx_interval = _Ctx(guild)
    ctx_interval.defer = AsyncMock()
    await cog.auto_interval.callback(cog, ctx_interval, 999)
    assert "範囲" in _text(ctx_interval.replies[-1])

    ctx_no_guild = _Ctx(None)
    ctx_no_guild.defer = AsyncMock()
    await cog._save_auto(ctx_no_guild, interval_hours=12)
    assert ctx_no_guild.replies == []


async def test_defer_only_for_pending_slash_interaction(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    _patch_cog_module(monkeypatch, "ephemeral_public_enabled", AsyncMock(return_value=True))

    done = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True))
    ctx_done = _Ctx(_guild(), interaction=done, bot=bot)
    ctx_done.defer = AsyncMock()
    await cog._defer(ctx_done)
    ctx_done.defer.assert_not_awaited()

    pending = SimpleNamespace(response=SimpleNamespace(is_done=lambda: False))
    ctx_pending = _Ctx(_guild(), interaction=pending, bot=bot)
    ctx_pending.defer = AsyncMock()
    await cog._defer(ctx_pending)
    ctx_pending.defer.assert_awaited_once_with(ephemeral=True)

    ctx_prefix = _Ctx(_guild(), interaction=None)
    ctx_prefix.defer = AsyncMock()
    await cog._defer(ctx_prefix)
    ctx_prefix.defer.assert_not_awaited()


async def test_write_auto_returns_errors_when_save_fails(bot, db, monkeypatch):
    cog = bot.get_cog("Backup")
    audit_mock = AsyncMock()
    _patch_cog_module(monkeypatch, "audit_event", audit_mock)
    ctx = _Ctx(_guild())
    assert await cog._write_auto(_Ctx(None), auto_enabled=True) == "この操作はサーバー内でだけ実行できます。"

    monkeypatch.setattr(backup_service, "save_config", AsyncMock(side_effect=ValueError("検証エラー")))
    assert await cog._write_auto(ctx, auto_enabled=True) == "検証エラー"

    monkeypatch.setattr(backup_service, "save_config", AsyncMock(side_effect=RuntimeError("db")))
    assert await cog._write_auto(ctx, auto_enabled=True) == "時間をおいて、もう一度やり直してください。"

    config = backup_service.BackupConfig(guild_id=GUILD)
    monkeypatch.setattr(backup_service, "save_config", AsyncMock(return_value=(config, {})))
    assert await cog._write_auto(ctx, auto_enabled=True) == (config, {})
    audit_mock.assert_not_awaited()


# --------------------------------------------------------------------------- #
# 確認ビュー（削除・復元）
# --------------------------------------------------------------------------- #
class _ViewResponse:
    def __init__(self) -> None:
        self.send_message = AsyncMock()
        self.defer = AsyncMock()
        self.send_modal = AsyncMock()
        self.edit_message = AsyncMock()
        self._done = False

    def is_done(self) -> bool:
        return self._done


def _view_interaction(bot, *, guild=None, user_id: int = OWNER, message_id: int | None = 300):
    guild = guild if guild is not None else _guild()
    return SimpleNamespace(
        client=bot,
        guild=guild,
        user=SimpleNamespace(id=user_id, __str__=lambda _s: "ユーザー"),
        message=SimpleNamespace(id=message_id, edit=AsyncMock()) if message_id is not None else None,
        response=_ViewResponse(),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


async def test_delete_view_confirm_and_cancel_guards(bot, db, monkeypatch):
    view = _cog_module().BackupDeleteView()
    record_deleted = AsyncMock()
    _patch_cog_module(monkeypatch, "record_backup_deleted", record_deleted)

    # guild 無し・非オーナー
    inter_dm = _view_interaction(bot, guild=SimpleNamespace(id=GUILD, owner_id=OWNER))
    inter_dm.guild = None
    await view.confirm.callback(inter_dm)
    assert "サーバー内でのみ" in _text(inter_dm.response.send_message.await_args.kwargs["embed"])

    inter_not_owner = _view_interaction(bot, user_id=99)
    await view.confirm.callback(inter_not_owner)
    assert "サーバーオーナーだけ" in _text(inter_not_owner.response.send_message.await_args.kwargs["embed"])

    # message 無し
    inter_no_msg = _view_interaction(bot, message_id=None)
    await view.confirm.callback(inter_no_msg)

    # 状態が無い・別種別
    inter_no_state = _view_interaction(bot)
    await view.confirm.callback(inter_no_state)
    assert "すでに処理されています" in _text(inter_no_state.response.send_message.await_args.kwargs["embed"])

    await view_state.save(db, message_id=300, guild_id=GUILD, kind="other", payload={})
    await view.confirm.callback(inter_no_state)
    assert "すでに処理されています" in _text(inter_no_state.response.send_message.await_args.kwargs["embed"])

    # 別サーバー
    await view_state.save(db, message_id=300, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": 999})
    inter_other_guild = _view_interaction(bot)
    await view.confirm.callback(inter_other_guild)
    assert "別のサーバー" in _text(inter_other_guild.response.send_message.await_args.kwargs["embed"])

    # backup_id が壊れている
    await view_state.save(
        db, message_id=300, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": GUILD, "backup_id": "x"}
    )
    inter_bad_id = _view_interaction(bot)
    await view.confirm.callback(inter_bad_id)
    assert "読み取れませんでした" in _text(inter_bad_id.response.send_message.await_args.kwargs["embed"])

    # claim できない（すでに実行中）
    await view_state.save(
        db,
        message_id=300,
        guild_id=GUILD,
        kind=backup_cog.DELETE_KIND,
        payload={"guild_id": GUILD, "backup_id": 10, "status": view_state.STATUS_EXECUTING},
    )
    inter_claimed = _view_interaction(bot)
    await view_state.claim(db, 300, backup_cog.DELETE_KIND)  # 先に claim しておく
    await view.confirm.callback(inter_claimed)
    assert "すでに処理されています" in _text(inter_claimed.followup.send.await_args.kwargs["embed"])

    # 削除直前にオーナーが移譲された
    await view_state.save(
        db, message_id=301, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": GUILD, "backup_id": 10}
    )
    inter_transfer = _view_interaction(bot, message_id=301)
    real_claim = view_state.claim

    async def transfer_after_claim(*args, **kwargs):
        claimed = await real_claim(*args, **kwargs)
        inter_transfer.guild.owner_id = 2
        return claimed

    monkeypatch.setattr(backup_cog.view_state, "claim", transfer_after_claim)
    await view.confirm.callback(inter_transfer)
    assert "サーバーオーナーが変わった" in _text(inter_transfer.followup.send.await_args.kwargs["embed"])
    inter_transfer.guild.owner_id = OWNER
    monkeypatch.setattr(backup_cog.view_state, "claim", real_claim)

    # 削除が例外・見つからない・成功
    await view_state.save(
        db, message_id=302, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": GUILD, "backup_id": 10}
    )
    monkeypatch.setattr(backup_service, "delete_snapshot", AsyncMock(side_effect=RuntimeError("db")))
    inter_error = _view_interaction(bot, message_id=302)
    await view.confirm.callback(inter_error)
    assert "削除できませんでした" in _text(inter_error.edit_original_response.await_args.kwargs["embed"])

    await view_state.save(
        db, message_id=303, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": GUILD, "backup_id": 10}
    )
    monkeypatch.setattr(backup_service, "delete_snapshot", AsyncMock(return_value=None))
    inter_gone = _view_interaction(bot, message_id=303)
    await view.confirm.callback(inter_gone)
    assert "見つかりません" in _text(inter_gone.edit_original_response.await_args.kwargs["embed"])

    await view_state.save(
        db, message_id=304, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": GUILD, "backup_id": 10}
    )
    deleted = _backup()
    monkeypatch.setattr(backup_service, "delete_snapshot", AsyncMock(return_value=deleted))
    inter_ok = _view_interaction(bot, message_id=304)
    await view.confirm.callback(inter_ok)
    assert "削除しました" in _text(inter_ok.edit_original_response.await_args.kwargs["embed"])
    record_deleted.assert_awaited_once()

    # cancel: 非オーナー・状態なし・成功（削除失敗も許容）
    inter_cancel_not_owner = _view_interaction(bot, user_id=99)
    await view.cancel.callback(inter_cancel_not_owner)

    inter_cancel_none = _view_interaction(bot, message_id=None)
    await view.cancel.callback(inter_cancel_none)

    await view_state.save(
        db, message_id=305, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": GUILD, "backup_id": 10}
    )
    inter_cancel_ok = _view_interaction(bot, message_id=305)
    await view.cancel.callback(inter_cancel_ok)
    assert "中止しました" in _text(inter_cancel_ok.edit_original_response.await_args.kwargs["embed"])
    assert await view_state.get(db, 305) is None

    await view_state.save(
        db, message_id=306, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": GUILD, "backup_id": 10}
    )
    inter_cancel_fail = _view_interaction(bot, message_id=306)
    monkeypatch.setattr(backup_cog.view_state, "delete", AsyncMock(side_effect=RuntimeError("db")))
    await view.cancel.callback(inter_cancel_fail)
    assert "中止しました" in _text(inter_cancel_fail.edit_original_response.await_args.kwargs["embed"])
    monkeypatch.setattr(backup_cog.view_state, "delete", view_state.delete)

    # 二重押し
    await view_state.save(
        db, message_id=307, guild_id=GUILD, kind=backup_cog.DELETE_KIND, payload={"guild_id": GUILD, "backup_id": 10}
    )
    await view_state.claim(db, 307, backup_cog.DELETE_KIND)
    inter_cancel_dup = _view_interaction(bot, message_id=307)
    await view.cancel.callback(inter_cancel_dup)
    assert "すでに処理されています" in _text(inter_cancel_dup.followup.send.await_args.kwargs["embed"])


async def test_restore_view_confirm_and_cancel_paths(bot, db):
    view = _cog_module().BackupRestoreView()
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()

    # 権限・メッセージ無し
    inter_not_owner = _view_interaction(bot, user_id=99)
    await view.confirm.callback(inter_not_owner)
    assert "復元できません" in _text(inter_not_owner.response.send_message.await_args.kwargs["embed"])

    inter_no_msg = _view_interaction(bot, message_id=None)
    await view.confirm.callback(inter_no_msg)

    inter_none = _view_interaction(bot, message_id=400)
    await view.confirm.callback(inter_none)
    assert "すでに処理されています" in _text(inter_none.response.send_message.await_args.kwargs["embed"])

    await view_state.save(
        db, message_id=400, guild_id=GUILD, kind=backup_cog.RESTORE_KIND, payload={"guild_id": GUILD, "backup_id": "x"}
    )
    await view.confirm.callback(inter_none)
    assert "読み取れませんでした" in _text(inter_none.response.send_message.await_args.kwargs["embed"])

    await view_state.save(
        db,
        message_id=400,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={"guild_id": GUILD, "backup_id": 10, "expires_at": future, "status": view_state.STATUS_CANCELED},
    )
    await view.confirm.callback(inter_none)
    assert "すでに処理" in _text(inter_none.response.send_message.await_args.kwargs["embed"])

    # 期限切れ
    await view_state.save(
        db,
        message_id=401,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={"guild_id": GUILD, "backup_id": 10, "expires_at": "2000-01-01T00:00:00+00:00"},
    )
    inter_expired = _view_interaction(bot, message_id=401)
    await view.confirm.callback(inter_expired)
    assert "期限が切れています" in _text(inter_expired.response.edit_message.await_args.kwargs["embed"])
    assert await view_state.get(db, 401) is None

    # 正常: Modal を開く
    await view_state.save(
        db,
        message_id=402,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={"guild_id": GUILD, "backup_id": 10, "expires_at": future},
    )
    inter_ok = _view_interaction(bot, message_id=402)
    await view.confirm.callback(inter_ok)
    modal = inter_ok.response.send_modal.await_args.args[0]
    assert isinstance(modal, _cog_module().BackupRestoreModal)
    assert modal.backup_id == 10 and modal.message_id == 402

    # cancel の各分岐
    inter_cancel_not_owner = _view_interaction(bot, user_id=99)
    await view.cancel.callback(inter_cancel_not_owner)

    inter_cancel_none = _view_interaction(bot, message_id=None)
    await view.cancel.callback(inter_cancel_none)

    await view_state.save(
        db,
        message_id=403,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={"guild_id": GUILD, "backup_id": 10, "expires_at": future},
    )
    inter_cancel_ok = _view_interaction(bot, message_id=403)
    await view.cancel.callback(inter_cancel_ok)
    assert "中止しました" in _text(inter_cancel_ok.edit_original_response.await_args.kwargs["embed"])
    assert await view_state.get(db, 403) is None

    await view_state.save(
        db,
        message_id=404,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={"guild_id": GUILD, "backup_id": 10, "expires_at": future},
    )
    await view_state.claim(db, 404, backup_cog.RESTORE_KIND)
    inter_cancel_dup = _view_interaction(bot, message_id=404)
    await view.cancel.callback(inter_cancel_dup)
    assert "すでに処理されています" in _text(inter_cancel_dup.followup.send.await_args.kwargs["embed"])


# --------------------------------------------------------------------------- #
# 監査ログ通知・定期自動保存
# --------------------------------------------------------------------------- #
async def test_audit_event_and_notify_log_channel_paths(bot, db, monkeypatch):
    guild = _guild()
    monkeypatch.setattr(backup_service, "record_audit", AsyncMock(return_value=None))
    await backup_cog.audit_event(bot, guild, "backup_delete")

    config = backup_service.BackupConfig(guild_id=GUILD)
    monkeypatch.setattr(backup_service, "record_audit", AsyncMock(return_value=config))
    await backup_cog.audit_event(bot, guild, "backup_delete")  # notify 無し

    monkeypatch.setattr(backup_cog.audit_service, "get_config", AsyncMock(side_effect=RuntimeError("db")))
    await backup_cog.audit_event(bot, guild, "backup_delete", notify=discord.Embed(title="x"))

    monkeypatch.setattr(
        backup_cog.audit_service,
        "get_config",
        AsyncMock(return_value=SimpleNamespace(enabled=False, log_channel_id=None)),
    )
    await backup_cog.audit_event(bot, guild, "backup_delete", notify=discord.Embed(title="x"))

    # notify_log_channel
    await backup_cog.notify_log_channel(guild, SimpleNamespace(log_channel_id=None), discord.Embed())
    await backup_cog.notify_log_channel(guild, SimpleNamespace(log_channel_id=1), discord.Embed())

    channel = SimpleNamespace(
        id=555,
        permissions_for=lambda _role: SimpleNamespace(view_channel=True),
        send=AsyncMock(),
    )
    guild._channels = {555: channel}
    guild.get_channel = lambda cid: channel if cid == 555 else None
    guild.default_role = SimpleNamespace(id=GUILD)
    await backup_cog.notify_log_channel(guild, SimpleNamespace(log_channel_id=555), discord.Embed(title="x"))
    channel.send.assert_not_awaited()


class _FakeLogChannel(discord.TextChannel):
    def __init__(self, channel_id: int = 555, *, public: bool = False) -> None:
        self.id = channel_id
        self._public = public
        self.sent: list = []
        self.send_error: Exception | None = None

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def permissions_for(self, _role) -> SimpleNamespace:
        return SimpleNamespace(view_channel=self._public)

    async def send(self, **kwargs) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(kwargs)


async def test_notify_log_channel_sends_private_and_suppresses_public_or_errors():
    channel = _FakeLogChannel()
    guild = _guild(default_role=SimpleNamespace(id=GUILD))
    guild.get_channel = lambda cid: channel if cid == 555 else None
    await backup_cog.notify_log_channel(guild, SimpleNamespace(log_channel_id=555), discord.Embed(title="x"))
    assert len(channel.sent) == 1

    channel.send_error = _forbidden()
    await backup_cog.notify_log_channel(guild, SimpleNamespace(log_channel_id=555), discord.Embed())
    channel.send_error = _http_error()
    await backup_cog.notify_log_channel(guild, SimpleNamespace(log_channel_id=555), discord.Embed())

    public = _FakeLogChannel(public=True)
    guild._channels = {556: public}
    guild.get_channel = lambda cid: public if cid == 556 else None
    await backup_cog.notify_log_channel(guild, SimpleNamespace(log_channel_id=556), discord.Embed())
    assert public.sent == []


async def test_record_auto_result_and_audit_wrappers(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    guild = _guild()
    events: list = []

    async def fake_audit(*args, **kwargs):
        events.append((args, kwargs))

    _patch_cog_module(monkeypatch, "audit_event", fake_audit)

    backup = _backup()
    await cog._record_auto_result(guild, backup_service.AutoSaveResult(backup_service.AUTO_CREATED, backup=backup))
    assert events[-1][1]["detail"]["backup_id"] == 10

    await cog._record_auto_result(guild, backup_service.AutoSaveResult(backup_service.AUTO_UNCHANGED))
    assert len(events) == 1  # 変更なしは通知しない

    await cog._record_auto_result(guild, backup_service.AutoSaveResult(backup_service.AUTO_BLOCKED, reason="満杯"))
    assert events[-1][1]["detail"]["status"] == backup_service.AUTO_BLOCKED
    assert "定期自動保存を見送りました" in _text(events[-1][1]["notify"])

    await cog._record_auto_result(guild, backup_service.AutoSaveResult(backup_service.AUTO_TOO_LARGE, reason="大きい"))
    assert events[-1][1]["actor_id"] is None

    await _cog_module().record_backup_deleted(bot, guild, backup, SimpleNamespace(id=5, __str__=lambda _s: "削除者"))
    assert events[-1][1]["detail"]["backup_id"] == 10


async def test_auto_save_loop_handles_due_guilds_failures_and_results(bot, db, monkeypatch):
    cog = bot.get_cog("Backup")
    guild = _guild()
    guild2 = _guild(guild_id=2)
    _patch_cog_module(monkeypatch, "snapshot_payload", lambda *_a, **_kw: {"roles": [], "channels": []})
    _patch_cog_module(monkeypatch, "tempvoice_room_ids", AsyncMock(return_value=set()))
    record = AsyncMock()
    monkeypatch.setattr(cog, "_record_auto_result", record)

    monkeypatch.setattr(backup_service, "due_guilds", AsyncMock(side_effect=RuntimeError("db")))
    await cog.auto_save_loop.coro(cog)  # 例外を外に出さない

    # 期限確認の失敗: 有効ギルド 2 件のうち先頭だけ保存に失敗しても、後続ギルドは保存される
    monkeypatch.setattr(backup_service, "due_guilds", AsyncMock(return_value=[GUILD, 2, 3]))
    bot.get_guild = {GUILD: guild, 2: guild2}.get
    guild.unavailable = False
    guild2.unavailable = False
    attempted: list[int] = []

    async def create_auto(_db, *, guild_id, payload):
        attempted.append(guild_id)
        if guild_id == GUILD:
            raise RuntimeError("boom")
        return backup_service.AutoSaveResult(backup_service.AUTO_CREATED, backup=_backup())

    monkeypatch.setattr(backup_service, "create_auto_snapshot", create_auto)
    await cog.auto_save_loop.coro(cog)
    assert attempted == [GUILD, 2]  # 3 はギルド不明でスキップ
    record.assert_awaited_once()
    assert record.await_args.args[0] is guild2

    # 変更なしの結果は記録関数を呼ぶが中で通知はしない
    record.reset_mock()
    monkeypatch.setattr(
        backup_service,
        "create_auto_snapshot",
        AsyncMock(return_value=backup_service.AutoSaveResult(backup_service.AUTO_UNCHANGED)),
    )
    await cog.auto_save_loop.coro(cog)
    assert record.await_count == 2

    # 全ギルドで保存時の例外なら記録しない
    record.reset_mock()
    monkeypatch.setattr(backup_service, "create_auto_snapshot", AsyncMock(side_effect=RuntimeError("boom")))
    await cog.auto_save_loop.coro(cog)
    record.assert_not_awaited()


async def test_backup_cog_lifecycle_starts_and_stops_loop(bot, monkeypatch):
    cog = bot.get_cog("Backup")
    events: list[str] = []

    class _FakeLoop:
        def __init__(self, running: bool = False) -> None:
            self.running = running

        def is_running(self) -> bool:
            return self.running

        def start(self) -> None:
            events.append("start")
            self.running = True

        def cancel(self) -> None:
            events.append("cancel")
            self.running = False

    loop = _FakeLoop()
    monkeypatch.setattr(cog, "auto_save_loop", loop)
    monkeypatch.setattr(cog.bot, "is_ready", lambda: True)
    monkeypatch.setattr(cog.bot, "add_view", lambda _v: None)
    await cog.cog_load()
    assert events == ["start"]
    # すでに起動済みなので on_ready では重ねて開始しない
    await cog.on_ready()
    assert events == ["start"]
    await cog.cog_unload()
    assert events == ["start", "cancel"]
    assert loop.running is False

    # 起動済みのループでは cog_load でも再起動しない
    running_loop = _FakeLoop(running=True)
    monkeypatch.setattr(cog, "auto_save_loop", running_loop)
    await cog.cog_load()
    await cog.on_ready()
    assert events == ["start", "cancel"]

    # 未接続のときは cog_load で開始しない。未起動なら on_ready で開始する
    ready_loop = _FakeLoop()
    monkeypatch.setattr(cog, "auto_save_loop", ready_loop)
    monkeypatch.setattr(cog.bot, "is_ready", lambda: False)
    await cog.cog_load()
    assert events == ["start", "cancel"]
    await cog.on_ready()
    assert events == ["start", "cancel", "start"]
    await cog.cog_unload()
    assert events == ["start", "cancel", "start", "cancel"]
    assert cog._auto_lock(GUILD) is cog._auto_lock(GUILD)


# --------------------------------------------------------------------------- #
# 復元 Modal の失敗経路
# --------------------------------------------------------------------------- #
async def test_restore_modal_on_submit_validates_and_reports(db, bot, monkeypatch):
    message_id = 800
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={
            "guild_id": GUILD,
            "backup_id": 10,
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "plan_digest": "digest",
            "ephemeral": True,
        },
    )
    modal = _cog_module().BackupRestoreModal(guild_id=GUILD, backup_id=10, message_id=message_id)
    modal.confirm_id._value = "10"

    def interaction(guild=None, *, user_id=OWNER, msg_id=message_id):
        return SimpleNamespace(
            client=bot,
            guild=guild if guild is not None else _guild(),
            user=SimpleNamespace(id=user_id, __str__=lambda _s: "オーナー"),
            message=SimpleNamespace(id=msg_id, edit=AsyncMock()),
            response=_ViewResponse(),
            followup=SimpleNamespace(send=AsyncMock()),
        )

    # 別サーバー・オーナー移譲・ID 不一致
    inter_other = interaction(_guild(guild_id=GUILD + 1))
    await modal.on_submit(inter_other)
    assert "別のサーバー" in _text(inter_other.response.send_message.await_args.kwargs["embed"])

    inter_not_owner = interaction(user_id=99)
    await modal.on_submit(inter_not_owner)
    assert "オーナーが変わった" in _text(inter_not_owner.response.send_message.await_args.kwargs["embed"])

    modal.confirm_id._value = "999"
    inter_mismatch = interaction()
    await modal.on_submit(inter_mismatch)
    assert "一致しません" in _text(inter_mismatch.response.send_message.await_args.kwargs["embed"])

    modal.confirm_id._value = "10"
    await view_state.delete(db, message_id)
    inter_missing_state = interaction()
    await modal.on_submit(inter_missing_state)
    assert "処理されています" in _text(inter_missing_state.response.send_message.await_args.kwargs["embed"])

    # 期限切れ
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={"guild_id": GUILD, "backup_id": 10, "expires_at": "2000-01-01T00:00:00+00:00"},
    )
    inter_expired = interaction()
    await modal.on_submit(inter_expired)
    assert "期限が切れています" in _text(inter_expired.response.send_message.await_args.kwargs["embed"])
    assert await view_state.get(db, message_id) is None


async def test_restore_modal_runs_and_reports_outcome_and_failures(db, bot, monkeypatch):
    message_id = 801
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={
            "guild_id": GUILD,
            "backup_id": 10,
            "expires_at": future,
            "plan_digest": "digest",
            "ephemeral": False,
        },
    )
    modal = _cog_module().BackupRestoreModal(guild_id=GUILD, backup_id=10, message_id=message_id)
    modal.confirm_id._value = "10"
    inter = SimpleNamespace(
        client=bot,
        guild=_guild(),
        user=SimpleNamespace(id=OWNER, __str__=lambda _s: "オーナー"),
        message=SimpleNamespace(id=message_id, edit=AsyncMock()),
        response=_ViewResponse(),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    # 実際の on_submit をロック保持中に呼ぶ: 二重実行を拒否し、状態を pending に戻す
    lock = backup_cog._restore_lock(bot, GUILD)
    await lock.acquire()
    try:
        await modal.on_submit(inter)
    finally:
        lock.release()
    assert "ほかの復元が実行中です" in _text(inter.response.send_message.await_args.kwargs["embed"])
    state = await view_state.get(db, message_id)
    assert state is not None and view_state.status_of(state) == view_state.STATUS_PENDING
    # ロック解放後は同じ確認を再取得して再試行できる
    reclaimed = await view_state.claim(db, message_id, backup_cog.RESTORE_KIND)
    assert reclaimed is not None
    await view_state.delete(db, message_id)

    # 正常実行（結果送信の失敗も許容）
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={
            "guild_id": GUILD,
            "backup_id": 10,
            "expires_at": future,
            "plan_digest": "digest",
            "ephemeral": False,
        },
    )
    snapshot = _backup()
    preview = _preview()
    outcome = backup_cog.RestoreOutcome(created=1)
    monkeypatch.setattr(modal, "_run", AsyncMock(return_value=(snapshot, preview, outcome)))
    recorded = AsyncMock()
    _patch_cog_module(monkeypatch, "_record_restore", recorded)
    inter.followup.send = AsyncMock(side_effect=_http_error())
    await modal.on_submit(inter)
    recorded.assert_awaited_once()
    assert inter.message.edit.await_args.kwargs == {"view": None}
    assert await view_state.get(db, message_id) is None

    # message.edit の失敗も許容
    await view_state.save(
        db,
        message_id=message_id,
        guild_id=GUILD,
        kind=backup_cog.RESTORE_KIND,
        payload={
            "guild_id": GUILD,
            "backup_id": 10,
            "expires_at": future,
            "plan_digest": "digest",
            "ephemeral": True,
        },
    )
    inter2 = SimpleNamespace(
        client=bot,
        guild=_guild(),
        user=SimpleNamespace(id=OWNER, __str__=lambda _s: "オーナー"),
        message=SimpleNamespace(id=message_id, edit=AsyncMock(side_effect=_forbidden())),
        response=_ViewResponse(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await modal.on_submit(inter2)
    inter2.followup.send.assert_awaited_once()


async def test_restore_modal_run_guards_and_errors(db, bot, monkeypatch):
    modal = _cog_module().BackupRestoreModal(guild_id=GUILD, backup_id=10, message_id=802)
    guild = _guild()
    inter = SimpleNamespace(
        client=bot,
        guild=guild,
        user=SimpleNamespace(id=OWNER, __str__=lambda _s: "オーナー"),
        message=SimpleNamespace(id=802, edit=AsyncMock()),
        response=_ViewResponse(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    inter.response._done = True
    bot.get_guild = lambda gid: guild if gid == GUILD else None
    message_id = 802
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()

    async def fresh_token() -> str:
        await view_state.delete(db, message_id)
        await view_state.save(
            db,
            message_id=message_id,
            guild_id=GUILD,
            kind=backup_cog.RESTORE_KIND,
            payload={
                "guild_id": GUILD,
                "backup_id": 10,
                "expires_at": future,
                "plan_digest": "d",
                "ephemeral": True,
            },
        )
        claimed = await view_state.claim(db, message_id, backup_cog.RESTORE_KIND)
        assert claimed is not None
        token = claimed.payload.get("claim_token")
        assert token
        return str(token)

    # ロック中: 有効な claim のトークンを渡し、pending に戻って再取得できることを確認
    lock = backup_cog._restore_lock(bot, GUILD)
    token = await fresh_token()
    await lock.acquire()
    try:
        assert await modal._run(inter, db, guild, token=token, masked=False, digest="d") is None
    finally:
        lock.release()
    assert "ほかの復元が実行中です" in _text(inter.followup.send.await_args.kwargs["embed"])
    state = await view_state.get(db, message_id)
    assert state is not None and view_state.status_of(state) == view_state.STATUS_PENDING
    assert await view_state.claim(db, message_id, backup_cog.RESTORE_KIND) is not None

    # オーナー移譲
    token = await fresh_token()
    guild.owner_id = 2
    assert await modal._run(inter, db, guild, token=token, masked=False, digest="d") is None
    guild.owner_id = OWNER
    assert "オーナーが変わった" in _text(inter.followup.send.await_args.kwargs["embed"])

    # バックアップ削除済み
    token = await fresh_token()
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=None))
    assert await modal._run(inter, db, guild, token=token, masked=False, digest="d") is None
    assert "見つかりません" in _text(inter.followup.send.await_args.kwargs["embed"])

    # 事前確認の BackupError / 想定外例外
    snapshot = _backup()
    monkeypatch.setattr(backup_service, "get_snapshot", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        backup_service, "ensure_same_guild", MagicMock(side_effect=backup_service.PreviewGuildMismatch("別サーバー"))
    )
    token = await fresh_token()
    assert await modal._run(inter, db, guild, token=token, masked=False, digest="d") is None
    assert "別サーバー" in _text(inter.followup.send.await_args.kwargs["embed"])

    monkeypatch.setattr(backup_service, "ensure_same_guild", MagicMock())
    monkeypatch.setattr(backup_service, "get_restore_links", AsyncMock(side_effect=RuntimeError("boom")))
    token = await fresh_token()
    assert await modal._run(inter, db, guild, token=token, masked=False, digest="d") is None
    assert "状態を確認できませんでした" in _text(inter.followup.send.await_args.kwargs["embed"])

    # 指紋が無い・変わった
    monkeypatch.setattr(backup_service, "get_restore_links", AsyncMock(return_value={}))
    _patch_cog_module(monkeypatch, "snapshot_payload", lambda *_a, **_kw: {"roles": [], "channels": []})
    _patch_cog_module(monkeypatch, "tempvoice_room_ids", AsyncMock(return_value=set()))
    _patch_cog_module(monkeypatch, "build_restore_preview", MagicMock(return_value=_preview()))
    monkeypatch.setattr(backup_service, "plan_digest", MagicMock(return_value="new"))
    token = await fresh_token()
    assert await modal._run(inter, db, guild, token=token, masked=False, digest="old") is None
    assert "構成が変わりました" in _text(inter.followup.send.await_args.kwargs["embed"])

    # 指紋一致 -> 実行（apply_restore_plan を差し替え）
    monkeypatch.setattr(backup_service, "plan_digest", MagicMock(return_value="same"))
    outcome = backup_cog.RestoreOutcome()
    _patch_cog_module(monkeypatch, "apply_restore_plan", AsyncMock(return_value=outcome))
    token = await fresh_token()
    result = await modal._run(inter, db, guild, token=token, masked=True, digest="same")
    assert result is not None and result[2] is outcome

    # response 未完了なら send_message で返す
    inter2 = SimpleNamespace(
        client=bot,
        guild=guild,
        user=SimpleNamespace(id=OWNER, __str__=lambda _s: "オーナー"),
        message=None,
        response=_ViewResponse(),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await modal._reply(inter2, discord.Embed(title="x"))
    inter2.response.send_message.assert_awaited_once()

    # _discard_restore_state の失敗を飲み込む
    monkeypatch.setattr(backup_cog.view_state, "delete", AsyncMock(side_effect=RuntimeError("db")))
    await backup_cog._discard_restore_state(db, 999)
    monkeypatch.setattr(backup_cog.view_state, "delete", view_state.delete)

    # 監査記録の詳細（失敗・リンク失敗・注意・スキップ・剥離）
    recorded: list = []

    async def fake_audit_event(*args, **kwargs):
        recorded.append((args, kwargs))

    _patch_cog_module(monkeypatch, "audit_event", fake_audit_event)
    preview = _preview(
        skips=[backup_service.PreviewSkip(_item("role", 1, "x"), reason=backup_service.SKIP_MANAGED)],
        stripped=[backup_service.StrippedPermission("role", 1, "R", ("administrator",))],
    )
    await _cog_module()._record_restore(
        bot,
        guild,
        snapshot,
        preview,
        outcome,
        actor=SimpleNamespace(id=5, __str__=lambda _s: "A"),
        result=discord.Embed(),
    )
    detail = recorded[-1][1]["detail"]
    assert detail["skipped"] == 1 and detail["stripped"] == 1 and detail["failed"] == 0
