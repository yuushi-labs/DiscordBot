"""サーバー権限監査スコア（Permission Audit Score）— Discord 非依存の純粋診断。

他 Bot 比較研究（2026-12-24）の Step 3-⑮。`cogs/ui.guild_validation_snapshot()` が作る
スナップショット（roles / channels / bot_top_role_position / bot_permissions /
verification_level / explicit_content_filter / mfa_level）と、`services.guild_settings.GuildSettings`
（または同じ項目を持つ辞書）を受け取り、次を返す。

- **0〜100 点の安全度スコア**とランク（A〜D）
- **改善提案（`Finding`）**: 重大度（`high` / `medium` / `low`）・理由・対処のヒント・配点
- **設定のヒント（`Hint`）**: Moriq の防御設定（ドライラン・ログチャンネル・隔離ロール等）の
  設定漏れを案内する（**スコアは下げない**）
- 集計（ロール数・チャンネル数・管理者権限のロール数・管理者権限のメンバー数）

**完全に読み取り専用**。Discord の権限を変更する処理も、DB へ書き込む処理も持たない。
管理者が自分の判断で直せるよう、問題の場所と対処の方法を日本語で示すだけにする。

誤検知を抑えるための方針:

- 危険権限の名前とビットは `services.role_validation.PERMISSION_BITS` と
  `services.tuning.DANGEROUS_ROLE_PERMISSIONS` を唯一の出どころにする。
- スナップショットに無い項目（例: 古い Bot の `verification_level`、`@everyone` の `is_default`）は
  判定せず、推測で加点も減点もしない（理由は `Hint` に残す）。
- 管理ログ・詳細監査ログのチャンネルは、`@everyone` が閲覧できる（`private` が `False`）と
  確認できたときだけ問題にする（`private` が `None` のときは確認できないので判定しない）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from services import role_validation, setup_preflight, tuning

SEV_HIGH = "high"
SEV_MEDIUM = "medium"
SEV_LOW = "low"

SEVERITY_LABELS: dict[str, str] = {SEV_HIGH: "重大", SEV_MEDIUM: "注意", SEV_LOW: "軽微"}
SEVERITY_ICONS: dict[str, str] = {SEV_HIGH: "🔴", SEV_MEDIUM: "🟠", SEV_LOW: "🟡"}
_SEVERITY_ORDER: dict[str, int] = {SEV_HIGH: 0, SEV_MEDIUM: 1, SEV_LOW: 2}

# 権限名の日本語表示（`role_validation.PERMISSION_BITS` の全項目に対応させる）。
PERMISSION_LABELS: dict[str, str] = {
    "administrator": "管理者",
    "manage_guild": "サーバーの管理",
    "manage_roles": "ロールの管理",
    "manage_channels": "チャンネルの管理",
    "manage_webhooks": "Webhook の管理",
    "manage_messages": "メッセージの管理",
    "manage_nicknames": "ニックネームの管理",
    "manage_threads": "スレッドの管理",
    "manage_expressions": "絵文字・ステッカーの管理",
    "manage_events": "イベントの管理",
    "view_audit_log": "監査ログを見る",
    "create_instant_invite": "招待を作成",
    "kick_members": "メンバーをキック",
    "ban_members": "メンバーをBAN",
    "moderate_members": "メンバーをタイムアウト",
    "mute_members": "メンバーをミュート",
    "deafen_members": "メンバーの聴取を停止",
    "move_members": "メンバーを移動",
    "mention_everyone": "@everyone へのメンション",
}

# `@everyone` に付いていたら重大な権限（サーバー全員が実行できる）。
EVERYONE_CRITICAL_PERMISSIONS: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_webhooks",
    "ban_members",
    "kick_members",
    "moderate_members",
    "mention_everyone",
)
# `@everyone` に付いていたら注意したい管理系の権限。
EVERYONE_MODERATE_PERMISSIONS: tuple[str, ...] = (
    "manage_messages",
    "manage_nicknames",
    "manage_threads",
    "manage_expressions",
    "manage_events",
    "view_audit_log",
    "create_instant_invite",
    "mute_members",
    "deafen_members",
    "move_members",
)
# チャンネル権限の上書きで `@everyone` に許可されていると危険な権限。
CHANNEL_CRITICAL_PERMISSIONS: tuple[str, ...] = ("manage_roles", "manage_webhooks", "manage_channels")
CHANNEL_MODERATE_PERMISSIONS: tuple[str, ...] = ("manage_messages", "manage_threads")

# 配点（100 点から引く）。理由とあわせて `Finding.deduction` に入れる。
DEDUCTIONS: dict[str, int] = {
    "everyone_critical": 40,
    "everyone_moderate": 12,
    "admin_roles_many": 8,
    "admin_roles_some": 3,
    "admin_members_many": 8,
    "admin_members_some": 3,
    "managed_admin_roles": 3,
    "bot_missing_permissions": 15,
    "quarantine_role_above_bot": 8,
    "quarantine_role_no_manage_roles": 8,
    "dangerous_roles_above_bot": 3,
    "everyone_channel_critical": 15,
    "everyone_channel_moderate": 8,
    "log_channel_public": 20,
    "verification_none": 5,
    "explicit_filter_disabled": 2,
    "mfa_none": 3,
}

# 管理者権限のロール・メンバーがこの数以上なら過剰付与として案内する。
ADMIN_ROLES_SOME = 3
ADMIN_ROLES_MANY = 5
ADMIN_MEMBERS_SOME = 4
ADMIN_MEMBERS_MANY = 6
DANGEROUS_ROLES_ABOVE_SOME = 3

# ランクの境界（上から順に評価する）。
RANK_THRESHOLDS: tuple[tuple[int, str, str], ...] = (
    (90, "A", "安全"),
    (75, "B", "良好"),
    (60, "C", "要確認"),
    (0, "D", "要改善"),
)

# 一覧の表示件数（Embed が長くなりすぎないように区切る）。
LIST_LIMIT = 5

_BITS: dict[str, int] = role_validation.PERMISSION_BITS


@dataclass(frozen=True, slots=True)
class Finding:
    """検出した 1 件の問題と対処のヒント。"""

    key: str
    severity: str
    title: str
    detail: str
    suggestion: str
    deduction: int


@dataclass(frozen=True, slots=True)
class Hint:
    """減点しない参考情報（Moriq の防御設定の案内・判定できなかった項目）。"""

    key: str
    title: str
    detail: str


@dataclass(frozen=True, slots=True)
class AuditResult:
    """権限監査の結果。"""

    available: bool
    reason: str | None = None
    score: int = 0
    rank: str = ""
    rank_label: str = ""
    findings: tuple[Finding, ...] = ()
    hints: tuple[Hint, ...] = ()
    role_count: int = 0
    channel_count: int = 0
    admin_role_count: int = 0
    admin_member_count: int | None = None
    admin_bot_count: int | None = None
    stats: Mapping[str, Any] = field(default_factory=dict)

    @property
    def high(self) -> tuple[Finding, ...]:
        return tuple(finding for finding in self.findings if finding.severity == SEV_HIGH)

    @property
    def medium(self) -> tuple[Finding, ...]:
        return tuple(finding for finding in self.findings if finding.severity == SEV_MEDIUM)

    @property
    def low(self) -> tuple[Finding, ...]:
        return tuple(finding for finding in self.findings if finding.severity == SEV_LOW)

    def summary(self) -> str:
        """Embed や画面向けの 1 行サマリー。"""
        if not self.available:
            return self.reason or "監査できませんでした。"
        return (
            f"重大 {len(self.high)} 件・注意 {len(self.medium)} 件・軽微 {len(self.low)} 件"
            f"（{self.score} 点・ランク {self.rank} {self.rank_label}）"
        )


def _to_int(value: Any) -> int | None:
    """整数（十進数字の文字列を含む）を厳密に読む（bool・小数・その他は `None`）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdecimal():
            return int(text)
    return None


