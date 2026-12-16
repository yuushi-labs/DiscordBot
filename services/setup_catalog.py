"""`/setup` 司令塔の共通機能カタログ（Discord 非依存）。

「巨大な一枚フォーム」ではなく、**初期セットアップの司令塔**として、
既存機能を 1 つのカタログに並べ、次の 4 点を構造化して返す（第 1 弾）。

- 必須 / 任意（`requirement`）
- 現在の状態（完了 / 未設定 / 意図的OFF / 権限不足 / 要手動対応）＝ **完了の定義**
- 必要な権限（Bot のギルド権限）と始め方（コマンド・画面）

**完了の定義（未設定と意図的OFFを混ぜない）**: 「未設定」はまだ一度も設定していない状態、
「意図的OFF」は設定したうえで OFF にしている状態で、別の状態として数える。区別は
各機能の設定行の有無（`updated_at` など、その機能自身が保存した証拠）で行う。
証拠が無いもの（ギルド設定のフラグだけを持つ AI 監視など）は「意図的OFF」と断定せず
「未設定」のままにする（履歴が無いことを「OFF にした」と読み替えない）。

カタログの状態は `services/setup_preflight.run()` の診断結果と突き合わせ、権限不足
（Bot に権限が無い）と要手動対応（Bot からは直せない：公開になったログチャンネル、
削除されたロール、Bot より上のロール）を分けて示す。読み取りのみで、書き込みはしない。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from services import setup_preflight
from services import starboard as starboard_service

REQUIRED = "required"
OPTIONAL = "optional"

REQUIREMENT_LABELS: dict[str, str] = {REQUIRED: "必須", OPTIONAL: "任意"}

PRESET_LABELS: dict[str, str] = {"relaxed": "ゆるめ", "standard": "標準", "strict": "厳格"}

_WEBHOOK_CHANNEL_TYPES = frozenset({"text", "news", "forum", "public_thread", "private_thread"})
"""Webhook を作れるチャンネルの種別（Webhook の自動削除の診断に使う）。"""


class FeatureStatus(StrEnum):
    """機能の状態（完了の定義）。「未設定」と「意図的OFF」は必ず別に数える。"""

    COMPLETE = "complete"
    UNSET = "unset"
    OFF = "off"
    MISSING_PERMISSION = "missing_permission"
    MANUAL = "manual"


STATUS_LABELS: dict[FeatureStatus, str] = {
    FeatureStatus.COMPLETE: "✅ 完了",
    FeatureStatus.UNSET: "⬜ 未設定",
    FeatureStatus.OFF: "⏸️ 意図的OFF",
    FeatureStatus.MISSING_PERMISSION: "🔒 権限不足",
    FeatureStatus.MANUAL: "📝 要手動対応",
}

CATEGORY_LABELS: dict[str, str] = {
    "core": "🛡️ 基本セットアップ（必須）",
    "safety": "🚨 安全・検知",
    "guide": "👋 案内・ロール",
    "ops": "🧰 運用",
}
CATEGORY_ORDER: tuple[str, ...] = ("core", "safety", "guide", "ops")


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    """カタログの 1 機能（静的な定義）。"""

    key: str
    label: str
    category: str
    requirement: str
    summary: str
    setup_hint: str
    permissions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FeatureState:
    """機能の現在の状態（評価結果）。"""

    status: FeatureStatus
    detail: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True)
class FeatureItem:
    """カタログの 1 行（定義＋状態）。"""

    spec: FeatureSpec
    status: FeatureStatus
    detail: str = ""
    reason: str = ""

    @property
    def key(self) -> str:
        return self.spec.key

    @property
    def label(self) -> str:
        return self.spec.label

    @property
    def required(self) -> bool:
        return self.spec.requirement == REQUIRED

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]

    @property
    def requirement_label(self) -> str:
        return REQUIREMENT_LABELS[self.spec.requirement]

    @property
    def needs_action(self) -> bool:
        """人の手が要る状態か（権限不足・要手動対応）。"""
        return self.status in {FeatureStatus.MISSING_PERMISSION, FeatureStatus.MANUAL}


@dataclass(frozen=True, slots=True)
class Checklist:
    """機能チェックリスト（カタログの評価結果のまとまり）。"""

    items: tuple[FeatureItem, ...]
    preflight: setup_preflight.PreflightResult
    # 読み取れなかったもの（「未設定」「記録なし」と混同しないために画面へ出す）。
    read_problems: tuple[str, ...] = ()

    def counts(self) -> dict[FeatureStatus, int]:
        counts = dict.fromkeys(FeatureStatus, 0)
        for item in self.items:
            counts[item.status] += 1
        return counts

    def by_category(self) -> dict[str, tuple[FeatureItem, ...]]:
        grouped: dict[str, list[FeatureItem]] = {key: [] for key in CATEGORY_ORDER}
        for item in self.items:
            grouped.setdefault(item.spec.category, []).append(item)
        return {key: tuple(values) for key, values in grouped.items() if values}

    @property
    def required_items(self) -> tuple[FeatureItem, ...]:
        return tuple(item for item in self.items if item.required)

    @property
    def required_remaining(self) -> tuple[FeatureItem, ...]:
        return tuple(item for item in self.required_items if item.status is not FeatureStatus.COMPLETE)

    def summary(self) -> str:
        """1 行の要約（ダッシュボードとチェックリストの見出しに使う）。"""
        required = self.required_items
        done = len(required) - len(self.required_remaining)
        counts = self.counts()
        parts = [f"必須 {done}/{len(required)} 完了"]
        for status in (
            FeatureStatus.COMPLETE,
            FeatureStatus.UNSET,
            FeatureStatus.OFF,
            FeatureStatus.MISSING_PERMISSION,
            FeatureStatus.MANUAL,
        ):
            parts.append(f"{STATUS_LABELS[status]} {counts[status]}")
        return "・".join(parts)


# --------------------------------------------------------------------------- #
# カタログ（並び順がそのまま画面の順）
# --------------------------------------------------------------------------- #
CATALOG: tuple[FeatureSpec, ...] = (
    FeatureSpec(
        key="antispam",
        label="荒らし対策の土台（Heat・アンチスパム・アンチレイド・Anti-Nuke）",
        category="core",
        requirement=REQUIRED,
        summary="スパム・レイド・管理体制の破壊を検知して、プリセットの厳しさで段階的に処置します。",
        setup_hint="`/setup` の Step 1（プリセットとお試し監視）。変更はダッシュボードの「プリセット変更」",
        permissions=(
            "view_channel",
            "send_messages",
            "embed_links",
            "read_message_history",
            "manage_messages",
            "moderate_members",
            "kick_members",
            "ban_members",
            "view_audit_log",
        ),
    ),
    FeatureSpec(
        key="log_channel",
        label="ログチャンネル（管理ログ・検知ログ）",
        category="core",
        requirement=REQUIRED,
        summary="処罰・検知・チケットの会話ログの送信先。`@everyone` が見られない非公開チャンネルだけを使います。",
        setup_hint="`/setup` の Step 2（`✨ #mod-log を自動作成` か既存の非公開チャンネル）",
        permissions=("view_channel", "send_messages", "embed_links"),
    ),
    FeatureSpec(
        key="mod_roles",
        label="管理者/Mod ロール・除外ロール",
        category="core",
        requirement=REQUIRED,
        summary="処罰と誤検知解除を操作できるロールと、荒らし検知から除外するロール（他 Bot・信頼メンバー）。",
        setup_hint="`/setup` の Step 3（`RoleSelect` で選ぶ。ID の手入力は不要）",
    ),
    FeatureSpec(
        key="quarantine",
        label="隔離ロール（任意）",
        category="safety",
        requirement=OPTIONAL,
        summary="段階的処置の隔離段で使うロール。未設定なら Discord 標準のタイムアウトまでで止めます。",
        setup_hint="`/setup` の Step 4（既存ロールを選ぶか `🛡️ 隔離ロールを自動作成`）",
        permissions=("manage_roles",),
    ),
    FeatureSpec(
        key="audit_log",
        label="詳細監査ログ（logging）",
        category="safety",
        requirement=OPTIONAL,
        summary="削除・編集・参加/退出・処罰・構成変更を非公開チャンネルへ記録します（既定 OFF）。",
        setup_hint="`/logging toggle on`・`/logging channel`・`/logging retention`（すべて管理者）",
        permissions=("view_channel", "send_messages", "embed_links"),
    ),
    FeatureSpec(
        key="ai_moderation",
        label="AI モデレーション（Jev AI・既定 OFF）",
        category="safety",
        requirement=OPTIONAL,
        summary="ローカル判定で何も検知しなかった投稿だけを AI で補助判定します。AI 単独の Kick/BAN はしません。",
        setup_hint="`/ai on`（管理者）。しきい値はダッシュボードの「AI 設定変更」",
        permissions=("manage_messages", "moderate_members"),
    ),
    FeatureSpec(
        key="bot_guard",
        label="不正 Bot・Webhook 監視（既定 OFF）",
        category="safety",
        requirement=OPTIONAL,
        summary="許可していない Bot の追加と、外部 Bot・Webhook の投稿を監視します。",
        setup_hint="`/antibot`（状態確認・切替）",
        permissions=("manage_messages", "kick_members", "ban_members"),
    ),
    FeatureSpec(
        key="welcome",
        label="ウェルカム（入室・退室メッセージ）",
        category="guide",
        requirement=OPTIONAL,
        summary="入室・退室メッセージと、参加時の自動付与ロール（既定 OFF）。",
        setup_hint="`/welcome setup`・ダッシュボードの「ウェルカム設定」",
        permissions=("view_channel", "send_messages", "embed_links", "manage_roles"),
    ),
    FeatureSpec(
        key="verify",
        label="認証パネル（Verify・既定 OFF）",
        category="guide",
        requirement=OPTIONAL,
        summary="押すだけで通る簡易ゲート（`button`）か計算問題（`math`）で認証済みロールを配ります。",
        setup_hint="`/verify setup`（`manage_roles`）",
        permissions=("view_channel", "send_messages", "embed_links", "manage_roles"),
    ),
    FeatureSpec(
        key="levels",
        label="レベル・XP（既定 OFF）",
        category="guide",
        requirement=OPTIONAL,
        summary="メッセージで XP を貯めてランキングを出し、レベルに応じた報酬ロールを配ります。",
        setup_hint="`/levels toggle on`・`/levels reward`（すべて管理者）",
        permissions=("manage_roles",),
    ),
    FeatureSpec(
        key="tickets",
        label="サポートチケット",
        category="ops",
        requirement=OPTIONAL,
        summary="パネルから専用チャンネルを開き、担当・終了時に会話ログを残します。",
        setup_hint="`/ticket panel`（設置）・`/ticket status`",
        permissions=("manage_channels", "view_channel", "send_messages", "embed_links", "attach_files"),
    ),
    FeatureSpec(
        key="tempvoice",
        label="自動ボイスチャンネル（既定 OFF）",
        category="ops",
        requirement=OPTIONAL,
        summary="ハブ VC に入った人へ個人用の一時ボイスチャンネルを作り、部屋主用のパネルを出します。",
        setup_hint="`/tempvoice setup`（ハブ VC を指定）・`/tempvoice status`",
        permissions=("view_channel", "manage_channels", "move_members"),
    ),
    FeatureSpec(
        key="announce",
        label="定期アナウンス（既定 OFF）",
        category="ops",
        requirement=OPTIONAL,
        summary="毎日・毎週の決まった時刻に、決まった文面を Embed で自動投稿します（タイムゾーン対応）。",
        setup_hint="`/announce add`・`/announce toggle`・`/announce test`（設定は `manage_guild`）",
        permissions=("view_channel", "send_messages", "embed_links"),
    ),
    FeatureSpec(
        key="starboard",
        label="スターボード（既定 OFF）",
        category="ops",
        requirement=OPTIONAL,
        summary="リアクションを集めた投稿を転載先チャンネルへ紹介します（転載元は明示許可制）。",
        setup_hint="`/starboard toggle on`・`/starboard channel`・`/starboard allow`（すべて管理者）",
        permissions=("view_channel", "send_messages", "embed_links", "add_reactions"),
    ),
    FeatureSpec(
        key="sticky",
        label="固定メッセージ（sticky・既定 OFF）",
        category="ops",
        requirement=OPTIONAL,
        summary="チャンネルのいちばん下に残る固定メッセージ（Embed）を貼り直し続けます。",
        setup_hint="`/sticky set`・`/sticky toggle on`（すべて管理者）",
        permissions=("view_channel", "send_messages", "embed_links", "manage_messages"),
    ),
    FeatureSpec(
        key="backup",
        label="サーバー構成バックアップ",
        category="ops",
        requirement=OPTIONAL,
        summary="チャンネル・ロール・権限のスナップショット（最大 3 枠）と定期自動保存（既定 OFF）。",
        setup_hint="`/backup create`・`/backup auto toggle`（`manage_guild`）・復元は `/backup restore`",
    ),
)

_SPECS: dict[str, FeatureSpec] = {spec.key: spec for spec in CATALOG}

# 下書きの項目 → 機能キー（保存できなかった理由を、どの機能として残すか）。
DRAFT_ITEM_FEATURES: dict[str, str] = {
    "preset": "antispam",
    "dry_run": "antispam",
    "log_channel_id": "log_channel",
    "admin_role_ids": "mod_roles",
    "exempt_role_ids": "mod_roles",
    "quarantine_role_id": "quarantine",
    "ai_moderation_enabled": "ai_moderation",
    "ai_dry_run": "ai_moderation",
    "ai_excluded_channel_ids": "ai_moderation",
    "ai_gray_threshold": "ai_moderation",
    "ai_out_threshold": "ai_moderation",
    "ai_gray_heat": "ai_moderation",
    "ai_out_heat": "ai_moderation",
    "ai_out_action": "ai_moderation",
    "ai_min_confidence": "ai_moderation",
}


# --------------------------------------------------------------------------- #
# スナップショットの組み立て（Bot 側で設定を読み終えたあとに呼ぶ）
# --------------------------------------------------------------------------- #
def _int(value: Any) -> int | None:
    """ID・数値を安全に整数にする（文字列は十進数字だけ）。

    `int("1_2")` は `12` を返すため、桁区切りや符号を含む文字列を ID として解釈しない。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text.isdecimal():
            return None
        value = text
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _int_list(values: Any) -> list[int]:
    if values is None:
        return []
    if isinstance(values, int | str):
        number = _int(values)
        return [number] if number is not None else []
    if not isinstance(values, Iterable) or isinstance(values, Mapping):
        return []
    return [number for item in values if (number := _int(item)) is not None]


