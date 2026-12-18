"""Manus レビュー（2026-12-12）の `[高]` 1 件・`[中]` 2 件の回帰テスト。

- チケット Transcript / ログを公開チャンネへ送らない（設定時・送信直前の両方）
- Web 管理権限の剥奪後、状態を変える API でキャッシュを使わずに拒否する
- 設定 Getter が別コルーチンの未コミット値（あとで rollback される値）を読まない
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import discord
import pytest
from fastapi.testclient import TestClient

from services import guild_settings, setup_sessions
from services import tickets as ticket_service
from services.database import Database
from web.app import create_app
from web.config import WebSettings

ROOT = Path(__file__).resolve().parents[1]
GUILD = 111
LOG_CHANNEL = 999


def _channel(*, public: bool, send: bool = True, embed: bool = True, channel_id: int = LOG_CHANNEL) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = "mod-log"
    channel.mention = f"<#{channel_id}>"
    channel.guild.id = GUILD
    channel.send = AsyncMock()

    def permissions_for(target: object) -> SimpleNamespace:
        if isinstance(target, MagicMock) and getattr(target, "id", None) == 500:
            return SimpleNamespace(view_channel=True, send_messages=send, embed_links=embed)
        return SimpleNamespace(view_channel=public, send_messages=send, embed_links=embed)

    channel.permissions_for.side_effect = permissions_for
    return channel


def _guild(channel: MagicMock, *, admins: list[MagicMock] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = GUILD
    guild.name = "テストサーバー"
    guild.default_role = MagicMock(spec=discord.Role)
    guild.default_role.id = 400
    bot_member = MagicMock(spec=discord.Member)
    bot_member.id = 500
    guild.me = bot_member
    owner = MagicMock(spec=discord.Member)
    owner.id = 1
    owner.send = AsyncMock()
    guild.owner = owner
    guild.members = list(admins or [])
    guild.get_channel.return_value = channel
    # 送信の直前に Discord から取り直す（キャッシュの遅れを見ない）。
    guild.fetch_channel = AsyncMock(return_value=channel)
    creator = MagicMock(spec=discord.Member)
    creator.id = 7
    creator.send = AsyncMock()
    guild.get_member.return_value = creator
    return guild


def _ticket() -> ticket_service.Ticket:
    return ticket_service.Ticket(id=1, guild_id=GUILD, channel_id=1234, user_id=7)


# --------------------------------------------------------------------------- #
# [高] ログ送信先の非公開チェック（共通ヘルパー）
# --------------------------------------------------------------------------- #
def test_private_log_channel_problem_rejects_public_and_accepts_private():
    from cogs.ui import private_log_channel_problem

    guild = _guild(_channel(public=True))
    public = private_log_channel_problem(_channel(public=True), guild, guild.me)
    assert public is not None and "非公開" in public
    assert private_log_channel_problem(_channel(public=False), guild, guild.me) is None


def test_private_log_channel_problem_rejects_unverifiable_and_wrong_type():
    from cogs.ui import private_log_channel_problem

    guild = _guild(_channel(public=False))
    broken = _channel(public=False)
    broken.permissions_for.side_effect = RuntimeError("権限を取得できません")
    problem = private_log_channel_problem(broken, guild, guild.me)
    assert problem is not None and "確認できません" in problem
    voice = MagicMock(spec=discord.VoiceChannel)
    assert "テキストチャンネル" in (private_log_channel_problem(voice, guild) or "")


def test_private_log_channel_problem_requires_bot_post_permissions():
    from cogs.ui import private_log_channel_problem

    channel = _channel(public=False, send=False)
    guild = _guild(channel)
    problem = private_log_channel_problem(channel, guild, guild.me)
    assert problem is not None and "メッセージを送信" in problem


def test_guild_snapshot_exposes_channel_privacy():
    from cogs.ui import guild_validation_snapshot

    private = _channel(public=False)
    public = _channel(public=True, channel_id=1000)
    guild = _guild(private)
    guild.channels = [private, public]
    guild.roles = []
    guild.member_count = 3
    snapshot = guild_validation_snapshot(guild)
    assert {item["id"]: item["private"] for item in snapshot["channels"]} == {
        LOG_CHANNEL: True,
        1000: False,
    }


# --------------------------------------------------------------------------- #
# [高] 送信直前の再確認: 公開チャンネルには Transcript を送らない
# --------------------------------------------------------------------------- #
async def test_transcript_is_never_posted_to_a_public_log_channel(db: Database):
    from cogs.tickets import _send_transcript

    admin = MagicMock(spec=discord.Member)
    admin.id = 2
    admin.bot = False
    admin.roles = []
    admin.guild_permissions = SimpleNamespace(administrator=True)
    admin.send = AsyncMock()
    channel = _channel(public=True)
    guild = _guild(channel, admins=[admin])
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)

    sent, warning = await _send_transcript(
        db, MagicMock(), guild, _ticket(), "会話ログ", "ticket-0001.txt", MagicMock()
    )

    assert sent is True, "Transcript は作成者への DM で保存される"
    assert channel.send.await_count == 0, "公開チャンネルには絶対に送らない"
    assert warning is not None and "非公開" in warning
    assert guild.get_member(7).send.await_count == 1
    assert guild.owner.send.await_count == 1, "管理者（オーナー）へ警告を送る"
    assert admin.send.await_count == 1


async def test_transcript_is_posted_to_a_private_log_channel(db: Database):
    from cogs.tickets import _send_transcript

    channel = _channel(public=False)
    guild = _guild(channel)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)

    sent, warning = await _send_transcript(
        db, MagicMock(), guild, _ticket(), "会話ログ", "ticket-0001.txt", MagicMock()
    )

    assert (sent, warning) == (True, None)
    assert channel.send.await_count == 1
    assert guild.get_member(7).send.await_count == 0


async def test_transcript_stops_when_the_channel_became_public_after_config(db: Database):
    """設定時は非公開でも、送信直前に公開へ変えられていたら送らない。"""
    from cogs.tickets import _send_transcript

    channel = _channel(public=False)
    guild = _guild(channel)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)
    # Discord 側で `@everyone` の閲覧が許可された（Gateway の反映を待たずに送信される状況）。
    channel.permissions_for.side_effect = lambda target: SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=True
    )

    sent, warning = await _send_transcript(
        db, MagicMock(), guild, _ticket(), "会話ログ", "ticket-0001.txt", MagicMock()
    )

    assert sent is True
    assert channel.send.await_count == 0
    assert warning is not None


# --------------------------------------------------------------------------- #
# [高] 設定時: `/setup` のログチャンネル選択・#mod-log 自動再利用
# --------------------------------------------------------------------------- #
async def test_setup_rejects_public_log_channel_selection(bot, db: Database):
    from cogs.setup import Step2View

    await setup_sessions.create(db, message_id=1000, guild_id=GUILD, step="log", draft={})
    channel = _channel(public=True)
    guild = _guild(channel)
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = 7
    interaction.user.guild_permissions = SimpleNamespace(administrator=False, manage_guild=True)
    interaction.message.id = 1000
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()

    view = Step2View(bot)
    view.log_select._values = [SimpleNamespace(id=LOG_CHANNEL)]
    await view._on_select(interaction)

    interaction.response.send_message.assert_awaited_once()
    embed = interaction.response.send_message.await_args.kwargs["embed"]
    assert "使えません" in embed.title
    interaction.response.edit_message.assert_not_awaited()
    session = await setup_sessions.get(db, 1000)
    assert not session.draft.get("log_channel_id"), "公開チャンネルは下書きにも入れない"


async def test_setup_accepts_private_log_channel_selection(bot, db: Database):
    from cogs.setup import Step2View

    await setup_sessions.create(db, message_id=1001, guild_id=GUILD, step="log", draft={})
    channel = _channel(public=False)
    guild = _guild(channel)
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = 7
    interaction.user.guild_permissions = SimpleNamespace(administrator=False, manage_guild=True)
    interaction.message.id = 1001
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()

    view = Step2View(bot)
    view.log_select._values = [SimpleNamespace(id=LOG_CHANNEL)]
    await view._on_select(interaction)

    interaction.response.send_message.assert_not_awaited()
    interaction.response.edit_message.assert_awaited_once()
    session = await setup_sessions.get(db, 1001)
    assert session.draft["log_channel_id"] == LOG_CHANNEL


async def test_setup_does_not_reuse_a_public_mod_log(bot, db: Database):
    from cogs.setup import Step2View

    await setup_sessions.create(db, message_id=1002, guild_id=GUILD, step="log", draft={})
    existing = _channel(public=True, channel_id=2222)
    existing.name = "mod-log"
    guild = _guild(existing)
    guild.text_channels = [existing]
    guild.create_text_channel = AsyncMock()
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = 7
    interaction.user.guild_permissions = SimpleNamespace(administrator=False, manage_guild=True)
    interaction.message.id = 1002
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.edit_original_response = AsyncMock()

    view = Step2View(bot)
    button = next(child for child in view.children if getattr(child, "custom_id", None) == "setup:log:create")
    await button.callback(interaction)

    guild.create_text_channel.assert_not_awaited()
    interaction.edit_original_response.assert_awaited_once()
    embed = interaction.edit_original_response.await_args.kwargs["embed"]
    assert "再利用できません" in embed.title
    session = await setup_sessions.get(db, 1002)
    assert not session.draft.get("log_channel_id")


def test_log_draft_problem_skips_unchanged_channel():
    """保存済みの公開チャンネルは、他の項目の保存を止めない（変更されたときだけ検証）。"""
    from cogs.setup import _log_draft_problem

    public = _channel(public=True)
    guild = _guild(public)
    current = guild_settings.GuildSettings(guild_id=GUILD, log_channel_id=LOG_CHANNEL)
    assert _log_draft_problem(guild, {"log_channel_id": LOG_CHANNEL}, current) is None
    assert _log_draft_problem(guild, {"log_channel_id": LOG_CHANNEL}, None) is not None
    assert _log_draft_problem(guild, {"log_channel_id": 31337}, current) is not None


def test_web_settings_reject_public_log_channel_from_snapshot():
    from services import role_validation

    snapshot = {
        "channels": [
            {"id": LOG_CHANNEL, "name": "mod-log", "type": "text", "private": False},
            {"id": 1234, "name": "staff-log", "type": "text", "private": True},
        ]
    }
    with pytest.raises(role_validation.RoleValidationError, match="非公開"):
        role_validation.validate_role_and_channel_fields(snapshot, {"log_channel_id": LOG_CHANNEL})
    role_validation.validate_role_and_channel_fields(snapshot, {"log_channel_id": 1234})
    # 古いブリッジ（`private` なし）でも保存自体は止めない（送信直前の再確認で守る）。
    legacy = {"channels": [{"id": LOG_CHANNEL, "name": "mod-log", "type": "text"}]}
    role_validation.validate_role_and_channel_fields(legacy, {"log_channel_id": LOG_CHANNEL})


# --------------------------------------------------------------------------- #
# [中] 設定 Getter が未コミット値を読まない
# --------------------------------------------------------------------------- #
async def test_get_settings_waits_for_a_pending_transaction_and_ignores_rollback(db: Database):
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold_then_rollback() -> None:
        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO guild_settings (guild_id, preset, dry_run, log_channel_id, updated_at)
                VALUES (?, 'strict', 0, 999, '2026-01-01T00:00:00+00:00')
                """,
                (GUILD,),
            )
            started.set()
            await release.wait()
            raise RuntimeError("rollback")

    holder = asyncio.create_task(hold_then_rollback())
    await started.wait()
    getter = asyncio.create_task(guild_settings.get_settings(db, GUILD))
    await asyncio.sleep(0.05)
    assert not getter.done(), "書き込みトランザクションが終わるまで待つ"

    release.set()
    with pytest.raises(RuntimeError):
        await holder
    settings = await getter
    assert settings.preset == "standard", "ロールバックされた未コミット値を読まない"
    assert settings.log_channel_id is None


