from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import help as help_cog

GUILD_ID = 424242424242424242
GUILD_OWNER_ID = 111111111111111111
MEMBER_ID = 222222222222222222
ADMIN_ROLE_ID = 333333333333333333
EXEMPT_ROLE_ID = 444444444444444444

GUILD = SimpleNamespace(id=GUILD_ID, owner_id=GUILD_OWNER_ID)


def _permissions(*names: str) -> SimpleNamespace:
    return SimpleNamespace(**{name: name in names for name in help_cog.ADMIN_PERMISSIONS})


def _member(
    member_id: int = MEMBER_ID,
    *,
    perms: tuple[str, ...] = (),
    role_ids: tuple[int, ...] = (),
) -> SimpleNamespace:
    """discord.Member の代わりに、判定に必要な属性だけ持つメンバー。"""
    return SimpleNamespace(
        id=member_id,
        guild_permissions=_permissions(*perms),
        roles=[SimpleNamespace(id=role_id) for role_id in role_ids],
    )


def _interaction(user: SimpleNamespace, *, embed=None, values: list[str] | None = None) -> SimpleNamespace:
    acknowledged_step = {"done": False}

    async def _defer(**kwargs) -> None:
        acknowledged_step["done"] = True

    response = SimpleNamespace(
        send_message=AsyncMock(),
        is_done=lambda: acknowledged_step["done"],
        defer=AsyncMock(side_effect=_defer),
    )
    return SimpleNamespace(
        user=user,
        guild=GUILD,
        message=SimpleNamespace(embeds=[embed] if embed is not None else []),
        data={"values": values} if values else {},
        response=response,
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _all_field_text(embed) -> str:
    return "\n".join(field.value for field in embed.fields)


def test_every_loaded_cog_has_a_genre(bot):
    grouped = help_cog.commands_by_genre(bot)
    other = grouped["other"]
    assert not other, f"ジャンル未分類のコマンドがあります: {[command.qualified_name for command in other]}"


def test_each_cog_belongs_to_at_most_one_genre():
    """同じ Cog を複数のジャンルに書かない（GENRE_BY_COG の取り合いを防ぐ）。"""
    owners: dict[str, list[str]] = {}
    for genre in help_cog.GENRES:
        for cog_name in genre.cog_names:
            owners.setdefault(cog_name, []).append(genre.key)
    duplicates = {cog: keys for cog, keys in owners.items() if len(keys) > 1}
    assert not duplicates, f"複数のジャンルに属しています: {duplicates}"


def test_every_genre_has_commands(bot):
    grouped = help_cog.commands_by_genre(bot)
    for genre in help_cog.GENRES:
        if genre.key in {"overview", "other"}:
            continue
        assert grouped[genre.key], f"{genre.label} にコマンドがありません"


def test_genre_split_assigns_each_cog_once(bot):
    """ジャンル分割で Cog の割り当てが重複・漏れなく1ジャンルだけに属する。"""
    assigned = [cog_name for genre in help_cog.GENRES for cog_name in genre.cog_names]
    assert len(assigned) == len(set(assigned))


def test_every_genre_fits_three_pages(bot):
    """分割後の各ジャンルは多くても3ページに収まる（オーナー表示＝全コマンド）。"""
    owner = help_cog.Viewer(is_bot_owner=True)
    grouped = help_cog.commands_by_genre(bot, owner)
    for genre in help_cog.GENRES:
        if genre.key == "overview":
            continue
        pages = help_cog.command_pages(grouped[genre.key])
        assert len(pages) <= 3, f"{genre.label} が {len(pages)} ページあります"


def test_overview_toc_includes_toc_lines_and_glossary_is_last(bot):
    """目次は各ジャンルの短い説明を含み、用語集は最後のフィールドになる。"""
    owner = help_cog.Viewer(is_bot_owner=True)
    embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["overview"], 1, owner)
    toc = next(field for field in embed.fields if field.name == "ジャンル一覧")
    grouped = help_cog.commands_by_genre(bot, owner)
    for genre in help_cog.GENRES:
        if genre.key in {"overview", "other"} or not grouped[genre.key]:
            continue
        assert genre.label in toc.value
        assert genre.toc_line in toc.value
    assert embed.fields[-1].name == "用語集（Web との対応）"


def test_help_select_options_stay_within_limit_and_include_split_genres(bot):
    """セレクトの選択肢は Discord の上限（25）以内で、分割後のジャンルも含む。"""
    view = help_cog.build_help_view(bot, 0, viewer=help_cog.Viewer(is_bot_owner=True))
    select = next(child for child in view.children if isinstance(child, discord.ui.Select))
    labels = [option.label for option in select.options]
    assert len(labels) <= 25
    for label in (
        "レーダー",
        "認証・案内",
        "設定・監査",
        "バックアップ・運用",
        "投票・抽選・イベント",
        "タグ・自動応答",
    ):
        assert label in labels


def test_search_matches_split_genre_labels(bot):
    """分割で生まれたジャンル名でも検索でき、そのジャンルのコマンドが当たる。"""
    owner = help_cog.Viewer(is_bot_owner=True)
    for key, label in (("radar", "レーダー"), ("verify", "認証・案内"), ("events", "投票・抽選・イベント")):
        expected = {
            command.qualified_name
            for command in help_cog.display_commands(bot)
            if help_cog.genre_for(command).key == key
        }
        found = {command.qualified_name for command in help_cog.search_commands(bot, label, owner)}
        assert expected and expected <= found, label