def build_snapshot(
    *,
    guild_id: int,
    settings: Mapping[str, Any] | None,
    features: Mapping[str, Mapping[str, Any]] | None = None,
    roles: Iterable[Mapping[str, Any]] = (),
    channels: Iterable[Mapping[str, Any]] = (),
    bot_permissions: int = 0,
    bot_top_role_position: int | None = None,
    assets: Iterable[Mapping[str, Any]] = (),
    blocked: Mapping[str, str] | None = None,
    settings_unknown: bool = False,
    assets_unknown: bool = False,
    blocked_unknown: bool = False,
) -> dict[str, Any]:
    """カタログ・プリフライトへ渡すスナップショットを作る（形を 1 か所に固定する）。

    `features` は機能ごとの設定を、評価に要る項目だけに絞った辞書で渡す
    （例: `{"logging": {"enabled": True, "log_channel_id": 11, "configured": True}}`）。
    `*_unknown` は「読み取れなかった」印で、空の設定・記録なしと区別する。
    """
    return {
        "guild_id": guild_id,
        "settings": dict(settings) if settings is not None else None,
        "settings_unknown": bool(settings_unknown),
        "features": {key: dict(value) for key, value in (features or {}).items()},
        "roles": [dict(role) for role in roles],
        "channels": [dict(channel) for channel in channels],
        "bot_permissions": int(bot_permissions or 0),
        "bot_top_role_position": _int(bot_top_role_position),
        "assets": [dict(asset) for asset in assets],
        "assets_unknown": bool(assets_unknown),
        "blocked": dict(blocked or {}),
        "blocked_unknown": bool(blocked_unknown),
    }


