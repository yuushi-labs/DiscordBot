from __future__ import annotations

import pytest

from services import rolepanel


async def test_create_and_get_panel(db):
    panel = await rolepanel.create_panel(
        db,
        message_id=100,
        guild_id=1,
        channel_id=2,
        title="色ロール",
        description="好きな色を選んでください",
        mode="single",
        role_ids=[10, 11, 10],
    )
    assert panel.role_ids == [10, 11]
    assert panel.multiple is False

    stored = await rolepanel.get_panel(db, 100)
    assert stored is not None
    assert stored.title == "色ロール"
    assert stored.mode == "single"
    assert stored.role_ids == [10, 11]


async def test_add_and_remove_roles(db):
    await rolepanel.create_panel(
        db, message_id=101, guild_id=1, channel_id=2, title="通知", mode="multi", role_ids=[10]
    )
    updated = await rolepanel.add_roles(db, 101, [11, 12, 11])
    assert updated is not None
    assert updated.role_ids == [10, 11, 12]

    removed = await rolepanel.remove_roles(db, 101, [11])
    assert removed is not None
    assert removed.role_ids == [10, 12]

    with pytest.raises(ValueError):
        await rolepanel.remove_roles(db, 101, [10, 12])


async def test_missing_panel_returns_none(db):
    assert await rolepanel.get_panel(db, 999) is None
    assert await rolepanel.add_roles(db, 999, [1]) is None
    assert await rolepanel.remove_roles(db, 999, [1]) is None


async def test_validation_errors(db):
    with pytest.raises(ValueError):
        rolepanel.validate_mode("both")
    with pytest.raises(ValueError):
        rolepanel.clean_title("   ")
    with pytest.raises(ValueError):
        rolepanel.normalize_role_ids([])
    with pytest.raises(ValueError):
        rolepanel.normalize_role_ids(list(range(1, 30)))


async def test_duplicate_role_registration_is_deduplicated_and_capped(db):
    """重複登録は 1 つにまとめ、25 個を超える指定は日本語エラーで拒否する。"""
    panel = await rolepanel.create_panel(
        db,
        message_id=200,
        guild_id=1,
        channel_id=2,
        title="重複",
        mode="multi",
        role_ids=[10, 10, 11, 11, 10],
    )
    assert panel.role_ids == [10, 11]

    # 既にあるロールを add しても重複しない。
    updated = await rolepanel.add_roles(db, 200, [10, 12, 12])
    assert updated is not None
    assert updated.role_ids == [10, 11, 12]

    with pytest.raises(ValueError, match="25"):
        rolepanel.normalize_role_ids([*panel.role_ids, *range(100, 130)])


async def test_list_panels_order(db):
    await rolepanel.create_panel(db, message_id=1, guild_id=5, channel_id=2, title="A", role_ids=[1])
    await rolepanel.create_panel(db, message_id=2, guild_id=5, channel_id=2, title="B", role_ids=[1])
    await rolepanel.create_panel(db, message_id=3, guild_id=6, channel_id=2, title="C", role_ids=[1])
    panels = await rolepanel.list_panels(db, 5)
    assert {panel.message_id for panel in panels} == {1, 2}


def test_toggle():
    assert rolepanel.toggle([1, 2], 3) == ("added", [1, 2, 3])
    assert rolepanel.toggle([1, 2], 1) == ("removed", [2])


def test_plan_toggle_multiple_handles_every_selected_role():
    """複数選択では、選ばれたロールをすべて付け外しする（values[0] だけ見ない）。"""
    plan = rolepanel.plan_toggle([10], [10, 11, 12], [10, 11], multiple=True)
    assert plan.add == [11]
    assert plan.remove == [10]
    assert plan.ignored == []
    assert plan.empty is False

    only_add = rolepanel.plan_toggle([], [10, 11, 12], [10, 11, 12], multiple=True)
    assert only_add.add == [10, 11, 12]
    assert only_add.remove == []


def test_plan_toggle_ignores_unknown_and_duplicate_roles():
    plan = rolepanel.plan_toggle([], [10, 11], [10, 10, 99], multiple=True)
    assert plan.add == [10]
    assert plan.ignored == [99]