def test_overview_embed_has_index(bot):
    embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["overview"])
    assert embed.title and "概要" in embed.title
    names = [field.name for field in embed.fields]
    assert "ジャンル一覧" in names
    assert "使い方" in names


def test_genre_page_lists_slash_usage_and_prefix_in_footer(bot):
    # `/poll` はジャンル分割で「投票・抽選・イベント」へ移った。
    genre = help_cog.GENRE_BY_KEY["events"]
    embeds = [help_cog.build_genre_embed(bot, genre, sub_page) for sub_page in range(1, 10)]
    text = "\n".join(_all_field_text(embed) for embed in embeds)
    assert "`/poll" in text
    assert ".!poll" not in text
    assert any(".!" in (embed.footer.text or "") for embed in embeds)


def test_usage_lines_are_slash_only(bot):
    """行を詰めすぎないよう、プレフィックスはフッターにまとめる。"""
    command = bot.get_command("poll")
    assert command is not None
    text = help_cog.usage_lines(command)
    assert "\n" not in text
    assert "/poll" in text and ".!poll" not in text


def test_genre_for_unknown_cog_falls_back(bot):
    command = next(iter(bot.walk_commands()))
    assert help_cog.genre_for(command).key in {genre.key for genre in help_cog.GENRES}


def test_help_view_has_expected_children(bot):
    view = help_cog.build_help_view(bot, 0)
    ids = {child.custom_id for child in view.children if getattr(child, "custom_id", None)}
    assert ids == {"help:page:prev", "help:page:home", "help:page:next", "help:genre:select"}
    assert view.timeout is None


# --------------------------------------------------------------------------- #
# 1. ジャンル内ページ分割と Embed 上限
# --------------------------------------------------------------------------- #
def test_genre_is_split_into_bounded_pages(bot):
    genre = help_cog.GENRE_BY_KEY["manage"]
    commands_in_genre = help_cog.commands_by_genre(bot)[genre.key]
    chunks = help_cog.command_pages(commands_in_genre)

    assert len(chunks) > 1, "「モデレーション」は 1 ページに収まらないはず"
    assert [command for chunk in chunks for command in chunk] == commands_in_genre
    for chunk in chunks:
        assert 0 < len(chunk) <= help_cog.MAX_COMMANDS_PER_PAGE

    for sub_page in range(1, len(chunks) + 1):
        embed = help_cog.build_genre_embed(bot, genre, sub_page)
        assert len(embed.fields) <= help_cog.MAX_EMBED_FIELDS
        assert len(embed) <= help_cog.MAX_EMBED_TOTAL
        assert f"({sub_page}/{len(chunks)})" in embed.title
        for embed_field in embed.fields:
            assert len(embed_field.name) <= help_cog.MAX_FIELD_NAME
            assert len(embed_field.value) <= help_cog.MAX_FIELD_VALUE

    shown = {
        embed_field.name
        for sub_page in range(1, len(chunks) + 1)
        for embed_field in help_cog.build_genre_embed(bot, genre, sub_page).fields
    }
    assert shown == {help_cog.command_field_name(command) for command in commands_in_genre}


def test_every_genre_page_stays_within_embed_limits(bot):
    for genre in help_cog.GENRES:
        if genre.key in {"overview", "other"}:
            continue
        chunks = help_cog.command_pages(help_cog.commands_by_genre(bot)[genre.key])
        for sub_page in range(1, len(chunks) + 1):
            embed = help_cog.build_genre_embed(bot, genre, sub_page)
            assert len(embed.fields) <= help_cog.MAX_EMBED_FIELDS
            assert len(embed) <= help_cog.MAX_EMBED_TOTAL


def test_help_pages_lists_subpages_in_order(bot):
    pages = help_cog.help_pages(bot)
    assert pages[0] == help_cog.HelpPage("overview", 1, 1)
    keys = [page.genre_key for page in pages]
    # 目次 → ジャンルの並び順（GENRES）どおり
    order = [genre.key for genre in help_cog.GENRES if genre.key != "overview"]
    seen = []
    for key in keys[1:]:
        if not seen or seen[-1] != key:
            seen.append(key)
    assert seen == [key for key in order if key in seen]
    manage_pages = [page for page in pages if page.genre_key == "manage"]
    assert [page.sub_page for page in manage_pages] == list(range(1, len(manage_pages) + 1))
    assert manage_pages[0].sub_pages == len(manage_pages)


# --------------------------------------------------------------------------- #
# 2. fallback のない HybridGroup 親の重複除外
# --------------------------------------------------------------------------- #
def test_groups_without_fallback_are_not_listed(bot):
    names = {command.qualified_name for command in help_cog.display_commands(bot)}
    for parent in ("antiraid", "backup", "backup auto", "cog", "logging", "panic", "tag", "levels", "ticket"):
        assert parent not in names
        assert f"{parent} " in " ".join(names), f"{parent} のサブコマンドが消えています"
    # 実際に同期されるサブコマンドは残る
    for child in ("antiraid status", "backup create", "cog list", "panic on"):
        assert child in names
    # fallback 付きのグループはスラッシュで実行できるので残す
    assert "embed" in names


