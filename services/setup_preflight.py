"""`/setup` の一括プリフライト（Discord 非依存）。

初期セットアップの司令塔 第 1 弾の「一括プリフライト」。サーバーのライブ状態を
辞書（スナップショット）で受け取り、次をまとめて診断する。

1. Bot のギルド権限（足りない権限の一覧。管理者 `administrator` は全権限を持つものとして扱う）
2. ロール階層（Bot が触るロールが Bot の最上位ロール以上にあるか・外部連携ロールか・削除済みか）
3. ログチャンネルの非公開性（`@everyone` に「チャンネルを見る」が開いていないか・Bot が投稿できるか）
4. `setup_state` に記録した「`/setup` が作成したロール・チャンネル」が残っているか

`services/` は `discord` を import しないため、`discord.Guild` ではなく
`cogs/setup.py` が作る辞書を受け取る。スナップショットの形は次のとおり。

```
{
  "guild_id": 1,
  "settings": {"exists": True, "preset": "standard", "dry_run": True,
               "log_channel_id": 10, "admin_role_ids": [1], "exempt_role_ids": [],
               "quarantine_role_id": 5, "ai_moderation_enabled": False, ...} | None,
  "features": {"logging": {"enabled": True, "log_channel_id": 11, ...},
               "verify": {"verified_role_id": 20, ...}, "levels": {"reward_role_ids": [21]},
               "welcome": {"auto_role_ids": [22]}, ...},
  "roles": [{"id", "name", "position", "managed", "permissions", "is_default"}],
  "channels": [{"id", "name", "type", "private", "bot_can_send"}],
  "bot_permissions": 0,
  "bot_top_role_position": 3,
  "assets": [{"kind", "asset_id", "name"}],
}
```

診断は読み取りだけを行い、Discord にも DB にも書き込まない（何度実行しても同じ結果）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from services import role_validation

OK = "ok"
WARN = "warn"
FAIL = "fail"

STATUS_LABELS: dict[str, str] = {OK: "✅ 問題なし", WARN: "⚠️ 注意", FAIL: "❌ 要対応"}

# 荒らし対策の土台（`cogs/antiraid.py`）が動くために必ず要る権限。
# ロールの付与（隔離・認証・報酬）に要る `manage_roles` などは、その機能を ON にした
# ときだけ必要なので、カタログ側の「必要権限」と合わせて不足を判定する。
CORE_BOT_PERMISSIONS: tuple[str, ...] = (
    "view_channel",
    "send_messages",
    "embed_links",
    "read_message_history",
    "manage_messages",
    "moderate_members",
    "kick_members",
    "ban_members",
    "view_audit_log",
)

# 権限名の日本語表示（利用者に「どれを付ければよいか」を伝える）。
PERMISSION_LABELS: dict[str, str] = {
    "view_channel": "チャンネルを見る",
    "send_messages": "メッセージを送信",
    "send_messages_in_threads": "スレッドでメッセージを送信",
    "embed_links": "埋め込みリンク",
    "attach_files": "ファイルを添付",
    "read_message_history": "メッセージ履歴を読む",
    "add_reactions": "リアクションを追加",
    "manage_messages": "メッセージの管理",
    "manage_channels": "チャンネルの管理",
    "manage_roles": "ロールの管理",
    "manage_webhooks": "Webhook の管理",
    "moderate_members": "メンバーをタイムアウト",
    "kick_members": "メンバーをキック",
    "ban_members": "メンバーをBAN",
    "view_audit_log": "監査ログを見る",
    "move_members": "メンバーを移動",
    "administrator": "管理者",
    "manage_guild": "サーバーの管理",
}


def permission_label(name: str) -> str:
    """権限名を日本語にする（未知の名前はそのまま返す）。"""
    return PERMISSION_LABELS.get(name, name)


# 権限ビット。**危険権限は `services/role_validation.PERMISSION_BITS` を唯一の出どころ**にし、
# ここには「危険ではないが、機能の前提として必要な」権限だけを足す（バックアップの差分表示
# `services/backup.DISPLAY_PERMISSION_BITS` と同じ方針。危険権限リスト側のテストが
# `role_validation.PERMISSION_BITS` の全項目を「危険」とみなすため、混ぜられない）。
PERMISSION_BITS: dict[str, int] = {
    **role_validation.PERMISSION_BITS,
    "add_reactions": 1 << 6,
    "view_channel": 1 << 10,
    "send_messages": 1 << 11,
    "embed_links": 1 << 14,
    "attach_files": 1 << 15,
    "read_message_history": 1 << 16,
    "send_messages_in_threads": 1 << 38,
}


def _int(value: Any) -> int | None:
    """ID を安全に整数にする（数値以外・極端な桁数は `None`）。

    文字列は十進数字だけを受け付ける（`int("1_2")` は `12` を返すため、桁区切りや
    符号を含む文字列を ID として解釈しない）。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text.isdecimal():
            return None
        value = text
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number


