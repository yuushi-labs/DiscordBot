from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

from discord.ext import commands

from cogs.owner import Owner
from main import RESTART_EXIT_CODE, restart_process
from services.update import InstallResult, PullResult


def _cog(restart: AsyncMock | None = None) -> tuple[Owner, SimpleNamespace]:
    bot = SimpleNamespace(
        db=None,
        restart=restart or AsyncMock(),
        settings=SimpleNamespace(dev_guild_id=None),
    )
    return Owner(bot), bot


def _ctx() -> SimpleNamespace:
    ctx = SimpleNamespace(
        interaction=object(),
        guild=SimpleNamespace(id=100),
        author=SimpleNamespace(id=1),
        reply=AsyncMock(),
        send=AsyncMock(),
        defer=AsyncMock(),
    )
    ctx.bot = SimpleNamespace(db=None)
    return ctx


# --------------------------------------------------------------- restart_process
def test_restart_process_uses_systemd_exit_code():
    exits: list[int] = []
    execs: list[tuple[str, list[str]]] = []
    mode = restart_process(
        env={"INVOCATION_ID": "abc"},
        argv=["main.py"],
        executable="/usr/bin/python3",
        exit_func=exits.append,
        exec_func=lambda program, args: execs.append((program, args)),
    )
    assert mode == "systemd"
    assert exits == [RESTART_EXIT_CODE]
    assert execs == []


def test_restart_process_uses_execv_without_systemd():
    execs: list[tuple[str, list[str]]] = []
    mode = restart_process(
        env={},
        argv=["main.py", "--flag"],
        executable="/usr/bin/python3",
        exit_func=lambda code: None,
        exec_func=lambda program, args: execs.append((program, args)),
    )
    assert mode == "exec"
    assert execs == [("/usr/bin/python3", ["/usr/bin/python3", "main.py", "--flag"])]


def test_restart_process_defaults_to_current_interpreter():
    execs: list[tuple[str, list[str]]] = []
    restart_process(env={}, argv=["main.py"], exec_func=lambda program, args: execs.append((program, args)))
    assert execs[0][0] == sys.executable
    assert execs[0][1][0] == sys.executable


# ----------------------------------------------------------------------- /restart
async def test_restart_command_replies_then_restarts():
    restart = AsyncMock()
    cog, _bot = _cog(restart)
    ctx = _ctx()

    await cog.restart_command.callback(cog, ctx)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert "再起動" in embed.title
    restart.assert_awaited_once()


# ------------------------------------------------------------------------ /update
async def test_update_reports_already_latest_without_restart(monkeypatch):
    restart = AsyncMock()
    cog, _bot = _cog(restart)
    ctx = _ctx()

    async def fake_pull(*args, **kwargs):
        return PullResult(ok=True, already_latest=True, summary="すでに最新です")

    monkeypatch.setattr("cogs.owner.update_service.git_pull", fake_pull)
    await cog.update_command.callback(cog, ctx)

    embed = ctx.send.await_args.kwargs["embed"]
    assert "すでに最新" in embed.title
    restart.assert_not_awaited()


async def test_update_failure_does_not_restart(monkeypatch):
    restart = AsyncMock()
    cog, _bot = _cog(restart)
    ctx = _ctx()

    async def fake_pull(*args, **kwargs):
        return PullResult(
            ok=False,
            already_latest=False,
            summary="ローカルに未コミットの変更があります。",
            detail="error: Your local changes",
        )

    monkeypatch.setattr("cogs.owner.update_service.git_pull", fake_pull)
    await cog.update_command.callback(cog, ctx)

    embed = ctx.send.await_args.kwargs["embed"]
    assert "更新できませんでした" in embed.title
    assert "未コミット" in embed.description
    restart.assert_not_awaited()


async def test_update_without_requirements_restarts(monkeypatch):
    restart = AsyncMock()
    cog, _bot = _cog(restart)
    ctx = _ctx()

    async def fake_pull(*args, **kwargs):
        return PullResult(
            ok=True,
            already_latest=False,
            summary="最新のコードに更新しました（1 ファイル）",
            detail="Updating a1b2c3..d4e5f6\nFast-forward\n cogs/owner.py | 3 ++-",
            changed_files=["cogs/owner.py"],
        )

    monkeypatch.setattr("cogs.owner.update_service.git_pull", fake_pull)
    await cog.update_command.callback(cog, ctx)

    embed = ctx.send.await_args.kwargs["embed"]
    assert "更新しました" in embed.title
    assert any("a1b2c3..d4e5f6" in (field.value or "") for field in embed.fields)
    restart.assert_awaited_once()


async def test_update_with_requirements_installs_then_restarts(monkeypatch):
    restart = AsyncMock()
    cog, _bot = _cog(restart)
    ctx = _ctx()

    async def fake_pull(*args, **kwargs):
        return PullResult(
            ok=True,
            already_latest=False,
            summary="最新のコードに更新しました（2 ファイル）",
            changed_files=["requirements.txt", "cogs/owner.py"],
        )

    async def fake_install(*args, **kwargs):
        return InstallResult(ok=True, summary="依存パッケージを更新しました")

    monkeypatch.setattr("cogs.owner.update_service.git_pull", fake_pull)
    monkeypatch.setattr("cogs.owner.update_service.install_requirements", fake_install)
    await cog.update_command.callback(cog, ctx)

    embed = ctx.send.await_args.kwargs["embed"]
    assert any("依存パッケージを更新しました" in (field.value or "") for field in embed.fields)
    restart.assert_awaited_once()


async def test_update_skips_restart_when_pip_fails(monkeypatch):
    restart = AsyncMock()
    cog, _bot = _cog(restart)
    ctx = _ctx()

    async def fake_pull(*args, **kwargs):
        return PullResult(ok=True, already_latest=False, summary="更新", changed_files=["requirements.txt"])

    async def fake_install(*args, **kwargs):
        return InstallResult(
            ok=False, summary="依存パッケージのインストールに失敗しました（再起動はしません）", detail="ERROR"
        )

    monkeypatch.setattr("cogs.owner.update_service.git_pull", fake_pull)
    monkeypatch.setattr("cogs.owner.update_service.install_requirements", fake_install)
    await cog.update_command.callback(cog, ctx)

    embed = ctx.send.await_args.kwargs["embed"]
    assert "依存パッケージの更新に失敗" in embed.title
    restart.assert_not_awaited()


def test_restart_and_update_are_owner_only_and_hybrid():
    cog, _bot = _cog()
    for name in ("restart_command", "update_command"):
        command = getattr(cog, name)
        assert isinstance(command, commands.HybridCommand), name
        assert any("is_owner" in getattr(check, "__qualname__", "") for check in command.checks), name