def test_hidden_groups_are_excluded_from_genre_counts_and_search(bot):
    grouped = help_cog.commands_by_genre(bot)
    assert "antiraid" not in {command.qualified_name for command in grouped["antiraid"]}
    found = {command.qualified_name for command in help_cog.search_commands(bot, "backup")}
    assert "backup" not in found
    assert "backup create" in found


def test_hidden_group_usage_points_at_subcommands(bot):
    # fallback なしのグループは表示しないが、誤って出てもサブコマンドの使い方を出す
    group = bot.get_command("tag")
    assert group is not None and not group.fallback
    text = help_cog.usage_lines(group)
    assert "/tag set" in text
    assert ".!tag" not in text


# --------------------------------------------------------------------------- #
# 3. 権限による表示の絞り込み
# --------------------------------------------------------------------------- #
async def test_general_member_sees_only_everyone_commands(bot):
    viewer = help_cog.Viewer()
    grouped = help_cog.commands_by_genre(bot, viewer)
    for commands_in_genre in grouped.values():
        for command in commands_in_genre:
            assert help_cog.permission_badge(command).startswith("👤"), command.qualified_name
    assert grouped["owner"] == []
    assert grouped["other"] == []
    assert "owner" not in {page.genre_key for page in help_cog.help_pages(bot, viewer)}


async def test_admin_sees_admin_commands_but_not_owner_commands(bot):
    viewer = help_cog.Viewer(is_admin=True)
    grouped = help_cog.commands_by_genre(bot, viewer)
    assert grouped["manage"]
    assert any(help_cog.permission_badge(command).startswith("🛡️") for command in grouped["manage"])
    # 👑 オーナー専用は Bot オーナーだけ
    assert grouped["owner"] == []


async def test_bot_owner_sees_every_command(bot):
    viewer = help_cog.Viewer(is_bot_owner=True)
    grouped = help_cog.commands_by_genre(bot, viewer)
    assert len(help_cog.display_commands(bot)) == sum(len(commands_in_genre) for commands_in_genre in grouped.values())
    assert grouped["owner"]
    assert "owner" in {page.genre_key for page in help_cog.help_pages(bot, viewer)}


async def test_resolve_viewer_uses_admin_role_but_not_exempt_role(bot, db):
    from services import guild_settings

    await guild_settings.update_settings(
        db,
        GUILD_ID,
        admin_role_ids=[ADMIN_ROLE_ID],
        exempt_role_ids=[EXEMPT_ROLE_ID],
    )

    admin = await help_cog.resolve_viewer(bot, _member(role_ids=(ADMIN_ROLE_ID,)), GUILD)
    assert admin.is_admin and admin.sees_admin_commands

    # 除外ロールは「処罰対象外」であって管理者ではない（管理者コマンドは見せない）。
    exempt = await help_cog.resolve_viewer(bot, _member(role_ids=(EXEMPT_ROLE_ID,)), GUILD)
    assert not exempt.is_admin
    assert not exempt.sees_admin_commands


async def test_resolve_viewer_permissions_and_owners(bot, monkeypatch):
    admin = await help_cog.resolve_viewer(bot, _member(perms=("manage_messages",)), GUILD)
    assert admin.is_admin

    plain = await help_cog.resolve_viewer(bot, _member(), GUILD)
    assert not plain.is_admin and not plain.sees_admin_commands

    guild_owner = await help_cog.resolve_viewer(bot, _member(GUILD_OWNER_ID), GUILD)
    assert guild_owner.is_guild_owner and guild_owner.sees_admin_commands

    monkeypatch.setattr(bot, "owner_id", MEMBER_ID, raising=False)
    # DM はサーバー権限を判定できないため、リファレンスとして全コマンドを表示する
    bot_owner_dm = await help_cog.resolve_viewer(bot, _member(MEMBER_ID), None)
    assert bot_owner_dm.is_bot_owner
    assert bot_owner_dm.sees_admin_commands
    assert not bot_owner_dm.in_guild

    # 一般ユーザーでも DM では管理者向けまで見えるが、👑 オーナー専用は見えない。
    dm = await help_cog.resolve_viewer(bot, _member(MEMBER_ID + 1), None)
    assert not dm.is_bot_owner
    assert dm.sees_admin_commands
    assert not dm.in_guild

    # 実行者が分からないときは保守的に「全員向け」だけ。
    anonymous = await help_cog.resolve_viewer(bot, None, None)
    assert not anonymous.sees_admin_commands
    assert not anonymous.in_guild


