"""ボタン式ロールパネルの永続 View（1 ロール = 1 ボタン）。

`custom_id` は固定のスロット名（`rolepanel:button:a` 〜 `rolepanel:button:t` の 20 個）にし、
数字（ロール ID・メッセージ ID）は埋め込まない。押されたボタンのスロット番号を、メッセージ ID で
DB から引き直したパネルの `role_ids` の同じ位置のロールへ対応させる。Bot を再起動しても
`cog_load()` で登録した永続 View がそのまま動く。
"""

from __future__ import annotations

import logging
from typing import Any

import discord

from cogs.ui import bot_db, error_embed
from services import rolepanel as rolepanel_service

from .views import refresh_panel_message, show_owned_roles, toggle_selection

logger = logging.getLogger(__name__)

# ボタン式パネルのロール用スロット（20 個 = 5 個 × 4 行）。`role_ids` の並び順と 1 対 1 に対応する。
BUTTON_SLOTS: tuple[str, ...] = (
    "rolepanel:button:a",
    "rolepanel:button:b",
    "rolepanel:button:c",
    "rolepanel:button:d",
    "rolepanel:button:e",
    "rolepanel:button:f",
    "rolepanel:button:g",
    "rolepanel:button:h",
    "rolepanel:button:i",
    "rolepanel:button:j",
    "rolepanel:button:k",
    "rolepanel:button:l",
    "rolepanel:button:m",
    "rolepanel:button:n",
    "rolepanel:button:o",
    "rolepanel:button:p",
    "rolepanel:button:q",
    "rolepanel:button:r",
    "rolepanel:button:s",
    "rolepanel:button:t",
)


def _slot_label(panel: rolepanel_service.RolePanel | None, guild: discord.Guild | None, index: int) -> str:
    """スロットに表示するロール名（未設定・削除済みでもラベルは空にしない）。"""
    if panel is None or index >= len(panel.role_ids):
        return "ロール"
    role_id = panel.role_ids[index]
    role = guild.get_role(role_id) if guild is not None else None
    name = role.name if role is not None else f"ロール {role_id}"
    return (name or f"ロール {role_id}")[:80]


def _slot_disabled(panel: rolepanel_service.RolePanel | None, index: int) -> bool:
    return panel is None or index >= len(panel.role_ids)


def _slot_style(disabled: bool) -> discord.ButtonStyle:
    return discord.ButtonStyle.secondary if disabled else discord.ButtonStyle.primary


def _pressed_button_label(interaction: discord.Interaction, custom_id: str) -> str | None:
    """押されたボタンの画面に出ていたラベルを返す（メッセージの部品から取れなければ `None`）。

    Web からの編集などで Discord のメッセージが古いまま（ロールの並びが変わった）とき、
    スロット番号だけでロールを決めるとボタンの表示と違うロールを配ってしまう。押された
    ボタンのラベルが今のロール名と一致するか確かめるために使う。
    """
    message = interaction.message
    components = getattr(message, "components", None) or []
    for row in components:
        for child in getattr(row, "children", None) or []:
            if getattr(child, "custom_id", None) == custom_id:
                label = getattr(child, "label", None)
                return str(label) if label is not None else None
    return None