# --------------------------------------------------------------------------- #
# 評価のヘルパー
# --------------------------------------------------------------------------- #
def _settings(snapshot: Mapping[str, Any]) -> Mapping[str, Any] | None:
    settings = snapshot.get("settings")
    return settings if isinstance(settings, Mapping) else None


def _feature(snapshot: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    features = snapshot.get("features")
    if not isinstance(features, Mapping):
        return {}
    value = features.get(key)
    return value if isinstance(value, Mapping) else {}


def _rows_by_id(rows: Any) -> dict[int, Mapping[str, Any]]:
    if not isinstance(rows, Iterable) or isinstance(rows, Mapping):
        return {}
    result: dict[int, Mapping[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_id = _int(row.get("id"))
        if row_id is not None:
            result[row_id] = row
    return result


def _channel_label(snapshot: Mapping[str, Any], channel_id: int | None) -> str:
    if channel_id is None:
        return "未設定"
    channel = _rows_by_id(snapshot.get("channels")).get(channel_id)
    if channel is None:
        return f"`{channel_id}`（見つかりません）"
    name = channel.get("name")
    return f"#{name}" if name else f"`{channel_id}`"


def _role_label(snapshot: Mapping[str, Any], role_id: int) -> str:
    role = _rows_by_id(snapshot.get("roles")).get(role_id)
    if role is None:
        return f"`{role_id}`（見つかりません）"
    name = role.get("name")
    return f"@{name}" if name else f"`{role_id}`"


def _missing_channel(snapshot: Mapping[str, Any], channel_id: int | None) -> bool:
    """そのチャンネルがスナップショットに無いか（スナップショット自体が空なら判定しない）。"""
    channels = _rows_by_id(snapshot.get("channels"))
    if not channels:
        return False
    return channel_id is not None and channel_id not in channels


def _channel_cannot_send(snapshot: Mapping[str, Any], channel_id: int | None) -> bool:
    """そのチャンネルが実在し、Bot が投稿できないと分かっているか。"""
    row = _channel_row(snapshot, channel_id)
    return row is not None and row.get("bot_can_send") is False


def _starboard_source_usable(snapshot: Mapping[str, Any], channel_id: int) -> bool:
    """転載元として使えるか（実行側と同じ基準で判定する）。

    `starboard_service.channel_problem()` は公開・NSFW・閲覧制限を見る（送信権限は見ない）。
    スナップショットに情報が無い場合は安全側（使えない）に倒す。
    """
    channel = _channel_row(snapshot, channel_id)
    if channel is None:
        return False
    return (
        starboard_service.channel_problem(
            is_text=str(channel.get("type") or "") in {"text", "news"},
            nsfw=bool(channel.get("nsfw")),
            everyone_can_view=channel.get("private") is False,
            restricted=bool(channel.get("restricted")),
        )
        is None
    )


def _channel_usable(snapshot: Mapping[str, Any], channel_id: int | None, *, public: bool = False) -> bool:
    """その ID のチャンネルが実在し、Bot が投稿できる見通しがあるか。

    `public=True` のときは `@everyone` が見られる（非公開でない）ことも要求する
    （スターボードの転載元など、公開が前提の用途）。確認できない値は安全側（使えない）に倒す。
    """
    channel = _channel_row(snapshot, channel_id)
    if channel is None:
        return False
    if channel.get("bot_can_send") is False:
        return False
    # `public=True` は `@everyone` が見られること（`private` が明示的に False）を要求する。
    return not (public and channel.get("private") is not False)


def _channel_exists(snapshot: Mapping[str, Any], channel_id: int | None) -> bool:
    """その ID のチャンネルが実在するか（Bot が投稿できるかは問わない）。

    既に投稿し終えたパネル（チケットパネル）の判定に使う。投稿先で Bot の送信権限だけを
    外しても、**残っているパネルのボタンは押せる**（チケット作成の案内は新しく作った
    チャンネルへ送る）。送信権限の不足を「チャンネルが無い」と表示して再設置を案内しない。
    """
    return _channel_row(snapshot, channel_id) is not None


def _missing_roles(snapshot: Mapping[str, Any], role_ids: Iterable[int]) -> list[int]:
    """スナップショットに無いロールの ID（スナップショット自体が空なら判定しない）。"""
    roles = _rows_by_id(snapshot.get("roles"))
    if not roles:
        return []
    return [role_id for role_id in role_ids if role_id not in roles]


def _role_labels(snapshot: Mapping[str, Any], role_ids: Iterable[int], *, empty: str = "なし") -> str:
    values = list(dict.fromkeys(role_ids))
    if not values:
        return empty
    shown = "・".join(_role_label(snapshot, role_id) for role_id in values[:5])
    if len(values) > 5:
        shown += f" 他{len(values) - 5}件"
    return shown


def _on_off(value: Any) -> str:
    return "ON" if bool(value) else "OFF"


# --------------------------------------------------------------------------- #
# 機能ごとの評価（完了の定義）
# --------------------------------------------------------------------------- #
def _eval_antispam(snapshot: Mapping[str, Any]) -> FeatureState:
    settings = _settings(snapshot)
    if not settings or not settings.get("exists"):
        return FeatureState(
            FeatureStatus.UNSET,
            "プリセットが未選択です。",
            "`/setup` を実行して、まずプリセット（ゆるめ / 標準 / 厳格）を選んでください。",
        )
    preset = str(settings.get("preset") or "")
    label = PRESET_LABELS.get(preset, preset or "未選択")
    mode = "お試し監視（処罰せず検知だけ）" if settings.get("dry_run", True) else "本番（実際に処置します）"
    return FeatureState(FeatureStatus.COMPLETE, f"プリセット: {label}／{mode}（常時 ON）")


def _eval_log_channel(snapshot: Mapping[str, Any]) -> FeatureState:
    settings = _settings(snapshot)
    channel_id = _int((settings or {}).get("log_channel_id"))
    if channel_id is None:
        return FeatureState(
            FeatureStatus.UNSET,
            "送信先が未設定です。",
            "`/setup` の Step 2 で非公開チャンネルを選ぶか、`✨ #mod-log を自動作成` を使ってください。",
        )
    return FeatureState(FeatureStatus.COMPLETE, f"送信先: {_channel_label(snapshot, channel_id)}")


def _eval_mod_roles(snapshot: Mapping[str, Any]) -> FeatureState:
    settings = _settings(snapshot)
    admin = _int_list((settings or {}).get("admin_role_ids"))
    exempt = _int_list((settings or {}).get("exempt_role_ids"))
    if not admin:
        return FeatureState(
            FeatureStatus.UNSET,
            "管理者/Mod ロールが未設定です。",
            "`/setup` の Step 3 で、処罰を任せるロールを選んでください。",
        )
    detail = f"管理者/Mod: {_role_labels(snapshot, admin)}／除外: {_role_labels(snapshot, exempt)}"
    guild_id = _int(snapshot.get("guild_id"))
    if guild_id is not None and guild_id in admin:
        detail += "\n`@everyone` はモデレーターとして扱いません（保存時に除外されます）。"
    missing = _missing_roles(snapshot, admin)
    missing_exempt = _missing_roles(snapshot, exempt)
    if missing or missing_exempt:
        # 除外ロールも「役割の一覧」として保存済みの値なので、削除されていれば同じく要手動対応にする
        # （管理者/Mod だけを見ると、詳細では「見つかりません」と出るのに完了、という食い違いになる）。
        parts = []
        if missing:
            parts.append(f"管理者/Mod ロールのうち {len(missing)} 件")
        if missing_exempt:
            parts.append(f"除外ロールのうち {len(missing_exempt)} 件")
        return FeatureState(
            FeatureStatus.MANUAL,
            detail,
            f"{'・'.join(parts)}が見つかりません（削除された可能性があります）。"
            "`/setup` の Step 3（ダッシュボードの「ロール変更」）で選び直してください。",
        )
    return FeatureState(FeatureStatus.COMPLETE, detail)


def _eval_quarantine(snapshot: Mapping[str, Any]) -> FeatureState:
    settings = _settings(snapshot) or {}
    role_id = _int(settings.get("quarantine_role_id"))
    if role_id is not None:
        return FeatureState(FeatureStatus.COMPLETE, f"隔離ロール: {_role_label(snapshot, role_id)}")
    if settings.get("exists"):
        return FeatureState(
            FeatureStatus.OFF,
            "隔離ロールを使いません（タイムアウトまでで止めます）。",
        )
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（任意）。",
        "`/setup` の Step 4 で隔離ロールを選ぶと、段階的処置の隔離段が使えます。",
    )


def _eval_audit_log(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "logging")
    channel = _int(config.get("log_channel_id"))
    if config.get("enabled"):
        detail = f"ON・送信先: {_channel_label(snapshot, channel)}・保持 {config.get('retention_days', 14)} 日"
        if channel is None:
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "送信先が未設定のため、監査ログは記録されません。`/logging channel` で非公開チャンネルを指定してください。",
            )
        return FeatureState(FeatureStatus.COMPLETE, detail)
    if config.get("configured"):
        return FeatureState(FeatureStatus.OFF, "設定は保存されていますが OFF です（記録していません）。")
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "`/logging toggle on` と `/logging channel` で非公開チャンネルを指定してください。",
    )