async def test_dm_help_lists_every_command_as_a_reference(bot, monkeypatch):
    """DM では Bot オーナーは文字通り全件、一般ユーザーは 👑 オーナー専用以外の全件を見られる。"""
    monkeypatch.setattr(bot, "owner_id", MEMBER_ID, raising=False)
    every = help_cog.display_commands(bot)

    owner_viewer = await help_cog.resolve_viewer(bot, _member(MEMBER_ID), None)
    owner_grouped = help_cog.commands_by_genre(bot, owner_viewer)
    assert sum(len(commands_in_genre) for commands_in_genre in owner_grouped.values()) == len(every)
    assert owner_grouped["owner"]
    assert "owner" in {page.genre_key for page in help_cog.help_pages(bot, owner_viewer)}

    member_viewer = await help_cog.resolve_viewer(bot, _member(MEMBER_ID + 1), None)
    member_grouped = help_cog.commands_by_genre(bot, member_viewer)
    expected = [
        command
        for command in every
        if help_cog.command_visible(command, help_cog.Viewer(is_guild_owner=True, is_admin=True, in_guild=False))
    ]
    assert sum(len(commands_in_genre) for commands_in_genre in member_grouped.values()) == len(expected)
    assert member_grouped["owner"] == []
    # サーバー専用・管理者向けも参照用に見えている。
    assert any(help_cog.permission_badge(command).startswith("🛡️") for command in member_grouped["manage"])
    assert any(help_cog.is_guild_only(command) for command in member_grouped["manage"])


async def test_bot_owner_detection_handles_teams_and_cache(bot, monkeypatch):
    """`owner_id` が未設定でも、`owner_ids` やチーム情報から判定する。"""
    monkeypatch.setattr(bot, "owner_id", None, raising=False)
    monkeypatch.setattr(bot, "owner_ids", {MEMBER_ID}, raising=False)
    assert await help_cog._is_bot_owner(bot, _member(MEMBER_ID))

    monkeypatch.setattr(bot, "owner_ids", set(), raising=False)
    team = SimpleNamespace(
        members=[
            SimpleNamespace(id=MEMBER_ID, role=discord.TeamMemberRole.admin),
            SimpleNamespace(id=MEMBER_ID + 1, role=discord.TeamMemberRole.read_only),
        ],
    )
    # チーム所有では `application.owner` も入るが、オーナー判定はチームの役割で行う。
    monkeypatch.setattr(
        bot,
        "_application",
        SimpleNamespace(owner=SimpleNamespace(id=MEMBER_ID + 2), team=team),
        raising=False,
    )
    assert await help_cog._is_bot_owner(bot, _member(MEMBER_ID))
    assert not await help_cog._is_bot_owner(bot, _member(MEMBER_ID + 1))
    assert not await help_cog._is_bot_owner(bot, _member(MEMBER_ID + 2))


async def test_search_hides_commands_the_viewer_cannot_use(bot):
    member_results = help_cog.search_commands(bot, "ban", help_cog.Viewer())
    assert all(help_cog.permission_badge(command).startswith("👤") for command in member_results)
    admin_results = help_cog.search_commands(bot, "ban", help_cog.Viewer(is_admin=True))
    assert any(command.qualified_name == "ban" for command in admin_results)


async def test_selecting_a_hidden_genre_shows_an_error(bot):
    interaction = _interaction(_member(), values=["owner"])
    view = help_cog.HelpView(bot, 0, viewer=help_cog.Viewer())
    await view.select_genre(interaction)

    # 実際の Select 押下は defer 済みなので、エラーは実行した人だけに見えるフォローアップで返す。
    interaction.response.send_message.assert_not_awaited()
    interaction.edit_original_response.assert_not_awaited()
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True
    embed = interaction.followup.send.await_args.kwargs["embed"]
    assert "表示できません" in embed.title


# --------------------------------------------------------------------------- #
# 4. 再起動後のページ復元と押した人の権限
# --------------------------------------------------------------------------- #
async def test_paging_uses_the_message_page_after_restart(bot):
    """永続 View の初期ページ（0）ではなく、表示中の Embed から前後を決める。"""
    viewer = help_cog.Viewer(is_admin=True)
    tools_embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["tools"], 1, viewer)
    assert "(1/" in tools_embed.title
    interaction = _interaction(_member(perms=("administrator",)), embed=tools_embed)

    view = help_cog.HelpView(bot, 0)  # 再起動直後の登録済み View（viewer なし）を想定
    await view.next_page(interaction)

    edited = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "日常の便利" in edited.title
    assert "(2/" in edited.title


@pytest.mark.parametrize("legacy_title, genre_key", help_cog.LEGACY_GENRE_TITLES)
async def test_legacy_genre_title_still_pages_correctly(bot, legacy_title, genre_key):
    """名前を変える前のタイトルのメッセージでも前後移動できる（別名の経路を通る）。"""
    viewer = help_cog.Viewer(is_admin=True)
    pages = help_cog.help_pages(bot, viewer)
    genre_pages = [page for page in pages if page.genre_key == genre_key]
    assert genre_pages, f"{genre_key} のページがありません"
    last = genre_pages[-1]
    genre = help_cog.GENRE_BY_KEY[genre_key]
    legacy_embed = help_cog.build_genre_embed(bot, genre, last.sub_page, viewer)
    assert not legacy_title.startswith(f"{genre.emoji} {genre.label}")
    legacy_embed.title = f"{legacy_title} ({last.sub_page}/{last.sub_pages})"
    interaction = _interaction(_member(perms=("administrator",)), embed=legacy_embed)

    view = help_cog.HelpView(bot, 0)  # 再起動後の登録済み View
    await view.next_page(interaction)

    edited = interaction.edit_original_response.await_args.kwargs["embed"]
    # 次のページはページ列でこのジャンルの直後（次のジャンルの1ページ目）。
    index = pages.index(last)
    next_genre = help_cog.GENRE_BY_KEY[pages[index + 1].genre_key]
    assert edited.title.startswith(f"{next_genre.emoji} {next_genre.label}")