def test_plan_toggle_single_switches_other_panel_roles():
    plan = rolepanel.plan_toggle([10, 20], [10, 11, 12], [11], multiple=False)
    assert plan.add == [11]
    assert plan.remove == [10]  # パネル内の他のロールだけを外す（20 は対象外）

    removing = rolepanel.plan_toggle([10], [10, 11], [10], multiple=False)
    assert removing.remove == [10]
    assert removing.add == []

    # 単一選択でも複数値が来たら最初の 1 つだけを処理する。
    first_only = rolepanel.plan_toggle([], [10, 11], [11, 10], multiple=False)
    assert first_only.add == [11]


def test_plan_toggle_empty_selection():
    plan = rolepanel.plan_toggle([10], [10, 11], [], multiple=True)
    assert plan.empty is True
    assert plan.ignored == []


# --------------------------------------------------------------------------- #
# 専用短縮 ID（スキーマ v20）
# --------------------------------------------------------------------------- #
async def test_short_id_starts_at_one_and_is_sequential_per_guild(db):
    """専用 ID はギルドごとに 1 から連番で、別ギルドでは 1 に戻る。"""
    first = await rolepanel.create_panel(db, message_id=1, guild_id=1, channel_id=2, title="A", role_ids=[10])
    second = await rolepanel.create_panel(db, message_id=2, guild_id=1, channel_id=2, title="B", role_ids=[10])
    other = await rolepanel.create_panel(db, message_id=3, guild_id=2, channel_id=2, title="C", role_ids=[10])
    assert (first.short_id, second.short_id, other.short_id) == (1, 2, 1)


async def test_short_id_survives_add_and_update(db):
    panel = await rolepanel.create_panel(db, message_id=11, guild_id=1, channel_id=2, title="色", role_ids=[10])
    added = await rolepanel.add_roles(db, 11, [11])
    assert added is not None and added.short_id == panel.short_id

    updated = await rolepanel.update_panel(db, 11, guild_id=1, title="色 2", mode="single")
    assert updated is not None and updated.short_id == panel.short_id
    assert updated.title == "色 2" and updated.mode == "single"


async def test_get_panel_by_short_id_is_guild_scoped(db):
    """同じ専用 ID でもギルドが違えば別のパネルを返し、存在しないギルドでは取得できない。"""
    mine = await rolepanel.create_panel(db, message_id=21, guild_id=1, channel_id=2, title="うち", role_ids=[10])
    theirs = await rolepanel.create_panel(db, message_id=22, guild_id=2, channel_id=2, title="よそ", role_ids=[10])
    assert mine.short_id == theirs.short_id == 1

    found = await rolepanel.get_panel_by_short_id(db, 1, 1)
    assert found is not None and found.message_id == 21
    found_other = await rolepanel.get_panel_by_short_id(db, 2, 1)
    assert found_other is not None and found_other.message_id == 22
    assert await rolepanel.get_panel_by_short_id(db, 3, 1) is None
    assert await rolepanel.get_panel_by_short_id(db, 1, 0) is None


async def test_resolve_panel_accepts_short_id_and_message_id(db):
    panel = await rolepanel.create_panel(
        db, message_id=987654321098765432, guild_id=1, channel_id=2, title="A", role_ids=[10]
    )
    by_short = await rolepanel.resolve_panel(db, 1, str(panel.short_id))
    by_message = await rolepanel.resolve_panel(db, 1, str(panel.message_id))
    assert by_short is not None and by_short.message_id == panel.message_id
    assert by_message is not None and by_message.short_id == panel.short_id


async def test_resolve_panel_rejects_invalid_and_foreign_ids(db):
    """数字以外・桁外れは ValueError、別ギルドのメッセージ ID は取得できない。"""
    panel = await rolepanel.create_panel(
        db, message_id=987654321098765432, guild_id=1, channel_id=2, title="A", role_ids=[10]
    )
    with pytest.raises(ValueError):
        await rolepanel.resolve_panel(db, 1, "パネルA")
    with pytest.raises(ValueError):
        await rolepanel.resolve_panel(db, 1, "123456789012345678901")
    assert await rolepanel.resolve_panel(db, 2, str(panel.message_id)) is None
    assert await rolepanel.resolve_panel(db, 1, "999999") is None


