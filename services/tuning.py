"""既定値（プリセットの数値・しきい値・隔離ロールの設定など）を 1 か所に集約する。

SPEC 9.4・第 11 章 #1・#3・#13 の決定（2026-12-18）をここに反映している。
値を変えるときはこのファイル・テスト・SPEC 9.4 を同時に更新する。ギルドごとの
上書き（`overrides`）は Web と `/setup` の数値詳細 Modal から行える。
"""

from __future__ import annotations

from typing import Final

# --- Heat（アンチスパム）---------------------------------------------------
# 検知シグナル 1 件あたりの配点。
HEAT_WEIGHTS: Final[dict[str, float]] = {
    "invite": 5.0,  # 他サーバーの招待リンク
    "everyone": 4.0,  # @everyone / @here
    "mass_mention": 3.0,  # 大量メンション
    "similar": 3.0,  # 類似文の連投（同一ユーザー）
    "cross_spam": 6.0,  # 複数人の分散スパム（クロスユーザー連投）
    "rapid": 2.0,  # 連投
    "emoji": 2.0,  # 絵文字・スタンプの過多
    "link": 1.0,  # 通常リンク
    "ngword": 3.0,  # NGワード（一致した投稿。フィルタの処置が Heat 加算のとき）
}

# 1 分あたりの減衰量。
HEAT_DECAY_PER_MINUTE: Final[float] = 1.0

# 標準プリセットの段階しきい値（この値以上でその段階に進む）。
STANDARD_THRESHOLDS: Final[dict[str, float]] = {
    "delete": 4.0,
    "warn": 7.0,
    "timeout": 12.0,
    "quarantine": 18.0,
    "kick": 26.0,
    "ban": 34.0,
}

# ゆるめ / 厳格は標準のしきい値にこの倍率をかける（大きいほど検知しにくい）。
PRESET_MULTIPLIERS: Final[dict[str, float]] = {
    "relaxed": 1.5,
    "standard": 1.0,
    "strict": 0.65,
}

DEFAULT_PRESET: Final[str] = "standard"
DEFAULT_DRY_RUN: Final[bool] = True  # 導入直後は誤検知確認を優先（SPEC 11.2 #3 で確定）
# Anti-Nuke の追加トリガー: 検知は既定 ON（検知＋通知のみ）、自動処罰は明示 opt-in（既定 OFF）。
DEFAULT_ANTINUKE_EXTRA_DETECTION: Final[bool] = True
DEFAULT_ANTINUKE_EXTRA_PUNISH: Final[bool] = False

# --- スパム判定のしきい値 --------------------------------------------------
MASS_MENTION_THRESHOLD: Final[int] = 5
EMOJI_THRESHOLD: Final[int] = 8
RAPID_WINDOW_SECONDS: Final[int] = 8
RAPID_COUNT_THRESHOLD: Final[int] = 5
# 正規化した本文全体の類似度。短文・挨拶でも誤爆しないよう厳しめに保つ。
SIMILARITY_RATIO: Final[float] = 0.9
RECENT_HISTORY: Final[int] = 8

# --- 類似判定のソルト（末尾ランダム文字列）対策 ------------------------------
# 末尾に付いた乱数・識別子を除いた「核」がこの長さ以上のときだけ、緩い閾値を使う。
SALT_CORE_MIN_LENGTH: Final[int] = 10
# 核が短くても、両方の投稿からソルトを除けているならコピペとみなす（挨拶 1 語 + 乱数 等）。
SALT_SHORT_CORE_MIN_LENGTH: Final[int] = 4
# ソルト（末尾トークン）とみなす長さの範囲。1 桁の数字や「!!」は対象外。
SALT_TOKEN_MIN_LENGTH: Final[int] = 6
SALT_TOKEN_MAX_LENGTH: Final[int] = 40
# 核同士の類似度と、短い核が長い核に含まれる割合（包含率）の閾値。
SALT_SIMILARITY_RATIO: Final[float] = 0.8
SALT_CONTAINMENT_RATIO: Final[float] = 0.9
# これを超える長さの本文はファジー比較をせず、完全一致だけで類似とみなす
# （長い本文の SequenceMatcher でイベントループを止めないための上限）。
SIMILARITY_MAX_COMPARE_CHARS: Final[int] = 600