def _bits(names: Iterable[str]) -> int:
    return sum(_BITS[name] for name in names)


def _permission_names(permissions: int, names: Iterable[str]) -> list[str]:
    """`names` のうち `permissions` に含まれるものを順番どおり返す。"""
    return [name for name in names if permissions & _BITS[name]]


def permission_text(names: Iterable[str]) -> str:
    """権限名の並びを日本語の表示にする（ロールの危険権限に無い権限は `setup_preflight` のラベルを使う）。"""
    labels = []
    for name in names:
        label = PERMISSION_LABELS.get(name) or setup_preflight.PERMISSION_LABELS.get(name) or name
        labels.append(f"「{label}」")
    return "、".join(labels)


def _join_limited(items: Sequence[str], limit: int = LIST_LIMIT) -> str:
    shown = "、".join(items[:limit])
    if len(items) > limit:
        shown += f" 他{len(items) - limit}件"
    return shown


def _setting(settings: Any, key: str, default: Any = None) -> Any:
    """設定を辞書でも `GuildSettings` のような属性オブジェクトでも読む。"""
    if settings is None:
        return default
    if isinstance(settings, Mapping):
        return settings.get(key, default)
    return getattr(settings, key, default)


def _parse_roles(snapshot: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """スナップショットの roles を正規化する（`roles` が無ければ `None`＝判定できない）。"""
    raw = snapshot.get("roles")
    if not isinstance(raw, list):
        return None
    roles: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        role_id = _to_int(item.get("id"))
        if role_id is None:
            continue
        permissions: int | None = None
        if "permissions" in item:
            value = _to_int(item.get("permissions"))
            if value is not None and value >= 0:
                permissions = value
        overwrites_raw = item.get("channel_overwrites")
        overwrites: dict[int, int] = {}
        if isinstance(overwrites_raw, Mapping):
            for raw_channel_id, entry in overwrites_raw.items():
                channel_id = _to_int(raw_channel_id)
                if channel_id is None or not isinstance(entry, Mapping):
                    continue
                allow = _to_int(entry.get("allow"))
                if allow is not None and allow >= 0:
                    overwrites[channel_id] = allow
        roles.append(
            {
                "id": role_id,
                "name": str(item.get("name") or f"ID {role_id}"),
                "position": _to_int(item.get("position")),
                "permissions": permissions,
                "managed": item.get("managed") is True,
                "is_default": item.get("is_default") is True,
                "channel_overwrites": overwrites,
            }
        )
    return roles


def _parse_channels(snapshot: Mapping[str, Any]) -> dict[int, dict[str, Any]]:
    """スナップショットの channels を ID 引きの辞書にする（表示と非公開判定用）。"""
    raw = snapshot.get("channels")
    if not isinstance(raw, list):
        return {}
    channels: dict[int, dict[str, Any]] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        channel_id = _to_int(item.get("id"))
        if channel_id is None:
            continue
        private = item.get("private")
        name = item.get("name")
        channels[channel_id] = {
            "id": channel_id,
            "name": str(name) if name else "",
            "type": str(item.get("type") or ""),
            "private": private if isinstance(private, bool) else None,
        }
    return channels


def _channel_label(channels: Mapping[int, Mapping[str, Any]], channel_id: int) -> str:
    channel = channels.get(channel_id)
    name = channel.get("name") if channel else None
    if name:
        return f"「#{name}」"
    return f"「チャンネル ID {channel_id}」"


def _rank_for(score: int) -> tuple[str, str]:
    for threshold, rank, label in RANK_THRESHOLDS:
        if score >= threshold:
            return rank, label
    return RANK_THRESHOLDS[-1][1], RANK_THRESHOLDS[-1][2]


def _unavailable(reason: str) -> AuditResult:
    return AuditResult(available=False, reason=reason)


def _everyone_findings(roles: list[dict[str, Any]], findings: list[Finding], hints: list[Hint]) -> list[dict[str, Any]]:
    """`@everyone` の危険権限を調べ、既定ロールの一覧を返す。"""
    default_roles = [role for role in roles if role["is_default"]]
    if not default_roles:
        hints.append(
            Hint(
                "everyone_unknown",
                "「@everyone」のロールを特定できませんでした",
                "スナップショットに既定ロールの印（is_default）が無いため、@everyone の権限とチャンネル上書きは判定していません。",
            )
        )
        return []
    default_role = default_roles[0]
    permissions = default_role["permissions"]
    if permissions is None:
        hints.append(
            Hint(
                "everyone_permissions_unknown",
                "「@everyone」の権限を読み取れませんでした",
                "スナップショットの権限値が欠けているため、@everyone の権限は判定していません（Bot を再起動すると改善する場合があります）。",
            )
        )
        return default_roles
    critical = _permission_names(permissions, EVERYONE_CRITICAL_PERMISSIONS)
    moderate = _permission_names(permissions, EVERYONE_MODERATE_PERMISSIONS)
    if critical:
        findings.append(
            Finding(
                key="everyone_critical",
                severity=SEV_HIGH,
                title="「@everyone」に危険な権限が付いています",
                detail=(
                    f"「@everyone」に {permission_text(critical)} が付いています。"
                    "サーバーに参加した全員がこれらの操作を実行できます。"
                ),
                suggestion=(
                    "Discord の サーバー設定 → ロール → @everyone を開き、これらの権限をオフにしてください。"
                    "必要なメンバーには個別のロールで付与します。"
                ),
                deduction=DEDUCTIONS["everyone_critical"],
            )
        )
    elif moderate:
        findings.append(
            Finding(
                key="everyone_moderate",
                severity=SEV_MEDIUM,
                title="「@everyone」に管理系の権限が付いています",
                detail=f"「@everyone」に {permission_text(moderate)} が付いています。",
                suggestion=(
                    "本当に全員へ許可する必要があるか確認し、不要なら Discord の サーバー設定 → ロール → @everyone でオフにしてください。"
                ),
                deduction=DEDUCTIONS["everyone_moderate"],
            )
        )
    return default_roles


def _admin_findings(
    roles: list[dict[str, Any]],
    *,
    admin_members: int | None,
    findings: list[Finding],
) -> list[dict[str, Any]]:
    """管理者権限を持つロール・メンバーの過剰付与を調べ、管理者ロールの一覧を返す。"""
    admin_roles = [
        role
        for role in roles
        if not role["is_default"] and role["permissions"] is not None and role["permissions"] & _BITS["administrator"]
    ]
    human_roles = [role for role in admin_roles if not role["managed"]]
    managed_roles = [role for role in admin_roles if role["managed"]]
    names = [f"「{role['name']}」" for role in human_roles]
    count = len(human_roles)
    if count >= ADMIN_ROLES_MANY:
        findings.append(
            Finding(
                key="admin_roles_many",
                severity=SEV_MEDIUM,
                title=f"「管理者」権限を持つロールが {count} 個あります",
                detail=(
                    f"対象: {_join_limited(names)}。"
                    "管理者権限はサーバーの全権限を含み、ロールの作成・BAN・Webhook など何でも実行できます。"
                ),
                suggestion=(
                    "Discord の サーバー設定 → ロール で、本当に必要なロールだけに絞ってください。"
                    "日常の管理は「サーバーの管理」「ロールの管理」「メンバーをキック」「メンバーをBAN」などの個別の権限で足りることも多いです。"
                ),
                deduction=DEDUCTIONS["admin_roles_many"],
            )
        )
    elif count >= ADMIN_ROLES_SOME:
        findings.append(
            Finding(
                key="admin_roles_some",
                severity=SEV_LOW,
                title=f"「管理者」権限を持つロールが {count} 個あります",
                detail=(
                    f"対象: {_join_limited(names)}。"
                    "管理者権限はサーバーの全権限を含みます。必要な役割に絞ると安全です。"
                ),
                suggestion="Discord の サーバー設定 → ロール で、管理者権限が本当に必要なロールだけに残してください。",
                deduction=DEDUCTIONS["admin_roles_some"],
            )
        )
    if managed_roles:
        managed_names = [f"「{role['name']}」" for role in managed_roles]
        findings.append(
            Finding(
                key="managed_admin_roles",
                severity=SEV_LOW,
                title="外部連携（Bot・連携ロール）に「管理者」権限があります",
                detail=(
                    f"対象: {_join_limited(managed_names)}。"
                    "連携先のサービスや Bot が乗っ取られると、サーバー全体を操作されるおそれがあります。"
                ),
                suggestion=(
                    "Discord の サーバー設定 → ロール で、その連携に管理者権限が本当に必要か確認し、不要なら外してください。"
                ),
                deduction=DEDUCTIONS["managed_admin_roles"],
            )
        )
    if admin_members is not None:
        if admin_members >= ADMIN_MEMBERS_MANY:
            findings.append(
                Finding(
                    key="admin_members_many",
                    severity=SEV_MEDIUM,
                    title=f"「管理者」権限を持つメンバー（人間）が {admin_members} 人います",
                    detail="管理者権限は Discord のすべての権限を含みます。多数の人に配ると、アカウントが乗っ取られたときの被害が大きくなります。",
                    suggestion=(
                        "管理者権限は必要な人だけに絞り、普段のモデレーションは管理者/Mod ロール（管理設定で指定）で行うのが安全です。"
                    ),
                    deduction=DEDUCTIONS["admin_members_many"],
                )
            )
        elif admin_members >= ADMIN_MEMBERS_SOME:
            findings.append(
                Finding(
                    key="admin_members_some",
                    severity=SEV_LOW,
                    title=f"「管理者」権限を持つメンバー（人間）が {admin_members} 人います",
                    detail="管理者権限は Discord のすべての権限を含みます。必要な人だけに絞ると安全です。",
                    suggestion="管理者権限は必要な人だけに絞り、普段のモデレーションは管理者/Mod ロールで行うのが安全です。",
                    deduction=DEDUCTIONS["admin_members_some"],
                )
            )
    return admin_roles


def _bot_findings(
    snapshot: Mapping[str, Any],
    roles: list[dict[str, Any]],
    settings: Any,
    findings: list[Finding],
    hints: list[Hint],
) -> None:
    """Bot の権限・階層と、Bot より上位のロールを調べる。"""
    bot_permissions = _to_int(snapshot.get("bot_permissions"))
    is_admin = bool(bot_permissions is not None and bot_permissions & _BITS["administrator"])
    if bot_permissions is not None and not is_admin:
        missing = [
            name
            for name in setup_preflight.CORE_BOT_PERMISSIONS
            if not bot_permissions & setup_preflight.PERMISSION_BITS[name]
        ]
        if missing:
            findings.append(
                Finding(
                    key="bot_missing_permissions",
                    severity=SEV_HIGH,
                    title="Bot に防御に必要な権限が足りていません",
                    detail=f"不足している権限: {permission_text(missing)}。このままでは荒らし対策・ログの一部が動きません。",
                    suggestion=(
                        "Discord の サーバー設定 → ロール → Moriq のロール を開き、足りない権限を付けてください"
                        "（/setup の一括プリフライトでも確認できます）。"
                    ),
                    deduction=DEDUCTIONS["bot_missing_permissions"],
                )
            )

    role_map = {role["id"]: role for role in roles}
    quarantine_id = _to_int(_setting(settings, "quarantine_role_id"))
    quarantine_role = role_map.get(quarantine_id) if quarantine_id is not None else None
    if (
        quarantine_role is not None
        and bot_permissions is not None
        and not is_admin
        and not bot_permissions & _BITS["manage_roles"]
    ):
        findings.append(
            Finding(
                key="quarantine_role_no_manage_roles",
                severity=SEV_MEDIUM,
                title="隔離ロールを設定していますが Bot に「ロールの管理」がありません",
                detail="段階的処置で隔離に進んでも、Bot がロールを付けられずタイムアウトで代用されます。",
                suggestion="Discord の サーバー設定 → ロール → Moriq のロール に「ロールの管理」を付けてください。",
                deduction=DEDUCTIONS["quarantine_role_no_manage_roles"],
            )
        )

    bot_top = _to_int(snapshot.get("bot_top_role_position"))
    if bot_top is None:
        return
    if (
        quarantine_role is not None
        and quarantine_role["position"] is not None
        and quarantine_role["position"] >= bot_top
    ):
        findings.append(
            Finding(
                key="quarantine_role_above_bot",
                severity=SEV_MEDIUM,
                title="隔離ロールが Bot の最上位ロール以上にあります",
                detail=(
                    f"隔離ロール「{quarantine_role['name']}」は Bot の最上位ロールより上（または同じ位置）にあるため、"
                    "Bot からロールを付与・剥離できません。"
                ),
                suggestion="Discord の サーバー設定 → ロール で Moriq のロールを隔離ロールより上へ移動してください。",
                deduction=DEDUCTIONS["quarantine_role_above_bot"],
            )
        )

    dangerous_bits = _bits(tuning.DANGEROUS_ROLE_PERMISSIONS)
    above_bot = [
        role
        for role in roles
        if not role["is_default"]
        and role["position"] is not None
        and role["position"] >= bot_top
        and role["permissions"] is not None
        and role["permissions"] & dangerous_bits
    ]
    if len(above_bot) >= DANGEROUS_ROLES_ABOVE_SOME:
        names = [
            f"「{role['name']}」"
            for role in sorted(above_bot, key=lambda item: (-(item["position"] or 0), item["name"]))
        ]
        findings.append(
            Finding(
                key="dangerous_roles_above_bot",
                severity=SEV_LOW,
                title=f"Bot より上位に危険な権限を持つロールが {len(above_bot)} 個あります",
                detail=(
                    f"対象: {_join_limited(names)}。"
                    "これらを持つメンバーには、Bot からタイムアウト・キック・BAN・ロール操作ができません。"
                ),
                suggestion=(
                    "荒らし対策の自動処置を効かせたい場合は、Discord の サーバー設定 → ロール で Moriq のロールを管理対象のロールより上へ移動してください"
                    "（役職の階層はサーバーの設計に関わるため、必要な範囲で構いません）。"
                ),
                deduction=DEDUCTIONS["dangerous_roles_above_bot"],
            )
        )

    protected_ids = list(_ids_setting(settings, "admin_role_ids")) + list(_ids_setting(settings, "exempt_role_ids"))
    protected_above = [
        role_map[role_id]
        for role_id in dict.fromkeys(protected_ids)
        if role_id in role_map
        and not role_map[role_id]["is_default"]
        and role_map[role_id]["position"] is not None
        and role_map[role_id]["position"] >= bot_top
    ]
    if protected_above:
        names = [f"「{role['name']}」" for role in protected_above]
        hints.append(
            Hint(
                "protected_roles_above_bot",
                "管理者/除外ロールが Bot より上位にあります",
                f"{_join_limited(names)} は Bot の最上位ロール以上にあります。"
                "そのロールを持つメンバーへのタイムアウト・BAN は Discord の仕様で実行できません（除外の扱いはそのまま有効です）。",
            )
        )


def _ids_setting(settings: Any, key: str) -> list[int]:
    raw = _setting(settings, key)
    if not isinstance(raw, (list, tuple, set)):
        return []
    result: list[int] = []
    for item in raw:
        value = _to_int(item)
        if value is not None and value > 0:
            result.append(value)
    return result


def _everyone_channel_findings(
    default_roles: list[dict[str, Any]],
    channels: Mapping[int, Mapping[str, Any]],
    findings: list[Finding],
) -> None:
    """`@everyone` のチャンネル上書きで、管理系の権限が許可されていないか調べる。"""
    default_role = next((role for role in default_roles if role["is_default"]), None)
    if default_role is None:
        return
    overwrites: Mapping[int, int] = default_role["channel_overwrites"]
    critical: list[tuple[int, list[str]]] = []
    moderate: list[tuple[int, list[str]]] = []
    for channel_id in sorted(overwrites):
        allow = overwrites[channel_id]
        critical_hits = _permission_names(allow, CHANNEL_CRITICAL_PERMISSIONS)
        if critical_hits:
            critical.append((channel_id, critical_hits))
            continue
        moderate_hits = _permission_names(allow, CHANNEL_MODERATE_PERMISSIONS)
        if moderate_hits:
            moderate.append((channel_id, moderate_hits))
    if critical:
        labels = [f"{_channel_label(channels, channel_id)}（{permission_text(hits)}）" for channel_id, hits in critical]
        used = [name for name in CHANNEL_CRITICAL_PERMISSIONS if any(name in hits for _, hits in critical)]
        findings.append(
            Finding(
                key="everyone_channel_critical",
                severity=SEV_HIGH,
                title="「@everyone」にチャンネル管理の権限が許可されています",
                detail=(
                    f"次のチャンネルで「@everyone」に{permission_text(used)}が許可されています: "
                    f"{_join_limited(labels)}。"
                ),
                suggestion=(
                    "Discord の チャンネル設定 → 権限 → @everyone で、これらの権限を拒否（または未設定）に戻してください。"
                ),
                deduction=DEDUCTIONS["everyone_channel_critical"],
            )
        )
    if moderate:
        labels = [f"{_channel_label(channels, channel_id)}（{permission_text(hits)}）" for channel_id, hits in moderate]
        used = [name for name in CHANNEL_MODERATE_PERMISSIONS if any(name in hits for _, hits in moderate)]
        findings.append(
            Finding(
                key="everyone_channel_moderate",
                severity=SEV_MEDIUM,
                title="「@everyone」にチャンネル内の管理権限が許可されています",
                detail=(
                    f"次のチャンネルで「@everyone」に{permission_text(used)}が許可されています: {_join_limited(labels)}。"
                ),
                suggestion=(
                    "Discord の チャンネル設定 → 権限 → @everyone で、これらの権限を拒否（または未設定）に戻してください。"
                ),
                deduction=DEDUCTIONS["everyone_channel_moderate"],
            )
        )


def _log_channel_findings(
    channels: Mapping[int, Mapping[str, Any]],
    settings: Any,
    logging_log_channel_id: int | None,
    findings: list[Finding],
) -> None:
    """管理ログ・詳細監査ログのチャンネルが `@everyone` に公開されていないか調べる。"""
    targets: list[tuple[str, int]] = []
    log_channel_id = _to_int(_setting(settings, "log_channel_id"))
    if log_channel_id is not None:
        targets.append(("管理ログチャンネル", log_channel_id))
    if logging_log_channel_id is not None:
        targets.append(("詳細監査ログの送信先", logging_log_channel_id))
    public: list[str] = []
    seen: set[int] = set()
    for label, channel_id in targets:
        if channel_id in seen:
            continue
        seen.add(channel_id)
        channel = channels.get(channel_id)
        if channel is None or channel["private"] is not False:
            continue
        public.append(f"{label}{_channel_label(channels, channel_id)}")
    if public:
        findings.append(
            Finding(
                key="log_channel_public",
                severity=SEV_HIGH,
                title="ログチャンネルが「@everyone」に公開されています",
                detail=(
                    f"{_join_limited(public)} は「@everyone」が閲覧できるチャンネルです。"
                    "チケットの会話ログや処罰の記録が全員に見える状態です。"
                ),
                suggestion=(
                    "Discord の チャンネル設定 → 権限 で「@everyone」の「チャンネルを見る」を拒否するか、"
                    "非公開のログチャンネルに変更してください（管理設定から選び直すこともできます）。"
                ),
                deduction=DEDUCTIONS["log_channel_public"],
            )
        )


def _server_setting_findings(snapshot: Mapping[str, Any], findings: list[Finding]) -> None:
    """サーバーのモデレーション・2FA 設定を調べる（スナップショットにある項目だけ）。"""
    verification = snapshot.get("verification_level")
    if isinstance(verification, str) and verification.strip().lower() == "none":
        findings.append(
            Finding(
                key="verification_none",
                severity=SEV_MEDIUM,
                title="参加時のメンバーシップ検証レベルが「なし」です",
                detail="新しく参加するメンバーに Discord 側の検証（メール確認など）を求めていません。",
                suggestion=(
                    "Discord の サーバー設定 → モデレーション → メンバーシップの検証レベル を「低」以上に設定すると、"
                    "荒らしの参加を抑えられます。"
                ),
                deduction=DEDUCTIONS["verification_none"],
            )
        )
    explicit = snapshot.get("explicit_content_filter")
    if isinstance(explicit, str) and explicit.strip().lower() == "disabled":
        findings.append(
            Finding(
                key="explicit_filter_disabled",
                severity=SEV_LOW,
                title="露骨なコンテンツのフィルタが無効です",
                detail="Discord の明示的なコンテンツフィルタが「スキャンしない」になっています。",
                suggestion=(
                    "Discord の サーバー設定 → モデレーション → 露骨なコンテンツのフィルタ を"
                    "「すべてのメンバーをスキャン」などに設定してください（年齢制限のないサーバー向け）。"
                ),
                deduction=DEDUCTIONS["explicit_filter_disabled"],
            )
        )
    mfa = snapshot.get("mfa_level")
    # discord.py の `MFALevel` の名前は `disabled` / `require_2fa`（念のため旧名の `none` も扱う）。
    if isinstance(mfa, str) and mfa.strip().lower() in {"disabled", "none"}:
        findings.append(
            Finding(
                key="mfa_none",
                severity=SEV_LOW,
                title="管理者操作の 2 段階認証が必須になっていません",
                detail="管理者権限を持つメンバーが 2 段階認証なしで操作できます。",
                suggestion=(
                    "Discord の サーバー設定 → モデレーション → 管理者の 2 ファクタ認証を必須にする を ON にすると安全です"
                    "（管理者全員に 2FA の設定が要ります）。"
                ),
                deduction=DEDUCTIONS["mfa_none"],
            )
        )


def _moriq_hints(settings: Any, hints: list[Hint]) -> None:
    """Moriq の防御設定の設定漏れを、減点せずに案内する。"""
    if settings is None:
        return
    if bool(_setting(settings, "dry_run", False)):
        hints.append(
            Hint(
                "dry_run",
                "お試し監視（ドライラン）が ON です",
                "検知の記録だけを行い、削除・タイムアウトなどの処置は実行しません。本番運用の準備ができたら、管理設定から OFF にできます"
                "（この項目は減点対象ではありません）。",
            )
        )
    if _to_int(_setting(settings, "log_channel_id")) in (None, 0):
        hints.append(
            Hint(
                "log_channel_missing",
                "管理ログチャンネルが未設定です",
                "荒らし対策の記録先が未設定です。/setup または管理設定から非公開のログチャンネルを指定すると、検知や処罰の記録を残せます。",
            )
        )
    if _to_int(_setting(settings, "quarantine_role_id")) in (None, 0):
        hints.append(
            Hint(
                "quarantine_missing",
                "隔離ロールが未設定です",
                "段階的処置の「隔離」まで進んだときにメンバーへ付けるロールがありません（/setup で自動作成できます）。",
            )
        )
    if not _ids_setting(settings, "admin_role_ids"):
        hints.append(
            Hint(
                "admin_roles_missing",
                "管理者/Mod ロールが未設定です",
                "Discord の権限を持たないメンバーを Bot のモデレーターとして扱いたい場合に、管理設定で指定します。",
            )
        )


def analyze(
    snapshot: Mapping[str, Any] | None,
    settings: Any = None,
    *,
    admin_members: int | None = None,
    admin_bots: int | None = None,
    logging_log_channel_id: int | None = None,
) -> AuditResult:
    """スナップショットと設定から権限監査スコアを計算する（読み取り専用・同期）。

    `snapshot` が無い（Bot 未起動・未参加）ときやロール一覧が読めないときは
    `available=False` と理由を返す。`admin_members` / `admin_bots` は Bot 側が
    `count_admin_members()` で数えた実人数（取れなければ `None`）。
    """
    if not snapshot:
        return _unavailable(
            "Bot が起動していないか、このサーバーに参加していないため、権限監査を実行できません（Bot を起動してから開いてください）。"
        )
    roles = _parse_roles(snapshot)
    if roles is None:
        return _unavailable(
            "Bot の状態（ロール一覧）を取得できないため、権限監査を実行できません（Bot を再起動してください）。"
        )
    channels = _parse_channels(snapshot)

    findings: list[Finding] = []
    hints: list[Hint] = []

    default_roles = _everyone_findings(roles, findings, hints)
    admin_roles = _admin_findings(roles, admin_members=admin_members, findings=findings)
    _bot_findings(snapshot, roles, settings, findings, hints)
    _everyone_channel_findings(default_roles, channels, findings)
    _log_channel_findings(channels, settings, logging_log_channel_id, findings)
    _server_setting_findings(snapshot, findings)
    _moriq_hints(settings, hints)

    if admin_members is None:
        hints.append(
            Hint(
                "admin_members_unavailable",
                "管理者権限の人数は確認できませんでした",
                "Bot の接続状態によってはメンバー数まで確認できないことがあります（ロール単位の判定は表示しています）。",
            )
        )
    if any(role["permissions"] is None for role in roles):
        hints.append(
            Hint(
                "role_permissions_unknown",
                "一部のロールの権限を読み取れませんでした",
                "スナップショットに権限値が欠けているロールは判定から外しています（Bot を再起動すると改善する場合があります）。",
            )
        )

    findings.sort(key=lambda finding: (_SEVERITY_ORDER.get(finding.severity, 9), -finding.deduction, finding.key))
    score = max(0, 100 - sum(finding.deduction for finding in findings))
    rank, rank_label = _rank_for(score)
    stats = {
        "roles": len(roles),
        "channels": len(channels),
        "admin_roles": len(admin_roles),
        "admin_members": admin_members,
        "admin_bots": admin_bots,
    }
    return AuditResult(
        available=True,
        reason=None,
        score=score,
        rank=rank,
        rank_label=rank_label,
        findings=tuple(findings),
        hints=tuple(hints),
        role_count=len(roles),
        channel_count=len(channels),
        admin_role_count=len(admin_roles),
        admin_member_count=admin_members,
        admin_bot_count=admin_bots,
        stats=stats,
    )