def _eval_ai_moderation(snapshot: Mapping[str, Any]) -> FeatureState:
    settings = _settings(snapshot) or {}
    if settings.get("ai_moderation_enabled"):
        mode = "ドライラン（判定ログのみ）" if settings.get("ai_dry_run", True) else "本番（アウト帯で削除＋処置）"
        thresholds = f"グレー {settings.get('ai_gray_threshold', 40)} / アウト {settings.get('ai_out_threshold', 70)}"
        detail = f"ON（{mode}・{thresholds}）"
        if _feature(snapshot, "ai").get("available") is False:
            # ON でも実行環境に AI の鍵が無ければ判定は動かない（設定だけでは完了にしない）。
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "AI の API キーが設定されていないため、判定は動きません（サーバーの `.env` に鍵を設定してください）。",
            )
        return FeatureState(FeatureStatus.COMPLETE, detail)
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "使うときだけ `/ai on` で有効にします（ドライランが既定）。",
    )


def _webhook_undeletable_channels(snapshot: Mapping[str, Any]) -> list[int]:
    """監視対象のうち、Bot が Webhook を削除できない（実効権限で拒否される）チャンネル。

    Webhook はテキスト系のチャンネルにしか作れないため、そこだけを見る。監視除外の
    チャンネル（スレッドは**親チャンネル**も含む。実行側 `_guard_channel_exempt()` と同じ）は
    実行側も削除しないので数えない。`bot_can_manage_webhooks` が無い（古い形の）
    スナップショットでは判定しない（未確認で誤って要対応にしない）。
    """
    settings = _settings(snapshot) or {}
    exempt = set(_int_list(settings.get("bot_guard_exempt_channel_ids")))
    rows = snapshot.get("channels")
    if not isinstance(rows, list):
        return []
    blocked: list[int] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        channel_id = _int(row.get("id"))
        if channel_id is None:
            continue
        # スレッドは親チャンネルで監視除外されていれば、実行側も削除しない（親の ID も照合する）。
        parent_id = _int(row.get("parent_id"))
        if channel_id in exempt or (parent_id is not None and parent_id in exempt):
            continue
        if str(row.get("type") or "") not in _WEBHOOK_CHANNEL_TYPES:
            continue
        if row.get("bot_can_manage_webhooks") is False:
            blocked.append(channel_id)
    return blocked


def _eval_bot_guard(snapshot: Mapping[str, Any]) -> FeatureState:
    settings = _settings(snapshot) or {}
    bot_add = bool(settings.get("anti_bot_add_enabled"))
    webhook = bool(settings.get("bot_webhook_guard_enabled"))
    auto_delete = bool(settings.get("webhook_auto_delete_enabled"))
    if bot_add or webhook:
        detail = f"不正な Bot 追加の監視: {_on_off(bot_add)}／外部 Bot・Webhook の監視: {_on_off(webhook)}"
        # Webhook の自動削除は `manage_webhooks` が無いと実行できない（実行側は権限を見て
        # 削除をあきらめる）。ON のときだけ必要権限として数え、OFF のときに要求しない。
        if webhook and auto_delete and setup_preflight.bot_missing_permissions(snapshot, ("manage_webhooks",)):
            return FeatureState(
                FeatureStatus.MANUAL,
                detail + "（Webhook の自動削除: ON）",
                "Webhook の自動削除が ON ですが、Bot に「Webhook の管理」の権限がないため、"
                "許可していない Webhook を削除できません。Discord のサーバー設定 → ロール で権限を付けるか、"
                "`/antibot` で自動削除を OFF にしてください。",
            )
        if webhook and auto_delete:
            blocked_channels = _webhook_undeletable_channels(snapshot)
            if blocked_channels:
                # ギルドの権限があっても、チャンネルの上書きで拒否されていれば実行側は
                # 削除を見送る（「完了」と言いながら動かない状態を作らない）。
                shown = "・".join(f"<#{channel_id}>" for channel_id in blocked_channels[:5])
                more = f" ほか {len(blocked_channels) - 5} 件" if len(blocked_channels) > 5 else ""
                return FeatureState(
                    FeatureStatus.MANUAL,
                    detail + "（Webhook の自動削除: ON）",
                    f"Webhook の自動削除が ON ですが、次のチャンネルでは「Webhook の管理」が拒否されているため、"
                    f"許可していない Webhook を削除できません: {shown}{more}。"
                    "チャンネルの権限（上書き）を直すか、`/antibot` で自動削除を OFF にしてください。",
                )
        return FeatureState(
            FeatureStatus.COMPLETE,
            detail,
        )
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "`/antibot` で状態を確認し、必要なときだけ ON にできます。",
    )