# --- クロスユーザー連投（チャンネル単位の分散スパム） ------------------------
# 件数だけでは発火させない。この時間内の別ユーザーの投稿が「類似 or 同じリンク」で
# つながったときだけクラスタとして検知する（イベント時の盛り上がりを誤検知しない）。
CHANNEL_HISTORY_WINDOW_SECONDS: Final[int] = 12
CHANNEL_HISTORY_MAX: Final[int] = 50
CROSS_SPAM_MIN_USERS: Final[int] = 3
# 通常の URL の共有だけでクラスタとする人数。イベント中に同じ動画リンクを数人が貼るのを
# 誤検知しないよう、招待（3 人）より 1 人多くする。
CROSS_SPAM_LINK_MIN_USERS: Final[int] = 4
# 同じ顔ぶれのクラスタで Heat と通知を繰り返さない間隔。
CROSS_SPAM_CLUSTER_COOLDOWN_SECONDS: Final[int] = 60

# --- NGワードフィルタ（Step 1-⑤） ----------------------------------------------
# 同じ人が短い間に何度も NGワードへ一致したとき、検知ログチャンネルへの通知を抑える間隔
# （検知の記録自体は毎回残す）。
NGWORD_ALERT_COOLDOWN_SECONDS: Final[int] = 30

# --- 分散スパム時の一時スローモード ------------------------------------------
# 元の秒数を保存し、一定時間後に自動で戻す（`dry_run` では実行しない）。
CROSS_SPAM_SLOWMODE_SECONDS: Final[int] = 10
CROSS_SPAM_SLOWMODE_RESTORE_SECONDS: Final[int] = 300
# 同じチャンネルで続けて発動しない間隔（自動復元後もこの間は再発動しない）。
CROSS_SPAM_SLOWMODE_COOLDOWN_SECONDS: Final[int] = 600
# 復元待ちを確認する間隔（タスクの周期）。
SLOWMODE_RESTORE_CHECK_SECONDS: Final[int] = 30
# 復元できない状態（権限不足・接続断）が続いたときに諦めるまでの時間。
SLOWMODE_RESTORE_MAX_AGE_SECONDS: Final[int] = 24 * 60 * 60

# --- 段階的処置のパラメータ ------------------------------------------------
STAGE_ORDER: Final[tuple[str, ...]] = ("delete", "warn", "timeout", "quarantine", "kick", "ban")
TIMEOUT_MINUTES: Final[int] = 10  # timeout 段階で付与する長さ
MAX_TIMEOUT_DAYS: Final[int] = 28  # Discord のタイムアウト上限
PURGE_MAX: Final[int] = 100  # /purge の 1 回上限
# /purge で履歴を遡る上限（投稿者指定で一致が少ないときに全履歴を読まないため）
PURGE_SCAN_LIMIT: Final[int] = 1000

# --- アンチレイド（JoinGate / JoinRaid）------------------------------------
RAID_JOIN_WINDOW_SECONDS: Final[int] = 10
RAID_JOIN_THRESHOLD: Final[int] = 8
JOIN_MIN_ACCOUNT_AGE_DAYS: Final[int] = 3
JOIN_REQUIRE_AVATAR: Final[bool] = True
SUSPICIOUS_NAME_PATTERNS: Final[tuple[str, ...]] = ("discord.gg/", "discord.com/invite", "http://", "https://")

# --- 不正 Bot 追加・外部 Bot/Webhook 監視 ------------------------------------
# Bot 追加の監査ログは反映が少し遅れるため、少し待ってから対象 ID の一致を確認する。
ANTIBOT_AUDIT_DELAY_SECONDS: Final[float] = 1.0
ANTIBOT_AUDIT_ATTEMPTS: Final[int] = 3
# この秒数より古い監査ログは「今回の追加」とみなさない（起動直後の過去分を拾わない）。
ANTIBOT_AUDIT_MAX_AGE_SECONDS: Final[int] = 120
# 参加時刻と監査ログの時刻のずれを許す幅（これを超えて古い記録は前の参加のものとして使わない）。
ANTIBOT_AUDIT_CLOCK_SKEW_SECONDS: Final[int] = 15
# 未許可の Bot 追加を行った実行者へ付けるタイムアウトの長さ。
ANTIBOT_ACTOR_TIMEOUT_MINUTES: Final[int] = 60
# 同じ Bot の再追加・同じ Webhook の繰り返し違反を数える期間。
ANTIBOT_REPEAT_WINDOW_HOURS: Final[int] = 24