async def test_get_settings_reads_committed_values(db: Database):
    await guild_settings.update_settings(db, GUILD, preset="strict", log_channel_id=LOG_CHANNEL)
    settings = await guild_settings.get_settings(db, GUILD)
    assert settings.preset == "strict"
    assert settings.log_channel_id == LOG_CHANNEL


# --------------------------------------------------------------------------- #
# [中] 権限剥奪後、書き込み API はキャッシュを使わず拒否する
# --------------------------------------------------------------------------- #
class _MutableOAuth:
    """Discord OAuth2 の差し替え（`guilds` を書き換えて権限剥奪を再現する）。"""

    def __init__(self) -> None:
        self.guilds: list[dict] = [
            {"id": str(GUILD), "name": "テストサーバー", "permissions": "8", "icon": None, "owner": False}
        ]
        self.fetches = 0
        self.fail = False

    def authorize_url(self, state: str) -> str:
        return f"https://discord.com/oauth2/authorize?client_id=test&state={state}&scope=identify%20guilds"

    async def exchange_code(self, code: str) -> str:
        return "access-token"

    async def fetch_user(self, token: str) -> dict:
        return {"id": "1", "username": "tester", "global_name": "テスター", "avatar": None}

    async def fetch_guilds(self, token: str) -> list[dict]:
        self.fetches += 1
        if self.fail:
            raise RuntimeError("Discord に接続できません")
        return list(self.guilds)