async def test_short_id_cannot_duplicate_within_guild(db):
    """同じギルドで同じ専用 ID は DB が拒否する（保存経路の取り違えを黙って通さない）。"""
    import sqlite3

    await rolepanel.create_panel(db, message_id=31, guild_id=1, channel_id=2, title="A", role_ids=[10])
    with pytest.raises(sqlite3.IntegrityError):
        await db.write(
            "INSERT INTO rolepanel_panels (message_id, guild_id, channel_id, short_id, title, description, mode,"
            " role_ids, created_at) VALUES (32, 1, 2, 1, 'B', '', 'multi', '[10]', 'now')"
        )
    # 別ギルドなら同じ番号でも保存できる。
    await db.write(
        "INSERT INTO rolepanel_panels (message_id, guild_id, channel_id, short_id, title, description, mode,"
        " role_ids, created_at) VALUES (33, 2, 2, 1, 'C', '', 'multi', '[10]', 'now')"
    )


async def test_delete_panel_is_guild_scoped(db):
    panel = await rolepanel.create_panel(db, message_id=41, guild_id=1, channel_id=2, title="A", role_ids=[10])
    assert await rolepanel.delete_panel(db, panel.message_id, guild_id=2) is False
    assert await rolepanel.get_panel(db, panel.message_id) is not None
    assert await rolepanel.delete_panel(db, panel.message_id, guild_id=1) is True
    assert await rolepanel.get_panel(db, panel.message_id) is None


async def test_move_panel_keeps_short_id_and_updates_location(db):
    """再投稿では同じ専用 ID のまま、メッセージ ID とチャンネルだけが付け替わる。"""
    panel = await rolepanel.create_panel(db, message_id=51, guild_id=1, channel_id=2, title="A", role_ids=[10])
    moved = await rolepanel.move_panel(db, 51, guild_id=1, new_message_id=52, new_channel_id=3)
    assert moved is not None
    assert moved.message_id == 52 and moved.channel_id == 3 and moved.short_id == panel.short_id
    assert await rolepanel.get_panel(db, 51) is None
    assert await rolepanel.get_panel_by_short_id(db, 1, panel.short_id) is not None

    assert await rolepanel.move_panel(db, 51, guild_id=1, new_message_id=53, new_channel_id=3) is None
    assert await rolepanel.move_panel(db, 52, guild_id=2, new_message_id=53, new_channel_id=3) is None


async def test_update_panel_validates_and_checks_reserved_roles(db):
    import sqlite3  # noqa: F401 - 例外の型を他テストと揃えるため

    from services import guild_settings

    panel = await rolepanel.create_panel(db, message_id=61, guild_id=1, channel_id=2, title="A", role_ids=[10])
    with pytest.raises(ValueError):
        await rolepanel.update_panel(db, 61, guild_id=1, title="   ")
    with pytest.raises(ValueError):
        await rolepanel.update_panel(db, 61, guild_id=1, mode="both")

    await guild_settings.update_settings(db, 1, admin_role_ids=[50])
    with pytest.raises(ValueError, match="両方に指定"):
        await rolepanel.update_panel(db, 61, guild_id=1, role_ids=[10, 50])
    # 失敗した更新は残らない。
    stored = await rolepanel.get_panel(db, 61)
    assert stored is not None and stored.role_ids == [10] and stored.title == "A"

    edited = await rolepanel.update_panel(db, 61, guild_id=1, description="説明", role_ids=[11, 12], mode="single")
    assert edited is not None
    assert edited.description == "説明" and edited.role_ids == [11, 12] and edited.mode == "single"
    assert edited.short_id == panel.short_id
    assert await rolepanel.update_panel(db, 61, guild_id=2, title="よそ") is None