# --- アンチ Nuke ------------------------------------------------------------
ANTINUKE_WINDOW_SECONDS: Final[int] = 10
ANTINUKE_CHANNEL_DELETE_THRESHOLD: Final[int] = 3
ANTINUKE_CHANNEL_CREATE_THRESHOLD: Final[int] = 3
ANTINUKE_ROLE_DELETE_THRESHOLD: Final[int] = 3
ANTINUKE_ROLE_CREATE_THRESHOLD: Final[int] = 3
ANTINUKE_BAN_THRESHOLD: Final[int] = 5
ANTINUKE_KICK_THRESHOLD: Final[int] = 5
ANTINUKE_ADMIN_GRANT_THRESHOLD: Final[int] = 1
# 追加トリガー（Webhook・Prune・危険なロール権限の付与・招待削除・サーバー設定変更）。
# 既定は「検知＋アラート通知のみ」で、自動処罰はギルド単位の明示 opt-in（既定 OFF）。
# 誤検知しやすい招待削除はしきい値を高め（5 回）にし、Prune・ロール権限付与・サーバー設定変更は
# 1 回で検知する（いずれも正規の管理者・除外ロール・Bot 自身・オーナーは対象外）。
ANTINUKE_WEBHOOK_CREATE_THRESHOLD: Final[int] = 3
ANTINUKE_WEBHOOK_DELETE_THRESHOLD: Final[int] = 3
ANTINUKE_PRUNE_THRESHOLD: Final[int] = 1
ANTINUKE_ROLE_PERM_GRANT_THRESHOLD: Final[int] = 1
ANTINUKE_INVITE_DELETE_THRESHOLD: Final[int] = 5
ANTINUKE_GUILD_UPDATE_THRESHOLD: Final[int] = 1

# --- 隔離ロール --------------------------------------------------------------
# 隔離ロールを付与するとき、各チャンネルに設定する拒否権限。
QUARANTINE_DENY_PERMISSIONS: Final[tuple[str, ...]] = (
    "send_messages",
    "send_messages_in_threads",
    "add_reactions",
    "speak",
    "create_public_threads",
    "create_private_threads",
)

# --- 権限昇格の防止 ----------------------------------------------------------
# パネル・自動ロール・隔離ロールなどで「利用者に付与させない」権限。
# これらを持つロールを付与できる経路（ロールパネル・welcome・setup・Web）は、
# 実行者が管理者であっても対象を実行者より下に限定し、自己付与の経路からは外す。
# サーバー全体への影響・他メンバーへの操作・秘匿情報の閲覧ができる権限を列挙する。
# 新しい Discord 権限が増えたら、付与経路を増やす前にここへ追加すること。
#
# この一覧は「ロール全体（ギルド単位）の権限」を対象にする。チャンネル権限の上書き
# （非公開チャンネルの閲覧など）はここではなく、`role_validation.py` と `cogs/ui.py` が
# スナップショット／Discord オブジェクトの上書きから別途検出して拒否する。
DANGEROUS_ROLE_PERMISSIONS: Final[tuple[str, ...]] = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_webhooks",
    "manage_messages",
    "manage_nicknames",
    "manage_threads",
    "manage_expressions",
    "manage_events",
    "view_audit_log",
    "create_instant_invite",
    "kick_members",
    "ban_members",
    "moderate_members",
    "mute_members",
    "deafen_members",
    "move_members",
    "mention_everyone",
)

# --- 入力の上限 --------------------------------------------------------------
# Discord の snowflake は 64bit（最大 20 桁）。将来の桁数増加を見て 25 桁までを許す。
MIN_SNOWFLAKE_DIGITS: Final[int] = 5
MAX_SNOWFLAKE_DIGITS: Final[int] = 25
# SQLite の INTEGER（符号付き 64bit）に収まる ID の上限。
MAX_SNOWFLAKE: Final[int] = 2**63 - 1
# list 系 API の `limit`。SQLite の `LIMIT -1`（無制限）にユーザー入力を渡さない。
MAX_LIST_LIMIT: Final[int] = 500
DEFAULT_LIST_LIMIT: Final[int] = 50

# --- 運用 ------------------------------------------------------------------
MOD_LOG_CHANNEL_NAME: Final[str] = "mod-log"
QUARANTINE_ROLE_NAME: Final[str] = "隔離"
SETUP_SESSION_TTL_HOURS: Final[int] = 24
