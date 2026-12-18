"""ロールパネル（`/rolepanel`）— ボタン／セレクトでロールを付け外しするパネル。

パネルにはギルド内で一意な専用 ID（Embed 左下の `パネルID: 3`）を付け、`add` / `remove` /
`edit` / `delete` / `repost` はその専用 ID で操作する（従来のメッセージ ID でも解決できる）。
ロールはメンションや ID の手打ちなしで、実行した人だけに見えるロール選択メニューから選べる。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from cogs.ui import (
    _clip,
    bot_db,
    channel_usable_problem,
    error_embed,
    field,
    group_command,
    hybrid_group,
    info_embed,
    parse_role_ids,
    reserved_role_problem,
    role_assign_problem,
    role_channel_overwrite_problem,
    role_hierarchy_problem,
    role_is_dangerous,
    success_embed,
    warning_embed,
)
from services import rolepanel as rolepanel_service
from services.guild_settings import GuildSettings, get_settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from main import DiscordBot

logger = logging.getLogger(__name__)

# 実行した人だけが使う一時的な UI（ロール選択・編集・削除確認）の寿命。
EPHEMERAL_UI_TIMEOUT = 900


@dataclass
class _RefreshLock:
    """パネルごとの更新ロックと、それを使っている（待っている）人の数。"""

    lock: asyncio.Lock = dc_field(default_factory=asyncio.Lock)
    users: int = 0


def can_assign(guild: discord.Guild, role: discord.Role) -> str | None:
    """Bot がそのロールを付け外しできるか。できない理由を返す（問題なければ `None`）。"""
    return role_hierarchy_problem(guild, role)


def panel_embed(panel: rolepanel_service.RolePanel, guild: discord.Guild) -> discord.Embed:
    embed = info_embed(panel.title, panel.description or "下のメニューからロールを選んでください。")
    lines = []
    for role_id in panel.role_ids:
        role = guild.get_role(role_id)
        lines.append(f"• {role.mention if role else f'`{role_id}`（削除済み）'}")
    embed.add_field(
        name="選べるロール",
        value="\n".join(lines) or "設定されたロールがありません。",
        inline=False,
    )
    embed.add_field(
        name="選択モード",
        value="1 つだけ選べます（別のロールを選ぶと切り替わります）"
        if not panel.multiple
        else "複数選べます（もう一度選ぶと外れます）",
        inline=False,
    )
    problems = [
        f"• {reason}"
        for role_id in panel.role_ids
        if (role := guild.get_role(role_id)) and (reason := can_assign(guild, role))
    ]
    if problems:
        field(embed, "⚠️ 設定に問題があります", "\n".join(problems), inline=False)
    # 専用 ID は Embed 左下（footer）に出す。操作はこの番号で行う。
    if panel.short_id:
        embed.set_footer(text=f"パネルID: {panel.short_id}")
    else:
        embed.set_footer(text=f"メッセージ ID: {panel.message_id}")
    return embed


def edit_embed(panel: rolepanel_service.RolePanel, guild: discord.Guild) -> discord.Embed:
    """`/rolepanel edit` の操作メニュー（実行者だけに見える）の Embed。"""
    embed = info_embed(f"パネルを編集 — パネルID: {panel.short_id}", _clip(panel.title, 256))
    embed.add_field(name="説明文", value=_clip(panel.description or "（なし）", 1024), inline=False)
    roles = [role for role_id in panel.role_ids if (role := guild.get_role(role_id)) is not None]
    missing = [role_id for role_id in panel.role_ids if guild.get_role(role_id) is None]
    lines = [f"• {role.mention}" for role in roles]
    lines.extend(f"• `{role_id}`（削除済み）" for role_id in missing)
    embed.add_field(name="対象ロール", value=_clip("\n".join(lines) or "なし", 1024), inline=False)
    embed.add_field(
        name="選択モード",
        value="`single`（1 つだけ）" if not panel.multiple else "`multi`（複数可）",
        inline=False,
    )
    embed.set_footer(text="下のメニューで編集できます。変更はすぐパネルに反映されます。")
    return embed


def role_setup_problems(
    guild: discord.Guild,
    roles: list[discord.Role],
    *,
    actor: discord.abc.User | discord.Member | None,
    settings: GuildSettings,
    allow_dangerous: bool = False,
) -> list[str]:
    """ロールを配布対象にできるか（階層・危険権限・予約ロール・チャンネル上書き）をまとめて検証する。

    `RoleSelect` で選んだあと、確定（作成ボタン・保存）を押すまでにロールの権限が
    変わることがあるため、保存の直前にもう一度この関数を通す。
    """
    problems: list[str] = []
    for role in roles:
        reason = role_assign_problem(guild, role, actor=actor, allow_dangerous=allow_dangerous)
        if reason is None:
            reason = reserved_role_problem(role, settings)
        if reason is not None:
            problems.append(f"{role.mention}: {reason}")
    return problems


def role_picker_problems(
    guild: discord.Guild,
    role_ids: list[int],
    *,
    actor: discord.abc.User | discord.Member | None,
    settings: GuildSettings,
) -> list[str]:
    """ロール ID の一覧（選択メニュー・編集メニューの値）を、最新の状態で検証する。"""
    problems: list[str] = []
    roles: list[discord.Role] = []
    for role_id in role_ids:
        role = guild.get_role(int(role_id))
        if role is None:
            problems.append(f"`{role_id}`: ロールが削除された可能性があります。")
            continue
        roles.append(role)
    problems.extend(role_setup_problems(guild, roles, actor=actor, settings=settings))
    return problems


def _selected_values(interaction: discord.Interaction) -> list[str]:
    """セレクトで選ばれた値を取り出す（`interaction.data` は型が広いので辞書にしてから読む）。"""
    raw = interaction.data
    data: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    values = data.get("values")
    return [str(value) for value in values] if isinstance(values, list) else []


async def _respond_ephemeral(
    interaction: discord.Interaction,
    embed: discord.Embed,
    *,
    view: discord.ui.View | None = None,
) -> None:
    """実行した人だけのメッセージを、状態に応じて更新する（返信済み・保留中でも落ちない）。"""
    if interaction.response.is_done():
        try:
            await interaction.edit_original_response(embed=embed, view=view)
            return
        except discord.HTTPException:
            logger.warning("実行した人だけのメッセージを更新できませんでした", exc_info=True)
        extra: dict[str, Any] = {"view": view} if view is not None else {}
        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
            **extra,
        )
        return
    await interaction.response.edit_message(embed=embed, view=view)


async def resolve_actor(guild: discord.Guild, user: discord.abc.User | discord.Member | None) -> discord.Member | None:
    """操作する人の「今の」ギルドメンバーを返す（取れなければ `None` ＝ fail-closed）。

    Interaction の `user` / `Context.author` は受信時の写しで、待っている間に外されたロールが
    反映されない。権限判定は必ずギルドの最新メンバーで行う（キャッシュに無ければ API で取る）。
    """
    user_id = getattr(user, "id", 0)
    if not user_id:
        return None
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException:
        return None


def can_manage_roles(member: discord.abc.User | discord.Member | None) -> bool:
    """その人が今も「ロールの管理」権限を持つか（コマンド実行時のチェックは古くなるため再確認する）。"""
    if not isinstance(member, discord.Member):
        return False
    return bool(member.guild_permissions.administrator or member.guild_permissions.manage_roles)


def channel_access_problem(channel: object, member: discord.abc.User | discord.Member | None) -> str | None:
    """その人がチャンネルを見られるか（見られない理由を返す）。"""
    if not isinstance(member, discord.Member) or not isinstance(channel, discord.TextChannel):
        return "この操作はサーバー内のテキストチャンネルでのみ行えます。"
    if not channel.permissions_for(member).view_channel:
        return f"{channel.mention} を見る権限がありません。"
    return None


def panel_access_problem(guild: discord.Guild, panel: rolepanel_service.RolePanel, member) -> str | None:
    """パネルの元チャンネルを見られるか。

    チャンネルが既に無い場合は「誰にも見えないパネル」なので、整理（削除・再投稿）できるよう
    管理権限だけで許可する。見られるチャンネルなのに閲覧権限が無い場合は、タイトルや説明文を
    見せない・コピーさせない・削除させないため拒否する。
    """
    channel = guild.get_channel(panel.channel_id)
    if channel is None:
        return None
    return channel_access_problem(channel, member)


async def send_failure_notice(interaction: discord.Interaction, embed: discord.Embed) -> None:
    """失敗を実行者だけに伝える（まだ応答していない Interaction でも送れるようにする）。"""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await interaction.response.send_message(
                embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
    except discord.HTTPException:
        logger.warning("失敗の通知を送れませんでした", exc_info=True)


async def ensure_panel_manager(interaction: discord.Interaction, owner_id: int) -> bool:
    """管理メニューを押した人が、開始した本人で、今も「ロールの管理」権限を持つか。"""
    if interaction.user.id != owner_id:
        await interaction.response.send_message(
            embed=error_embed("操作できません", "このメニューは実行した人だけが使えます。"),
            ephemeral=True,
        )
        return False
    if not can_manage_roles(interaction.user):
        await interaction.response.send_message(
            embed=error_embed(
                "操作できません",
                "「ロールの管理」権限がなくなったため、この操作は実行できません。権限を確認してください。",
            ),
            ephemeral=True,
        )
        return False
    return True


class RolePanelView(discord.ui.View):
    """ロールパネルの永続 View（`cog_load()` で登録する）。"""

    def __init__(
        self,
        panel: rolepanel_service.RolePanel | None = None,
        guild: discord.Guild | None = None,
        refresh=None,
    ) -> None:
        super().__init__(timeout=None)
        self.panel = panel
        # 管理側の更新と同じロック・最新行の読み直しを通すためのコールバック（Cog が渡す）。
        self.refresh = refresh

        options: list[discord.SelectOption] = []
        if panel is not None:
            for role_id in panel.role_ids:
                role = guild.get_role(role_id) if guild is not None else None
                label = role.name if role is not None else f"ロール {role_id}"
                options.append(discord.SelectOption(label=label[:100], value=str(role_id)))
        if not options:
            options = [discord.SelectOption(label="パネル未設定", value="none")]

        select: discord.ui.Select[discord.ui.View] = discord.ui.Select(
            placeholder="ロールを選択",
            custom_id="rolepanel:select",
            min_values=1,
            max_values=max(1, min(len(panel.role_ids), 25)) if panel and panel.multiple else 1,
            options=options,
        )
        select.callback = self.toggle_role  # type: ignore[method-assign]
        self.add_item(select)

        refresh = discord.ui.Button(
            label="表示を更新",
            style=discord.ButtonStyle.secondary,
            emoji="🔄",
            custom_id="rolepanel:refresh",
            row=1,
        )
        refresh.callback = self.refresh_panel
        self.add_item(refresh)

        check: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="所持ロール確認",
            style=discord.ButtonStyle.primary,
            emoji="📋",
            custom_id="rolepanel:check",
            row=1,
        )
        check.callback = self.check_roles  # type: ignore[method-assign]
        self.add_item(check)

    async def toggle_role(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このパネルはサーバー内でのみ使えます。"),
                ephemeral=True,
            )
            return
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        selected: list[int] = []
        for raw in _selected_values(interaction):
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value not in selected:
                selected.append(value)
        if not selected:
            await interaction.response.send_message(embed=error_embed("ロールを特定できません"), ephemeral=True)
            return
        if interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "パネルのメッセージを特定できませんでした。"), ephemeral=True
            )
            return
        panel = await rolepanel_service.get_panel(bot_db(interaction), interaction.message.id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/rolepanel create` で作り直してください。"),
                ephemeral=True,
            )
            return
        plan = rolepanel_service.plan_toggle(
            [role.id for role in interaction.user.roles],
            panel.role_ids,
            selected,
            multiple=panel.multiple,
        )
        if plan.empty and not plan.ignored:
            await interaction.response.send_message(
                embed=error_embed("このロールは選べません", "パネルの設定が更新された可能性があります。"),
                ephemeral=True,
            )
            return

        add_roles: list[discord.Role] = []
        remove_roles: list[discord.Role] = []
        problems: list[str] = []
        # パネル作成後に admin/exempt/quarantine へ指定されたロールは配らない（付与直前の再検証）。
        settings = await get_settings(interaction.client.db, interaction.guild.id)  # type: ignore[attr-defined]
        for role_id in plan.add:
            role = interaction.guild.get_role(role_id)
            if role is None:
                problems.append(f"`{role_id}`: ロールが削除された可能性があります。")
                continue
            reason = can_assign(interaction.guild, role)
            if reason is not None or (reason := reserved_role_problem(role, settings)):
                problems.append(f"{role.mention}: {reason}")
            elif role_is_dangerous(role):
                # パネル作成後に権限が付いた・古い設定が残っている場合の最終防衛。
                problems.append(f"{role.mention}: 危険な権限を持つため、このパネルからは付与できません。")
            elif overwrite_problem := role_channel_overwrite_problem(interaction.guild, role):
                # ロール全体の権限が安全でも、チャンネル上書きで非公開チャンネルを
                # 覗ける・チャンネル内でメッセージを消せるロールは配らない。
                problems.append(f"{role.mention}: {overwrite_problem}")
            else:
                add_roles.append(role)
        for role_id in plan.remove:
            role = interaction.guild.get_role(role_id)
            if role is None:
                continue
            # 単一選択で他のロールを外す場合は、外せないロールを黙って残す。
            if can_assign(interaction.guild, role) is not None:
                continue
            remove_roles.append(role)
        for role_id in plan.ignored:
            problems.append(f"`{role_id}`: このパネルでは選べないロールです。")

        if not panel.multiple:
            # 単一選択の切り替えは、付与と解除の両方ができる場合だけ実行する
            # （付与できないのに古いロールだけ外れる状態を防ぐ）。
            missing_targets = [
                role_id
                for role_id in plan.remove
                if (role := interaction.guild.get_role(role_id)) is not None
                and can_assign(interaction.guild, role) is not None
            ]
            if problems or missing_targets:
                embed = error_embed(
                    "ロールを切り替えられません",
                    "\n".join(problems)
                    or "選択中のロールを外せないため、切り替えを中止しました（Bot の権限やロールの位置を確認してください）。",
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

        if not add_roles and not remove_roles:
            embed = error_embed("ロールを変更できません", "\n".join(problems) or "Bot の権限を確認してください。")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        member = interaction.user
        # ロール操作は複数回の API 呼び出しになるため、先に応答を保留する。
        await interaction.response.defer(ephemeral=True)
        added_ok: list[discord.Role] = []
        try:
            # 付与は 1 つずつ行い、途中で失敗しても成功済みのロールだけを巻き戻せるようにする。
            for role in add_roles:
                await member.add_roles(role, reason="ロールパネル")
                added_ok.append(role)
            if remove_roles:
                await member.remove_roles(*remove_roles, reason="ロールパネル")
        except discord.Forbidden:
            if added_ok:
                # 付与だけ成功した場合は、単一選択の状態へ戻す（両方持ったままにしない）。
                try:
                    await member.remove_roles(*added_ok, reason="ロールパネル（切り替え失敗の巻き戻し）")
                except discord.HTTPException:
                    logger.warning("ロールパネルの巻き戻しに失敗しました user=%s", member.id)
            await interaction.followup.send(
                embed=error_embed("ロールを変更できません", "Bot の権限やロールの位置を確認してください。"),
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            logger.exception("ロールパネルでロール変更に失敗しました")
            if added_ok:
                # 付与だけ成功した可能性があるため、記録済みのロールを巻き戻す。
                try:
                    await member.remove_roles(*added_ok, reason="ロールパネル（切り替え失敗の巻き戻し）")
                except discord.HTTPException:
                    logger.warning("ロールパネルの巻き戻しに失敗しました user=%s", member.id)
            await interaction.followup.send(
                embed=error_embed("ロールを変更できません", "時間をおいて再試行してください。"),
                ephemeral=True,
            )
            return

        lines: list[str] = []
        if add_roles:
            lines.append("**付けたロール**\n" + "\n".join(f"✅ {role.mention}" for role in add_roles))
        if remove_roles:
            lines.append("**外したロール**\n" + "\n".join(f"🗑️ {role.mention}" for role in remove_roles))
        embed = success_embed("ロールを変更しました", "\n".join(lines))
        if problems:
            field(embed, "⚠️ 変更できなかったロール", _clip("\n".join(problems), 1000), inline=False)
        if not panel.multiple:
            embed.set_footer(text="1 つだけ選べるパネルです。別のロールを選ぶと切り替わります。")
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def check_roles(self, interaction: discord.Interaction) -> None:
        """押した人がこのパネルから今どれを持っているかをエフェメラル表示する。"""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このパネルはサーバー内でのみ使えます。"), ephemeral=True
            )
            return
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        if interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "パネルのメッセージを特定できませんでした。"), ephemeral=True
            )
            return
        panel = await rolepanel_service.get_panel(bot_db(interaction), interaction.message.id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/rolepanel create` で作り直してください。"),
                ephemeral=True,
            )
            return
        held = {role.id for role in interaction.user.roles}
        owned = [
            role for role_id in panel.role_ids if (role := interaction.guild.get_role(role_id)) and role.id in held
        ]
        missing = [
            role for role_id in panel.role_ids if (role := interaction.guild.get_role(role_id)) and role.id not in held
        ]
        embed = info_embed(
            "📋 あなたの所持ロール",
            f"このパネルで選べるロールのうち、今持っているものです（{len(owned)} / {len(panel.role_ids)}）。",
        )
        embed.add_field(
            name="持っているロール",
            value="\n".join(f"✅ {role.mention}" for role in owned) or "なし",
            inline=False,
        )
        embed.add_field(
            name="まだ持っていないロール",
            value="\n".join(f"▫️ {role.mention}" for role in missing) or "なし（すべて所持）",
            inline=False,
        )
        embed.set_footer(
            text="1 つだけ選べるパネルでは、別のロールを選ぶと今のロールが外れます。"
            if not panel.multiple
            else "複数選択のパネルです。"
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def refresh_panel(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このパネルはサーバー内でのみ使えます。"), ephemeral=True
            )
            return
        if interaction.message is None:
            await interaction.response.send_message(
                embed=error_embed("操作できません", "パネルのメッセージを特定できませんでした。"), ephemeral=True
            )
            return
        panel = await rolepanel_service.get_panel(bot_db(interaction), interaction.message.id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/rolepanel create` で作り直してください。"),
                ephemeral=True,
            )
            return
        if self.refresh is None:
            await interaction.response.edit_message(
                embed=panel_embed(panel, interaction.guild), view=RolePanelView(panel, interaction.guild)
            )
            return
        # 管理側の更新と同じロックで、最新の行を読み直してから描画する
        # （古い表示が、あとから新しい表示を上書きしない）。
        await interaction.response.defer()
        if not await self.refresh(interaction.guild, panel):
            await interaction.followup.send(
                embed=error_embed("表示を更新できません", "時間をおいて、もう一度押してください。"),
                ephemeral=True,
            )


class PanelTextModal(discord.ui.Modal):
    """パネルのタイトル・説明文を編集する Modal（`/rolepanel edit` から開く）。"""

    def __init__(
        self,
        guild: discord.Guild,
        panel: rolepanel_service.RolePanel,
        *,
        save,
    ) -> None:
        super().__init__(title="パネルのタイトルと説明文を編集", timeout=EPHEMERAL_UI_TIMEOUT)
        self.guild = guild
        self.save = save
        # 開いた時点の値。変わっていない項目は送らない（他の人の同時編集を上書きしない）。
        self.original_title = panel.title
        self.original_description = panel.description
        self.title_input: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="タイトル",
            default=panel.title,
            max_length=rolepanel_service.MAX_TITLE,
            required=True,
        )
        self.description_input: discord.ui.TextInput[discord.ui.View] = discord.ui.TextInput(
            label="説明文（空にすると既定の案内文になります）",
            default=panel.description,
            style=discord.TextStyle.paragraph,
            max_length=rolepanel_service.MAX_DESCRIPTION,
            required=False,
        )
        self.add_item(self.title_input)
        self.add_item(self.description_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            title_text = str(self.title_input.value or "")
            description_text = str(self.description_input.value or "")
            # 変えた項目だけを保存する（変えていない説明文で、他の人の変更を巻き戻さない）。
            title = None if title_text.strip() == self.original_title else rolepanel_service.clean_title(title_text)
            description = (
                None
                if description_text.strip() == self.original_description
                else rolepanel_service.clean_description(description_text)
            )
        except ValueError as error:
            await interaction.response.send_message(embed=error_embed("保存できません", str(error)), ephemeral=True)
            return
        if title is None and description is None:
            await interaction.response.send_message(
                embed=info_embed("変更はありません", "タイトルも説明文も変わっていません。"), ephemeral=True
            )
            return
        await self.save(interaction, title=title, description=description)


async def panel_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """`panel_id` の候補（`{専用ID}: {タイトル}`）を返す。

    オートコンプリートはコマンドの権限チェックを通らないため、ここでも
    「ロールの管理」権限と、パネルの元チャンネルの閲覧権限を確認する。
    """
    guild = interaction.guild
    db = getattr(interaction.client, "db", None)
    if guild is None or db is None:
        return []
    if not can_manage_roles(interaction.user):
        return []
    choices: list[app_commands.Choice[str]] = []
    after_short_id = 0
    page_size = 50
    try:
        # 先に件数で切らず、検索してから閲覧できるものだけを 25 件集める。
        # 閲覧できないパネルばかりのページでも、次のページへ進んで候補を探す。
        while len(choices) < 25:
            page = await rolepanel_service.search_panels(
                db, guild.id, current, limit=page_size, after_short_id=after_short_id
            )
            if not page:
                break
            after_short_id = max(panel.short_id for panel in page)
            for panel in page:
                if panel_access_problem(guild, panel, interaction.user) is not None:
                    continue
                choices.append(
                    app_commands.Choice(name=_clip(f"{panel.short_id}: {panel.title}", 100), value=str(panel.short_id))
                )
                if len(choices) >= 25:
                    break
            if len(page) < page_size:
                break
    except Exception:  # noqa: BLE001 - 候補が出ないだけでコマンド自体は動かす
        logger.exception("ロールパネルの候補を取得できませんでした guild=%s", getattr(guild, "id", None))
        return []
    return choices


class RolePanel(commands.Cog):
    def __init__(self, bot: DiscordBot) -> None:
        self.bot = bot
        # パネルごとのメッセージ更新を直列化し、古い表示があとから上書きしないようにする。
        self._refresh_locks: dict[tuple[int, int], _RefreshLock] = {}

    async def cog_load(self) -> None:
        self.bot.add_view(RolePanelView(refresh=self._refresh_message))

    def panel_view(
        self, panel: rolepanel_service.RolePanel | None = None, guild: discord.Guild | None = None
    ) -> RolePanelView:
        """この Cog の直列化された更新処理を渡したパネル View を作る。"""
        return RolePanelView(panel, guild, refresh=self._refresh_message)

    async def cog_unload(self) -> None:
        # 登録済みの永続 View は discord.py 側で再利用される。追加の後始末は不要。
        return None

    @hybrid_group(
        name="rolepanel",
        description="ボタン／セレクトでロールを付け外しできるパネルを管理します。",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def rolepanel(self, ctx: commands.Context) -> None:
        await ctx.reply(
            embed=info_embed(
                "ロールパネルの使い方",
                "`/rolepanel create` でパネルを作成します（ロールを省略すると選択メニューが出ます）。\n"
                "パネルには専用 ID（Embed 左下の `パネルID: 3`）が付き、`/rolepanel add`・`remove`・"
                "`edit`・`delete`・`repost` はこの ID で操作できます。`/rolepanel list` で一覧を確認できます。",
            ),
            mention_author=False,
        )

    # ------------------------------------------------------------------ #
    # 作成
    # ------------------------------------------------------------------ #
    @group_command(rolepanel, name="create", description="ロールパネルを投稿します。")
    @app_commands.describe(
        title="パネルのタイトル",
        roles="付与するロール（メンション・ID・ロール名をカンマかスペース区切り）。省略すると選択メニューを表示します",
        description="パネルの説明文（任意）",
        mode="single は 1 つだけ、multi は複数選択できます",
        channel="投稿先のチャンネル（省略すると実行したチャンネル）",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="single（1 つだけ）", value="single"),
            app_commands.Choice(name="multi（複数可）", value="multi"),
        ]
    )
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def create(
        self,
        ctx: commands.Context,
        title: str,
        roles: str | None = None,
        description: str | None = None,
        mode: str = "multi",
        channel: discord.TextChannel | None = None,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            title = rolepanel_service.clean_title(title)
            description = rolepanel_service.clean_description(description)
            mode = rolepanel_service.validate_mode(mode)
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return

        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("投稿できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author):
            await ctx.reply(embed=error_embed("投稿できません", problem), mention_author=False)
            return
        if problem := channel_usable_problem(target, guild.me):
            await ctx.reply(
                embed=error_embed("投稿できません", f"Bot がこのチャンネルに投稿できません。\n{problem}"),
                mention_author=False,
            )
            return

        if roles is None:
            await self._show_role_picker(ctx, title=title, description=description or "", mode=mode, channel=target)
            return

        resolved, missing = parse_role_ids(roles, guild)
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        if not resolved:
            await ctx.reply(
                embed=error_embed("ロールを指定してください", "対象ロールを 1 つ以上指定してください。"),
                mention_author=False,
            )
            return
        try:
            rolepanel_service.normalize_role_ids([role.id for role in resolved])
        except ValueError as error:
            await ctx.reply(embed=error_embed("設定を確認してください", str(error)), mention_author=False)
            return
        settings = await get_settings(self.bot.db, guild.id)
        problems = role_setup_problems(guild, resolved, actor=ctx.author, settings=settings)
        if problems:
            await ctx.reply(
                embed=error_embed(
                    "作成できません",
                    "次のロールはこのパネルに設定できません（Bot かあなたの階層不足・危険な権限・予約ロール）。\n"
                    + _clip("\n".join(problems), 1000),
                ),
                mention_author=False,
            )
            return

        panel, problem = await self._publish_panel(
            guild,
            target,
            title=title,
            description=description,
            mode=mode,
            role_ids=[role.id for role in resolved],
        )
        if panel is None:
            await ctx.reply(
                embed=error_embed("作成できません", problem or "パネルを作成できませんでした。"),
                mention_author=False,
            )
            return
        await ctx.reply(
            embed=success_embed(
                "ロールパネルを作成しました",
                f"{target.mention} に投稿しました（パネルID: `{panel.short_id}` / メッセージ ID: `{panel.message_id}`）。\n"
                f"`/rolepanel add {panel.short_id}` のように専用IDで操作できます。",
            ),
            mention_author=False,
        )

    async def _show_role_picker(
        self,
        ctx: commands.Context,
        *,
        title: str,
        description: str,
        mode: str,
        channel: discord.TextChannel,
    ) -> None:
        """ロールを省略した `create` で、実行した人だけに見えるロール選択メニューを出す。"""
        if ctx.interaction is None:
            await ctx.reply(
                embed=error_embed(
                    "ロールを指定してください",
                    "ロールの選択メニューはスラッシュコマンド（`/rolepanel create`）で使えます。\n"
                    "`.!rolepanel create タイトル @ロール` のように、ロールをメンションで指定することもできます。",
                ),
                mention_author=False,
            )
            return
        if ctx.guild is None:
            return
        view = self._build_create_view(
            guild=ctx.guild,
            channel=channel,
            title=title,
            description=description,
            mode=mode,
            owner_id=ctx.author.id,
        )
        embed = info_embed(
            f"ロールを選択 — {title}", "このパネルに出すロールを選んでから「このロールで作成」を押してください。"
        )
        embed.add_field(name="選択モード", value="1 つだけ" if mode == "single" else "複数可", inline=False)
        embed.add_field(name="投稿先", value=channel.mention, inline=False)
        embed.set_footer(text="このメニューは実行した人だけに見えます。")
        await ctx.interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    def _build_create_view(
        self,
        *,
        guild: discord.Guild,
        channel: discord.TextChannel,
        title: str,
        description: str,
        mode: str,
        owner_id: int,
    ) -> discord.ui.View:
        """`create` のロール選択メニューを組み立てる（永続化しない・実行者だけが操作できる）。"""
        state: dict[str, object] = {"role_ids": [], "submitted": False, "published": False}
        view = discord.ui.View(timeout=EPHEMERAL_UI_TIMEOUT)

        select: discord.ui.RoleSelect[discord.ui.View] = discord.ui.RoleSelect(
            placeholder="パネルに出すロールを選択（最大 25 個）",
            min_values=1,
            max_values=rolepanel_service.MAX_ROLES,
            row=0,
        )

        async def on_select(interaction: discord.Interaction) -> None:
            if not await ensure_panel_manager(interaction, owner_id):
                return
            state["role_ids"] = [int(value) for value in _selected_values(interaction) if value.isdecimal()]
            # 選んだだけでは何も作らない（「このロールで作成」で確定する）。
            await interaction.response.defer()

        select.callback = on_select  # type: ignore[method-assign]
        view.add_item(select)

        confirm: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="このロールで作成", style=discord.ButtonStyle.primary, emoji="✅", row=1
        )

        async def on_confirm(interaction: discord.Interaction) -> None:
            # 連打で 2 つ投稿しないよう、await の前に確保する（失敗時に戻す）。
            if state["published"]:
                await interaction.response.send_message(
                    embed=info_embed("作成済みです", "パネルは作成済みです。`/rolepanel list` で確認できます。"),
                    ephemeral=True,
                )
                return
            if state["submitted"]:
                await interaction.response.send_message(
                    embed=info_embed("作成中です", "少し待ってから、もう一度確認してください。"), ephemeral=True
                )
                return
            if not await ensure_panel_manager(interaction, owner_id):
                return
            state["submitted"] = True
            try:
                await confirm_once(interaction)
            except Exception:
                logger.exception("ロールパネルの作成中に想定外の失敗をしました")
                if state["published"]:
                    # 投稿は終わっている。再試行させず、結果だけ伝える（通知が失敗してもガードは維持）。
                    await send_failure_notice(
                        interaction,
                        info_embed(
                            "作成しました",
                            "パネルは作成済みです。結果の表示だけ失敗しました。`/rolepanel list` で確認できます。",
                        ),
                    )
                    return
                state["submitted"] = False
                await send_failure_notice(
                    interaction, error_embed("作成できません", "時間をおいて、もう一度お試しください。")
                )

        async def confirm_once(interaction: discord.Interaction) -> None:
            # メニューを開いたときのギルドは、再接続（READY）で作り直されると古い写しになる。
            # 確定は Interaction 側の最新ギルドで行い、同じギルドでなければ拒否する。
            current_guild = interaction.guild
            if current_guild is None or current_guild.id != guild.id:
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed(
                        "作成できません", "サーバーの情報を取得できませんでした。もう一度お試しください。"
                    ),
                    ephemeral=True,
                )
                return
            raw_role_ids = state["role_ids"]
            role_ids = [int(role_id) for role_id in raw_role_ids] if isinstance(raw_role_ids, list) else []
            if not role_ids:
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed(
                        "ロールを選んでください",
                        "選択メニューから 1 つ以上選んでから「このロールで作成」を押してください。",
                    ),
                    ephemeral=True,
                )
                return
            # セレクトを表示したあとにロールの権限・設定が変わり得るため、確定時に最新状態で再検証する。
            settings = await get_settings(self.bot.db, current_guild.id)
            problems = role_picker_problems(current_guild, role_ids, actor=interaction.user, settings=settings)
            if problems:
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed(
                        "作成できません",
                        "選んだロールのいずれかが、選択したあとに条件を外れました。\n"
                        + _clip("\n".join(problems), 1000),
                    ),
                    ephemeral=True,
                )
                return
            # 表示したあとに投稿先の権限も変わり得るため、投稿の直前にもう一度確認する。
            # ギルドの再同期などでチャンネルは作り直されることがあるので、ID から取り直す。
            current_channel = current_guild.get_channel(channel.id)
            if not isinstance(current_channel, discord.TextChannel):
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed("作成できません", "投稿先のチャンネルが見つかりません。"),
                    ephemeral=True,
                )
                return
            for target_member, label in ((interaction.user, "あなた"), (current_guild.me, "Bot")):
                if target_member is None:
                    continue
                if problem := channel_usable_problem(current_channel, target_member):
                    state["submitted"] = False
                    await interaction.response.send_message(
                        embed=error_embed(
                            "作成できません",
                            f"{label}が {current_channel.mention} に投稿できません。\n{problem}",
                        ),
                        ephemeral=True,
                    )
                    return
            await interaction.response.defer(ephemeral=True)
            panel, problem = await self._publish_panel(
                current_guild,
                current_channel,
                title=title,
                description=description,
                mode=mode,
                role_ids=role_ids,
            )
            if panel is None:
                # 投稿できなかったときはやり直せるよう、連打防止の確保を戻す。
                state["submitted"] = False
                await _respond_ephemeral(
                    interaction, error_embed("作成できません", problem or "パネルを作成できませんでした。")
                )
                return
            state["published"] = True
            await _respond_ephemeral(
                interaction,
                success_embed(
                    "ロールパネルを作成しました",
                    f"{channel.mention} に投稿しました（パネルID: `{panel.short_id}` / メッセージ ID: `{panel.message_id}`）。",
                ),
            )

        confirm.callback = on_confirm  # type: ignore[method-assign]
        view.add_item(confirm)
        return view

    async def _publish_panel(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        *,
        title: str,
        description: str,
        mode: str,
        role_ids: list[int],
    ) -> tuple[rolepanel_service.RolePanel | None, str | None]:
        """パネルをチャンネルに投稿し、DB に登録して永続 View を付ける。

        戻り値は `(パネル, 失敗理由)`。途中で失敗したら投稿したメッセージは残さない。
        """
        roles = [role for role_id in role_ids if (role := guild.get_role(role_id)) is not None]
        embed = info_embed(title, description or "下のメニューからロールを選んでください。")
        field(embed, "選べるロール", "\n".join(f"• {role.mention}" for role in roles) or "なし", inline=False)
        field(embed, "選択モード", "1 つだけ選べます" if mode == "single" else "複数選べます", inline=False)
        try:
            message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("ロールパネルの投稿に失敗しました channel=%s", channel.id)
            return None, "パネルを投稿できませんでした（Bot の権限を確認してください）。"

        try:
            panel = await rolepanel_service.create_panel(
                self.bot.db,
                message_id=message.id,
                guild_id=guild.id,
                channel_id=channel.id,
                title=title,
                description=description,
                mode=mode,
                role_ids=role_ids,
            )
        except ValueError as error:
            # 予約ロールとの重なりなど、設定そのものの問題はそのまま伝える。
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
            return None, str(error)
        except Exception:
            # 登録できなかったパネルを残さない（ボタンを押しても «パネルが見つかりません» になるため）。
            logger.exception("ロールパネルの登録に失敗しました: %s", message.id)
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
            return None, "パネルの登録に失敗しました。もう一度お試しください。"

        try:
            await message.edit(embed=panel_embed(panel, guild), view=self.panel_view(panel, guild))
        except discord.HTTPException:
            # ボタン無しのパネルを残さない（押しても何も起きないメッセージを見せない）。
            logger.warning("ロールパネルの表示更新に失敗しました: %s", message.id)
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
            with contextlib.suppress(Exception):
                await rolepanel_service.delete_panel(self.bot.db, message.id, guild_id=guild.id)
            return None, "パネルの表示に失敗しました。もう一度お試しください。"
        return panel, None

    # ------------------------------------------------------------------ #
    # ロールの追加・削除
    # ------------------------------------------------------------------ #
    @group_command(rolepanel, name="add", description="既存のロールパネルに対象ロールを追加します。")
    @app_commands.describe(
        panel_id="パネルID（Embed 左下の専用ID。候補から選べます）",
        roles="追加するロール（メンション・ID・名前をカンマかスペース区切り）",
        role="追加するロール（スラッシュでは選択式・任意）",
    )
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def add(
        self,
        ctx: commands.Context,
        panel_id: str,
        roles: str | None = None,
        role: discord.Role | None = None,
    ) -> None:
        await self._combine_roles(ctx, panel_id, roles=roles, role=role, adding=True)

    @group_command(rolepanel, name="remove", description="ロールパネルから対象ロールを外します。")
    @app_commands.describe(
        panel_id="パネルID（Embed 左下の専用ID。候補から選べます）",
        roles="外すロール（メンション・ID・名前をカンマかスペース区切り）",
        role="外すロール（スラッシュでは選択式・任意）",
    )
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def remove(
        self,
        ctx: commands.Context,
        panel_id: str,
        roles: str | None = None,
        role: discord.Role | None = None,
    ) -> None:
        await self._combine_roles(ctx, panel_id, roles=roles, role=role, adding=False)

    async def _combine_roles(
        self,
        ctx: commands.Context,
        panel_id: str,
        *,
        roles: str | None,
        role: discord.Role | None,
        adding: bool,
    ) -> None:
        """`roles`（メンション・ID・名前の一覧）と `role`（スラッシュのロール選択）をまとめる。

        プレフィックスではカンマ区切りの `roles` をそのまま受け取れるよう、リスト側を先に
        解釈する（従来の `.!rolepanel add 1 @a,@b` を壊さない）。
        """
        guild = ctx.guild
        assert guild is not None
        resolved, missing = parse_role_ids(roles, guild) if roles else ([], [])
        if missing:
            await ctx.reply(
                embed=error_embed("ロールが見つかりません", f"確認してください: {', '.join(missing)}"),
                mention_author=False,
            )
            return
        targets = [*resolved]
        if role is not None and all(existing.id != role.id for existing in targets):
            targets.append(role)
        if not targets:
            await ctx.reply(
                embed=error_embed(
                    "ロールを指定してください",
                    "`role`（スラッシュの選択）か `roles`（メンション・ID・名前をカンマ区切り）で指定してください。",
                ),
                mention_author=False,
            )
            return
        await self._change_roles(ctx, panel_id, targets, adding=adding)

    async def _change_roles(
        self,
        ctx: commands.Context,
        panel_id: str,
        roles: list[discord.Role],
        *,
        adding: bool,
    ) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            panel = await rolepanel_service.resolve_panel(self.bot.db, guild.id, panel_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("パネルIDが正しくありません", str(error)), mention_author=False)
            return
        if panel is None:
            await ctx.reply(
                embed=error_embed(
                    "パネルが見つかりません",
                    f"`{panel_id}` のパネルはこのサーバーに登録されていません。`/rolepanel list` で専用IDを確認してください。",
                ),
                mention_author=False,
            )
            return
        if problem := panel_access_problem(guild, panel, ctx.author):
            await ctx.reply(
                embed=error_embed("操作できません", problem),
                mention_author=False,
            )
            return
        # ロック待ちやメッセージ更新で 3 秒を超えても失敗しないよう、先に応答を保留する
        # （プレフィックス実行では何もしない）。
        await ctx.defer()
        # 再投稿（メッセージ ID の付け替え）と直列化する。ロックの後に読み直し、
        # 権限が変わっていればもう一度確認する。
        async with self._panel_lock(panel.guild_id, panel.short_id):
            actor = await resolve_actor(guild, ctx.author)
            if actor is None or not can_manage_roles(actor):
                await ctx.reply(
                    embed=error_embed("変更できません", "「ロールの管理」権限がなくなったため実行できません。"),
                    mention_author=False,
                )
                return
            current = await rolepanel_service.get_panel(self.bot.db, panel.message_id)
            if current is None:
                await ctx.reply(
                    embed=error_embed("パネルが見つかりません", "削除された可能性があります。"),
                    mention_author=False,
                )
                return
            if problem := panel_access_problem(guild, current, actor):
                await ctx.reply(embed=error_embed("操作できません", problem), mention_author=False)
                return
            if adding:
                settings = await get_settings(self.bot.db, guild.id)
                # スラッシュの Role は受信時の写し（階層・権限が古い）。ID から最新のロールを引き直して検証する。
                problems = role_picker_problems(guild, [role.id for role in roles], actor=actor, settings=settings)
                if problems:
                    await ctx.reply(
                        embed=error_embed("追加できません", _clip("\n".join(problems), 1000)), mention_author=False
                    )
                    return
            try:
                updated = (
                    await rolepanel_service.add_roles(
                        self.bot.db, current.message_id, [role.id for role in roles], guild_id=guild.id
                    )
                    if adding
                    else await rolepanel_service.remove_roles(
                        self.bot.db, current.message_id, [role.id for role in roles], guild_id=guild.id
                    )
                )
            except ValueError as error:
                await ctx.reply(embed=error_embed("変更できません", str(error)), mention_author=False)
                return
            if updated is None:
                await ctx.reply(
                    embed=error_embed(
                        "パネルが見つかりません", "削除された可能性があります。`/rolepanel list` を確認してください。"
                    ),
                    mention_author=False,
                )
                return
            refreshed = await self._refresh_locked(guild, updated)
        description = f"パネルID: `{updated.short_id}` / 対象ロール: {len(updated.role_ids)} 個"
        if not refreshed:
            description += "\n⚠️ 元のメッセージを更新できませんでした。`/rolepanel repost` で投稿し直してください。"
        await ctx.reply(embed=success_embed("ロールパネルを更新しました", description), mention_author=False)

    @group_command(rolepanel, name="list", description="このサーバーのロールパネル一覧を表示します。")
    @commands.has_guild_permissions(manage_roles=True)
    async def list_panels(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        assert guild is not None
        # パネルのタイトル・ID は、そのチャンネルを見られない人には見せない。
        # プレフィックス実行では内容を出さないので、問い合わせる前に案内だけ返す。
        if ctx.interaction is None:
            await ctx.reply(
                embed=info_embed(
                    "一覧はスラッシュコマンドで表示します",
                    "パネルの一覧にはタイトルや専用IDが含まれるため、実行した人だけに見える形で表示します。\n"
                    "`/rolepanel list` を実行してください。",
                ),
                mention_author=False,
            )
            return
        # 見られないチャンネルのパネルは、タイトルも含めて見せない（管理権限≠閲覧権限）。
        # 件数は「一部の抜き出し」ではなく、実際の登録数を数える（1 回のクエリを分割して読む）。
        visible_count = 0
        hidden = 0
        newest: list[rolepanel_service.RolePanel] = []
        async for batch in rolepanel_service.iter_panels(self.bot.db, guild.id):
            for panel in batch:
                if panel_access_problem(guild, panel, ctx.author) is not None:
                    hidden += 1
                    continue
                visible_count += 1
                newest.append(panel)
                newest.sort(key=lambda item: item.created_at, reverse=True)
                del newest[10:]
        embed = info_embed("ロールパネル一覧", f"登録数: {visible_count} 件")
        if not visible_count:
            embed.add_field(name="パネルなし", value="`/rolepanel create` で作成できます。", inline=False)
        for panel in newest:
            channel = guild.get_channel(panel.channel_id)
            embed.add_field(
                name=_clip(f"#{panel.short_id} {panel.title}", 100),
                value=(
                    f"パネルID: `{panel.short_id}`\n"
                    f"メッセージ ID: `{panel.message_id}`\n"
                    f"チャンネル: {channel.mention if channel else '`不明`'}\n"
                    f"ロール数: {len(panel.role_ids)} / モード: `{panel.mode}`"
                ),
                inline=False,
            )
        if hidden:
            embed.set_footer(text=f"見る権限の無いチャンネルのパネル {hidden} 件は表示していません。")
        await ctx.interaction.response.send_message(embed=embed, ephemeral=True)

    # ------------------------------------------------------------------ #
    # 再生成・削除・編集
    # ------------------------------------------------------------------ #
    @group_command(rolepanel, name="repost", description="ロールパネルを同じ設定・同じ専用IDのまま投稿し直します。")
    @app_commands.describe(
        panel_id="パネルID（Embed 左下の専用ID。候補から選べます）",
        channel="投稿先のチャンネル（省略すると元のチャンネル）",
    )
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def repost(self, ctx: commands.Context, panel_id: str, channel: discord.TextChannel | None = None) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            panel = await rolepanel_service.resolve_panel(self.bot.db, guild.id, panel_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("パネルIDが正しくありません", str(error)), mention_author=False)
            return
        if panel is None:
            await ctx.reply(
                embed=error_embed(
                    "パネルが見つかりません",
                    f"`{panel_id}` のパネルはこのサーバーに登録されていません。`/rolepanel list` で専用IDを確認してください。",
                ),
                mention_author=False,
            )
            return
        if problem := panel_access_problem(guild, panel, ctx.author):
            await ctx.reply(
                embed=error_embed("操作できません", f"元のパネルを表示できません。\n{problem}"), mention_author=False
            )
            return

        target = channel or guild.get_channel(panel.channel_id) or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.reply(
                embed=error_embed("投稿できません", "テキストチャンネルを指定してください。"), mention_author=False
            )
            return
        if problem := channel_usable_problem(target, ctx.author):
            await ctx.reply(embed=error_embed("投稿できません", problem), mention_author=False)
            return
        if problem := channel_usable_problem(target, guild.me):
            await ctx.reply(
                embed=error_embed("投稿できません", f"Bot がこのチャンネルに投稿できません。\n{problem}"),
                mention_author=False,
            )
            return

        await ctx.defer()
        # 再投稿は「メッセージの付け替え」と「ボタンの取り付け」の間が一時的な状態になる。
        # その間に別の再投稿や設定変更（add/remove/edit）が割り込まないよう、パネル単位で直列化する。
        async with self._panel_lock(panel.guild_id, panel.short_id):
            # ロックの後に読み直す（待っている間に権限・パネルが変わっているかもしれない）。
            actor = await resolve_actor(guild, ctx.author)
            if actor is None or not can_manage_roles(actor):
                await ctx.reply(
                    embed=error_embed("投稿できません", "「ロールの管理」権限がなくなったため実行できません。"),
                    mention_author=False,
                )
                return
            if problem := channel_usable_problem(target, actor):
                await ctx.reply(embed=error_embed("投稿できません", problem), mention_author=False)
                return
            if problem := channel_usable_problem(target, guild.me):
                await ctx.reply(
                    embed=error_embed("投稿できません", f"Bot がこのチャンネルに投稿できません。\n{problem}"),
                    mention_author=False,
                )
                return
            latest = await rolepanel_service.get_panel(self.bot.db, panel.message_id)
            if latest is None:
                await ctx.reply(
                    embed=error_embed(
                        "パネルが見つかりません", "削除された可能性があります。`/rolepanel list` を確認してください。"
                    ),
                    mention_author=False,
                )
                return
            if problem := panel_access_problem(guild, latest, actor):
                await ctx.reply(embed=error_embed("操作できません", problem), mention_author=False)
                return
            try:
                # 操作ボタン（永続 View）は登録が終わるまで付けない。
                # 先に付けると、登録前の一瞬に押された人が «パネルが見つかりません» になる。
                message = await target.send(
                    embed=panel_embed(latest, guild), allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                logger.exception("ロールパネルの再投稿に失敗しました channel=%s", target.id)
                await ctx.reply(
                    embed=error_embed(
                        "投稿できません", "パネルを投稿できませんでした（Bot の権限を確認してください）。"
                    ),
                    mention_author=False,
                )
                return

            try:
                updated = await rolepanel_service.move_panel(
                    self.bot.db,
                    latest.message_id,
                    guild_id=guild.id,
                    new_message_id=message.id,
                    new_channel_id=target.id,
                )
            except Exception:
                logger.exception("ロールパネルの再投稿を登録できませんでした: %s", message.id)
                with contextlib.suppress(discord.HTTPException):
                    await message.delete()
                await ctx.reply(
                    embed=error_embed("投稿できません", "パネルの登録に失敗しました。もう一度お試しください。"),
                    mention_author=False,
                )
                return
            if updated is None:
                with contextlib.suppress(discord.HTTPException):
                    await message.delete()
                await ctx.reply(
                    embed=error_embed(
                        "パネルが見つかりません", "削除された可能性があります。`/rolepanel list` を確認してください。"
                    ),
                    mention_author=False,
                )
                return

            # 登録できたら、最新の設定を読み直して操作ボタンを付ける（描画と保存内容をずらさない）。
            if not await self._refresh_locked(guild, updated):
                logger.error("ロールパネルの再投稿に操作ボタンを付けられませんでした: %s", message.id)
                await self._recover_failed_repost(ctx, guild, original=latest, replacement=message)
                return

            # 旧メッセージが残っていれば消す（残っていなくても成功扱い）。
            old_channel = guild.get_channel(latest.channel_id)
            if isinstance(old_channel, discord.TextChannel) and latest.message_id != message.id:
                with contextlib.suppress(discord.HTTPException):
                    await old_channel.get_partial_message(latest.message_id).delete()

        await ctx.reply(
            embed=success_embed(
                "ロールパネルを投稿し直しました",
                f"{target.mention} に投稿しました（パネルID: `{updated.short_id}` / メッセージ ID: `{updated.message_id}`）。",
            ),
            mention_author=False,
        )

    async def _recover_failed_repost(
        self,
        ctx: commands.Context,
        guild: discord.Guild,
        *,
        original: rolepanel_service.RolePanel,
        replacement: discord.Message,
    ) -> None:
        """再投稿で操作ボタンを付けられなかったときの後始末（ロックを持ったまま呼ぶ）。

        元のメッセージがまだ残っていて、登録がまだ失敗した投稿を指している場合だけ元へ戻す。
        戻せない場合は、どちらの投稿が登録されているかを正直に伝える（黙って両方壊さない）。
        """
        original_available = False
        old_channel = guild.get_channel(original.channel_id)
        if isinstance(old_channel, discord.TextChannel):
            try:
                await old_channel.fetch_message(original.message_id)
                original_available = True
            except discord.HTTPException:
                logger.warning("再投稿の元メッセージを確認できませんでした: %s", original.message_id)

        if not original_available:
            await ctx.reply(
                embed=error_embed(
                    "投稿しましたが操作ボタンを付けられませんでした",
                    "元のメッセージは既に無いため、戻さずに新しい投稿を登録したままにしています。"
                    "`/rolepanel repost` でもう一度やり直してください。",
                ),
                mention_author=False,
            )
            return

        try:
            restored = await rolepanel_service.restore_panel_location(
                self.bot.db,
                guild_id=guild.id,
                expected_message_id=replacement.id,
                message_id=original.message_id,
                channel_id=original.channel_id,
            )
        except Exception:
            logger.exception(
                "再投稿の巻き戻しに失敗しました original=%s replacement=%s", original.message_id, replacement.id
            )
            await ctx.reply(
                embed=error_embed(
                    "投稿しましたが操作ボタンを付けられませんでした",
                    "登録の巻き戻しにも失敗しました。パネルは新しいメッセージに登録されています。"
                    "`/rolepanel list` で確認し、`/rolepanel repost` でやり直してください。",
                ),
                mention_author=False,
            )
            return
        if not restored:
            await ctx.reply(
                embed=error_embed(
                    "投稿しましたが操作ボタンを付けられませんでした",
                    "登録を元に戻せませんでした（別の操作で変更された可能性があります）。"
                    "`/rolepanel list` で状態を確認し、必要なら `/rolepanel repost` でやり直してください。",
                ),
                mention_author=False,
            )
            return
        with contextlib.suppress(discord.HTTPException):
            await replacement.delete()
        await ctx.reply(
            embed=error_embed(
                "投稿し直せませんでした",
                "元のパネルはそのまま使えます。時間をおいて、もう一度お試しください。",
            ),
            mention_author=False,
        )

    @group_command(rolepanel, name="delete", description="ロールパネルを削除します（確認ボタン付き）。")
    @app_commands.describe(panel_id="パネルID（Embed 左下の専用ID。候補から選べます）")
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def delete_panel(self, ctx: commands.Context, panel_id: str) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            panel = await rolepanel_service.resolve_panel(self.bot.db, guild.id, panel_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("パネルIDが正しくありません", str(error)), mention_author=False)
            return
        if panel is None:
            await ctx.reply(
                embed=error_embed(
                    "パネルが見つかりません",
                    f"`{panel_id}` のパネルはこのサーバーに登録されていません。`/rolepanel list` で専用IDを確認してください。",
                ),
                mention_author=False,
            )
            return
        if problem := panel_access_problem(guild, panel, ctx.author):
            await ctx.reply(embed=error_embed("操作できません", problem), mention_author=False)
            return
        view = self._build_delete_view(guild=guild, panel=panel, owner_id=ctx.author.id)
        channel = guild.get_channel(panel.channel_id)
        embed = warning_embed(
            "このロールパネルを削除しますか？",
            "削除するとパネルのメッセージも消え、元に戻せません。",
        )
        embed.add_field(name="パネルID", value=f"`{panel.short_id}`", inline=True)
        embed.add_field(name="タイトル", value=_clip(panel.title, 256), inline=True)
        embed.add_field(name="チャンネル", value=channel.mention if channel else "`不明`", inline=True)
        embed.add_field(name="対象ロール", value=f"{len(panel.role_ids)} 個", inline=True)
        embed.set_footer(text="この確認メニューは実行した人だけが操作できます。")
        if ctx.interaction is not None:
            await ctx.interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:
            # プレフィックス実行の返信は誰でも読めるため、パネルの内容入りのメニューは出さない。
            await ctx.reply(
                embed=info_embed(
                    "確認メニューはスラッシュコマンドで開きます",
                    "削除は、パネルの内容を含む確認画面（実行した人だけに表示）で行います。\n"
                    "`/rolepanel delete` を実行してください。",
                ),
                mention_author=False,
            )

    def _build_delete_view(
        self,
        *,
        guild: discord.Guild,
        panel: rolepanel_service.RolePanel,
        owner_id: int,
    ) -> discord.ui.View:
        """削除の確認メニューを組み立てる（実行者だけが押せる・永続化しない）。"""
        state: dict[str, bool] = {"submitted": False, "deleted": False}
        view = discord.ui.View(timeout=EPHEMERAL_UI_TIMEOUT)

        confirm: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="削除する", style=discord.ButtonStyle.danger, emoji="🗑️", row=0
        )

        async def on_confirm(interaction: discord.Interaction) -> None:
            if not await ensure_panel_manager(interaction, owner_id):
                return
            if state["deleted"]:
                await interaction.response.send_message(
                    embed=info_embed("削除済みです", "このパネルは削除が完了しています。"), ephemeral=True
                )
                return
            if state["submitted"]:
                await interaction.response.send_message(
                    embed=info_embed("削除しています", "結果が表示されるまで待ってください。"), ephemeral=True
                )
                return
            state["submitted"] = True
            try:
                await delete_once(interaction)
            except Exception:
                logger.exception("ロールパネルの削除中に想定外の失敗をしました")
                if state["deleted"]:
                    # 削除は終わっている。再試行させず、結果だけ伝える（通知が失敗してもガードは維持）。
                    await send_failure_notice(
                        interaction,
                        info_embed(
                            "削除しました",
                            "パネルは削除済みです。結果の表示だけ失敗しました。`/rolepanel list` で確認できます。",
                        ),
                    )
                    return
                state["submitted"] = False
                await send_failure_notice(
                    interaction, error_embed("削除できません", "時間をおいて、もう一度お試しください。")
                )

        async def delete_once(interaction: discord.Interaction) -> None:
            # メニューを開いたあとに権限・パネルが変わっているかもしれないので、直前にも確認する。
            problem = panel_access_problem(guild, panel, interaction.user)
            if not can_manage_roles(interaction.user) or problem:
                state["submitted"] = False
                await interaction.response.send_message(
                    embed=error_embed("削除できません", problem or "「ロールの管理」権限がありません。"), ephemeral=True
                )
                return
            await interaction.response.defer(ephemeral=True)
            # 先に DB から消す。消せなかった（既に無い）ときは、メッセージを消さない
            # （古い確認画面から、再投稿で使われているメッセージを消してしまわないため）。
            deleted = await rolepanel_service.delete_panel(self.bot.db, panel.message_id, guild_id=guild.id)
            if not deleted:
                state["submitted"] = False
                await _respond_ephemeral(
                    interaction,
                    error_embed(
                        "削除できません", "パネルが既に削除されています。`/rolepanel list` を確認してください。"
                    ),
                )
                return
            state["deleted"] = True
            message_deleted = False
            channel = guild.get_channel(panel.channel_id)
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.get_partial_message(panel.message_id).delete()
                    message_deleted = True
                except discord.HTTPException:
                    logger.warning("ロールパネルのメッセージを削除できませんでした: %s", panel.message_id)
            description = f"パネルID `{panel.short_id}`（{_clip(panel.title, 100)}）を削除しました。"
            if not message_deleted:
                description += "\n⚠️ 元のメッセージは削除できませんでした（権限を確認してください）。"
            await _respond_ephemeral(interaction, success_embed("ロールパネルを削除しました", description))

        confirm.callback = on_confirm  # type: ignore[method-assign]
        view.add_item(confirm)

        cancel: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="キャンセル", style=discord.ButtonStyle.secondary, row=0
        )

        async def on_cancel(interaction: discord.Interaction) -> None:
            if not await ensure_panel_manager(interaction, owner_id):
                return
            if state["deleted"]:
                await _respond_ephemeral(interaction, info_embed("削除済みです", "このパネルは削除が完了しています。"))
                return
            if state["submitted"]:
                await _respond_ephemeral(
                    interaction,
                    info_embed(
                        "削除を処理中です", "削除の結果が表示されるまで待ってください（キャンセルできません）。"
                    ),
                )
                return
            await _respond_ephemeral(interaction, info_embed("キャンセルしました", "パネルは削除していません。"))

        cancel.callback = on_cancel  # type: ignore[method-assign]
        view.add_item(cancel)
        return view

    @group_command(rolepanel, name="edit", description="パネルのタイトル・説明文・選択モード・対象ロールを編集します。")
    @app_commands.describe(panel_id="パネルID（Embed 左下の専用ID。候補から選べます）")
    @app_commands.autocomplete(panel_id=panel_autocomplete)
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def edit(self, ctx: commands.Context, panel_id: str) -> None:
        guild = ctx.guild
        assert guild is not None
        try:
            panel = await rolepanel_service.resolve_panel(self.bot.db, guild.id, panel_id)
        except ValueError as error:
            await ctx.reply(embed=error_embed("パネルIDが正しくありません", str(error)), mention_author=False)
            return
        if panel is None:
            await ctx.reply(
                embed=error_embed(
                    "パネルが見つかりません",
                    f"`{panel_id}` のパネルはこのサーバーに登録されていません。`/rolepanel list` で専用IDを確認してください。",
                ),
                mention_author=False,
            )
            return
        if problem := panel_access_problem(guild, panel, ctx.author):
            await ctx.reply(embed=error_embed("操作できません", problem), mention_author=False)
            return
        view = self._build_edit_view(guild=guild, panel=panel, owner_id=ctx.author.id)
        if ctx.interaction is not None:
            await ctx.interaction.response.send_message(embed=edit_embed(panel, guild), view=view, ephemeral=True)
        else:
            # プレフィックス実行の返信は誰でも読めるため、パネルの内容入りのメニューは出さない。
            await ctx.reply(
                embed=info_embed(
                    "編集メニューはスラッシュコマンドで開きます",
                    "編集は、パネルの内容を含むメニュー（実行した人だけに表示）で行います。\n"
                    "`/rolepanel edit` を実行してください。",
                ),
                mention_author=False,
            )

    def _build_edit_view(
        self,
        *,
        guild: discord.Guild,
        panel: rolepanel_service.RolePanel,
        owner_id: int,
    ) -> discord.ui.View:
        """/rolepanel edit の操作メニューを組み立てる（実行者だけ・永続化しない）。"""
        state: dict[str, rolepanel_service.RolePanel] = {"panel": panel}

        async def save(
            interaction: discord.Interaction,
            *,
            title: str | None = None,
            description: str | None = None,
            mode: str | None = None,
            role_ids: list[int] | None = None,
        ) -> None:
            # Modal 送信でも呼ばれるので、ここでも本人・権限を確認する。
            if not await ensure_panel_manager(interaction, owner_id):
                return
            # DB 読み書きとパネルメッセージの更新で 3 秒を超えても失敗しないよう、先に応答を保留する。
            if not interaction.response.is_done():
                await interaction.response.defer()
            # 同じパネルの再投稿・設定変更と直列化する（途中の状態を読んで書き戻さない）。
            current = state["panel"]
            async with self._panel_lock(guild.id, current.short_id):
                await save_locked(interaction, title=title, description=description, mode=mode, role_ids=role_ids)

        async def save_locked(
            interaction: discord.Interaction,
            *,
            title: str | None = None,
            description: str | None = None,
            mode: str | None = None,
            role_ids: list[int] | None = None,
        ) -> None:
            # ロックを待っている間に権限を外されているかもしれないので、ここでも確認する
            # （Interaction の user は受信時の写しなので、ギルドの最新メンバーで判定する）。
            actor = await resolve_actor(guild, interaction.user)
            if actor is None or not can_manage_roles(actor):
                await _respond_ephemeral(
                    interaction, error_embed("保存できません", "「ロールの管理」権限がなくなったため実行できません。")
                )
                return
            current = state["panel"]
            fresh = await rolepanel_service.get_panel(self.bot.db, current.message_id)
            if fresh is None:
                await _respond_ephemeral(
                    interaction,
                    error_embed(
                        "パネルが見つかりません", "削除された可能性があります。`/rolepanel list` を確認してください。"
                    ),
                )
                return
            # メニューを開いたあとに元チャンネルの閲覧権限を外されたら、内容も返さず変更もしない。
            if problem := panel_access_problem(guild, fresh, actor):
                await _respond_ephemeral(interaction, error_embed("保存できません", problem))
                return
            if mode is not None and title is None and description is None and role_ids is None and fresh.mode == mode:
                # 別のメニューが先に同じモードへ変えている（ボタンの表示は古い）。何もせず今の状態を出す。
                await _respond_ephemeral(
                    interaction,
                    info_embed(f"すでに {mode} です", "他の操作で先に変更されています。下のメニューが今の設定です。"),
                    view=build_view(fresh),
                )
                return
            target_ids = list(fresh.role_ids) if role_ids is None else list(role_ids)
            # 確定時（モード変更・ロール入れ替え・タイトル変更のすべて）に全ロールを最新状態で検証する。
            settings = await get_settings(self.bot.db, guild.id)
            problems = role_picker_problems(guild, target_ids, actor=actor, settings=settings)
            if problems:
                await _respond_ephemeral(
                    interaction,
                    error_embed(
                        "保存できません",
                        "対象ロールのいずれかが条件を外れています（先にロールを入れ替えてください）。\n"
                        + _clip("\n".join(problems), 1000),
                    ),
                    view=build_view(fresh),
                )
                return
            try:
                updated = await rolepanel_service.update_panel(
                    self.bot.db,
                    fresh.message_id,
                    guild_id=guild.id,
                    title=title,
                    description=description,
                    mode=mode,
                    role_ids=role_ids,
                    # ロールを変えない編集は、検証に使った一覧を期待値として渡し、
                    # 他のモデレーターの同時変更を古い一覧で上書きしない。
                    expect_role_ids=target_ids if role_ids is None else None,
                )
            except ValueError as error:
                await _respond_ephemeral(interaction, error_embed("保存できません", str(error)), view=build_view(fresh))
                return
            if updated is None:
                await _respond_ephemeral(
                    interaction, error_embed("パネルが見つかりません", "削除された可能性があります。")
                )
                return
            state["panel"] = updated
            embed = edit_embed(updated, guild)
            if not await self._refresh_locked(guild, updated):
                field(
                    embed,
                    "⚠️ 元のメッセージを更新できませんでした",
                    "`/rolepanel repost` で投稿し直してください。",
                    inline=False,
                )
            await _respond_ephemeral(interaction, embed, view=build_view(updated))

        def build_view(current: rolepanel_service.RolePanel) -> discord.ui.View:
            view = discord.ui.View(timeout=EPHEMERAL_UI_TIMEOUT)

            select: discord.ui.RoleSelect[discord.ui.View] = discord.ui.RoleSelect(
                placeholder="対象ロールを入れ替え（選んだロールに置き換えます）",
                min_values=1,
                max_values=rolepanel_service.MAX_ROLES,
                row=0,
            )

            async def on_select(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                role_ids = [int(value) for value in _selected_values(interaction) if value.isdecimal()]
                if not role_ids:
                    await interaction.response.send_message(
                        embed=error_embed("ロールを選んでください", "入れ替えるロールを 1 つ以上選んでください。"),
                        ephemeral=True,
                    )
                    return
                await save(interaction, role_ids=role_ids)

            select.callback = on_select  # type: ignore[method-assign]
            view.add_item(select)

            text: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="タイトル・説明を編集", style=discord.ButtonStyle.primary, emoji="📝", row=1
            )

            async def on_text(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                latest = await rolepanel_service.get_panel(self.bot.db, state["panel"].message_id)
                if latest is None:
                    await interaction.response.send_message(
                        embed=error_embed("パネルが見つかりません", "削除された可能性があります。"), ephemeral=True
                    )
                    return
                if problem := panel_access_problem(guild, latest, interaction.user):
                    await interaction.response.send_message(
                        embed=error_embed("編集できません", problem), ephemeral=True
                    )
                    return
                state["panel"] = latest
                await interaction.response.send_modal(PanelTextModal(guild, latest, save=save))

            text.callback = on_text  # type: ignore[method-assign]
            view.add_item(text)

            single: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="1 つだけ選べる",
                style=discord.ButtonStyle.success if current.mode == "single" else discord.ButtonStyle.secondary,
                row=1,
            )

            async def on_single(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                # 「すでに同じモードか」は古い表示ではなく、保存時に最新の行で判定する（save）。
                await save(interaction, mode="single")

            single.callback = on_single  # type: ignore[method-assign]
            view.add_item(single)

            multi: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="複数選べる",
                style=discord.ButtonStyle.success if current.mode == "multi" else discord.ButtonStyle.secondary,
                row=1,
            )

            async def on_multi(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                await save(interaction, mode="multi")

            multi.callback = on_multi  # type: ignore[method-assign]
            view.add_item(multi)

            close: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                label="閉じる", style=discord.ButtonStyle.secondary, row=2
            )

            async def on_close(interaction: discord.Interaction) -> None:
                if not await ensure_panel_manager(interaction, owner_id):
                    return
                await _respond_ephemeral(
                    interaction, info_embed("編集メニューを閉じました", "パネルはそのまま使えます。")
                )

            close.callback = on_close  # type: ignore[method-assign]
            view.add_item(close)
            return view

        return build_view(panel)

    @asynccontextmanager
    async def _panel_lock(self, guild_id: int, short_id: int) -> AsyncIterator[None]:
        """パネル（ギルド＋専用ID）単位の操作を直列化する。

        メッセージ ID ではなく**パネルの身元**でロックするので、再投稿でメッセージ ID が
        変わっても同じロックになる（再投稿の途中に別の再投稿や設定変更が割り込まない）。
        `locked()` だけを見て「未使用」と判断すると、解放直後〜待ち人の取得前を取り違えて
        同じパネルに 2 本のロックができてしまうため、利用者（待ち人を含む）を数え、
        0 になったときだけエントリを外す。
        """
        key = (int(guild_id), int(short_id))
        entry = self._refresh_locks.get(key)
        if entry is None:
            entry = _RefreshLock()
            self._refresh_locks[key] = entry
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users <= 0 and self._refresh_locks.get(key) is entry:
                del self._refresh_locks[key]

    async def _refresh_locked(self, guild: discord.Guild, panel: rolepanel_service.RolePanel) -> bool:
        """ロックを持ったまま、最新の行を読み直してパネルの表示を更新する（成功したかを返す）。"""
        latest = await rolepanel_service.get_panel(self.bot.db, panel.message_id)
        if latest is None:
            # 削除・再投稿で登録が無くなったメッセージは描画しない（古い写しで復活させない）。
            return False
        channel = guild.get_channel(latest.channel_id)
        if not isinstance(channel, discord.TextChannel):
            return False
        try:
            message = channel.get_partial_message(latest.message_id)
            await message.edit(embed=panel_embed(latest, guild), view=self.panel_view(latest, guild))
        except discord.HTTPException:
            logger.warning("ロールパネルのメッセージ更新に失敗しました: %s", latest.message_id)
            return False
        return True

    async def _refresh_message(self, guild: discord.Guild, panel: rolepanel_service.RolePanel) -> bool:
        """パネルのメッセージ（Embed と View）を今の設定で更新する。成功したかを返す。

        同じパネルの操作を直列化し、**ロックを取ってから最新の行を読み直して**描画する。
        古いスナップショットで描画した表示が、あとから新しい表示を上書きしない。
        """
        async with self._panel_lock(panel.guild_id, panel.short_id):
            return await self._refresh_locked(guild, panel)


async def setup(bot: DiscordBot) -> None:
    await bot.add_cog(RolePanel(bot))