async def test_paging_across_genre_boundary_after_restart(bot):
    viewer = help_cog.Viewer(is_admin=True)
    pages = help_cog.help_pages(bot, viewer)
    # 「日常の便利」の最終サブページ → 次のジャンル（投票・抽選・イベント）へ。
    last_tools = max(index for index, page in enumerate(pages) if page.genre_key == "tools")
    tools_embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["tools"], pages[last_tools].sub_page, viewer)
    interaction = _interaction(_member(perms=("administrator",)), embed=tools_embed)

    view = help_cog.HelpView(bot, 0)
    await view.next_page(interaction)

    edited = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "投票・抽選・イベント" in edited.title


async def test_member_cannot_page_into_admin_commands_from_an_admin_message(bot):
    admin_embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["manage"], 2, help_cog.Viewer(is_admin=True))
    interaction = _interaction(_member(), embed=admin_embed)
    view = help_cog.HelpView(bot, 0, viewer=help_cog.Viewer(is_admin=True))
    await view.next_page(interaction)

    edited = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "🛡️" not in _all_field_text(edited)
    assert "👑" not in _all_field_text(edited)


async def test_slash_help_defers_before_viewer_lookup(bot, monkeypatch):
    """スラッシュの `/help` も設定・権限の読み込みより先に defer する。"""
    calls: list[str] = []
    cog = bot.get_cog("Help")
    ctx = SimpleNamespace(
        interaction=SimpleNamespace(response=SimpleNamespace(is_done=lambda: False)),
        author=_member(perms=("administrator",)),
        guild=GUILD,
        bot=bot,
        defer=AsyncMock(side_effect=lambda **kwargs: calls.append("defer")),
        send=AsyncMock(),
    )

    async def tracking_resolve(*args, **kwargs):
        calls.append("resolve")
        return help_cog.Viewer(is_admin=True)

    # 実際にロードされた Cog の関数のグローバル（テストの import とは別インスタンス）を差し替える。
    command_callback = cog.help_command.callback
    monkeypatch.setitem(command_callback.__globals__, "resolve_viewer", tracking_resolve)
    await command_callback(cog, ctx)

    assert calls[:2] == ["defer", "resolve"]
    ctx.send.assert_awaited_once()


async def test_slash_help_defers_even_when_settings_read_is_slow(bot, monkeypatch):
    """設定の読み込みが遅くても、上限付きで待ってから必ず先に defer する。"""
    import asyncio
    import time

    calls: list[str] = []
    cog = bot.get_cog("Help")
    ctx = SimpleNamespace(
        interaction=SimpleNamespace(response=SimpleNamespace(is_done=lambda: False)),
        author=_member(),
        guild=GUILD,
        bot=bot,
        defer=AsyncMock(side_effect=lambda **kwargs: calls.append(kwargs)),
        send=AsyncMock(),
    )

    async def slow_settings_read(_ctx):
        await asyncio.sleep(5)
        return False

    command_callback = cog.help_command.callback
    monkeypatch.setitem(command_callback.__globals__, "ephemeral_public_enabled", slow_settings_read)

    started = time.monotonic()
    await command_callback(cog, ctx)
    elapsed = time.monotonic() - started

    assert len(calls) == 1
    # 設定を読めないときは非公開（実行者だけ）に倒す（プライバシー設定の取り違え防止）。
    assert calls[0]["ephemeral"] is True
    assert elapsed < 3, "設定の読み込みで Discord の初回応答期限を使い切ってはいけない"


async def test_slash_help_completes_response_when_registry_closed(bot):
    """アンロード済み（登録簿 closed）でも、defer した応答を宙ぶらりんにしない。"""
    cog = bot.get_cog("Help")
    cog._views.close()
    ctx = SimpleNamespace(
        interaction=SimpleNamespace(response=SimpleNamespace(is_done=lambda: False)),
        author=_member(),
        guild=GUILD,
        bot=bot,
        defer=AsyncMock(),
        send=AsyncMock(),
    )

    await cog.help_command.callback(cog, ctx)

    ctx.send.assert_awaited_once()
    embed = ctx.send.await_args.kwargs["embed"]
    assert "表示できません" in embed.title
    assert ctx.send.await_args.kwargs.get("view") is None


async def test_component_press_is_acknowledged_before_settings_lookup(bot, monkeypatch):
    """設定の読み込み（DB）より先に defer し、3 秒の期限切れを避ける。"""
    calls: list[str] = []
    interaction = _interaction(_member(perms=("administrator",)))
    interaction.response.defer = AsyncMock(side_effect=lambda: calls.append("defer"))

    real_resolve = help_cog.resolve_viewer

    async def tracking_resolve(*args, **kwargs):
        calls.append("resolve")
        return await real_resolve(*args, **kwargs)

    monkeypatch.setattr(help_cog, "resolve_viewer", tracking_resolve)
    view = help_cog.HelpView(bot, 0)
    await view.next_page(interaction)

    assert calls[:2] == ["defer", "resolve"]