class RolePanelButtonView(discord.ui.View):
    """ボタン式ロールパネルの永続 View（`cog_load()` で登録する）。"""

    def __init__(
        self,
        panel: rolepanel_service.RolePanel | None = None,
        guild: discord.Guild | None = None,
        refresh=None,
    ) -> None:
        super().__init__(timeout=None)
        self.panel = panel
        self.guild = guild
        self.refresh = refresh

        disabled_a = _slot_disabled(panel, 0)
        button_a: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 0),
            style=_slot_style(disabled_a),
            custom_id="rolepanel:button:a",
            row=0,
            disabled=disabled_a,
        )
        button_a.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_a)

        disabled_b = _slot_disabled(panel, 1)
        button_b: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 1),
            style=_slot_style(disabled_b),
            custom_id="rolepanel:button:b",
            row=0,
            disabled=disabled_b,
        )
        button_b.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_b)

        disabled_c = _slot_disabled(panel, 2)
        button_c: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 2),
            style=_slot_style(disabled_c),
            custom_id="rolepanel:button:c",
            row=0,
            disabled=disabled_c,
        )
        button_c.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_c)

        disabled_d = _slot_disabled(panel, 3)
        button_d: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 3),
            style=_slot_style(disabled_d),
            custom_id="rolepanel:button:d",
            row=0,
            disabled=disabled_d,
        )
        button_d.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_d)

        disabled_e = _slot_disabled(panel, 4)
        button_e: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 4),
            style=_slot_style(disabled_e),
            custom_id="rolepanel:button:e",
            row=0,
            disabled=disabled_e,
        )
        button_e.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_e)

        disabled_f = _slot_disabled(panel, 5)
        button_f: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 5),
            style=_slot_style(disabled_f),
            custom_id="rolepanel:button:f",
            row=1,
            disabled=disabled_f,
        )
        button_f.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_f)

        disabled_g = _slot_disabled(panel, 6)
        button_g: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 6),
            style=_slot_style(disabled_g),
            custom_id="rolepanel:button:g",
            row=1,
            disabled=disabled_g,
        )
        button_g.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_g)

        disabled_h = _slot_disabled(panel, 7)
        button_h: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 7),
            style=_slot_style(disabled_h),
            custom_id="rolepanel:button:h",
            row=1,
            disabled=disabled_h,
        )
        button_h.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_h)

        disabled_i = _slot_disabled(panel, 8)
        button_i: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 8),
            style=_slot_style(disabled_i),
            custom_id="rolepanel:button:i",
            row=1,
            disabled=disabled_i,
        )
        button_i.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_i)

        disabled_j = _slot_disabled(panel, 9)
        button_j: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 9),
            style=_slot_style(disabled_j),
            custom_id="rolepanel:button:j",
            row=1,
            disabled=disabled_j,
        )
        button_j.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_j)

        disabled_k = _slot_disabled(panel, 10)
        button_k: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 10),
            style=_slot_style(disabled_k),
            custom_id="rolepanel:button:k",
            row=2,
            disabled=disabled_k,
        )
        button_k.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_k)

        disabled_l = _slot_disabled(panel, 11)
        button_l: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 11),
            style=_slot_style(disabled_l),
            custom_id="rolepanel:button:l",
            row=2,
            disabled=disabled_l,
        )
        button_l.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_l)

        disabled_m = _slot_disabled(panel, 12)
        button_m: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 12),
            style=_slot_style(disabled_m),
            custom_id="rolepanel:button:m",
            row=2,
            disabled=disabled_m,
        )
        button_m.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_m)

        disabled_n = _slot_disabled(panel, 13)
        button_n: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 13),
            style=_slot_style(disabled_n),
            custom_id="rolepanel:button:n",
            row=2,
            disabled=disabled_n,
        )
        button_n.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_n)

        disabled_o = _slot_disabled(panel, 14)
        button_o: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 14),
            style=_slot_style(disabled_o),
            custom_id="rolepanel:button:o",
            row=2,
            disabled=disabled_o,
        )
        button_o.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_o)

        disabled_p = _slot_disabled(panel, 15)
        button_p: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 15),
            style=_slot_style(disabled_p),
            custom_id="rolepanel:button:p",
            row=3,
            disabled=disabled_p,
        )
        button_p.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_p)

        disabled_q = _slot_disabled(panel, 16)
        button_q: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 16),
            style=_slot_style(disabled_q),
            custom_id="rolepanel:button:q",
            row=3,
            disabled=disabled_q,
        )
        button_q.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_q)

        disabled_r = _slot_disabled(panel, 17)
        button_r: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 17),
            style=_slot_style(disabled_r),
            custom_id="rolepanel:button:r",
            row=3,
            disabled=disabled_r,
        )
        button_r.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_r)

        disabled_s = _slot_disabled(panel, 18)
        button_s: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 18),
            style=_slot_style(disabled_s),
            custom_id="rolepanel:button:s",
            row=3,
            disabled=disabled_s,
        )
        button_s.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_s)

        disabled_t = _slot_disabled(panel, 19)
        button_t: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label=_slot_label(panel, guild, 19),
            style=_slot_style(disabled_t),
            custom_id="rolepanel:button:t",
            row=3,
            disabled=disabled_t,
        )
        button_t.callback = self.press_slot  # type: ignore[method-assign]
        self.add_item(button_t)

        refresh_button: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="表示を更新",
            style=discord.ButtonStyle.secondary,
            emoji="🔄",
            custom_id="rolepanel:button:refresh",
            row=4,
        )
        refresh_button.callback = self.refresh_panel  # type: ignore[method-assign]
        self.add_item(refresh_button)

        check_button: discord.ui.Button[discord.ui.View] = discord.ui.Button(
            label="所持ロール確認",
            style=discord.ButtonStyle.primary,
            emoji="📋",
            custom_id="rolepanel:button:check",
            row=4,
        )
        check_button.callback = self.check_roles  # type: ignore[method-assign]
        self.add_item(check_button)

    async def press_slot(self, interaction: discord.Interaction) -> None:
        """押されたスロットの位置にあるロールを付け外しする（最新の DB の設定で判定する）。"""
        raw = interaction.data
        data: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
        custom_id = str(data.get("custom_id") or "")
        if custom_id not in BUTTON_SLOTS:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        index = BUTTON_SLOTS.index(custom_id)
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                embed=error_embed("操作できません", "このパネルはサーバー内でのみ使えます。"),
                ephemeral=True,
            )
            return
        if interaction.message is None:
            await interaction.response.send_message(embed=error_embed("操作できません"), ephemeral=True)
            return
        panel = await rolepanel_service.get_panel(bot_db(interaction), interaction.message.id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("パネルが見つかりません", "`/rolepanel create` で作り直してください。"),
                ephemeral=True,
            )
            return
        if panel.style != "button":
            await interaction.response.send_message(
                embed=error_embed(
                    "パネルの表示が古くなっています",
                    "このパネルはセレクト式に変更されました。「表示を更新」を押すか、`/rolepanel repost` で\n"
                    "投稿し直してください。",
                ),
                ephemeral=True,
            )
            return
        if index >= len(panel.role_ids):
            await interaction.response.send_message(
                embed=error_embed(
                    "このボタンは使えません",
                    "パネルのロールが減ったため、このボタンは今は無効です。「表示を更新」を押してください。",
                ),
                ephemeral=True,
            )
            return
        # 表示とロールの並びがずれていないか確かめる（Web 保存後などでメッセージが古いままのとき）。
        pressed_label = _pressed_button_label(interaction, custom_id)
        expected_label = _slot_label(panel, interaction.guild, index)
        if pressed_label is not None and pressed_label != expected_label:
            await interaction.response.send_message(
                embed=error_embed(
                    "表示が古くなっています",
                    "パネルのロールが変更されました。ボタンの表示と内容がずれているため、このままでは変更しません。\n"
                    "「表示を更新」を押すか、`/rolepanel repost` で投稿し直してから、もう一度押してください。",
                ),
                ephemeral=True,
            )
            return
        await toggle_selection(interaction, [panel.role_ids[index]])

    async def check_roles(self, interaction: discord.Interaction) -> None:
        await show_owned_roles(interaction)

    async def refresh_panel(self, interaction: discord.Interaction) -> None:
        await refresh_panel_message(interaction, self.refresh)
