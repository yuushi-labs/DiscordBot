"""荒らし対策 Cog で共有する定数・ラベル（Heat の段階・監視処置・`/antibot` の表示名）。

複数のモジュールから参照する値だけを置く（処理は各機能モジュール側）。
"""

from __future__ import annotations

import discord

from services import heat, moderation

_AUDIT_ACTIONS = {
    discord.AuditLogAction.channel_delete: "channel_delete",
    discord.AuditLogAction.channel_create: "channel_create",
    discord.AuditLogAction.role_delete: "role_delete",
    discord.AuditLogAction.role_create: "role_create",
    discord.AuditLogAction.ban: "ban",
    discord.AuditLogAction.kick: "kick",
}

# 追加トリガー（Step 2-⑩。既定は検知＋通知のみ。自動処罰はギルド単位の opt-in）。
# `role_update` の危険権限付与（`role_perm_grant`）と `member_role_update` の管理者付与
# （`admin_grant`）は before/after を見て判定するためここには入れない。
_EXTRA_AUDIT_ACTIONS = {
    discord.AuditLogAction.webhook_create: "webhook_create",
    discord.AuditLogAction.webhook_delete: "webhook_delete",
    discord.AuditLogAction.member_prune: "member_prune",
    discord.AuditLogAction.invite_delete: "invite_delete",
    discord.AuditLogAction.guild_update: "guild_update",
}

_STAGE_LABELS = {
    heat.Stage.DELETE: "削除",
    heat.Stage.WARN: "警告",
    heat.Stage.TIMEOUT: "タイムアウト",
    heat.Stage.QUARANTINE: "隔離",
    heat.Stage.KICK: "キック",
    heat.Stage.BAN: "BAN",
}

# 段階 → 処罰履歴のアクション種別（DM 通知のラベルにも使う）。
_STAGE_ACTIONS = {
    heat.Stage.WARN: moderation.ACTION_WARN,
    heat.Stage.TIMEOUT: moderation.ACTION_TIMEOUT,
    heat.Stage.QUARANTINE: moderation.ACTION_QUARANTINE,
    heat.Stage.KICK: moderation.ACTION_KICK,
    heat.Stage.BAN: moderation.ACTION_BAN,
}

# 対象メンバーへ DM で知らせる処置（警告はチャンネルで伝わるため DM しない）。
_DM_STAGES = frozenset({heat.Stage.TIMEOUT, heat.Stage.QUARANTINE, heat.Stage.KICK, heat.Stage.BAN})

# 不正な Bot 追加・外部 Bot/Webhook 監視で実際に行った処置の表示名。
_GUARD_ACTION_LABELS = {
    "bot_kick": "Bot をキック",
    "bot_ban": "Bot を BAN",
    "actor_timeout": "実行者をタイムアウト",
    "role_strip": "実行者の危険権限ロールを剥離",
    "delete": "投稿を削除",
    "webhook_delete": "Webhook を削除",
}

# 分散スパムの通知に並べる投稿者の上限（Embed の長さ制限を守る）。
_CROSS_ALERT_USER_LIMIT = 8
# チャンネル履歴をメモリから捨てるまでの猶予（最終投稿からこの秒数を超えたら捨てる）。
_CHANNEL_HISTORY_IDLE_SECONDS = 120


def _describe_guard_actions(actions: list[str]) -> str:
    """実行した処置の一覧を日本語にする（1 つも無ければ「未実施」）。"""
    if not actions:
        return "処置なし"
    return "、".join(_GUARD_ACTION_LABELS.get(action, action) for action in actions)


_ANTIBOT_USAGE = (
    "`.!antibot status` / `on` / `off` / `webhook_on` / `webhook_off` / `autodelete_on` / `autodelete_off`\n"
    "`allowbot <Bot ID>` / `unallowbot <Bot ID>` / `allowwebhook <Webhook ID>` / "
    "`unallowwebhook <Webhook ID>` / `exempt <#チャンネル>` / `unexempt <#チャンネル>`"
)

_ANTIBOT_TOGGLE_LABELS = {
    "anti_bot_add_enabled": "不正なBot追加の監視",
    "bot_webhook_guard_enabled": "外部Bot/Webhookの投稿監視",
    "webhook_auto_delete_enabled": "Webhookの自動削除",
}

_ANTIBOT_LIST_LABELS = {
    "allowed_bot_ids": "許可Bot",
    "allowed_webhook_ids": "許可Webhook",
    "bot_guard_exempt_channel_ids": "監視除外チャンネル",
}