async def test_paging_replaces_view_in_registry(bot):
    """置き換えた View は登録簿から外れ、新しい View だけが残る。"""
    registry = help_cog.HelpRegistry()
    view = help_cog.build_help_view(bot, 0, registry)
    registry.add(view)
    interaction = _interaction(_member(perms=("administrator",)))

    await view.next_page(interaction)

    assert view not in registry
    assert registry.views and registry.views[-1] is not view


async def test_paging_failure_leaves_no_new_view(bot):
    """表示更新に失敗したら、登録した新しい View を停止して登録から外す。"""
    registry = help_cog.HelpRegistry()
    view = help_cog.build_help_view(bot, 0, registry)
    registry.add(view)
    interaction = _interaction(_member(perms=("administrator",)))
    interaction.edit_original_response = AsyncMock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        await view.next_page(interaction)

    assert registry.views == [view]


async def test_unloaded_cog_does_not_register_new_views(bot):
    """Cog の解除後に押されても、停止できない View を作って付け直さない。"""
    registry = help_cog.HelpRegistry()
    view = help_cog.build_help_view(bot, 0, registry)
    registry.add(view)
    registry.close()
    interaction = _interaction(_member(perms=("administrator",)))

    await view.next_page(interaction)

    assert registry.views == []
    interaction.edit_original_response.assert_not_awaited()


# --------------------------------------------------------------------------- #
# 5. 検索と永続 View
# --------------------------------------------------------------------------- #
def test_search_commands_by_keyword(bot):
    found = help_cog.search_commands(bot, "チケット")
    assert found
    assert any("ticket" in command.qualified_name for command in found)
    assert help_cog.search_commands(bot, "そんなコマンドはない") == []


def test_search_multiword_query_matches_all_terms(bot):
    """「チケット 作成」（空白あり）は句全体では当たらなくても、各語を含むコマンドが当たる。"""
    found = help_cog.search_commands(bot, "チケット 作成")
    assert found
    assert any("ticket" in command.qualified_name for command in found)
    admin_found = help_cog.search_commands(bot, "チケット 作成", help_cog.Viewer(is_admin=True))
    assert any("ticket" in command.qualified_name for command in admin_found)
    # 句全体で検索する従来の指定（`/embed create`）もそのまま当たる。
    assert "embed" in {command.qualified_name for command in help_cog.search_commands(bot, "embed create")}


def test_permission_badges(bot):
    owner = next(command for command in bot.walk_commands() if command.cog_name == "Owner")
    assert "オーナー" in help_cog.permission_badge(owner)
    admin = next(command for command in bot.walk_commands() if command.qualified_name == "ban")
    assert "管理者" in help_cog.permission_badge(admin)
    everyone = next(command for command in bot.walk_commands() if command.qualified_name == "dice")
    assert "全員" in help_cog.permission_badge(everyone)


def test_search_embed_lists_usage(bot):
    embed = help_cog.build_search_embed(bot, "poll")
    text = _all_field_text(embed)
    assert "/poll" in text and ".!poll" not in text
    assert ".!" in (embed.footer.text or "")
    assert "全員" in text


def test_search_embed_stays_within_limits(bot):
    embed = help_cog.build_search_embed(bot, "。", help_cog.Viewer(is_bot_owner=True))
    assert len(embed.fields) <= help_cog.MAX_EMBED_FIELDS
    assert len(embed) <= help_cog.MAX_EMBED_TOTAL
    for embed_field in embed.fields:
        assert len(embed_field.value) <= help_cog.MAX_FIELD_VALUE


def test_search_embed_counts_omitted_entries_after_trimming(bot):
    """Embed の文字数上限で削った分も「省略」の件数に含める。"""
    query = "。"  # ほぼ全コマンドの説明に一致する
    matches = help_cog.search_commands(bot, query, help_cog.Viewer(is_bot_owner=True))
    embed = help_cog.build_search_embed(bot, query, help_cog.Viewer(is_bot_owner=True))
    assert len(matches) > len(embed.fields)
    assert f"{len(matches)} 件見つかりました（{len(matches) - len(embed.fields)} 件は省略）" in embed.description
    assert len(embed) <= help_cog.MAX_EMBED_TOTAL


def test_fallback_group_uses_its_slash_name(bot):
    """`/embed create` のように fallback 付きグループは実際のスラッシュ名で出す・検索する。"""
    found = {command.qualified_name for command in help_cog.search_commands(bot, "embed create")}
    assert "embed" in found
    assert {command.qualified_name for command in help_cog.search_commands(bot, "/embed create")} == found
    embed = help_cog.build_search_embed(bot, "embed create")
    names = [embed_field.name for embed_field in embed.fields]
    assert "/embed create" in names
    assert "/embed" not in names


def test_search_matches_genre_label_and_key(bot):
    """ジャンル名・キーでも検索でき、そのジャンルのコマンドがまとめてヒットする。"""
    owner = help_cog.Viewer(is_bot_owner=True)
    expected = {
        command.qualified_name
        for command in help_cog.display_commands(bot)
        if help_cog.genre_for(command).key == "antiraid"
    }
    found = {command.qualified_name for command in help_cog.search_commands(bot, "荒らし対策", owner)}
    assert expected and expected <= found

    # キーでも引ける（名前・説明に "info" を含まない info ジャンルのコマンドで確かめる）。
    needle_free = next(
        command
        for command in help_cog.display_commands(bot)
        if help_cog.genre_for(command).key == "info"
        and "info" not in command.qualified_name.lower()
        and "info" not in (command.description or "").lower()
        and all("info" not in alias.lower() for alias in command.aliases)
    )
    found_by_key = {command.qualified_name for command in help_cog.search_commands(bot, "info", owner)}
    assert needle_free.qualified_name in found_by_key