async def test_short_id_is_not_shared_with_remaining_panels_after_delete(db):
    """削除しても残りのパネルの番号は変わらず、次のパネルは使っていない番号になる。

    （空いた最大番号は使い回し得るが、既存パネルと同じ番号にはならない。）
    """
    first = await rolepanel.create_panel(db, message_id=71, guild_id=1, channel_id=2, title="A", role_ids=[10])
    second = await rolepanel.create_panel(db, message_id=72, guild_id=1, channel_id=2, title="B", role_ids=[10])
    await rolepanel.delete_panel(db, first.message_id, guild_id=1)
    third = await rolepanel.create_panel(db, message_id=73, guild_id=1, channel_id=2, title="C", role_ids=[10])
    assert (second.short_id, third.short_id) == (2, 3)
    assert await rolepanel.get_panel_by_short_id(db, 1, 1) is None
    stored = await rolepanel.get_panel_by_short_id(db, 1, 3)
    assert stored is not None and stored.message_id == 73


async def test_migration_v20_backfills_short_ids_per_guild(tmp_path):
    """v19 の DB を開くと、既存パネルにギルドごとの連番（1, 2, 3...）が振られる。"""
    import aiosqlite

    from services import database as database_module

    path = tmp_path / "v19.db"
    conn = await aiosqlite.connect(path)
    try:
        for version, script in database_module.MIGRATIONS:
            if version > 19:
                break
            await conn.executescript(script)
        await conn.execute("INSERT INTO schema_version (version) VALUES (19)")
        rows = [
            (101, 1, "1つ目", "2026-12-01T00:00:00+00:00"),
            (102, 1, "2つ目", "2026-12-02T00:00:00+00:00"),
            (103, 2, "別ギルド", "2026-12-01T00:00:00+00:00"),
            (104, 1, "同時刻", "2026-12-02T00:00:00+00:00"),
        ]
        for message_id, guild_id, title, created_at in rows:
            await conn.execute(
                "INSERT INTO rolepanel_panels"
                " (message_id, guild_id, channel_id, title, description, mode, role_ids, created_at)"
                " VALUES (?, ?, 2, ?, '', 'multi', '[10]', ?)",
                (message_id, guild_id, title, created_at),
            )
        await conn.commit()
    finally:
        await conn.close()

    database = database_module.Database(path)
    await database.connect()
    try:
        assert await database.schema_version() == database_module.SCHEMA_VERSION
        cursor = await database.conn.execute(
            "SELECT message_id, guild_id, short_id FROM rolepanel_panels ORDER BY message_id"
        )
        got = [(row["message_id"], row["guild_id"], row["short_id"]) for row in await cursor.fetchall()]
        await cursor.close()
        # 新規パネルは振り終わった続きの番号になる。
        panel = await rolepanel.create_panel(
            database, message_id=105, guild_id=1, channel_id=2, title="新規", role_ids=[10]
        )
    finally:
        await database.close()

    assert got == [(101, 1, 1), (102, 1, 2), (103, 2, 1), (104, 1, 3)]
    assert panel.short_id == 4


def test_parse_panel_ref_rejects_out_of_range_and_non_numeric():
    """SQLite の INTEGER を超える値は SQL に渡す前に日本語エラーで拒否する。"""
    assert rolepanel.parse_panel_ref("3") == "3"
    assert rolepanel.parse_panel_ref("#1234567890123456789") == "1234567890123456789"
    assert rolepanel.parse_panel_ref(rolepanel.MAX_SQLITE_INT) == str(rolepanel.MAX_SQLITE_INT)
    with pytest.raises(ValueError):
        rolepanel.parse_panel_ref("9223372036854775808")  # 2^63（20 桁だが範囲外）
    with pytest.raises(ValueError):
        rolepanel.parse_panel_ref("abc")
    with pytest.raises(ValueError):
        rolepanel.parse_panel_ref("123456789012345678901")


async def test_resolve_panel_rejects_out_of_range_without_crashing(db):
    with pytest.raises(ValueError):
        await rolepanel.resolve_panel(db, 1, "9223372036854775808")