def _web_settings(tmp_path: Path) -> WebSettings:
    return WebSettings(
        db_path=tmp_path / "web.db",
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="http://testserver/auth/callback",
        session_secret="test-session-secret",
        dev_token="",
    )


def _seed_web_db(path: Path) -> None:
    async def seed() -> None:
        database = Database(path)
        await database.connect()
        try:
            await guild_settings.update_settings(
                database, GUILD, preset="standard", dry_run=True, log_channel_id=LOG_CHANNEL
            )
        finally:
            await database.close()

    asyncio.run(seed())


def _read_settings(path: Path):
    async def read():
        database = Database(path)
        await database.connect()
        try:
            return await guild_settings.get_settings(database, GUILD)
        finally:
            await database.close()

    return asyncio.run(read())


def _login(client: TestClient) -> dict:
    response = client.get("/auth/login", follow_redirects=False)
    assert response.status_code == 302, response.text
    state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
    callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
    assert callback.status_code == 302, callback.text
    return client.get("/api/me").json()


def test_write_api_rechecks_permissions_instead_of_using_the_cache(tmp_path: Path):
    """表示用キャッシュ（最大 60 秒）が残っていても、状態を変える API は拒否する。"""
    _seed_web_db(tmp_path / "web.db")
    oauth = _MutableOAuth()
    app = create_app(settings=_web_settings(tmp_path), oauth_client=oauth)
    with TestClient(app) as client:
        me = _login(client)
        assert client.get(f"/api/guilds/{GUILD}/settings").status_code == 200
        # Discord 側で MANAGE_GUILD / ADMINISTRATOR を剥奪された。
        oauth.guilds = []
        # 読み取り（表示）はキャッシュの範囲で従来どおり。
        assert client.get(f"/api/guilds/{GUILD}/settings").status_code == 200
        # 書き込みは毎回問い合わせ直すので、キャッシュ中でも拒否される。
        response = client.put(
            f"/api/guilds/{GUILD}/settings",
            json={"preset": "strict", "csrf": me["csrf"]},
        )
        assert response.status_code == 403, response.text
        # 剥奪が分かった時点でキャッシュも捨てる（次の読み取りも拒否）。
        assert client.get(f"/api/guilds/{GUILD}/settings").status_code == 403
    assert _read_settings(tmp_path / "web.db").preset == "standard", "拒否した操作は保存しない"