def _eval_welcome(snapshot: Mapping[str, Any]) -> FeatureState:
    """ウェルカムの状態。通知先と自動付与ロールの**両方**を確かめて理由を集める。

    権限不足などで戻る前に、設定側で見つからないもの（通知先・自動付与ロール）を
    すべて理由に含める（一つずつ直しては再診断を繰り返さない）。
    """
    config = _feature(snapshot, "welcome")
    channel = _int(config.get("channel_id"))
    auto_roles = _int_list(config.get("auto_role_ids"))
    if config.get("enabled"):
        detail = f"ON・通知先: {_channel_label(snapshot, channel)}"
        if auto_roles:
            detail += f"・自動付与: {_role_labels(snapshot, auto_roles)}"
        problems: list[str] = []
        if channel is None:
            problems.append(
                "通知先が未設定のため、メッセージは送られません。ダッシュボードの「ウェルカム設定」で選んでください。"
            )
        elif _missing_channel(snapshot, channel):
            problems.append(
                "通知先のチャンネルが見つかりません（削除された可能性があります）。ダッシュボードの「ウェルカム設定」で選び直してください。"
            )
        elif _channel_cannot_send(snapshot, channel):
            # チャンネルは実在しても、Bot の送信権限が無ければメッセージは送られない。
            problems.append(
                "Bot が通知先に投稿できません（閲覧・送信・埋め込みリンクの権限を確認するか、別のチャンネルを選んでください）。"
            )
        missing_roles = _missing_roles(snapshot, auto_roles)
        if missing_roles:
            problems.append(
                f"自動付与ロールのうち {len(missing_roles)} 件（{_role_labels(snapshot, missing_roles)}）が"
                "見つかりません（削除された可能性があります）。「ウェルカム設定」で選び直してください。"
            )
        if problems:
            return FeatureState(FeatureStatus.MANUAL, detail, "／".join(problems))
        return FeatureState(FeatureStatus.COMPLETE, detail)
    if config.get("configured"):
        return FeatureState(FeatureStatus.OFF, "設定は保存されていますが OFF です。")
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "`/welcome setup` か、ダッシュボードの「ウェルカム設定」から始められます。",
    )


def _eval_verify(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "verify")
    role_id = _int(config.get("verified_role_id"))
    if config.get("enabled"):
        mode = "計算問題" if config.get("mode") == "math" else "ボタン（押すだけ）"
        detail = f"ON（{mode}）・認証済みロール: {_role_label(snapshot, role_id) if role_id else '未設定'}"
        if role_id is None:
            return FeatureState(
                FeatureStatus.MANUAL, detail, "認証済みロールが未設定のため、認証しても何も配られません。"
            )
        if not config.get("posted"):
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "認証パネルが未投稿です。`/verify publish` で投稿してください。",
            )
        # 投稿済みでも、実際の投稿先・メッセージが消えていればメンバーは押せない。
        # 投稿先が分からない（スナップショットに無い）ときは削除と決めつけない。
        posted_channel = _int(config.get("posted_channel_id"))
        if posted_channel is not None and _missing_channel(snapshot, posted_channel):
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "認証パネルを投稿したチャンネルが見つかりません（削除された可能性があります）。"
                "`/verify publish` で投稿し直してください。",
            )
        if config.get("posted_present") is False:
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "認証パネルの投稿が見つかりません（削除された可能性があります）。`/verify publish` で投稿し直してください。",
            )
        if "posted_present" in config and config.get("posted_present") is None:
            # 確認できなかったことと、確認できて存在することを混同しない（削除とは決めつけない）。
            return FeatureState(
                FeatureStatus.COMPLETE,
                detail,
                "認証パネルの投稿を確認できませんでした（一時的なエラーの可能性があります）。"
                "「📋 チェックリストを読み直す」で再確認してください。",
            )
        return FeatureState(FeatureStatus.COMPLETE, detail)
    if config.get("configured"):
        return FeatureState(FeatureStatus.OFF, "設定は保存されていますが OFF です（パネルは反応しません）。")
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "`/verify setup` で設置できます（`button` は押すだけで通る簡易ゲートです）。",
    )


def _eval_levels(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "levels")
    rewards = _int_list(config.get("reward_role_ids"))
    if config.get("enabled"):
        detail = "ON（メッセージで XP を加算）"
        if rewards:
            detail += f"・報酬ロール: {_role_labels(snapshot, rewards)}"
        return FeatureState(FeatureStatus.COMPLETE, detail)
    if config.get("configured"):
        return FeatureState(FeatureStatus.OFF, "設定は保存されていますが OFF です。")
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "`/levels toggle on` で有効にできます（設定は管理者のみ）。",
    )


def _panel_channel_present(snapshot: Mapping[str, Any], entry: Mapping[str, Any]) -> bool | None:
    """パネルの投稿先チャンネルが実在するか（`True` / `False`＝無い / `None`＝確認できず）。

    `_panel_states()` が返す `channel_present` を優先する（REST で確認できたチャンネルを、
    ギルドのチャンネル一覧に無いだけで「削除済み」と読み違えない）。古い形（`channel_present`
    なし）だけ、スナップショットのチャンネル一覧で判定する。
    """
    if "channel_present" in entry:
        state = entry.get("channel_present")
        if state is True:
            return True
        return False if state is False else None
    return _channel_exists(snapshot, _int(entry.get("channel_id")))


