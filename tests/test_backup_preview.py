"""バックアップ第 2 段階（ドライラン差分表示 `/backup preview` / `/backup diff`）のテスト。

- 作成・更新・変更なし・スキップ（`managed` / Bot・実行者の階層 / `@everyone` の強化）
- 危険権限の剥離（ロールの権限とチャンネル上書きの allow 側）
- 旧形式（payload 形式 v1）のバックアップ読込・別ギルドの拒否
- 差分表示に秘密値を出さないこと
- プレビューが DB にも Discord サーバーにも一切書き込まないこと（ドライラン）
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cogs import backup as backup_cog
from services import backup as backup_service

ROOT = Path(__file__).resolve().parents[1]
GUILD = 100
OTHER_GUILD = 200


def _patch_personal_reply(monkeypatch, capture) -> None:
    """`cogs.backup` パッケージ内で `personal_reply` を持つモジュールをすべて差し替える。"""
    targets = [
        module
        for key, module in list(sys.modules.items())
        if (key == "cogs.backup" or key.startswith("cogs.backup.")) and hasattr(module, "personal_reply")
    ]
    assert targets
    for module in targets:
        monkeypatch.setattr(module, "personal_reply", capture)


def _cog_sources() -> list[Path]:
    """`cogs/backup/` パッケージの各モジュール。"""
    return sorted((ROOT / "cogs" / "backup").glob("*.py"))


def _cog_functions() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for path in _cog_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.setdefault(node.name, node)
    return functions


# --------------------------------------------------------------------------- #
# テスト用の payload
# --------------------------------------------------------------------------- #
def _role(role_id: int, name: str, **overrides: object) -> dict[str, object]:
    role: dict[str, object] = {
        "id": role_id,
        "name": name,
        "position": 0,
        "permissions": 0,
        "color": 0,
        "hoist": False,
        "mentionable": False,
        "managed": False,
    }
    role.update(overrides)
    return role


def _channel(channel_id: int, name: str, **overrides: object) -> dict[str, object]:
    channel: dict[str, object] = {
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
    channel.update(overrides)
    return channel


def _payload(guild_id: int, roles: list[dict[str, object]], channels: list[dict[str, object]]) -> dict[str, object]:
    return {"guild": {"id": guild_id, "name": "テスト"}, "roles": roles, "channels": channels}


def _preview(
    backup_payload: dict[str, object],
    current_payload: dict[str, object],
    **kwargs: object,
) -> backup_service.BackupPreview:
    options: dict[str, object] = {"guild_id": GUILD, "bot_top_position": 10, "actor_top_position": 5}
    options.update(kwargs)
    return backup_service.build_preview(backup_payload, current_payload, **options)


# --------------------------------------------------------------------------- #
# 作成・更新・変更なし
# --------------------------------------------------------------------------- #
def test_classifies_creates_updates_and_unchanged_items():
    backup_payload = _payload(
        GUILD,
        roles=[
            _role(100, "@everyone", position=0),
            _role(9, "Member", position=1, permissions=1024, mentionable=True),
            _role(11, "新ロール", position=2, permissions=2048),
        ],
        channels=[
            _channel(20, "カテゴリA", type="category", position=0),
            _channel(21, "general", category_id=20, topic="ルール", slowmode_delay=5),
            _channel(22, "ボイス", type="voice", position=2, bitrate=64000, user_limit=5),
            _channel(23, "お知らせ", category_id=20),
        ],
    )
    current_payload = _payload(
        GUILD,
        roles=[
            _role(100, "@everyone", position=0),
            _role(9, "Member", position=1, permissions=1024, mentionable=True),
        ],
        channels=[
            _channel(20, "カテゴリA", type="category", position=0),
            _channel(21, "general", category_id=20, topic="ルール", slowmode_delay=5),
            _channel(22, "ボイス", type="voice", position=2, bitrate=48000, user_limit=5),
        ],
    )
    preview = _preview(backup_payload, current_payload)

    # 新規はロール・（無い）カテゴリ・チャンネル。カテゴリ 20 は既存なので作成しない。
    assert [item.id for item in preview.creates_of(backup_service.PREVIEW_KIND_ROLE)] == [11]
    assert [item.id for item in preview.creates_of(backup_service.PREVIEW_KIND_CATEGORY)] == []
    assert [item.id for item in preview.creates_of(backup_service.PREVIEW_KIND_CHANNEL)] == [23]
    # ID が一致して差分があるものは更新（何が変わるかも日本語で出す）。
    assert [(change.item.id, change.changes) for change in preview.updates] == [
        (22, ("ビットレート: 48000 → 64000 bps",))
    ]
    # 差分が無いものは変更なし。
    assert {item.id for item in preview.unchanged} == {100, 9, 20, 21}
    assert preview.skips == [] and preview.stripped == []
    assert preview.has_changes is True
    # 危険権限が無いので剥離は 0 件。
    assert preview.stripped_count == 0


def test_lists_what_changes_on_an_existing_role_and_channel():
    backup_payload = _payload(
        GUILD,
        roles=[_role(9, "あたらしい名前", position=3, permissions=1024 | 2048, color=0xFF0000, hoist=True)],
        channels=[
            _channel(
                21,
                "rules",
                position=2,
                category_id=20,
                topic="秘密ではない新しい説明",
                slowmode_delay=30,
                nsfw=True,
            ),
        ],
    )
    current_payload = _payload(
        GUILD,
        roles=[_role(9, "ふるい名前", position=1, permissions=1024, color=0, hoist=False)],
        channels=[
            _channel(21, "general", position=0, category_id=None, topic="古い説明", slowmode_delay=0, nsfw=False)
        ],
    )
    preview = _preview(backup_payload, current_payload)
    role_changes = preview.updates[0].changes
    assert "名前: ふるい名前 → あたらしい名前" in role_changes
    assert "色: #000000 → #ff0000" in role_changes
    assert "位置: 1 → 3" in role_changes
    assert "権限: 追加 send_messages" in role_changes
    assert "表示を分ける: OFF → ON" in role_changes

    channel_changes = preview.updates[1].changes
    assert "名前: general → rules" in channel_changes
    assert "位置: 0 → 2" in channel_changes
    assert "カテゴリ: なし → ID 20" in channel_changes
    # トピックは本文を出さず「変更」とだけ表示する（秘密値が入りうるため）。
    assert "トピック: 変更" in channel_changes
    assert "低速モード: 0 秒 → 30 秒" in channel_changes
    assert "NSFW: OFF → ON" in channel_changes


# --------------------------------------------------------------------------- #
# スキップ（安全側で見送る）
# --------------------------------------------------------------------------- #
def test_skips_managed_hierarchy_everyone_escalation_and_member_overwrites():
    roles = [
        _role(100, "@everyone", position=0, permissions=1024),  # 現在 0 → 権限を強める
        _role(12, "連携ロール", position=3, managed=True),
        _role(30, "Bot より上", position=12),
        _role(31, "実行者より上", position=6),
        _role(32, "ふつうのロール", position=2),
    ]
    current_roles = [
        _role(100, "@everyone", position=0, permissions=0),
        _role(12, "連携ロール", position=3, managed=True),
        _role(30, "Bot より上", position=12),
        _role(31, "実行者より上", position=6),
        _role(32, "ふつうのロール", position=2),
    ]
    backup_payload = _payload(
        GUILD,
        roles=roles,
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 777, "target_type": "member", "allow": 1024, "deny": 0}],
            )
        ],
    )
    current_payload = _payload(GUILD, roles=current_roles, channels=[_channel(21, "general")])

    preview = _preview(backup_payload, current_payload, actor_top_position=5)
    reasons = [skip.reason for skip in preview.skips]
    assert backup_service.SKIP_MANAGED in reasons
    assert backup_service.SKIP_BOT_HIERARCHY in reasons
    assert backup_service.SKIP_ACTOR_HIERARCHY in reasons
    assert backup_service.SKIP_EVERYONE_ESCALATION in reasons
    assert backup_service.SKIP_MEMBER_OVERWRITE in reasons

    # スキップしたものは作成・更新に数えない。
    assert {item.id for item in preview.creates} == set()
    # チャンネル 21 はメンバー個別の上書きしか差分が無いので「変更なし」（対象外は別に知らせる）。
    assert {item.id for item in preview.unchanged} == {21, 32}
    # 見送りの理由は日本語で説明できる。
    for skip in preview.skips:
        assert skip.reason_label in backup_service.SKIP_REASON_LABELS.values()
        assert skip.reason_label != skip.reason
    # メンバー個別の上書きは件数だけ出す（対象メンバーの名前は出さない）。
    member_skip = next(skip for skip in preview.skips if skip.reason == backup_service.SKIP_MEMBER_OVERWRITE)
    assert "1 件" in member_skip.detail


def test_everyone_may_lose_permissions():
    """@everyone は「強める方向」だけを見送る（削除は安全なので通す）。"""
    backup_payload = _payload(GUILD, roles=[_role(100, "@everyone", position=0, permissions=0)], channels=[])
    current_payload = _payload(GUILD, roles=[_role(100, "@everyone", position=0, permissions=1024)], channels=[])
    preview = _preview(backup_payload, current_payload)
    assert preview.skips == []
    assert preview.updates[0].item.id == 100
    assert "権限: 削除 view_channel" in preview.updates[0].changes


# --------------------------------------------------------------------------- #
# 危険権限の剥離
# --------------------------------------------------------------------------- #
def test_strips_newly_granted_dangerous_permissions_on_roles_and_overwrites():
    dangerous_new_role = _role(
        40,
        "危険ロール",
        position=2,
        permissions=(1 << 1) | (1 << 3) | (1 << 5) | 1024,  # kick + administrator + manage_guild + view
    )
    already_dangerous = _role(41, "既存の管理者", position=3, permissions=1 << 3)
    granted_later = _role(42, "あとで管理者", position=4, permissions=1 << 3)
    backup_payload = _payload(
        GUILD,
        roles=[_role(100, "@everyone", position=0), dangerous_new_role, already_dangerous, granted_later],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[
                    {"target_id": 40, "target_type": "role", "allow": (1 << 3) | 1024, "deny": 0},
                    {"target_id": 41, "target_type": "role", "allow": 0, "deny": 1 << 3},
                ],
            )
        ],
    )
    current_payload = _payload(
        GUILD,
        roles=[
            _role(100, "@everyone", position=0),
            _role(41, "既存の管理者", position=3, permissions=1 << 3),
            _role(42, "あとで管理者", position=4, permissions=0),
        ],
        channels=[_channel(21, "general")],
    )
    preview = _preview(backup_payload, current_payload)

    role_strips = {(strip.role_name, strip.permissions) for strip in preview.stripped if strip.target_kind == "role"}
    assert ("危険ロール", ("kick_members", "administrator", "manage_guild")) in role_strips
    # すでに持っていた危険権限は「新しく付与」ではないので剥離しない。
    assert all(name != "既存の管理者" for name, _ in role_strips)
    assert ("あとで管理者", ("administrator",)) in role_strips

    channel_strips = [strip for strip in preview.stripped if strip.target_kind == "channel"]
    assert len(channel_strips) == 1
    assert channel_strips[0].channel_name == "general"
    assert channel_strips[0].role_name == "危険ロール"
    assert channel_strips[0].permissions == ("administrator",)
    # deny 側の危険権限は「付与」ではないので剥離しない。
    assert all(strip.role_name != "既存の管理者" for strip in channel_strips)

    # 剥離した結果、既存ロール 42 は「変更なし」になる（権限は追加されない）。
    assert 42 in {item.id for item in preview.unchanged}
    # 新規ロールは作成のまま、チャンネル上書きは view_channel だけが追加される。
    assert 40 in {item.id for item in preview.creates}
    overwrite_changes = next(change for change in preview.updates if change.item.id == 21).changes
    assert "権限上書き: 追加 2" in overwrite_changes
    assert preview.stripped_count == 5


# --------------------------------------------------------------------------- #
# 旧形式・別ギルド
# --------------------------------------------------------------------------- #
def test_reads_legacy_v1_payload_without_comparing_missing_fields():
    legacy = {
        "guild": {"id": GUILD},
        "roles": [{"id": 9, "name": "Member"}],
        "channels": [{"id": 21, "name": "general", "type": "text"}],
    }
    current = _payload(
        GUILD,
        roles=[_role(9, "Member", position=4, permissions=1024)],
        channels=[_channel(21, "general", topic="今の説明", slowmode_delay=5)],
    )
    preview = _preview(legacy, current)
    # 保存されていない項目（権限・topic など）は差分として扱わない。
    assert preview.updates == [] and preview.creates == [] and preview.stripped == []
    assert {item.id for item in preview.unchanged} == {9, 21}
    assert backup_service.PREVIEW_LEGACY_NOTICE in preview.notes


def test_rejects_a_backup_from_another_guild():
    backup_payload = _payload(OTHER_GUILD, roles=[_role(9, "Member")], channels=[])
    current_payload = _payload(GUILD, roles=[], channels=[])
    with pytest.raises(backup_service.PreviewGuildMismatch):
        backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD)
    with pytest.raises(backup_service.PreviewGuildMismatch):
        backup_service.ensure_same_guild(backup_payload, GUILD)
    # 旧形式で guild が無い payload は DB の行で絞られている前提で通す。
    assert backup_service.ensure_same_guild({"roles": []}, GUILD) is None
    assert backup_service.ensure_same_guild(_payload(GUILD, [], []), GUILD) is None


# --------------------------------------------------------------------------- #
# 秘密値を出さない
# --------------------------------------------------------------------------- #
def test_preview_never_shows_secret_values_from_the_backup():
    secret = "https://discord.com/api/webhooks/123456789/SECRET-WEBHOOK-TOKEN"
    backup_payload = _payload(
        GUILD,
        roles=[_role(9, "Member")],
        channels=[_channel(21, "general", topic=f"連絡先: {secret}")],
    )
    current_payload = _payload(GUILD, roles=[_role(9, "Member")], channels=[_channel(21, "general", topic=None)])
    preview = _preview(backup_payload, current_payload)
    assert preview.updates[0].changes == ("トピック: 未設定 → 設定",)

    snapshot = _snapshot(backup_payload)
    text = json.dumps(backup_cog.preview_embed(snapshot, preview).to_dict(), ensure_ascii=False)
    assert "SECRET-WEBHOOK-TOKEN" not in text
    assert "webhooks" not in text
    assert "トピック: 未設定 → 設定" in text


# --------------------------------------------------------------------------- #
# Embed の上限
# --------------------------------------------------------------------------- #
def _snapshot(payload: dict[str, object]) -> backup_service.Backup:
    return backup_service.Backup(
        id=7,
        guild_id=GUILD,
        created_at="2026-12-12T00:00:00+00:00",
        kind=backup_service.KIND_MANUAL,
        created_by=1,
        payload_hash=None,
        schema_version=backup_service.SNAPSHOT_SCHEMA_VERSION,
        role_count=len(payload.get("roles") or []),
        channel_count=len(payload.get("channels") or []),
        size_bytes=100,
        payload=payload,
    )


def test_preview_embed_stays_within_discord_limits():
    long_name = "とても長い名前のロール-" + "あ" * 80
    roles = [_role(1000 + index, f"{long_name}{index}", position=index, permissions=1 << 13) for index in range(30)]
    channels = [_channel(2000 + index, f"ch-{long_name}{index}", position=index) for index in range(30)]
    backup_payload = _payload(GUILD, roles=roles, channels=channels)
    current_payload = _payload(GUILD, roles=[], channels=[])
    preview = _preview(backup_payload, current_payload)
    embed = backup_cog.preview_embed(_snapshot(backup_payload), preview)

    assert len(embed) <= 6000
    assert len(embed.fields) <= 25
    for item in embed.fields:
        assert len(item.name) <= 256
        assert len(item.value) <= 1024
    # 多い分は「…ほか N 件」で要約する。
    assert any("ほか" in item.value for item in embed.fields)


# --------------------------------------------------------------------------- #
# ドライラン: DB にも Discord にも書き込まない
# --------------------------------------------------------------------------- #
async def _table_counts(db) -> dict[str, int]:
    cursor = await db.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    names = [str(row["name"]) for row in await cursor.fetchall()]
    await cursor.close()
    counts: dict[str, int] = {}
    for name in names:
        query = await db.conn.execute(f"SELECT COUNT(*) AS count FROM {name}")  # noqa: S608 - 名前は sqlite_master から
        row = await query.fetchone()
        await query.close()
        counts[name] = int(row["count"]) if row else 0
    return counts


def _fake_guild(guild_id: int = GUILD) -> SimpleNamespace:
    def channel(channel_id: int, name: str, **kwargs: object) -> SimpleNamespace:
        base = {
            "id": channel_id,
            "name": name,
            "type": "text",
            "position": 0,
            "category_id": None,
            "overwrites": {},
            "topic": None,
            "slowmode_delay": 0,
            "nsfw": False,
            "bitrate": None,
            "user_limit": None,
        }
        base.update(kwargs)
        return SimpleNamespace(**base)

    def role(role_id: int, name: str, position: int, permissions: int) -> SimpleNamespace:
        return SimpleNamespace(
            id=role_id,
            name=name,
            position=position,
            permissions=SimpleNamespace(value=permissions),
            color=SimpleNamespace(value=0),
            hoist=False,
            mentionable=False,
            managed=False,
        )

    return SimpleNamespace(
        id=guild_id,
        name="テスト",
        owner_id=1,
        me=SimpleNamespace(top_role=SimpleNamespace(position=10)),
        roles=[role(guild_id, "@everyone", 0, 0), role(9, "Member", 1, 1024)],
        channels=[channel(21, "general", topic="ルール"), channel(22, "ボイス", type="voice", position=1)],
    )


async def test_preview_command_writes_nothing_to_the_database_or_discord(bot, db, monkeypatch):
    payload = _payload(
        GUILD,
        roles=[
            _role(GUILD, "@everyone", position=0),
            _role(9, "Member", position=1, permissions=1024),
            _role(41, "新ロール", position=2, permissions=0),
        ],
        channels=[
            _channel(21, "general", topic="ルール"),
            _channel(22, "ボイス", type="voice", position=1, bitrate=64000, user_limit=5),
            _channel(23, "お知らせ"),
        ],
    )
    snapshot = await backup_service.create_snapshot(db, guild_id=GUILD, payload=payload)
    before = await _table_counts(db)
    before_version = await db.schema_version()

    cog = bot.get_cog("Backup")
    embeds: list[object] = []

    async def capture(ctx, *_args, **kwargs):
        embeds.append(kwargs["embed"])

    _patch_personal_reply(monkeypatch, capture)
    guild = _fake_guild()
    author = SimpleNamespace(
        id=2,
        top_role=SimpleNamespace(position=5),
        guild_permissions=SimpleNamespace(administrator=False),
        __str__=lambda self: "管理者",
    )
    ctx = SimpleNamespace(guild=guild, author=author, interaction=None)

    await cog.preview_command.callback(cog, ctx, snapshot.id)
    await cog.diff_command.callback(cog, ctx, snapshot.id)

    after = await _table_counts(db)
    assert after == before  # どのテーブルにも 1 行も増減しない
    assert await db.schema_version() == before_version
    assert len(embeds) == 2
    # 返信はプレビューだけで、サーバーへ変更を加えない旨を明記する。
    assert "何も書き込みません" in str(embeds[0].description)
    assert "作成（ロール）" in [item.name for item in embeds[0].fields]


def test_preview_path_calls_no_write_or_mutation_function():
    """プレビュー経路のコードに、DB・Discord の書き込み呼び出しが無いことを構文で確かめる。"""
    functions = _cog_functions()
    forbidden = {
        "create_snapshot",
        "create_auto_snapshot",
        "save_config",
        "delete_snapshot",
        "record_audit",
        "record_created",
        "save",
        "claim",
        "write",
        "create_role",
        "create_text_channel",
        "create_voice_channel",
        "create_category",
        "edit",
        "delete",
        "set_permissions",
        "edit_original_response",
    }
    for name in ("preview_command", "diff_command", "_show_preview"):
        calls = {
            node.func.attr
            for node in ast.walk(functions[name])
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert not calls & forbidden, (name, calls & forbidden)


def test_preview_logic_is_pure_and_never_awaits():
    """差分計算（services 側）は同期の純粋関数で、DB も Discord も触らない。"""
    source = (ROOT / "services" / "backup.py").read_text(encoding="utf-8")
    marker = "# 復元プレビュー（第 2 段階・ドライラン差分表示）"
    section = source[source.index(marker) :]
    tree = ast.parse(section)
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Await)]
    attributes = {
        node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not attributes & {"execute", "commit", "send", "edit", "delete", "write"}
    imports = {
        alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names
    }
    assert "discord" not in imports


# --------------------------------------------------------------------------- #
# コマンドの登録・権限
# --------------------------------------------------------------------------- #
def test_preview_and_diff_are_manage_guild_hybrid_commands(bot):
    cog = bot.get_cog("Backup")
    names = {command.qualified_name for command in cog.walk_commands()}
    assert {"backup preview", "backup diff"} <= names

    functions = _cog_functions()
    for name in ("preview_command", "diff_command"):
        decorators: set[str] = set()
        for decorator in functions[name].decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            if isinstance(target, ast.Attribute):
                decorators.add(target.attr)
        assert "has_guild_permissions" in decorators, name
        assert "guild_owner_only" not in decorators, name


async def test_unknown_backup_id_is_reported_without_writing(bot, db, monkeypatch):
    cog = bot.get_cog("Backup")
    embeds: list[object] = []

    async def capture(ctx, *_args, **kwargs):
        embeds.append(kwargs["embed"])

    _patch_personal_reply(monkeypatch, capture)
    ctx = SimpleNamespace(
        guild=_fake_guild(),
        author=SimpleNamespace(id=2, top_role=SimpleNamespace(position=5), guild_permissions=None),
        interaction=None,
    )
    await cog._show_preview(ctx, 999)
    assert embeds and "見つかりません" in embeds[-1].title


# --------------------------------------------------------------------------- #
# Qodo レビューの指摘（表示の安全側・入力検証）
# --------------------------------------------------------------------------- #
def test_hidden_channels_are_masked_and_category_labels_too():
    backup_payload = _payload(
        GUILD,
        roles=[_role(9, "Member")],
        channels=[
            _channel(20, "秘密カテゴリ", type="category"),
            _channel(21, "秘密チャンネル", category_id=20, slowmode_delay=30),
            _channel(22, "ふつう", category_id=20),
        ],
    )
    current_payload = _payload(
        GUILD,
        roles=[_role(9, "Member")],
        channels=[
            _channel(20, "秘密カテゴリ", type="category"),
            _channel(21, "秘密チャンネル", category_id=20, slowmode_delay=0),
            _channel(22, "ふつう", category_id=20),
        ],
    )
    preview = backup_service.build_preview(
        backup_payload,
        current_payload,
        guild_id=GUILD,
        bot_top_position=10,
        hidden_channel_ids={20, 21},
    )
    # カテゴリ・チャンネルはどちらも既存なので「作成」は無い。
    assert preview.creates == []
    updated = {change.item.id: change.changes for change in preview.updates}
    assert updated[21] == ("低速モード: 0 秒 → 30 秒",)
    text = json.dumps(backup_cog.preview_embed(_snapshot(backup_payload), preview).to_dict(), ensure_ascii=False)
    assert "秘密チャンネル" not in text
    assert "秘密カテゴリ" not in text
    assert backup_service.MASKED_CHANNEL_NAME in text
    assert backup_service.PREVIEW_HIDDEN_NOTICE in preview.notes


def test_hidden_channel_name_is_masked_in_the_name_change_line():
    backup_payload = _payload(GUILD, roles=[], channels=[_channel(21, "秘密の新しい名前")])
    current_payload = _payload(GUILD, roles=[], channels=[_channel(21, "秘密の古い名前")])
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD, hidden_channel_ids={21})
    change = preview.updates[0]
    assert change.item.name == backup_service.MASKED_CHANNEL_NAME
    assert change.changes == ("名前: 非公開チャンネル → 非公開チャンネル",)


def test_everyone_overwrite_that_widens_access_keeps_the_deny():
    current_payload = _payload(
        GUILD,
        roles=[_role(100, "@everyone", position=0)],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 100, "target_type": "role", "allow": 0, "deny": 1 << 10}],
            )
        ],
    )
    backup_payload = _payload(
        GUILD,
        roles=[_role(100, "@everyone", position=0)],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 100, "target_type": "role", "allow": 1 << 10, "deny": 0}],
            )
        ],
    )
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD)
    # 許可を足さず拒否も維持するので実際の変更は無い → 「変更なし」ではなく名前つきのスキップ。
    assert preview.updates == []
    assert 21 not in {item.id for item in preview.unchanged}
    skip = next(s for s in preview.skips if s.reason == backup_service.SKIP_EVERYONE_ESCALATION)
    assert skip.item.id == 21
    assert "view_channel" in skip.detail
    assert preview.has_changes is False


def test_new_channel_keeps_saved_everyone_deny_and_drops_dangerous_allow():
    backup_payload = _payload(
        GUILD,
        roles=[_role(100, "@everyone", position=0)],
        channels=[
            _channel(
                21,
                "new-private",
                overwrites=[
                    {"target_id": 100, "target_type": "role", "allow": 1 << 13 | 1 << 11, "deny": 1 << 10},
                ],
            )
        ],
    )
    current_payload = _payload(GUILD, roles=[_role(100, "@everyone", position=0)], channels=[])
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD)
    # 危険権限（manage_messages）だけを剥離し、@everyone の deny（非公開）は保存どおりに残す。
    channel_strip = [strip for strip in preview.stripped if strip.target_kind == "channel"]
    assert len(channel_strip) == 1
    assert channel_strip[0].permissions == ("manage_messages",)
    assert [item.id for item in preview.creates] == [21]

    # 実際に適用する上書き: manage_messages を落とし、send_messages の許可と view_channel の拒否は残す。
    plan = backup_service._plan_overwrites(
        {"overwrites": {("role", GUILD): {"allow": 1 << 13 | 1 << 11, "deny": 1 << 10}}},
        None,
        role_names={},
        default_role_id=GUILD,
        available_role_ids={GUILD},
    )
    assert plan.effective[("role", GUILD)] == {"allow": 1 << 11, "deny": 1 << 10}


def test_everyone_restriction_is_reported_alongside_other_changes():
    current_payload = _payload(
        GUILD,
        roles=[_role(100, "@everyone", position=0)],
        channels=[
            _channel(
                21,
                "general",
                slowmode_delay=0,
                overwrites=[{"target_id": 100, "target_type": "role", "allow": 0, "deny": 1 << 10}],
            )
        ],
    )
    backup_payload = _payload(
        GUILD,
        roles=[_role(100, "@everyone", position=0)],
        channels=[
            _channel(
                21,
                "general",
                slowmode_delay=10,
                overwrites=[{"target_id": 100, "target_type": "role", "allow": 1 << 10, "deny": 0}],
            )
        ],
    )
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD)
    changes = next(change for change in preview.updates if change.item.id == 21).changes
    assert "低速モード: 0 秒 → 10 秒" in changes
    assert "@everyone の権限は強めません: view_channel" in changes


async def test_oversized_backup_ids_are_not_bound_to_sqlite(db):
    huge = 2**63 + 12345
    assert await backup_service.get_snapshot(db, GUILD, huge) is None
    assert await backup_service.delete_snapshot(db, GUILD, huge) is None


def test_embed_writer_reports_truncation_with_the_footer():
    embed = backup_cog.info_embed("タイトル", "説明")
    writer = backup_cog._EmbedWriter(embed, budget=120)
    assert writer.add("フィールド", "あ" * 500) is True
    assert writer.dropped is True
    assert embed.fields[0].value.endswith("…")


def test_live_managed_role_is_skipped_even_if_the_backup_omits_the_flag():
    legacy_role = {"id": 12, "name": "連携ロール"}  # 旧形式（managed が無い）
    backup_payload = _payload(GUILD, roles=[legacy_role], channels=[])
    current_payload = _payload(GUILD, roles=[_role(12, "連携ロール", position=3, managed=True)], channels=[])
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD)
    assert [skip.reason for skip in preview.skips] == [backup_service.SKIP_MANAGED]
    assert preview.updates == []


def test_actor_top_role_itself_cannot_be_changed():
    backup_payload = _payload(GUILD, roles=[_role(31, "実行者ロール", position=5, permissions=1024)], channels=[])
    current_payload = _payload(GUILD, roles=[_role(31, "実行者ロール", position=5)], channels=[])
    preview = backup_service.build_preview(
        backup_payload, current_payload, guild_id=GUILD, bot_top_position=10, actor_top_position=5
    )
    assert [skip.reason for skip in preview.skips] == [backup_service.SKIP_ACTOR_HIERARCHY]


def test_position_above_the_bot_is_a_named_skip_not_a_move():
    backup_payload = _payload(GUILD, roles=[_role(9, "Member", position=12, permissions=1024)], channels=[])
    current_payload = _payload(GUILD, roles=[_role(9, "Member", position=1, permissions=1024)], channels=[])
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD, bot_top_position=10)
    assert preview.updates == []
    # 位置だけが差分のときは「変更なし」と言わず、名前つきのスキップで伝える。
    assert preview.unchanged == []
    skip = next(s for s in preview.skips if s.reason == backup_service.SKIP_POSITION)
    assert skip.item.id == 9
    assert "位置 1 → 12" in skip.detail


def test_position_above_the_bot_still_reports_other_changes():
    backup_payload = _payload(GUILD, roles=[_role(9, "新しい名前", position=12, permissions=1024)], channels=[])
    current_payload = _payload(GUILD, roles=[_role(9, "古い名前", position=1, permissions=1024)], channels=[])
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD, bot_top_position=10)
    assert [change.changes for change in preview.updates] == [("名前: 古い名前 → 新しい名前",)]
    assert [skip.reason for skip in preview.skips] == [backup_service.SKIP_POSITION]


def test_overwrites_for_roles_that_will_not_exist_are_skipped():
    backup_payload = _payload(
        GUILD,
        roles=[_role(12, "連携ロール", position=3, managed=True)],
        channels=[
            _channel(
                21,
                "general",
                overwrites=[{"target_id": 12, "target_type": "role", "allow": 1024, "deny": 0}],
            )
        ],
    )
    current_payload = _payload(GUILD, roles=[], channels=[_channel(21, "general")])
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD)
    assert backup_service.SKIP_ROLE_UNAVAILABLE in [skip.reason for skip in preview.skips]
    assert preview.updates == []
    assert [item.id for item in preview.unchanged] == [21]


def test_headline_says_nothing_will_change_when_only_skips_exist():
    backup_payload = _payload(GUILD, roles=[], channels=[_channel(21, "general", type="voice")])
    current_payload = _payload(GUILD, roles=[], channels=[_channel(21, "general", type="text")])
    preview = backup_service.build_preview(backup_payload, current_payload, guild_id=GUILD)
    assert preview.has_changes is False and preview.skips
    embed = backup_cog.preview_embed(_snapshot(backup_payload), preview)
    assert "差分はすべてスキップ" in embed.description


def test_malformed_guild_identity_is_rejected():
    # `isdigit()` は真でも `int()` に通らない上付き数字・数字でない文字列・長すぎる数字も拒否する。
    for value in ("abc", 1.5, True, "\u00b2", "9" * 30, ""):
        payload = {"guild": {"id": value}, "roles": [], "channels": []}
        with pytest.raises(backup_service.PreviewGuildMismatch):
            backup_service.ensure_same_guild(payload, GUILD)


def test_prefix_help_lists_every_backup_subcommand(bot):
    cog = bot.get_cog("Backup")
    registered = {command.name for command in cog.backup_group.commands}
    assert set(backup_cog.BACKUP_SUBCOMMANDS) == registered
    assert {"preview", "diff"} <= set(backup_cog.BACKUP_SUBCOMMANDS)