def test_search_orders_exact_name_and_alias_first(bot):
    """名前完全一致とエイリアス完全一致を、部分一致や説明一致より前に出す。"""
    assert help_cog.search_commands(bot, "poll")[0].qualified_name == "poll"
    assert help_cog.search_commands(bot, "/poll")[0].qualified_name == "poll"
    # `help` のエイリアスは `h`。名前の一部一致（h を含む名前）より前に来る。
    assert help_cog.search_commands(bot, "h")[0].qualified_name == "help"


def test_search_embed_zero_results_notes_hidden_admin_commands(bot):
    """0 件のとき、権限で隠れた管理者向けの存在を案内する（一般メンバー向け）。"""
    member_embed = help_cog.build_search_embed(bot, "そんなコマンドはない", help_cog.Viewer())
    assert "権限のある人にだけ表示されます" in member_embed.description
    admin_embed = help_cog.build_search_embed(bot, "そんなコマンドはない", help_cog.Viewer(is_admin=True))
    assert "権限のある人にだけ表示されます" not in admin_embed.description


async def test_prefix_help_search_keeps_first_word(bot, monkeypatch):
    """`.!help チケット 作成` で「チケット」を捨てず、検索語の先頭に残す。"""
    cog = bot.get_cog("Help")
    captured: dict = {}

    async def fake_personal_reply(ctx, **kwargs) -> None:
        captured.update(kwargs)

    ctx = SimpleNamespace(interaction=None, author=_member(), guild=GUILD, bot=bot)
    # チケット作成系（panel / form）は管理者向けで一般メンバーには表示されないため、管理者で実行する。
    admin_ctx = SimpleNamespace(interaction=None, author=_member(perms=("administrator",)), guild=GUILD, bot=bot)
    command_callback = cog.help_command.callback
    monkeypatch.setitem(command_callback.__globals__, "personal_reply", fake_personal_reply)

    await command_callback(cog, admin_ctx, "チケット", query="作成")
    embed = captured["embed"]
    assert embed.title == "🔎 検索: チケット 作成"
    # 空白を含む検索語でも0件にならず、チケット系がヒットする。
    assert "件見つかりました" in embed.description
    assert "見つかりませんでした" not in embed.description
    # 検索結果には「目次へ」だけの小さい View が付く（ロード済み Cog のクラスで判定する）。
    assert isinstance(captured.get("view"), command_callback.__globals__["SearchHelpView"])

    # キーワードだけ（`.!help チケット`）も引き続き検索として扱う。
    await command_callback(cog, ctx, "チケット")
    assert captured["embed"].title == "🔎 検索: チケット"
    assert "件見つかりました" in captured["embed"].description
    assert "見つかりませんでした" not in captured["embed"].description


async def test_search_view_is_discarded_when_reply_fails(bot, monkeypatch):
    """検索結果の送信に失敗したら View を停止して登録簿から外し、例外をそのまま出る。"""
    cog = bot.get_cog("Help")
    captured: dict = {}

    async def failing_reply(ctx, **kwargs) -> None:
        captured.update(kwargs)
        raise RuntimeError("send failed")

    ctx = SimpleNamespace(interaction=None, author=_member(perms=("administrator",)), guild=GUILD, bot=bot)
    command_callback = cog.help_command.callback
    monkeypatch.setitem(command_callback.__globals__, "personal_reply", failing_reply)

    with pytest.raises(RuntimeError, match="send failed"):
        await command_callback(cog, ctx, query="poll")
    view = captured["view"]
    assert view not in cog._views
    assert view.is_finished()


async def test_genre_view_is_discarded_when_reply_fails(bot, monkeypatch):
    """ジャンル表示の送信に失敗した場合も、検索結果と同じく View を停止して登録簿から外す。"""
    cog = bot.get_cog("Help")
    captured: dict = {}

    async def failing_reply(ctx, **kwargs) -> None:
        captured.update(kwargs)
        raise RuntimeError("send failed")

    ctx = SimpleNamespace(interaction=None, author=_member(perms=("administrator",)), guild=GUILD, bot=bot)
    command_callback = cog.help_command.callback
    monkeypatch.setitem(command_callback.__globals__, "personal_reply", failing_reply)

    with pytest.raises(RuntimeError, match="send failed"):
        await command_callback(cog, ctx)
    view = captured["view"]
    assert view not in cog._views
    assert view.is_finished()


def test_search_view_has_only_toc_button(bot):
    """検索結果の View は「目次へ」ボタンだけで、ページ送りやセレクトは付けない。"""
    view = help_cog.build_search_view(bot, viewer=help_cog.Viewer(is_admin=True))
    buttons = [child for child in view.children if isinstance(child, discord.ui.Button)]
    assert [button.label for button in buttons] == ["目次へ"]
    assert buttons[0].custom_id == "help:page:home"
    assert not any(isinstance(child, discord.ui.Select) for child in view.children)