def _eval_tickets(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "tickets")
    panels = _int(config.get("panels")) or 0
    if panels:
        detail = f"パネル {panels} 件を設置済み"
        # パネルごとに「投稿先のチャンネルが実在するか」と「投稿が実在するか」を組にして判定する
        # （別々のパネルの条件を組み合わせて「完了」にしない）。投稿先に送れるかは問わない
        # （残っているパネルは押せて、チケットの案内は新しいチャンネルへ送るため）。
        entries = config.get("panels_detail")
        if isinstance(entries, list) and entries:
            missing_channel = False
            missing_post = False
            unconfirmed = False
            any_present = False
            judged = False
            # **最後の 1 件まで見る**。正常なパネルが 1 件見つかった時点で「完了」にすると、
            # その後に控えている削除・破損したパネルを見落とす（壊れているものが 1 つでも
            # あれば、メンバーがそのパネルを開けないので要対応）。
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                judged = True
                channel_state = _panel_channel_present(snapshot, entry)
                if channel_state is False:
                    missing_channel = True
                    continue
                if channel_state is None:
                    # チャンネルの実在を確認できなかった（淺い集計でキャッシュに無い・一時エラー等）。
                    # 削除と決めつけず、「未確認」として扱う（状態を変えない）。
                    unconfirmed = True
                    continue
                presence = entry.get("present")
                if presence is True:
                    any_present = True
                elif presence is None:
                    unconfirmed = True
                else:
                    missing_post = True
            known: list[str] = []
            if missing_post:
                known.append("パネルの投稿が見つかりません（削除された可能性があります）。")
            if missing_channel:
                known.append("パネルを設置したチャンネルが見つかりません（削除された可能性があります）。")
            if known:
                # 正常なパネルが残っていても「完了」にしない（1 件でも壊れていれば要対応）。
                if unconfirmed:
                    # 確認できなかったことと、確認できて存在することを混同しない（削除とは決めつけない）。
                    # ただし、別のパネルで**判明している問題**があるなら「完了」にしない
                    # （未確認が、わかっている削除を上書きしない）。
                    return FeatureState(
                        FeatureStatus.MANUAL,
                        detail,
                        "".join(known) + "ほかのパネルは投稿を確認できませんでした。"
                        "`/ticket panel` で設置し直し、「📋 チェックリストを読み直す」で再確認してください。",
                    )
                return FeatureState(
                    FeatureStatus.MANUAL,
                    detail,
                    "".join(known) + "`/ticket panel` で設置し直してください。",
                )
            if unconfirmed:
                return FeatureState(
                    FeatureStatus.COMPLETE,
                    detail,
                    "パネルの投稿を確認できませんでした（一時的なエラーの可能性があります）。"
                    "「📋 チェックリストを読み直す」で再確認してください。",
                )
            if judged and any_present:
                return FeatureState(FeatureStatus.COMPLETE, detail)
        channel_ids = _int_list(config.get("panel_channel_ids"))
        # 投稿先が分かれば、チャンネルがまだあるかまで確かめる（送信権限は問わない）。
        if channel_ids and not any(_channel_exists(snapshot, channel_id) for channel_id in channel_ids):
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "パネルを設置したチャンネルが見つかりません（削除された可能性があります）。"
                "`/ticket panel` で設置し直してください。",
            )
        if config.get("panel_present") is False:
            # チャンネルが残っていても、パネルの投稿（押せるボタン）が消えていれば開けない。
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "パネルの投稿が見つかりません（削除された可能性があります）。`/ticket panel` で設置し直してください。",
            )
        if "panel_present" in config and config.get("panel_present") is None:
            # 確認できなかったことと、確認できて存在することを混同しない（削除とは決めつけない）。
            return FeatureState(
                FeatureStatus.COMPLETE,
                detail,
                "パネルの投稿を確認できませんでした（一時的なエラーの可能性があります）。"
                "「📋 チェックリストを読み直す」で再確認してください。",
            )
        return FeatureState(FeatureStatus.COMPLETE, detail)
    return FeatureState(
        FeatureStatus.UNSET,
        "パネルが未設置です。",
        "`/ticket panel` でパネルを投稿すると、メンバーがチケットを開けるようになります。",
    )


def _channel_row(snapshot: Mapping[str, Any], channel_id: int | None) -> Mapping[str, Any] | None:
    """スナップショットのチャンネル行（見つからなければ `None`）。"""
    if channel_id is None:
        return None
    return _rows_by_id(snapshot.get("channels")).get(channel_id)


def _eval_tempvoice(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "tempvoice")
    hub = _int(config.get("hub_channel_id"))
    if config.get("enabled") and hub is not None:
        row = _channel_row(snapshot, hub)
        if row is None:
            return FeatureState(
                FeatureStatus.MANUAL,
                f"ON・ハブ VC: {_channel_label(snapshot, hub)}",
                "ハブ VC が見つかりません（削除された可能性があります）。`/tempvoice setup` で選び直してください。",
            )
        if str(row.get("type") or "") not in {"voice", "stage"}:
            return FeatureState(
                FeatureStatus.MANUAL,
                f"ON・ハブ VC: {_channel_label(snapshot, hub)}",
                "ハブにはボイスチャンネルを指定してください（部屋を作れません）。`/tempvoice setup` で選び直してください。",
            )
        # 部屋を作るカテゴリを明示している場合は、そのカテゴリが実在し種別も正しいかを見る
        # （消えていると実行側は部屋の作成を中止する）。未指定ならハブのカテゴリに従う。
        category = _int(config.get("category_id"))
        if category is not None:
            category_row = _channel_row(snapshot, category)
            if category_row is None:
                return FeatureState(
                    FeatureStatus.MANUAL,
                    f"ON・ハブ VC: {_channel_label(snapshot, hub)}",
                    "部屋を作るカテゴリが見つかりません（削除された可能性があります）。"
                    "`/tempvoice setup` でカテゴリを選び直すか、未指定（ハブと同じカテゴリ）にしてください。",
                )
            if str(category_row.get("type") or "") != "category":
                return FeatureState(
                    FeatureStatus.MANUAL,
                    f"ON・ハブ VC: {_channel_label(snapshot, hub)}",
                    "部屋を作る場所にはカテゴリを指定してください（部屋を作れません）。`/tempvoice setup` で選び直してください。",
                )
        return FeatureState(FeatureStatus.COMPLETE, f"ON・ハブ VC: {_channel_label(snapshot, hub)}")
    if config.get("enabled"):
        return FeatureState(
            FeatureStatus.MANUAL,
            "ON ですがハブ VC が未設定です。",
            "`/tempvoice setup` でハブ VC を指定してください（部屋が作られません）。",
        )
    if config.get("configured"):
        return FeatureState(FeatureStatus.OFF, "設定は保存されていますが OFF です。")
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "`/tempvoice setup` でハブ VC を指定すると使えます。",
    )


def _eval_announce(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "announce")
    total = _int(config.get("total")) or 0
    enabled = _int(config.get("enabled")) or 0
    if total and enabled:
        detail = f"ON {enabled} 件（登録 {total} 件）"
        # 有効な登録の投稿先が実際に使えるかまで見る（削除・権限喪失なら送信は見送られる）。
        channel_ids = _int_list(config.get("enabled_channel_ids"))
        if channel_ids:
            usable = [channel_id for channel_id in channel_ids if _channel_usable(snapshot, channel_id)]
            if not usable:
                return FeatureState(
                    FeatureStatus.MANUAL,
                    detail,
                    "有効なアナウンスの投稿先がすべて使えません（削除されたか、Bot が投稿できません）。"
                    "`/announce edit` で投稿先を選び直してください。",
                )
            if len(usable) < len(channel_ids):
                return FeatureState(
                    FeatureStatus.COMPLETE,
                    detail,
                    f"{len(channel_ids) - len(usable)} 件の投稿先が使えないため、そのアナウンスは投稿されません。"
                    "`/announce edit` で投稿先を選び直してください。",
                )
        return FeatureState(FeatureStatus.COMPLETE, detail)
    if total:
        return FeatureState(
            FeatureStatus.OFF,
            f"登録は {total} 件ありますが、すべて OFF です（投稿していません）。",
        )
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "`/announce add` で作成し、`/announce toggle` で ON にしたものだけが投稿されます。",
    )