def test_write_page_rechecks_permissions_instead_of_using_the_cache(tmp_path: Path):
    """フォーム送信（画面）の POST も同じくキャッシュを使わない。"""
    _seed_web_db(tmp_path / "web.db")
    oauth = _MutableOAuth()
    app = create_app(settings=_web_settings(tmp_path), oauth_client=oauth)
    with TestClient(app) as client:
        me = _login(client)
        assert client.get(f"/guilds/{GUILD}/settings").status_code == 200
        oauth.guilds = []
        response = client.post(
            f"/guilds/{GUILD}/settings",
            data={"preset": "strict", "csrf": me["csrf"]},
            follow_redirects=False,
        )
        assert response.status_code == 403, response.text
    assert _read_settings(tmp_path / "web.db").preset == "standard"


def test_permission_cache_is_dropped_when_discord_lookup_fails(tmp_path: Path):
    _seed_web_db(tmp_path / "web.db")
    oauth = _MutableOAuth()
    app = create_app(settings=_web_settings(tmp_path), oauth_client=oauth)
    with TestClient(app) as client:
        me = _login(client)
        assert client.get(f"/guilds/{GUILD}/settings").status_code == 200
        # 書き込みは（キャッシュを使わず）問い合わせる。そこで失敗したら古い一覧を捨てる。
        oauth.fail = True
        response = client.put(f"/api/guilds/{GUILD}/settings", json={"preset": "strict", "csrf": me["csrf"]})
        assert response.status_code == 403
        oauth.fail = False
        before = oauth.fetches
        assert client.get(f"/guilds/{GUILD}/settings").status_code == 200
        assert oauth.fetches == before + 1, "失敗時にキャッシュを捨て、次の要求で問い合わせ直す"


