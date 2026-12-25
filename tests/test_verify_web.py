"""Web 認証（`mode:web`）と認証待ちの一括承認・却下（Step 3-⑭ 第 1 弾）のテスト。

- `services/verify`: トークンの発行・検証・1 回限りの消費、待ちリクエストの管理
- `cogs/verify`: パネル押下でのリンク発行、`web_complete`、一括承認・却下、確認 Button
- Web: `/verify/<token>` の公開認証ページ（ログイン・本人照合・CSRF・1 回限り）、
  `/guilds/{id}/verify` の認証待ち一覧と一括承認・却下（権限・楽観照合・監査）
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import unquote

import discord
import pytest
from fastapi.testclient import TestClient

from services import bot_bridge
from services import verify as verify_service
from services.database import Database
from web.app import create_app

from .test_verify import (  # noqa: F401
    GUILD,
    MANAGER_GUILD,
    MEMBER_ROLE,
    UNVERIFIED_ROLE,
    FakeGuild,
    FakeMember,
    FakeOAuthWithManager,
    _interaction,
    _post_panel,
    _verify_cog,
    build_guild,
    snapshot,
)
from .test_web import (  # noqa: F401
    GOOD_GUILD,
    MANAGE_GUILD_ONLY,
    FakeOAuth,
    login,
    seeded,
    web_settings,
)

SECRET = "test-session-secret"


def _make_app(path):
    return create_app(settings=web_settings(path.parent), oauth_client=FakeOAuth())


def _form(csrf: str, **overrides) -> dict[str, str]:
    values = {"csrf": csrf}
    values.update({key: str(value) for key, value in overrides.items()})
    return values


async def _seed_verify(path, *, mode: str = "web", enabled: bool = True) -> verify_service.VerifySettings:
    """`seeded` の DB に認証パネル（既定は Web 認証・投稿済み）を入れる。"""
    database = Database(path)
    await database.connect()
    try:
        await verify_service.save_settings(
            database,
            GOOD_GUILD,
            mode=mode,
            verified_role_id=MEMBER_ROLE,
            unverified_role_id=UNVERIFIED_ROLE,
            channel_id=555,
            enabled=enabled,
        )
        await verify_service.set_panel_message(database, GOOD_GUILD, message_id=999, posted_channel_id=555)
        return await verify_service.get_settings(database, GOOD_GUILD)
    finally:
        await database.close()


async def _issue(
    path,
    *,
    user_id: int,
    secret: str = SECRET,
    ttl_seconds: int = 600,
    guild_id: int = GOOD_GUILD,
    now: datetime | None = None,
) -> str:
    database = Database(path)
    await database.connect()
    try:
        settings = await verify_service.get_settings(database, guild_id)
        token, _ = await verify_service.issue_web_request(
            database,
            guild_id,
            user_id,
            settings.version,
            secret,
            ttl_seconds=ttl_seconds,
            now=now,
        )
        return token
    finally:
        await database.close()


async def _latest(path, guild_id: int = GOOD_GUILD) -> str:
    database = Database(path)
    await database.connect()
    try:
        value = await verify_service.latest_requested_at(database, guild_id)
        assert value is not None
        return value
    finally:
        await database.close()


async def _pending_count(path, guild_id: int = GOOD_GUILD) -> int:
    database = Database(path)
    await database.connect()
    try:
        return await verify_service.count_web_requests(database, guild_id)
    finally:
        await database.close()


class AdminMember(FakeMember):
    """管理者（Administrator）権限を持つ偽メンバー（Web 側の再確認用）。"""

    @property
    def guild_permissions(self) -> discord.Permissions:  # type: ignore[override]
        return discord.Permissions(administrator=True)


class PlainMember(FakeMember):
    """管理者ではない偽メンバー。"""

    @property
    def guild_permissions(self) -> discord.Permissions:  # type: ignore[override]
        return discord.Permissions(manage_roles=True)


# --------------------------------------------------------------------------- #
# サービス層: トークンと待ちリクエスト
# --------------------------------------------------------------------------- #
def test_web_mode_is_accepted_and_has_a_default_description():
    assert "web" in verify_service.MODES
    assert verify_service.validate_mode(" WEB ") == "web"
    assert "Web 認証" in verify_service.MODE_LABELS["web"]
    assert "Web 認証ページ" in verify_service.default_description("web")


async def test_web_token_roundtrip_and_one_time_consumption(db):
    settings = await verify_service.save_settings(db, 1, mode="web", verified_role_id=MEMBER_ROLE, enabled=True)
    token, request = await verify_service.issue_web_request(db, 1, 42, settings.version, SECRET)
    claims = verify_service.parse_web_token(token, SECRET)
    assert claims is not None
    assert (claims.guild_id, claims.user_id) == (1, 42)
    assert claims.settings_version == settings.version
    # 検証は消費しない。
    assert await verify_service.validate_web_token(db, token, SECRET) is not None
    assert await verify_service.count_web_requests(db, 1) == 1
    # 消費は 1 回だけ。
    consumed = await verify_service.consume_web_token(db, token, SECRET)
    assert consumed is not None and consumed.user_id == 42
    assert await verify_service.consume_web_token(db, token, SECRET) is None
    assert await verify_service.validate_web_token(db, token, SECRET) is None
    assert await verify_service.count_web_requests(db, 1) == 0
    assert request.token_hash != token


async def test_web_token_is_tamper_resistant_and_secret_bound(db):
    token, _ = await verify_service.issue_web_request(db, 1, 42, "", SECRET)
    head, payload, signature = token.split(".")
    # ペイロードを差し替えても署名が合わない。
    assert verify_service.parse_web_token(f"{head}.{payload[:-2]}AA.{signature}", SECRET) is None
    assert verify_service.parse_web_token(token, "another-secret") is None
    assert verify_service.parse_web_token("v2." + payload + "." + signature, SECRET) is None
    assert verify_service.parse_web_token("not-a-token", SECRET) is None
    assert verify_service.parse_web_token(None, SECRET) is None
    with pytest.raises(ValueError):
        verify_service.make_web_token("", guild_id=1, user_id=42, settings_version="", nonce="n" * 10, expires_epoch=1)


async def test_web_token_expires_after_ttl_and_old_links_are_rejected(db):
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    token, request = await verify_service.issue_web_request(db, 1, 42, "", SECRET, now=now, ttl_seconds=600)
    assert verify_service.request_is_active(request, now=now + timedelta(seconds=599)) is True
    assert verify_service.request_is_active(request, now=now + timedelta(seconds=600)) is False
    later = now + timedelta(seconds=600)
    assert verify_service.parse_web_token(token, SECRET, now=later) is None
    assert await verify_service.validate_web_token(db, token, SECRET, now=later) is None
    assert await verify_service.consume_web_token(db, token, SECRET, now=later) is None


async def test_reissue_replaces_the_previous_link(db):
    first, _ = await verify_service.issue_web_request(db, 1, 42, "", SECRET)
    second, _ = await verify_service.issue_web_request(db, 1, 42, "", SECRET)
    assert await verify_service.validate_web_token(db, first, SECRET) is None
    assert await verify_service.consume_web_token(db, first, SECRET) is None
    assert await verify_service.validate_web_token(db, second, SECRET) is not None
    assert await verify_service.count_web_requests(db, 1) == 1


async def test_requests_list_delete_clear_and_retention(db):
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    await verify_service.issue_web_request(db, 1, 10, "", SECRET, now=now - timedelta(days=40))
    await verify_service.issue_web_request(db, 1, 20, "", SECRET, now=now)
    # 新しい発行のときに 30 日を過ぎた古い行を掃除する。
    await verify_service.issue_web_request(db, 1, 30, "", SECRET, now=now)
    rows = await verify_service.list_web_requests(db, 1, limit=10)
    assert [row.user_id for row in rows] == [20, 30]
    assert await verify_service.count_web_requests(db, 1) == 2
    assert await verify_service.delete_web_request(db, 1, 20) is True
    assert await verify_service.delete_web_request(db, 1, 20) is False
    assert await verify_service.clear_web_requests(db, 1) == 1
    assert await verify_service.count_web_requests(db, 1) == 0


async def test_reserve_release_and_finalize_web_token(db):
    token, _ = await verify_service.issue_web_request(db, 1, 42, "", SECRET)
    now = datetime.now(UTC)
    first = await verify_service.reserve_web_token(db, token, SECRET, now=now)
    assert first is not None and first.token_hash
    # 同時の 2 件目は予約できない（二重に認証させない）。
    assert await verify_service.reserve_web_token(db, token, SECRET, now=now + timedelta(seconds=5)) is None
    # 古い予約は取り直せる（処理中に落ちた場合の回復）。
    reclaimed = await verify_service.reserve_web_token(db, token, SECRET, now=now + timedelta(seconds=61))
    assert reclaimed is not None
    assert await verify_service.release_web_token(db, token) is True
    assert await verify_service.reserve_web_token(db, token, SECRET, now=now + timedelta(seconds=70)) is not None
    assert await verify_service.finalize_web_token(db, token) is True
    assert await verify_service.finalize_web_token(db, token) is False
    assert await verify_service.count_web_requests(db, 1) == 0


# --------------------------------------------------------------------------- #
# Cog: Web 認証のリンク発行・完了・一括承認・却下
# --------------------------------------------------------------------------- #
async def test_web_panel_press_issues_a_link_and_adds_a_pending_request(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="web")
    interaction = _interaction(bot, guild, member, message_id=999)
    await cog.handle_panel_press(interaction)
    assert member.added == []
    call = interaction.response.send_message.calls[0]["kwargs"]
    assert call["ephemeral"] is True
    embed = call["embed"]
    assert "Web 認証のリンクを発行しました" in embed.title
    assert "/verify/v1." in embed.description
    privacy = next(field.value for field in embed.fields if field.name == "プライバシー")
    assert "IP アドレス" in privacy
    assert await verify_service.count_web_requests(bot.db, guild.id) == 1
    # リンクのトークンはリンク発行時と同じ鍵で検証できる。
    url = embed.description.split("\n")[-1].strip()
    token = url.rsplit("/verify/", 1)[1]
    secret = await verify_service.web_token_secret(bot.db, "")
    claims = verify_service.parse_web_token(token, secret)
    assert claims is not None and claims.user_id == member.id


async def test_web_panel_press_refuses_when_the_dashboard_is_disabled(bot):
    cog = _verify_cog(bot)
    bot.settings.web_enabled = False
    try:
        guild = build_guild()
        member = FakeMember(guild, member_id=20)
        guild._members[member.id] = member
        await _post_panel(bot, guild, mode="web")
        interaction = _interaction(bot, guild, member, message_id=999)
        await cog.handle_panel_press(interaction)
    finally:
        del bot.settings.web_enabled
    embed = interaction.response.send_message.calls[0]["kwargs"]["embed"]
    assert "WEB_ENABLED" in embed.description
    assert await verify_service.count_web_requests(bot.db, guild.id) == 0


async def test_web_complete_grants_the_role_and_clears_pending(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    settings = await _post_panel(bot, guild, mode="web", unverified=UNVERIFIED_ROLE)
    token, request = await verify_service.issue_web_request(
        bot.db, guild.id, member.id, settings.version, await verify_service.web_token_secret(bot.db, "")
    )
    assert token
    bot.get_guild = lambda guild_id: guild  # type: ignore[method-assign]
    result = await cog.web_complete(
        guild.id, member.id, expected_version=settings.version, token_hash=request.token_hash
    )
    assert result["ok"] is True and result["status"] == "ok"
    assert [role.id for role in member.added] == [MEMBER_ROLE]
    assert await verify_service.count_web_requests(bot.db, guild.id) == 0


async def test_web_complete_does_not_delete_a_newer_reissued_link(bot):
    """古いトークンでの完了が、処理中に再発行された新しいリンクの待ちを消さない。"""
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    settings = await _post_panel(bot, guild, mode="web")
    secret = await verify_service.web_token_secret(bot.db, "")
    _, old_request = await verify_service.issue_web_request(bot.db, guild.id, member.id, settings.version, secret)
    new_token, _ = await verify_service.issue_web_request(bot.db, guild.id, member.id, settings.version, secret)
    bot.get_guild = lambda guild_id: guild  # type: ignore[method-assign]
    result = await cog.web_complete(
        guild.id, member.id, expected_version=settings.version, token_hash=old_request.token_hash
    )
    assert result["ok"] is True
    assert await verify_service.count_web_requests(bot.db, guild.id) == 1
    assert await verify_service.validate_web_token(bot.db, new_token, secret) is not None


async def test_web_complete_rejects_a_stale_settings_version(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="web")
    bot.get_guild = lambda guild_id: guild  # type: ignore[method-assign]
    result = await cog.web_complete(guild.id, member.id, expected_version="old-version")
    assert result["ok"] is False
    assert "設定が変わり" in (result["message"] or "")
    assert member.added == []


async def test_web_complete_reports_missing_guild_and_member(bot):
    cog = _verify_cog(bot)
    bot.get_guild = lambda guild_id: None  # type: ignore[method-assign]
    missing = await cog.web_complete(1, 2, expected_version="")
    assert missing["ok"] is False and "参加していません" in missing["message"]

    guild = build_guild()
    bot.get_guild = lambda guild_id: guild  # type: ignore[method-assign]
    result = await cog.web_complete(guild.id, 404, expected_version="")
    assert result["ok"] is False and "メンバーが見つかりません" in result["message"]


async def test_perform_bulk_approve_approves_pending_and_skips_bots(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    bot_member = FakeMember(guild, member_id=21, bot=True)
    guild._members[member.id] = member
    guild._members[bot_member.id] = bot_member
    settings = await _post_panel(bot, guild, mode="web", unverified=UNVERIFIED_ROLE)
    secret = await verify_service.web_token_secret(bot.db, "")
    await verify_service.issue_web_request(bot.db, guild.id, member.id, settings.version, secret)
    await verify_service.issue_web_request(bot.db, guild.id, bot_member.id, settings.version, secret)
    result = await cog.perform_bulk_approve(guild, limit=10, expected_count=2)
    assert result["ok"] is True
    assert (result["approved"], result["skipped"], result["failed"]) == (1, 1, 0)
    assert [role.id for role in member.added] == [MEMBER_ROLE]
    assert bot_member.added == []
    assert await verify_service.count_web_requests(bot.db, guild.id) == 0


async def test_perform_bulk_approve_refuses_when_the_count_changed(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    settings = await _post_panel(bot, guild, mode="web")
    await verify_service.issue_web_request(bot.db, guild.id, member.id, settings.version, "secret-x")
    result = await cog.perform_bulk_approve(guild, expected_count=5)
    assert result["ok"] is False
    assert "人数が変わりました" in result["reason"]
    assert member.added == []


async def test_perform_bulk_reject_clears_pending_without_changing_roles(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    settings = await _post_panel(bot, guild, mode="web")
    await verify_service.issue_web_request(bot.db, guild.id, member.id, settings.version, "secret-x")
    result = await cog.perform_bulk_reject(guild, expected_count=1)
    assert result == {"ok": True, "rejected": 1}
    assert await verify_service.count_web_requests(bot.db, guild.id) == 0
    assert member.added == [] and member.removed == []


async def test_web_bulk_actions_require_an_administrator_on_the_bot_side(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    admin = AdminMember(guild, member_id=30)
    plain = PlainMember(guild, member_id=31)
    guild._members[admin.id] = admin
    guild._members[plain.id] = plain
    settings = await _post_panel(bot, guild, mode="web")
    await verify_service.issue_web_request(bot.db, guild.id, 20, settings.version, "secret-x")
    bot.get_guild = lambda guild_id: guild  # type: ignore[method-assign]
    denied = await cog.web_bulk_approve(guild.id, actor_id=plain.id, actor_name="一般")
    assert denied["ok"] is False and "管理者" in denied["reason"]
    assert await verify_service.count_web_requests(bot.db, guild.id) == 1
    rejected = await cog.web_bulk_reject(guild.id, actor_id=plain.id)
    assert rejected["ok"] is False
    allowed = await cog.web_bulk_reject(guild.id, actor_id=admin.id, actor_name="管理者")
    assert allowed == {"ok": True, "rejected": 1}


async def test_bulk_confirm_view_rejects_other_users_and_cancels(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    actor = AdminMember(guild, member_id=30)
    other = PlainMember(guild, member_id=31)
    view = cog._bulk_confirm_view(actor_id=actor.id, action="approve", limit=5, expected_count=1)
    confirm, cancel = view.children

    other_interaction = _interaction(bot, guild, other)
    await confirm.callback(other_interaction)  # type: ignore[union-attr]
    assert "実行した人だけ" in other_interaction.response.send_message.calls[0]["kwargs"]["embed"].description

    cancel_interaction = _interaction(bot, guild, actor)
    cancel_interaction.response.edit_message = _interaction(bot, guild, actor).response.send_message
    await cancel.callback(cancel_interaction)  # type: ignore[union-attr]
    assert "中止" in cancel_interaction.response.edit_message.calls[0]["kwargs"]["embed"].title


async def test_pending_embed_and_pending_names(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    settings = await _post_panel(bot, guild, mode="web")
    await verify_service.issue_web_request(bot.db, guild.id, member.id, settings.version, "secret-x")
    requests = await verify_service.list_web_requests(bot.db, guild.id)
    embed = await cog.pending_embed(guild, requests, total=1)
    text = embed.fields[0].value
    assert "テスター" in text and "リンク有効" in text
    empty = await cog.pending_embed(guild, [], total=0)
    assert "いません" in empty.description
    bot.get_guild = lambda guild_id: guild  # type: ignore[method-assign]
    names = await cog.web_pending_names(guild.id, [str(member.id), "404", "bad"])
    assert names == {"ok": True, "names": {str(member.id): "テスター"}}


# --------------------------------------------------------------------------- #
# Web: 公開の Web 認証ページ
# --------------------------------------------------------------------------- #
def test_verify_web_page_requires_login_and_shows_the_confirm_button(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    token = asyncio.run(_issue(seeded, user_id=1))
    with TestClient(_make_app(seeded)) as client:
        anonymous = client.get(f"/verify/{token}", follow_redirects=False)
        assert anonymous.status_code == 302
        assert "/login" in anonymous.headers["location"]
        login(client)
        page = client.get(f"/verify/{token}")
        assert page.status_code == 200
        assert "認証する" in page.text
        assert "管理サーバー" in page.text
        assert "認証済み" in page.text
        assert "no-store" in page.headers.get("cache-control", "")
        assert token not in page.text


def test_verify_web_submit_grants_once_and_consumes_the_token(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    token = asyncio.run(_issue(seeded, user_id=1))
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {"ok": True, "status": "ok", "granted": True, "message": None}

    bot_bridge.set_action_runner(runner)
    try:
        with TestClient(_make_app(seeded)) as client:
            me = login(client)
            response = client.post(f"/verify/{token}", data=_form(me["csrf"]))
            assert response.status_code == 200
            assert "認証が完了しました" in response.text
            assert [name for name, _ in calls] == ["verify.web_complete"]
            payload = calls[0][1]
            assert payload["guild_id"] == GOOD_GUILD
            assert payload["user_id"] == 1
            assert payload["actor_id"] == "1"
            assert payload["expected_version"]
            # 1 回限り: もう一度は 400。
            again = client.post(f"/verify/{token}", data=_form(me["csrf"]))
            assert again.status_code == 400
            assert "有効期限" in again.text or "無効" in again.text
            assert asyncio.run(_pending_count(seeded)) == 0
    finally:
        bot_bridge.set_action_runner(None)


def test_verify_web_page_rejects_another_account(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    token = asyncio.run(_issue(seeded, user_id=42))
    with TestClient(_make_app(seeded)) as client:
        me = login(client)
        page = client.get(f"/verify/{token}")
        assert page.status_code == 403
        assert "別の Discord アカウント" in page.text
        submitted = client.post(f"/verify/{token}", data=_form(me["csrf"]))
        assert submitted.status_code == 403
        assert asyncio.run(_pending_count(seeded)) == 1


def test_verify_web_page_rejects_invalid_expired_and_stale_links(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    with TestClient(_make_app(seeded)) as client:
        me = login(client)
        invalid = client.get("/verify/v1.broken.signature")
        assert invalid.status_code == 400
        assert "無効" in invalid.text

        expired = asyncio.run(_issue(seeded, user_id=1, ttl_seconds=60))

        # 期限切れの行を直接古い期限にする。
        async def expire() -> None:
            database = Database(seeded)
            await database.connect()
            try:
                await database.write(
                    "UPDATE verify_web_requests SET expires_at = ? WHERE guild_id = ?",
                    ("2000-01-01T00:00:00+00:00", GOOD_GUILD),
                )
            finally:
                await database.close()

        asyncio.run(expire())
        assert client.get(f"/verify/{expired}").status_code == 400

        # 設定が変わったら（世代が変わる）古いリンクは使えない。
        fresh = asyncio.run(_issue(seeded, user_id=1))
        asyncio.run(_seed_verify(seeded))
        stale = client.get(f"/verify/{fresh}")
        assert stale.status_code == 400
        assert "設定が変更された" in stale.text
        assert client.post(f"/verify/{fresh}", data=_form(me["csrf"])).status_code == 400
        assert asyncio.run(_pending_count(seeded)) == 1


def test_verify_web_submit_requires_csrf(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    token = asyncio.run(_issue(seeded, user_id=1))
    with TestClient(_make_app(seeded)) as client:
        login(client)
        response = client.post(f"/verify/{token}", data={"csrf": "wrong"})
        assert response.status_code == 403
        assert asyncio.run(_pending_count(seeded)) == 1


def test_verify_web_submit_refuses_when_the_bot_is_offline(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    token = asyncio.run(_issue(seeded, user_id=1))
    bot_bridge.set_action_runner(None)
    with TestClient(_make_app(seeded)) as client:
        me = login(client)
        response = client.post(f"/verify/{token}", data=_form(me["csrf"]))
        assert response.status_code == 503
        assert "Bot が起動していない" in response.text
        # トークンは消費されずに残る（Bot 起動後に同じリンクで再挑戦できる）。
        assert asyncio.run(_pending_count(seeded)) == 1


def test_verify_web_page_reports_partial_success_and_failure(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    token = asyncio.run(_issue(seeded, user_id=1))

    async def runner(name: str, payload: dict) -> dict:
        return {
            "ok": True,
            "status": "partial",
            "granted": True,
            "message": "未認証ロール `未認証` を外せませんでした。",
        }

    bot_bridge.set_action_runner(runner)
    try:
        with TestClient(_make_app(seeded)) as client:
            me = login(client)
            first = client.post(f"/verify/{token}", data=_form(me["csrf"]))
            assert first.status_code == 200
            assert "未認証ロールを外せませんでした" in first.text
            assert "未認証ロール `未認証`" in first.text
    finally:
        bot_bridge.set_action_runner(None)

    token2 = asyncio.run(_issue(seeded, user_id=1))

    async def failing(name: str, payload: dict) -> dict:
        return {"ok": False, "status": "error", "granted": False, "message": "隔離中のため認証できません。"}

    bot_bridge.set_action_runner(failing)
    try:
        with TestClient(_make_app(seeded)) as client:
            me = login(client)
            second = client.post(f"/verify/{token2}", data=_form(me["csrf"]))
            assert second.status_code == 200
            assert "隔離中のため認証できません。" in second.text
    finally:
        bot_bridge.set_action_runner(None)


# --------------------------------------------------------------------------- #
# Web: 認証パネル画面の認証待ち一覧・一括承認・却下
# --------------------------------------------------------------------------- #
def test_verify_page_lists_pending_and_bulk_approve_calls_the_bot(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    asyncio.run(_issue(seeded, user_id=42))
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        if name == "verify.pending_names":
            return {"ok": True, "names": {"42": "あい"}}
        return {"ok": True, "requested": 1, "approved": 1, "skipped": 0, "failed": 0, "remaining": 0}

    bot_bridge.set_action_runner(runner)
    try:
        with TestClient(_make_app(seeded)) as client:
            me = login(client)
            page = client.get(f"/guilds/{GOOD_GUILD}/verify")
            assert page.status_code == 200
            assert "認証待ち" in page.text
            assert "あい" in page.text
            assert "一括承認" in page.text
            response = client.post(
                f"/guilds/{GOOD_GUILD}/verify/pending/approve",
                data=_form(me["csrf"], expected_count=1, cutoff=asyncio.run(_latest(seeded))),
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "saved=bulk_approved" in response.headers["location"]
            approve_calls = [(name, payload) for name, payload in calls if name == "verify.bulk_approve"]
            assert len(approve_calls) == 1
            payload = approve_calls[0][1]
            assert payload["expected_count"] == 1
            assert payload["cutoff"] == asyncio.run(_latest(seeded))
            assert payload["actor_id"] == "1"
            assert payload["limit"] == 25
            logs = client.get(f"/api/guilds/{GOOD_GUILD}/audit-logs").json()
            assert logs[0]["action"] == "verify.bulk_approve"
    finally:
        bot_bridge.set_action_runner(None)


def test_verify_pending_approve_shows_the_bot_reason_on_failure(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    asyncio.run(_issue(seeded, user_id=42))

    async def runner(name: str, payload: dict) -> dict:
        return {
            "ok": False,
            "reason": "認証待ちの人数が変わりました。画面を再読み込みしてから、もう一度お試しください。",
        }

    bot_bridge.set_action_runner(runner)
    try:
        with TestClient(_make_app(seeded)) as client:
            me = login(client)
            response = client.post(
                f"/guilds/{GOOD_GUILD}/verify/pending/approve",
                data=_form(me["csrf"], expected_count=1, cutoff=asyncio.run(_latest(seeded))),
                follow_redirects=False,
            )
            assert response.status_code == 302
            assert "人数が変わりました" in unquote(response.headers["location"])
    finally:
        bot_bridge.set_action_runner(None)


def test_verify_pending_approve_requires_bot_and_admin(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    asyncio.run(_issue(seeded, user_id=42))
    bot_bridge.set_action_runner(None)
    with TestClient(_make_app(seeded)) as client:
        me = login(client)
        offline = client.post(
            f"/guilds/{GOOD_GUILD}/verify/pending/approve",
            data=_form(me["csrf"], expected_count=1, cutoff=asyncio.run(_latest(seeded))),
            follow_redirects=False,
        )
        assert "Bot が起動していない" in unquote(offline.headers["location"])

    # 「サーバー管理」＋「ロールの管理」だけ（管理者ではない）のギルドは一括処理できない。
    asyncio.run(_seed_verify_for_manager(seeded))
    app = create_app(settings=web_settings(seeded.parent), oauth_client=FakeOAuthWithManager())
    with TestClient(app) as client:
        me = login(client)
        denied = client.post(
            f"/guilds/{MANAGER_GUILD}/verify/pending/approve",
            data=_form(me["csrf"], expected_count=1, cutoff=asyncio.run(_latest(seeded, MANAGER_GUILD))),
            follow_redirects=False,
        )
        assert "管理者（Administrator）権限が必要" in unquote(denied.headers["location"])
        denied_reject = client.post(
            f"/guilds/{MANAGER_GUILD}/verify/pending/reject",
            data=_form(me["csrf"], expected_count=1, cutoff=asyncio.run(_latest(seeded, MANAGER_GUILD))),
            follow_redirects=False,
        )
        assert "管理者（Administrator）権限が必要" in unquote(denied_reject.headers["location"])


async def _seed_verify_for_manager(path) -> None:
    database = Database(path)
    await database.connect()
    try:
        await verify_service.save_settings(
            database,
            MANAGER_GUILD,
            mode="web",
            verified_role_id=MEMBER_ROLE,
            channel_id=556,
            enabled=True,
        )
        await verify_service.set_panel_message(database, MANAGER_GUILD, message_id=777, posted_channel_id=556)
        settings = await verify_service.get_settings(database, MANAGER_GUILD)
        await verify_service.issue_web_request(database, MANAGER_GUILD, 42, settings.version, SECRET)
    finally:
        await database.close()


def test_verify_pending_reject_works_without_the_bot_and_audits(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    asyncio.run(_issue(seeded, user_id=42))
    bot_bridge.set_action_runner(None)
    with TestClient(_make_app(seeded)) as client:
        me = login(client)
        response = client.post(
            f"/guilds/{GOOD_GUILD}/verify/pending/reject",
            data=_form(me["csrf"], expected_count=1, cutoff=asyncio.run(_latest(seeded))),
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=bulk_rejected" in response.headers["location"]
        assert asyncio.run(_pending_count(seeded)) == 0
        logs = client.get(f"/api/guilds/{GOOD_GUILD}/audit-logs").json()
        assert logs[0]["action"] == "verify.bulk_reject"

    # 人数が変わっていたら却下しない（楽観照合）。
    asyncio.run(_issue(seeded, user_id=42))
    with TestClient(_make_app(seeded)) as client:
        me = login(client)
        stale = client.post(
            f"/guilds/{GOOD_GUILD}/verify/pending/reject",
            data=_form(me["csrf"], expected_count=9, cutoff=asyncio.run(_latest(seeded))),
            follow_redirects=False,
        )
        assert "人数が変わりました" in unquote(stale.headers["location"])
        assert asyncio.run(_pending_count(seeded)) == 1


def test_verify_pending_routes_require_csrf(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    asyncio.run(_issue(seeded, user_id=42))
    with TestClient(_make_app(seeded)) as client:
        login(client)
        for path in ("approve", "reject"):
            response = client.post(
                f"/guilds/{GOOD_GUILD}/verify/pending/{path}",
                data={"csrf": "wrong", "expected_count": "1"},
            )
            assert response.status_code == 403
        assert asyncio.run(_pending_count(seeded)) == 1


def test_verify_web_request_table_stores_no_personal_data(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    token = asyncio.run(_issue(seeded, user_id=42))

    async def columns() -> set[str]:
        database = Database(seeded)
        await database.connect()
        try:
            cursor = await database.conn.execute("PRAGMA table_info(verify_web_requests)")
            rows = await cursor.fetchall()
            await cursor.close()
            return {str(row["name"]) for row in rows}
        finally:
            await database.close()

    assert asyncio.run(columns()) == {
        "guild_id",
        "user_id",
        "token_hash",
        "settings_version",
        "requested_at",
        "expires_at",
        "claimed_at",
    }

    async def stored_hash() -> str:
        database = Database(seeded)
        await database.connect()
        try:
            cursor = await database.conn.execute("SELECT token_hash FROM verify_web_requests")
            row = await cursor.fetchone()
            await cursor.close()
            return str(row["token_hash"])
        finally:
            await database.close()

    stored = asyncio.run(stored_hash())
    assert stored and stored != token and token not in stored
    assert token not in str(asyncio.run(_pending_rows(seeded)))


async def _pending_rows(path):
    database = Database(path)
    await database.connect()
    try:
        cursor = await database.conn.execute("SELECT * FROM verify_web_requests")
        rows = await cursor.fetchall()
        await cursor.close()
        return [tuple(row) for row in rows]
    finally:
        await database.close()


def test_verify_web_page_rate_limited(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    with TestClient(_make_app(seeded)) as client:
        login(client)
        # 1 分 30 回の上限を超えると 429。
        statuses = [client.get("/verify/v1.bad.signature", follow_redirects=False).status_code for _ in range(32)]
        assert 429 in statuses


async def test_perform_bulk_approve_skips_requests_from_an_older_settings_version(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    await _post_panel(bot, guild, mode="web")
    await verify_service.issue_web_request(bot.db, guild.id, member.id, "old-version", "secret-x")
    result = await cog.perform_bulk_approve(guild, expected_count=1)
    assert result["ok"] is True
    assert (result["approved"], result["failed"]) == (0, 1)
    assert member.added == []
    assert await verify_service.count_web_requests(bot.db, guild.id) == 1


async def test_perform_bulk_approve_requires_web_mode(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    member = FakeMember(guild, member_id=20)
    guild._members[member.id] = member
    settings = await _post_panel(bot, guild, mode="button")
    await verify_service.issue_web_request(bot.db, guild.id, member.id, settings.version, "secret-x")
    result = await cog.perform_bulk_approve(guild, expected_count=1)
    assert result["ok"] is False
    assert "Web 認証ではありません" in result["reason"]
    assert member.added == []


async def test_perform_bulk_approve_keeps_requests_when_member_lookup_fails_temporarily(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    settings = await _post_panel(bot, guild, mode="web")
    await verify_service.issue_web_request(bot.db, guild.id, 21, settings.version, "secret-x")

    async def failing_fetch(member_id):
        raise discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "temporary")

    guild.fetch_member = failing_fetch  # type: ignore[method-assign]
    result = await cog.perform_bulk_approve(guild, expected_count=1)
    assert result["ok"] is True
    assert (result["approved"], result["skipped"], result["failed"]) == (0, 0, 1)
    # 一時的な取得失敗では待ちを消さない。
    assert await verify_service.count_web_requests(bot.db, guild.id) == 1


async def test_perform_bulk_approve_drops_confirmed_missing_members(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    settings = await _post_panel(bot, guild, mode="web")
    await verify_service.issue_web_request(bot.db, guild.id, 404, settings.version, "secret-x")
    result = await cog.perform_bulk_approve(guild, expected_count=1)
    assert result["ok"] is True
    assert (result["approved"], result["skipped"], result["failed"]) == (0, 1, 0)
    assert await verify_service.count_web_requests(bot.db, guild.id) == 0


async def test_perform_bulk_approve_uses_the_cutoff_and_ignores_newer_requests(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    first = FakeMember(guild, member_id=20)
    second = FakeMember(guild, member_id=21)
    guild._members[first.id] = first
    guild._members[second.id] = second
    settings = await _post_panel(bot, guild, mode="web")
    t0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    await verify_service.issue_web_request(bot.db, guild.id, first.id, settings.version, "secret-x", now=t0)
    cutoff = await verify_service.latest_requested_at(bot.db, guild.id)
    assert cutoff is not None
    await verify_service.issue_web_request(
        bot.db, guild.id, second.id, settings.version, "secret-y", now=t0 + timedelta(seconds=30)
    )
    # 確認後に増えた 1 人は数えない（expected_count=1 のまま実行できる）。
    result = await cog.perform_bulk_approve(guild, limit=10, expected_count=1, cutoff=cutoff)
    assert result["ok"] is True
    assert result["approved"] == 1
    assert result["remaining"] == 1
    assert [role.id for role in first.added] == [MEMBER_ROLE]
    assert second.added == []


async def test_perform_bulk_reject_with_cutoff_keeps_newer_requests(bot):
    cog = _verify_cog(bot)
    guild = build_guild()
    settings = await _post_panel(bot, guild, mode="web")
    t0 = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    await verify_service.issue_web_request(bot.db, guild.id, 20, settings.version, "secret-x", now=t0)
    cutoff = await verify_service.latest_requested_at(bot.db, guild.id)
    assert cutoff is not None
    await verify_service.issue_web_request(
        bot.db, guild.id, 21, settings.version, "secret-y", now=t0 + timedelta(seconds=30)
    )
    result = await cog.perform_bulk_reject(guild, expected_count=1, cutoff=cutoff)
    assert result == {"ok": True, "rejected": 1}
    rows = await verify_service.list_web_requests(bot.db, guild.id)
    assert [row.user_id for row in rows] == [21]


def _seed_pending(path, guild_id: int, user_id: int) -> None:
    async def run() -> None:
        database = Database(path)
        await database.connect()
        try:
            await verify_service.issue_web_request(database, guild_id, user_id, "", SECRET)
        finally:
            await database.close()

    asyncio.run(run())


def test_verify_page_hides_pending_details_without_manage_roles(seeded, snapshot):  # noqa: F811
    _seed_pending(seeded, MANAGE_GUILD_ONLY, 4242)
    with TestClient(_make_app(seeded)) as client:
        login(client)
        page = client.get(f"/guilds/{MANAGE_GUILD_ONLY}/verify")
        assert page.status_code == 200
        assert "認証待ちの一覧を表示するには" in page.text
        assert "4242" not in page.text


def test_verify_web_failed_grant_releases_the_link_for_a_retry(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    token = asyncio.run(_issue(seeded, user_id=1))
    calls = 0

    async def runner(name: str, payload: dict) -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"ok": False, "status": "error", "granted": False, "message": "一時的に認証できませんでした。"}
        return {"ok": True, "status": "ok", "granted": True, "message": None}

    bot_bridge.set_action_runner(runner)
    try:
        with TestClient(_make_app(seeded)) as client:
            me = login(client)
            first = client.post(f"/verify/{token}", data=_form(me["csrf"]))
            assert first.status_code == 200
            assert "一時的に認証できませんでした。" in first.text
            # 失敗してもリンクは消えない（同じトークンで再試行できる）。
            assert asyncio.run(_pending_count(seeded)) == 1
            second = client.post(f"/verify/{token}", data=_form(me["csrf"]))
            assert second.status_code == 200
            assert "認証が完了しました" in second.text
            assert calls == 2
            assert asyncio.run(_pending_count(seeded)) == 0
    finally:
        bot_bridge.set_action_runner(None)


def test_verify_pending_routes_require_cutoff(seeded, snapshot):  # noqa: F811
    asyncio.run(_seed_verify(seeded))
    asyncio.run(_issue(seeded, user_id=42))
    with TestClient(_make_app(seeded)) as client:
        me = login(client)
        for path in ("approve", "reject"):
            response = client.post(
                f"/guilds/{GOOD_GUILD}/verify/pending/{path}",
                data=_form(me["csrf"], expected_count=1),
                follow_redirects=False,
            )
            assert "確認できませんでした" in unquote(response.headers["location"])
        assert asyncio.run(_pending_count(seeded)) == 1