async def test_search_view_toc_button_shows_overview(bot):
    """「目次へ」を押すと検索結果から目次（概要）に切り替わる。"""
    interaction = _interaction(_member(perms=("administrator",)), embed=help_cog.build_search_embed(bot, "poll"))
    view = help_cog.build_search_view(bot, viewer=help_cog.Viewer(is_admin=True))
    await view.home_page(interaction)

    edited = interaction.edit_original_response.await_args.kwargs["embed"]
    assert edited.title.startswith("📖 概要・目次")


def test_overview_lists_all_shortcuts_in_dm(bot):
    """DM でもショートカットを全部案内し、サーバー専用は分けて示す。"""
    genre = help_cog.GENRE_BY_KEY["overview"]
    viewer = help_cog.Viewer(is_admin=True, in_guild=False)
    embed = help_cog.build_genre_embed(bot, genre, 1, viewer)
    values = {embed_field.name: embed_field.value for embed_field in embed.fields}
    server_only = next(value for name, value in values.items() if "サーバー専用" in name)
    available = next(value for name, value in values.items() if "ショートカット" in name and "サーバー専用" not in name)
    # サーバー専用（guild_only）は専用のフィールドに入れ、実行できる側には入れない。
    assert "`.!backup`" in server_only
    assert "`.!levels`" in server_only
    assert "`.!backup`" not in available
    assert "`.!levels`" not in available
    # DM でも実行できるものはその逆。
    assert "`.!remind`" in available
    assert "`.!remind`" not in server_only
    assert "サーバー内でのみ実行できます" in server_only


def test_overview_notes_that_dm_is_a_reference(bot):
    genre = help_cog.GENRE_BY_KEY["overview"]
    dm_usage = next(
        embed_field.value
        for embed_field in help_cog.build_genre_embed(
            bot, genre, 1, help_cog.Viewer(is_admin=True, in_guild=False)
        ).fields
        if embed_field.name == "使い方"
    )
    # 一般ユーザーの DM では 👑 オーナー専用が見えないので「除外」を明記する。
    assert "DM ではコマンドリファレンスとしてBot オーナー専用を除く全コマンドを表示" in dm_usage
    assert "サーバー専用のコマンドはサーバー内で実行" in dm_usage

    owner_usage = next(
        embed_field.value
        for embed_field in help_cog.build_genre_embed(
            bot, genre, 1, help_cog.Viewer(is_bot_owner=True, is_guild_owner=True, is_admin=True, in_guild=False)
        ).fields
        if embed_field.name == "使い方"
    )
    assert "DM ではコマンドリファレンスとして全コマンドを表示" in owner_usage
    assert "Bot オーナー専用を除く" not in owner_usage

    # 実行者が分からない（管理者向けを出さない）ときは「全表示」と言わない。
    unknown_usage = next(
        embed_field.value
        for embed_field in help_cog.build_genre_embed(bot, genre, 1, help_cog.Viewer(in_guild=False)).fields
        if embed_field.name == "使い方"
    )
    assert "コマンドリファレンス" not in unknown_usage
    assert "管理者・オーナー向けのコマンドは、権限のある人にだけ表示しています" in unknown_usage

    guild_usage = next(
        embed_field.value
        for embed_field in help_cog.build_genre_embed(bot, genre, 1, help_cog.Viewer(is_admin=True)).fields
        if embed_field.name == "使い方"
    )
    assert "コマンドリファレンス" not in guild_usage


def test_overview_guides_first_run_to_setup(bot):
    genre = help_cog.GENRE_BY_KEY["overview"]
    usage = next(
        embed_field.value
        for embed_field in help_cog.build_genre_embed(bot, genre, 1, help_cog.Viewer(is_admin=True)).fields
        if embed_field.name == "使い方"
    )
    assert "`/setup`" in usage
    assert "7ページ" in usage
    assert "基本設定は最後のページの保存ボタンで反映" in usage
    assert "お試し監視は初期ON" in usage


def test_overview_lists_prefix_only_shortcuts(bot):
    """スラッシュにないグループも `.!backup` 等として目次で見つけられる。"""
    embed = help_cog.build_genre_embed(bot, help_cog.GENRE_BY_KEY["overview"], 1, help_cog.Viewer(is_admin=True))
    text = "\n".join(embed_field.value for embed_field in embed.fields)
    assert "`.!backup`" in text
    assert "`.!levels`" in text
    # 一覧の行には親コマンドを出さない（二重表示の解消を維持）
    genre_names = [embed_field.name for embed_field in embed.fields]
    assert "ジャンル一覧" in genre_names


def test_persistent_help_view_shares_cog_registry(bot):
    """初期 View と Cog が同じ登録リストを共有し、cog_unload で追加分も止められる。"""
    cog = bot.get_cog("Help")
    assert cog is not None
    assert cog._view._registry is cog._views
    assert cog._view in cog._views


def test_command_examples_use_real_arguments_and_subcommands():
    assert help_cog.COMMAND_EXAMPLES["timeout"] == "/timeout @ユーザー 10 理由"
    assert "announce send" not in help_cog.COMMAND_EXAMPLES
    assert help_cog.COMMAND_EXAMPLES["announce add"].startswith("/announce add ")