def _eval_starboard(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "starboard")
    board = _int(config.get("board_channel_id"))
    allowed = _int(config.get("allowed_channels")) or 0
    if config.get("enabled") and board is not None:
        detail = f"ON・転載先: {_channel_label(snapshot, board)}・転載元 {allowed} 件"
        if _missing_channel(snapshot, board):
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "転載先のチャンネルが見つかりません（削除された可能性があります）。`/starboard channel` で選び直してください。",
            )
        board_row = _channel_row(snapshot, board)
        if board_row is not None and board_row.get("bot_can_send") is False:
            # ギルド全体の権限が足りていても、転載先のチャンネル権限で送信を拒否されていれば
            # 転載できない（実行側は投稿をあきらめる。プリフライトのギルド権限では見えない）。
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "転載先のチャンネルに投稿できません（Bot の「メッセージを送信」権限がありません）。"
                "Discord のチャンネル設定で権限を付けるか、`/starboard channel` で別のチャンネルを選んでください。",
            )
        if not allowed:
            return FeatureState(
                FeatureStatus.MANUAL,
                detail,
                "転載元が 1 つも許可されていないため、リアクションを集めても転載されません。"
                "`/starboard allow` で対象チャンネルを許可してください。",
            )
        # 許可行が残っていても、転載元が削除・非公開・NSFW・制限付きなら転載できない。
        # 判定は実行側（`cogs/starboard.py`）と同じ `starboard_service.channel_problem()` を使い、
        # 転載元には送信権限を要求しない（投稿先は転載先で別に確認する）。
        channel_ids = _int_list(config.get("allowed_channel_ids"))
        if channel_ids:
            usable = [channel_id for channel_id in channel_ids if _starboard_source_usable(snapshot, channel_id)]
            if not usable:
                return FeatureState(
                    FeatureStatus.MANUAL,
                    detail,
                    "許可した転載元がすべて使えません（削除されたか、公開チャンネルではなくなりました）。"
                    "`/starboard allow` で対象を選び直してください。",
                )
            if len(usable) < len(channel_ids):
                return FeatureState(
                    FeatureStatus.COMPLETE,
                    detail,
                    f"許可した転載元のうち {len(channel_ids) - len(usable)} 件が使えないため、そこからの転載は行われません。"
                    "`/starboard disallow` で外すか、`/starboard allow` で選び直してください。",
                )
        return FeatureState(FeatureStatus.COMPLETE, detail)
    if config.get("enabled"):
        return FeatureState(
            FeatureStatus.MANUAL,
            "ON ですが転載先が未設定です。",
            "`/starboard channel` で転載先チャンネルを指定してください。",
        )
    if config.get("configured"):
        return FeatureState(FeatureStatus.OFF, "設定は保存されていますが OFF です。")
    return FeatureState(
        FeatureStatus.UNSET,
        "未設定です（既定 OFF）。",
        "`/starboard toggle on`・`/starboard channel`・`/starboard allow` で始められます。",
    )


def _eval_sticky(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "sticky")
    count = _int(config.get("count")) or 0
    active = _int(config.get("active"))
    paused = _int(config.get("paused"))
    detail = f"登録 {count} 件"
    if not config.get("enabled"):
        if config.get("configured") or count:
            return FeatureState(
                FeatureStatus.OFF,
                f"OFF（{detail}は残っていますが、貼り直していません）。",
            )
        return FeatureState(
            FeatureStatus.UNSET,
            "未設定です（既定 OFF）。",
            "`/sticky set` で登録し、`/sticky toggle on` で有効にします。",
        )
    if count:
        if active == 0 and paused:
            # 登録はあるが全部一時停止中（実行側は停止中の項目を処理しない）。
            return FeatureState(
                FeatureStatus.MANUAL,
                f"ON・{detail}（すべて一時停止中）",
                "登録した固定メッセージがすべて一時停止中です。`/sticky resume` で再開してください。",
            )
        return FeatureState(FeatureStatus.COMPLETE, f"ON・{detail}")
    return FeatureState(
        FeatureStatus.MANUAL,
        "ON ですが固定するメッセージが未登録です。",
        "`/sticky set` でチャンネルと本文を登録してください。",
    )


def _eval_backup(snapshot: Mapping[str, Any]) -> FeatureState:
    config = _feature(snapshot, "backup")
    count = _int(config.get("count")) or 0
    auto = _on_off(config.get("auto_enabled"))
    if count:
        return FeatureState(FeatureStatus.COMPLETE, f"バックアップ {count} 件・定期自動保存: {auto}")
    detail = f"バックアップがまだありません（定期自動保存: {auto}"
    if config.get("auto_enabled"):
        detail += "。最初の自動保存を待っています"
    detail += "）。"
    return FeatureState(
        FeatureStatus.UNSET,
        detail,
        "`/backup create` で今すぐ 1 件作れます（最大 3 枠）。",
    )


_EVALUATORS = {
    "antispam": _eval_antispam,
    "log_channel": _eval_log_channel,
    "mod_roles": _eval_mod_roles,
    "quarantine": _eval_quarantine,
    "audit_log": _eval_audit_log,
    "ai_moderation": _eval_ai_moderation,
    "bot_guard": _eval_bot_guard,
    "welcome": _eval_welcome,
    "verify": _eval_verify,
    "levels": _eval_levels,
    "tickets": _eval_tickets,
    "tempvoice": _eval_tempvoice,
    "announce": _eval_announce,
    "starboard": _eval_starboard,
    "sticky": _eval_sticky,
    "backup": _eval_backup,
}


# --------------------------------------------------------------------------- #
# プリフライトの指摘を機能へ結び付ける
# --------------------------------------------------------------------------- #
def _feature_channel_ids(snapshot: Mapping[str, Any]) -> dict[str, int | None]:
    """機能ごとの「設定済みのログチャンネル」（プリフライトの指摘を結び付ける）。"""
    settings = _settings(snapshot) or {}
    return {
        "log_channel": _int(settings.get("log_channel_id")),
        "audit_log": _int(_feature(snapshot, "logging").get("log_channel_id")),
    }


def _feature_role_ids(snapshot: Mapping[str, Any]) -> dict[str, list[int]]:
    """機能ごとの「Bot が付与するロール」（プリフライトの指摘を結び付ける）。"""
    settings = _settings(snapshot) or {}
    verify = _feature(snapshot, "verify")
    levels = _feature(snapshot, "levels")
    welcome = _feature(snapshot, "welcome")
    quarantine = _int(settings.get("quarantine_role_id"))
    return {
        "quarantine": [quarantine] if quarantine is not None else [],
        "verify": [
            value
            for value in (_int(verify.get("verified_role_id")), _int(verify.get("unverified_role_id")))
            if value is not None
        ],
        "levels": _int_list(levels.get("reward_role_ids")),
        "welcome": _int_list(welcome.get("auto_role_ids")),
    }


def blocking_permissions(spec: FeatureSpec, *, role_ids: Iterable[int] = ()) -> tuple[str, ...]:
    """その機能で**いま塞がっている**権限（部分適用・チェックリストの判定に使う）。

    `manage_roles` は「実際にロールを配る設定になっている」ときだけ必須にする。
    ウェルカムのメッセージだけ・XP の記録だけで使っているギルドに、ロールの管理を
    要求しない（不要な権限を増やさせない）。
    """
    if spec.permissions and "manage_roles" in spec.permissions and not list(role_ids):
        return tuple(name for name in spec.permissions if name != "manage_roles")
    return spec.permissions