# 保存せず表示だけを返す POST（プレビュー）。権限はキャッシュで足りる。
READ_ONLY_POST_ROUTES = {"api_welcome_preview"}


def test_every_state_changing_route_skips_the_permission_cache():
    """POST/PUT/PATCH/DELETE のルートは `write_guild_access`（毎回照会）を通す。"""
    source = (ROOT / "web" / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    lines = source.splitlines()
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        routes = [
            decorator
            for decorator in node.decorator_list
            if isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr in {"post", "put", "patch", "delete"}
        ]
        # ギルド単位のデータを扱うルートだけを対象にする（ログイン等は対象外）。
        if not any(
            "{guild_id}" in str(getattr(decorator.args[0], "value", "")) for decorator in routes if decorator.args
        ):
            continue
        if node.name in READ_ONLY_POST_ROUTES:
            continue
        body = "\n".join(lines[node.lineno - 1 : node.end_lineno])
        if "write_guild_access(" not in body:
            offenders.append(f"{node.name}: 権限を問い合わせ直していない")
        if "current_guilds(" in body:
            offenders.append(f"{node.name}: 古い一覧を使っている")
    assert offenders == []


async def test_transcript_warns_when_the_log_channel_is_missing(db: Database):
    """設定済みのチャンネルが削除されている場合も、黙って成功扱いにしない。"""
    from cogs import tickets as tickets_cog

    tickets_cog._ADMIN_WARNED.clear()
    channel = _channel(public=False)
    guild = _guild(channel)
    guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "unknown channel"))
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)

    sent, warning = await tickets_cog._send_transcript(
        db, MagicMock(), guild, _ticket(), "会話ログ", "ticket-0001.txt", MagicMock()
    )

    assert sent is True, "作成者の DM へは保存する"
    assert channel.send.await_count == 0
    assert warning is not None and "見つかりません" in warning
    assert guild.owner.send.await_count == 1


async def test_admin_warning_is_not_repeated_for_the_same_problem(db: Database):
    from cogs import tickets as tickets_cog

    tickets_cog._ADMIN_WARNED.clear()
    channel = _channel(public=True)
    guild = _guild(channel)
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)

    for _ in range(2):
        await tickets_cog._send_transcript(
            db, MagicMock(), guild, _ticket(), "会話ログ", "ticket-0001.txt", MagicMock()
        )

    assert guild.owner.send.await_count == 1, "同じ理由の警告 DM を再試行のたびに送らない"

    # 非公開に直って送れるようになったら印を消し、また壊れたら知らせる。
    private = _channel(public=False)
    channel.permissions_for.side_effect = private.permissions_for.side_effect
    await tickets_cog._send_transcript(db, MagicMock(), guild, _ticket(), "会話ログ", "ticket-0001.txt", MagicMock())
    channel.permissions_for.side_effect = _channel(public=True).permissions_for.side_effect
    await tickets_cog._send_transcript(db, MagicMock(), guild, _ticket(), "会話ログ", "ticket-0001.txt", MagicMock())
    assert guild.owner.send.await_count == 2