def _ids(values: Any) -> list[int]:
    """ID の並びを整数の並びにする（壊れた値は無視する）。"""
    if values is None:
        return []
    if isinstance(values, int | str):
        number = _int(values)
        return [number] if number is not None else []
    if not isinstance(values, Iterable):
        return []
    return [number for item in values if (number := _int(item)) is not None]


@dataclass(frozen=True, slots=True)
class Check:
    """プリフライトの 1 項目（画面表示用）。"""

    key: str
    label: str
    status: str
    detail: str


@dataclass(frozen=True, slots=True)
class PreflightResult:
    """一括プリフライトの結果。

    `missing_permissions` / `channel_problems` / `role_problems` は、カタログ
    （`services/setup_catalog.py`）が「どの機能が止まるか」を機能ごとに示すために使う。
    """

    checks: tuple[Check, ...] = ()
    missing_permissions: frozenset[str] = frozenset()
    channel_problems: dict[int, str] = field(default_factory=dict)
    role_problems: dict[int, str] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    @property
    def failed(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if check.status == FAIL)

    @property
    def warned(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if check.status == WARN)

    @property
    def ok(self) -> bool:
        """要対応（FAIL）が 1 件も無いか（注意だけなら True）。"""
        return not self.failed

    def summary(self) -> str:
        return f"要対応 {len(self.failed)} 件・注意 {len(self.warned)} 件・確認 {len(self.checks)} 項"


def _settings(snapshot: Mapping[str, Any]) -> Mapping[str, Any]:
    settings = snapshot.get("settings")
    return settings if isinstance(settings, Mapping) else {}