def _apply_preflight(
    spec: FeatureSpec,
    state: FeatureState,
    preflight: setup_preflight.PreflightResult,
    *,
    channel_ids: Mapping[str, int | None],
    role_ids: Mapping[str, list[int]],
) -> FeatureState:
    """前提（権限・ロール階層・ログチャンネル）の問題を、機能の状態へ反映する。

    権限が足りないことを「その機能の状態」にするのは、**必須の機能**か、
    **すでに ON で動いている機能**（＝いま動かない）のときだけにする。任意の機能が
    未設定・意図的OFF のままなら、状態は変えずに理由だけを添える（ON にするまで
    権限は要らないため、「権限不足」と表示すると、必須の不足と混ざって見える）。
    """
    feature_roles = role_ids.get(spec.key) or []

    def _merge(reason: str) -> str:
        """評価器が出した理由（例: 通知先が未設定）を消さずに、前提の問題を足す。"""
        return f"{state.reason}／{reason}" if state.reason else reason

    def _blocking() -> bool:
        """その問題で「いま動かない」と言えるか（必須か、すでに ON で動いている機能）。"""
        return spec.requirement == REQUIRED or state.status is FeatureStatus.COMPLETE

    missing = [
        name for name in blocking_permissions(spec, role_ids=feature_roles) if name in preflight.missing_permissions
    ]
    if missing:
        shown = "・".join(f"「{setup_preflight.permission_label(name)}」" for name in missing)
        reason = _merge(f"Bot に {shown} の権限がありません。サーバー設定 → ロール で付けてください。")
        if _blocking():
            return FeatureState(FeatureStatus.MISSING_PERMISSION, state.detail, reason)
        return FeatureState(state.status, state.detail, reason)

    channel_id = channel_ids.get(spec.key)
    if channel_id is not None and channel_id in preflight.channel_problems:
        reason = _merge(preflight.channel_problems[channel_id])
        if _blocking():
            return FeatureState(FeatureStatus.MANUAL, state.detail, reason)
        return FeatureState(state.status, state.detail, reason)

    for role_id in feature_roles:
        if role_id in preflight.role_problems:
            reason = _merge(preflight.role_problems[role_id])
            if _blocking():
                return FeatureState(FeatureStatus.MANUAL, state.detail, reason)
            return FeatureState(state.status, state.detail, reason)
    return state


def _blocked_features(snapshot: Mapping[str, Any]) -> dict[str, str]:
    """保存できなかった理由（部分適用の残り）を機能キーごとにまとめる。

    同じ機能に複数の理由があるときは、重複を除いて 1 本の文にする。
    """
    blocked = snapshot.get("blocked")
    if not isinstance(blocked, Mapping):
        return {}
    collected: dict[str, list[str]] = {}
    for item_key, reason in blocked.items():
        feature = DRAFT_ITEM_FEATURES.get(str(item_key))
        text = str(reason).strip()
        if feature is None or not text:
            continue
        collected.setdefault(feature, [])
        if text not in collected[feature]:
            collected[feature].append(text)
    return {key: " / ".join(values) for key, values in collected.items()}


def _apply_blocked(item: FeatureItem, reason: str) -> FeatureItem:
    """前回の保存で適用できなかった項目を「要手動対応」として残す（理由残留）。"""
    note = f"前回の保存で適用できませんでした: {reason}"
    # 評価器・プリフライトが出した理由（例: 通知先が未設定／権限不足）を消さずに併記する。
    merged = f"{item.reason}／{note}" if item.reason else note
    return FeatureItem(spec=item.spec, status=FeatureStatus.MANUAL, detail=item.detail, reason=merged)


def tracked_permissions() -> tuple[str, ...]:
    """カタログの全機能が要求する権限（プリフライトで不足を調べる対象）。"""
    return tuple(dict.fromkeys(name for spec in CATALOG for name in spec.permissions))


def spec_of(key: str) -> FeatureSpec | None:
    return _SPECS.get(key)


# カタログの機能キー → スナップショットの設定キー（読み取りに失敗した機能を「未設定」と
# 混ぜないために使う。読めなかったことを「一度も設定していない」と読み替えない）。
# ギルド設定（AI 監視・不正 Bot 監視）はスナップショット全体の読み取りに含まれるため、
# ここには個別の設定を持つ機能だけを並べる。
SNAPSHOT_FEATURE_KEYS: dict[str, str] = {
    "audit_log": "logging",
    "welcome": "welcome",
    "verify": "verify",
    "levels": "levels",
    "tickets": "tickets",
    "tempvoice": "tempvoice",
    "announce": "announce",
    "starboard": "starboard",
    "sticky": "sticky",
    "backup": "backup",
}

# ギルド設定（`snapshot["settings"]`）だけを見て状態を決める機能。設定を読めなかった
# ときは「未設定」ではなく「要手動対応（読めませんでした）」として出す。
_SETTINGS_FEATURE_KEYS: frozenset[str] = frozenset(
    {"antispam", "log_channel", "mod_roles", "quarantine", "ai_moderation", "bot_guard"}
)


def _unreadable(snapshot: Mapping[str, Any], key: str) -> bool:
    """その機能の設定を読めなかったか（`_safe_call` が失敗した印）。"""
    snapshot_key = SNAPSHOT_FEATURE_KEYS.get(key)
    if snapshot_key is None:
        return False
    return bool(_feature(snapshot, snapshot_key).get("unknown"))


def build_checklist(snapshot: Mapping[str, Any]) -> Checklist:
    """スナップショットから機能チェックリストを作る（読み取りのみ）。"""
    preflight = setup_preflight.run(snapshot, permissions=tracked_permissions())
    blocked = _blocked_features(snapshot)
    channel_ids = _feature_channel_ids(snapshot)
    role_ids = _feature_role_ids(snapshot)
    settings_unknown = bool(snapshot.get("settings_unknown"))
    # 読めなかったものを「未設定」「記録なし」と混同しない（学習事項: 取得失敗は否定値と区別する）。
    read_problems: list[str] = []
    if settings_unknown:
        read_problems.append("ギルド設定を読めませんでした（未設定とは限りません）。")
    if snapshot.get("assets_unknown"):
        read_problems.append("`/setup` が作成したロール・チャンネルの記録を読めませんでした。")
    if snapshot.get("blocked_unknown"):
        read_problems.append("前回保存できなかった理由を読めませんでした（表示できていない理由があります）。")
    items: list[FeatureItem] = []
    for spec in CATALOG:
        if _unreadable(snapshot, spec.key) or (settings_unknown and spec.key in _SETTINGS_FEATURE_KEYS):
            reason = "ギルド設定を読めませんでした。" if settings_unknown else "設定を読み取れませんでした。"
            state = FeatureState(
                FeatureStatus.MANUAL,
                reason,
                "一時的な読み取りエラーの可能性があります。「📋 チェックリストを読み直す」で再確認してください。",
            )
            items.append(FeatureItem(spec=spec, status=state.status, detail=state.detail, reason=state.reason))
            continue
        state = _EVALUATORS[spec.key](snapshot)
        state = _apply_preflight(spec, state, preflight, channel_ids=channel_ids, role_ids=role_ids)
        item = FeatureItem(spec=spec, status=state.status, detail=state.detail, reason=state.reason)
        if spec.key in blocked:
            item = _apply_blocked(item, blocked[spec.key])
        items.append(item)
    return Checklist(
        items=tuple(items),
        preflight=preflight,
        read_problems=tuple(read_problems),
    )