async def test_admin_warning_reports_that_nothing_was_saved(db: Database):
    """作成者の DM も失敗したら、どこにも保存されていないことを管理者へ伝える。"""
    from cogs import tickets as tickets_cog

    tickets_cog._ADMIN_WARNED.clear()
    channel = _channel(public=True)
    guild = _guild(channel)
    guild.get_member.return_value.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "closed"))
    await guild_settings.update_settings(db, GUILD, log_channel_id=LOG_CHANNEL)

    sent, warning = await tickets_cog._send_transcript(
        db, MagicMock(), guild, _ticket(), "会話ログ", "ticket-0001.txt", MagicMock()
    )

    assert sent is False and warning is not None
    embed = guild.owner.send.await_args.kwargs["embed"]
    assert "どこにも保存されていません" in embed.description


async def test_moderation_log_is_not_sent_to_a_public_channel():
    from cogs.admin import _log_punishment

    channel = _channel(public=True)
    guild = _guild(channel)
    bot = MagicMock()
    bot.db = None
    # 設定は「ログチャンネルあり」として返す（DB を使わない差し替え）。
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "cogs.admin.records.get_settings", AsyncMock(return_value=SimpleNamespace(log_channel_id=LOG_CHANNEL))
        )
        await _log_punishment(bot, guild, "ban", 7, 3, "理由")

    assert channel.send.await_count == 0
    assert guild.fetch_channel.await_count == 1, "宛先はキャッシュではなく送信直前に取り直す"


async def test_moderation_log_is_sent_to_a_private_channel():
    from cogs.admin import _log_punishment

    channel = _channel(public=False)
    guild = _guild(channel)
    bot = MagicMock()
    bot.db = None
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "cogs.admin.records.get_settings", AsyncMock(return_value=SimpleNamespace(log_channel_id=LOG_CHANNEL))
        )
        await _log_punishment(bot, guild, "ban", 7, 3, "理由")

    assert channel.send.await_count == 1


async def test_apply_draft_uses_the_validated_baseline_for_the_log_channel(bot, db: Database):
    """検証後に別の保存が入っても、未検証のログチャンネルを書き戻さない。"""
    from cogs import setup

    await guild_settings.update_settings(db, GUILD, log_channel_id=555)
    validated = await guild_settings.get_settings(db, GUILD)
    # 検証の後・保存の前に、別の保存が公開の 555 から非公開の 777 へ直した。
    await guild_settings.update_settings(db, GUILD, log_channel_id=777)
    draft = setup._draft_from_settings(validated)

    await setup._apply_draft(bot, GUILD, draft, current=validated)

    stored = await guild_settings.get_settings(db, GUILD)
    assert stored.log_channel_id == 777, "検証していない値（555）を書き戻さない"


async def test_update_settings_does_not_restore_a_stale_log_channel(db: Database):
    """検証の後に別の保存がログチャンネルを直したら、古い値で上書きしない（期待値チェック）。"""
    await guild_settings.update_settings(db, GUILD, log_channel_id=555)
    checked = (await guild_settings.get_settings(db, GUILD)).log_channel_id
    # 検証の後・保存の前に、別の保存が非公開の 777 へ直した。
    await guild_settings.update_settings(db, GUILD, log_channel_id=777)

    await guild_settings.update_settings(
        db,
        GUILD,
        log_channel_checked_against=checked,
        log_channel_id=555,
        preset="strict",
    )

    stored = await guild_settings.get_settings(db, GUILD)
    assert stored.log_channel_id == 777, "検証後に直された値を古い値で戻さない"
    assert stored.preset == "strict", "他の項目は保存する"