async def test_update_panel_detects_concurrent_role_change(db):
    """ロールを変えない編集が、他のモデレーターの同時変更を古い一覧で上書きしない。"""
    panel = await rolepanel.create_panel(db, message_id=81, guild_id=1, channel_id=2, title="A", role_ids=[10])
    updated = await rolepanel.update_panel(db, 81, guild_id=1, role_ids=[11])
    assert updated is not None

    with pytest.raises(ValueError, match="ロールが変更されました"):
        await rolepanel.update_panel(db, 81, guild_id=1, title="新しいタイトル", expect_role_ids=panel.role_ids)
    stored = await rolepanel.get_panel(db, 81)
    assert stored is not None and stored.title == "A" and stored.role_ids == [11]

    # 最新の一覧を期待値にすれば保存できる。
    edited = await rolepanel.update_panel(db, 81, guild_id=1, title="新しいタイトル", expect_role_ids=[11])
    assert edited is not None and edited.title == "新しいタイトル" and edited.role_ids == [11]


async def test_search_panels_matches_title_and_ids_without_newest_cap(db):
    """検索は「新しい 100 件」で切らず、一致したものに件数制限をかける。"""
    for index in range(110):
        await rolepanel.create_panel(
            db,
            message_id=210000000000000000 + index,
            guild_id=1,
            channel_id=2,
            title=f"パネル{index}",
            role_ids=[50 + index],
        )
    await rolepanel.create_panel(
        db, message_id=210000000000000999, guild_id=2, channel_id=2, title="パネル0", role_ids=[10]
    )

    await rolepanel.create_panel(db, message_id=210000000000000100, guild_id=1, channel_id=2, title="色", role_ids=[10])
    found = await rolepanel.search_panels(db, 1, "パネル3", limit=25)
    ids = {panel.short_id for panel in found}
    assert {4, 31, 32} <= ids
    assert 2 not in ids and 3 not in ids
    # 新しい順では 100 件より後ろになる古いパネル（専用ID 104）もタイトルで見つかる。
    old = await rolepanel.search_panels(db, 1, "パネル103")
    assert [panel.short_id for panel in old] == [104]

    by_id = await rolepanel.search_panels(db, 1, "1", limit=25)
    assert by_id and by_id[0].short_id == 1
    assert all(panel.guild_id == 1 for panel in by_id)
    # LIKE のワイルドカードは文字として扱う。
    assert await rolepanel.search_panels(db, 1, "%", limit=25) == []


async def test_iter_panels_streams_all_rows_in_batches(db):
    """一覧用の読み取りは 1 つのクエリを分割して返し、上限で打ち切らない。"""
    for index in range(5):
        await rolepanel.create_panel(
            db, message_id=310000000000000000 + index, guild_id=1, channel_id=2, title=f"P{index}", role_ids=[10]
        )
    batches = [batch async for batch in rolepanel.iter_panels(db, 1, batch_size=2)]
    assert [len(batch) for batch in batches] == [2, 2, 1]
    assert [panel.short_id for batch in batches for panel in batch] == [1, 2, 3, 4, 5]


async def test_iter_panels_does_not_count_uncommitted_rows(db):
    """一覧の読み取りは書き込みと排他し、未確定（あとで取り消される）行を数えない。"""
    import asyncio

    await rolepanel.create_panel(
        db, message_id=410000000000000001, guild_id=1, channel_id=2, title="確定", role_ids=[10]
    )

    inserted = asyncio.Event()
    release = asyncio.Event()

    async def writer() -> None:
        async with db.transaction():
            await db.conn.execute(
                "INSERT INTO rolepanel_panels"
                " (message_id, guild_id, channel_id, short_id, title, description, mode, role_ids, created_at)"
                " VALUES (410000000000000002, 1, 2, 2, '未確定', '', 'multi', '[10]', 'now')"
            )
            inserted.set()
            await release.wait()
            raise RuntimeError("rollback")

    async def read_all() -> list[rolepanel.RolePanel]:
        return [panel async for batch in rolepanel.iter_panels(db, 1, batch_size=2) for panel in batch]

    task = asyncio.create_task(writer())
    await inserted.wait()
    reader = asyncio.create_task(read_all())
    await asyncio.sleep(0.05)
    assert not reader.done()  # 書き込みが終わるまで読まない（未確定の行を見ない）
    release.set()
    with pytest.raises(RuntimeError):
        await task
    panels = await reader
    assert [panel.short_id for panel in panels] == [1]