def _feature(snapshot: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    features = snapshot.get("features")
    if not isinstance(features, Mapping):
        return {}
    value = features.get(key)
    return value if isinstance(value, Mapping) else {}


def _by_id(rows: Any) -> dict[int, Mapping[str, Any]]:
    """`roles` / `channels` の並びを ID 引きの辞書にする（ID の無い行は無視）。"""
    if not isinstance(rows, Iterable):
        return {}
    result: dict[int, Mapping[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_id = _int(row.get("id"))
        if row_id is not None:
            result[row_id] = row
    return result


def _log_channel_ids(snapshot: Mapping[str, Any]) -> list[int]:
    """非公開であるべきログチャンネル（管理ログ・詳細監査ログ）の ID。"""
    settings = _settings(snapshot)
    candidates = [_int(settings.get("log_channel_id")), _int(_feature(snapshot, "logging").get("log_channel_id"))]
    return [channel_id for channel_id in candidates if channel_id is not None]


def _managed_role_ids(snapshot: Mapping[str, Any]) -> list[int]:
    """Bot が付与・剥奪するロール（隔離・認証・レベル報酬・ウェルカム自動付与）の ID。"""
    settings = _settings(snapshot)
    verify = _feature(snapshot, "verify")
    levels = _feature(snapshot, "levels")
    welcome = _feature(snapshot, "welcome")
    candidates = [
        _int(settings.get("quarantine_role_id")),
        _int(verify.get("verified_role_id")),
        _int(verify.get("unverified_role_id")),
    ]
    values = [role_id for role_id in candidates if role_id is not None]
    values.extend(_ids(levels.get("reward_role_ids")))
    values.extend(_ids(welcome.get("auto_role_ids")))
    return list(dict.fromkeys(values))


def _protected_role_ids(snapshot: Mapping[str, Any]) -> list[int]:
    """処罰しない（または処罰できない）ロール。階層は「注意」として知らせる。"""
    settings = _settings(snapshot)
    return list(dict.fromkeys([*_ids(settings.get("admin_role_ids")), *_ids(settings.get("exempt_role_ids"))]))


def _granted_permissions(snapshot: Mapping[str, Any]) -> int:
    return _int(snapshot.get("bot_permissions")) or 0


def bot_missing_permissions(snapshot: Mapping[str, Any], permissions: Iterable[str]) -> list[str]:
    """渡した権限のうち Bot に無いもの（`administrator` は全権限を持つものとして扱う）。

    カタログが「その設定のときにだけ要る権限」を判定するために使う（コアの権限は含めない）。
    実行側が同じ権限で拒否する動作（例: Webhook の自動削除は `manage_webhooks` が要る）を、
    チェックリストでも「権限不足」として見せるための入口。
    """
    granted = _granted_permissions(snapshot)
    if granted & PERMISSION_BITS["administrator"]:
        return []
    return [name for name in dict.fromkeys(permissions) if not granted & PERMISSION_BITS.get(name, 0)]


def _missing_permissions(snapshot: Mapping[str, Any], permissions: Iterable[str]) -> list[str]:
    """足りない権限の並び（管理者 `administrator` は全権限を持つものとして扱う）。"""
    granted = _granted_permissions(snapshot)
    if granted & PERMISSION_BITS["administrator"]:
        return []
    tracked = list(dict.fromkeys([*CORE_BOT_PERMISSIONS, *permissions]))
    return [name for name in tracked if not granted & PERMISSION_BITS.get(name, 0)]


def _check_permissions(snapshot: Mapping[str, Any], permissions: Iterable[str]) -> Check:
    missing = _missing_permissions(snapshot, permissions)
    if not missing:
        return Check("permissions", "Bot の権限", OK, "荒らし対策とログに必要な権限は揃っています。")
    shown = "・".join(f"「{permission_label(name)}」" for name in missing[:8])
    if len(missing) > 8:
        shown += f" 他{len(missing) - 8}件"
    core_missing = [name for name in missing if name in CORE_BOT_PERMISSIONS]
    detail = f"Bot に {shown} の権限がありません。Discord のサーバー設定 → ロール で Bot のロールに付けてください。"
    return Check("permissions", "Bot の権限", FAIL if core_missing else WARN, detail)


def _check_log_channels(snapshot: Mapping[str, Any]) -> tuple[Check, dict[int, str]]:
    channel_ids = _log_channel_ids(snapshot)
    if not channel_ids:
        return Check(
            "log_channel", "ログチャンネル", OK, "ログチャンネルは未設定です（`/setup` の Step 2 で選べます）。"
        ), {}
    channels = _by_id(snapshot.get("channels"))
    problems: dict[int, str] = {}
    for channel_id in channel_ids:
        channel = channels.get(channel_id)
        label = f"#{channel.get('name')}" if channel and channel.get("name") else f"`{channel_id}`"
        if channel is None:
            problems[channel_id] = f"{label} が見つかりません（削除された可能性があります）。"
            continue
        private = channel.get("private")
        if private is False:
            problems[channel_id] = (
                f"{label} は `@everyone` が閲覧できる公開チャンネルです。"
                "チケットの会話ログや処罰の記録が全員に見えるため、"
                "`@everyone` の「チャンネルを見る」を拒否した非公開チャンネルに変更してください。"
            )
            continue
        if private is None:
            problems[channel_id] = (
                f"{label} の閲覧権限を確認できませんでした。"
                "`@everyone` が閲覧できない非公開チャンネルにしてください（確認できるまでは送信しません）。"
            )
            continue
        if channel.get("bot_can_send") is not True:
            # 確認できなかった（`None`）を「投稿できる」と読み替えない（fail-closed）。
            if channel.get("bot_can_send") is None:
                problems[channel_id] = (
                    f"Bot が {label} に投稿できるか確認できませんでした"
                    "（閲覧・送信・埋め込みリンクの権限を確認してください）。"
                )
                continue
            problems[channel_id] = (
                f"Bot が {label} に投稿できません（閲覧・送信・埋め込みリンクの権限を確認してください）。"
            )
    if not problems:
        shown = "・".join(
            f"#{channels[channel_id].get('name')}" for channel_id in channel_ids if channel_id in channels
        )
        return Check("log_channel", "ログチャンネル", OK, f"{shown} は非公開で、Bot も投稿できます。"), {}
    detail = "\n".join(problems.values())
    return Check("log_channel", "ログチャンネル", FAIL, detail), problems


def _check_role_hierarchy(snapshot: Mapping[str, Any]) -> tuple[Check, dict[int, str], list[str]]:
    role_ids = _managed_role_ids(snapshot)
    roles = _by_id(snapshot.get("roles"))
    bot_top = _int(snapshot.get("bot_top_role_position"))
    warnings: list[str] = []
    problems: dict[int, str] = {}
    for role_id in role_ids:
        role = roles.get(role_id)
        if role is None:
            problems[role_id] = f"ロール `{role_id}` が見つかりません（削除された可能性があります）。"
            continue
        name = role.get("name") or role_id
        if role.get("is_default") is True:
            # `@everyone` は実際の操作で拒否される（既定ロールは付与・剥奪できない）。
            problems[role_id] = f"`{name}` は既定ロール（`@everyone`）のため、Bot から付与できません。"
            continue
        if role.get("managed") is True:
            problems[role_id] = f"`{name}` は外部連携（Bot・連携ロール）で管理されているため、Bot から付与できません。"
            continue
        position = _int(role.get("position"))
        if bot_top is None:
            problems[role_id] = f"`{name}` を扱えるか判定できません（Bot のロール位置を取得できませんでした）。"
            continue
        if position is None:
            # 位置が分からない対象は階層比較を飛ばして「操作できます」と判定しない（fail-closed）。
            problems[role_id] = f"`{name}` の位置を確認できないため、Bot が付与できるか判定できません。"
            continue
        if position >= bot_top:
            problems[role_id] = (
                f"`{name}` が Bot の最上位ロール以上にあるため、Bot から付与できません。"
                "サーバー設定 → ロール で Bot のロールを上へ移動してください。"
            )

    protected_above: list[str] = []
    if bot_top is not None:
        for role_id in _protected_role_ids(snapshot):
            role = roles.get(role_id)
            if role is None or role.get("is_default") is True:
                continue
            position = _int(role.get("position"))
            if position is not None and position >= bot_top:
                protected_above.append(str(role.get("name") or role_id))
    if protected_above:
        shown = "・".join(f"`{name}`" for name in protected_above[:3])
        if len(protected_above) > 3:
            shown += f" 他{len(protected_above) - 3}件"
        warnings.append(
            f"管理者/除外ロールの {shown} は Bot の最上位ロール以上にあります。"
            "そのロールを持つメンバーへのタイムアウト・BAN は Discord の仕様で実行できません"
            "（除外ロールとしての扱いはそのまま有効です）。"
        )
    if problems:
        return Check("role_hierarchy", "ロール階層", FAIL, "\n".join(problems.values())), problems, warnings
    if not role_ids:
        return Check("role_hierarchy", "ロール階層", OK, "Bot が付与するロールは未設定です。"), {}, warnings
    return (
        Check("role_hierarchy", "ロール階層", OK, "Bot が付与するロールはすべて Bot の下にあり、操作できます。"),
        {},
        warnings,
    )


def _check_assets(snapshot: Mapping[str, Any]) -> tuple[Check, list[str]]:
    """`/setup` が作成したロール・チャンネルが残っているかを確認する。

    **いまの設定が指しているもの**だけを問題にする。過去に作って置き換えたもの
    （設定は別のロール・チャンネルを指している）は履歴なので、直すよう促さない。
    """
    if snapshot.get("assets_unknown"):
        # 記録を読めなかったことを「記録はありません」と読み替えない。
        return (
            Check(
                "assets",
                "作成したロール・チャンネル",
                WARN,
                "`/setup` が作成したものの記録を読めませんでした。時間をおいて、もう一度お試しください。",
            ),
            [],
        )
    assets = snapshot.get("assets")
    if not isinstance(assets, Iterable) or isinstance(assets, Mapping):
        return Check("assets", "作成したロール・チャンネル", OK, "記録はありません。"), []
    settings = _settings(snapshot)
    channels = _by_id(snapshot.get("channels"))
    roles = _by_id(snapshot.get("roles"))
    active = {
        "log_channel": _int(settings.get("log_channel_id")),
        "quarantine_role": _int(settings.get("quarantine_role_id")),
    }
    missing: list[str] = []
    known = 0
    current_assets = 0
    for asset in assets:
        if not isinstance(asset, Mapping):
            continue
        asset_id = _int(asset.get("asset_id"))
        if asset_id is None:
            continue
        known += 1
        kind = str(asset.get("kind") or "")
        if kind not in active or active[kind] != asset_id:
            # 設定から外された（置き換えられた）作成物は履歴として扱う。
            continue
        current_assets += 1
        name = str(asset.get("name") or asset_id)
        if kind == "log_channel" and asset_id not in channels:
            missing.append(f"`#{name}`（チャンネル ID `{asset_id}`）")
        elif kind == "quarantine_role" and asset_id not in roles:
            missing.append(f"`{name}`（ロール ID `{asset_id}`）")
    if not known:
        return Check("assets", "作成したロール・チャンネル", OK, "記録はありません。"), []
    if missing:
        shown = "・".join(missing[:5])
        return (
            Check(
                "assets",
                "作成したロール・チャンネル",
                WARN,
                f"`/setup` で作成した {shown} が削除されています（いまの設定が指しています）。設定を選び直してください。",
            ),
            [f"{shown} が削除されています。"],
        )
    if not current_assets:
        # 記録はあるが、いまの設定はそれらを指していない（置き換え済み）。「残っています」とは言えない。
        return (
            Check(
                "assets",
                "作成したロール・チャンネル",
                OK,
                "いまの設定が参照する作成物の記録はありません（以前に作成したものは置き換え済みです）。",
            ),
            [],
        )
    return Check("assets", "作成したロール・チャンネル", OK, "`/setup` で作成したものは残っています。"), []


def run(
    snapshot: Mapping[str, Any],
    *,
    permissions: Iterable[str] = (),
) -> PreflightResult:
    """一括プリフライトを実行して結果を返す（読み取りのみ）。

    `permissions` には、カタログの機能が必要とする権限を渡す（機能ごとの不足判定に使う）。
    ここで渡された権限は `CORE_BOT_PERMISSIONS` と合わせて不足を調べる。
    """
    # イテレータを渡されても 2 回の走査（本文と戻り値）で同じ結果になるよう、先に実体化する。
    permissions = tuple(permissions)
    permission_check = _check_permissions(snapshot, permissions)
    log_check, channel_problems = _check_log_channels(snapshot)
    role_check, role_problems, role_warnings = _check_role_hierarchy(snapshot)
    asset_check, asset_warnings = _check_assets(snapshot)

    missing = frozenset(_missing_permissions(snapshot, permissions))
    warnings = [*role_warnings, *asset_warnings]
    bot_top = _int(snapshot.get("bot_top_role_position"))
    if bot_top is None:
        warnings.append(
            "Bot の最上位ロールの位置を取得できませんでした。ロールの付与（隔離・認証・報酬）は実行できない場合があります。"
        )
    checks = (permission_check, log_check, role_check, asset_check)
    return PreflightResult(
        checks=checks,
        missing_permissions=missing,
        channel_problems=channel_problems,
        role_problems=role_problems,
        warnings=tuple(warnings),
    )