async def test_update_panel_rejects_a_stale_revision(db):
    panel = await rolepanel.create_panel(db, message_id=1, guild_id=1, channel_id=2, title="A", role_ids=[10])
    stale = panel.updated_at
    await rolepanel.update_panel(db, 1, guild_id=1, title="B", expect_updated_at=stale)
    with pytest.raises(ValueError, match="他の人が先にパネルを保存しました"):
        await rolepanel.update_panel(db, 1, guild_id=1, title="C", expect_updated_at=stale)


# --------------------------------------------------------------------------- #
# ボタン式（スキーマ v40）と revision 楽観ロック
# --------------------------------------------------------------------------- #
async def test_button_style_panel_and_capacity(db):
    panel = await rolepanel.create_panel(
        db,
        message_id=300,
        guild_id=1,
        channel_id=2,
        title="ボタン",
        mode="multi",
        role_ids=[10, 11],
        style="button",
    )
    assert panel.style == "button"
    assert panel.revision == 0
    stored = await rolepanel.get_panel(db, 300)
    assert stored is not None and stored.style == "button"

    with pytest.raises(ValueError):
        rolepanel.validate_style("dropdown")
    with pytest.raises(ValueError, match="20"):
        await rolepanel.create_panel(
            db,
            message_id=301,
            guild_id=1,
            channel_id=2,
            title="多すぎ",
            mode="multi",
            role_ids=list(range(1, 22)),
            style="button",
        )

    # ボタン式では 20 個を超える追加を拒否する。
    many = await rolepanel.create_panel(
        db,
        message_id=302,
        guild_id=1,
        channel_id=2,
        title="20個",
        mode="multi",
        role_ids=list(range(100, 120)),
        style="button",
    )
    assert len(many.role_ids) == 20
    with pytest.raises(ValueError, match="20"):
        await rolepanel.add_roles(db, 302, [999])


async def test_update_panel_style_switch_and_revision_conflict(db):
    panel = await rolepanel.create_panel(
        db, message_id=310, guild_id=1, channel_id=2, title="切替", mode="multi", role_ids=[10, 11]
    )
    assert panel.style == "select"
    assert panel.revision == 0

    updated = await rolepanel.update_panel(db, 310, guild_id=1, style="button", expect_revision=0)
    assert updated is not None
    assert updated.style == "button"
    assert updated.revision == 1

    # 古い revision では保存できない。
    with pytest.raises(rolepanel.RevisionConflict):
        await rolepanel.update_panel(db, 310, guild_id=1, title="上書き", expect_revision=0)
    # 文字列の整数でも受け付ける。旧クライアントの updated_at（ISO 文字列）も従来どおり照合する。
    with pytest.raises(rolepanel.RevisionConflict):
        await rolepanel.update_panel(db, 310, guild_id=1, title="上書き", expect_revision="0")
    still = await rolepanel.get_panel(db, 310)
    assert still is not None and still.title == "切替" and still.revision == 1

    updated2 = await rolepanel.update_panel(db, 310, guild_id=1, title="更新", expect_revision="1")
    assert updated2 is not None and updated2.revision == 2

    # ロールの追加・削除でも revision が進む。
    added = await rolepanel.add_roles(db, 310, [12])
    assert added is not None and added.revision == 3
    removed = await rolepanel.remove_roles(db, 310, [12])
    assert removed is not None and removed.revision == 4

    # 21 個以上のロールを持つパネルはボタン式へ切り替えられない。
    await rolepanel.create_panel(
        db, message_id=311, guild_id=1, channel_id=2, title="25個", mode="multi", role_ids=list(range(200, 225))
    )
    with pytest.raises(ValueError, match="20"):
        await rolepanel.update_panel(db, 311, guild_id=1, style="button")
    with pytest.raises(ValueError, match="20"):
        await rolepanel.update_panel(db, 311, guild_id=1, role_ids=list(range(200, 222)), style="button")
