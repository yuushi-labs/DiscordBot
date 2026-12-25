"""SQLite（WAL）への非同期アクセスをまとめる唯一の入口。

Bot プロセスと将来の Web ダッシュボードが同じ `.db` を共有する前提のため、
接続時に WAL・busy_timeout・foreign_keys を必ず設定する（SPEC 第 2 章）。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA_VERSION = 46

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id           INTEGER PRIMARY KEY,
    preset             TEXT    NOT NULL DEFAULT 'standard',
    dry_run            INTEGER NOT NULL DEFAULT 1,
    log_channel_id     INTEGER,
    admin_role_ids     TEXT    NOT NULL DEFAULT '[]',
    exempt_role_ids    TEXT    NOT NULL DEFAULT '[]',
    quarantine_role_id INTEGER,
    overrides          TEXT    NOT NULL DEFAULT '{}',
    updated_at         TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS heat_state (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    heat       REAL    NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS punishments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    moderator_id INTEGER,
    action       TEXT    NOT NULL,
    reason       TEXT,
    expires_at   TEXT,
    created_at   TEXT    NOT NULL,
    message_id   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_punishments_guild_user
    ON punishments (guild_id, user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS detections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    channel_id  INTEGER,
    message_id  INTEGER,
    rule        TEXT    NOT NULL,
    heat        REAL    NOT NULL,
    action      TEXT    NOT NULL,
    dry_run     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL,
    released_at TEXT,
    released_by INTEGER
);
CREATE INDEX IF NOT EXISTS idx_detections_guild_user
    ON detections (guild_id, user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS setup_sessions (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    step       TEXT    NOT NULL,
    draft      TEXT    NOT NULL DEFAULT '{}',
    updated_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS view_states (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    payload    TEXT    NOT NULL DEFAULT '{}',
    updated_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS backups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    created_at TEXT    NOT NULL,
    payload    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_backups_guild
    ON backups (guild_id, created_at DESC);
"""

# v2: 緊急ロックダウンの復旧情報（ギルドごとに有効なものは 1 件だけ）。
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS lockdowns (
    guild_id        INTEGER PRIMARY KEY,
    panel_message_id INTEGER,
    previous        TEXT    NOT NULL DEFAULT '{}',
    active          INTEGER NOT NULL DEFAULT 1,
    started_at      TEXT    NOT NULL,
    released_at     TEXT,
    updated_at      TEXT    NOT NULL
);
"""

# v3: 第 2 弾の実用コマンド（ロールパネル・ウェルカム・チケット・投票・リマインダー・タグ・AFK・抽選）。
SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS rolepanel_panels (
    message_id  INTEGER PRIMARY KEY,
    guild_id    INTEGER NOT NULL,
    channel_id  INTEGER NOT NULL,
    title       TEXT    NOT NULL,
    description TEXT    NOT NULL DEFAULT '',
    mode        TEXT    NOT NULL DEFAULT 'multi',
    role_ids    TEXT    NOT NULL DEFAULT '[]',
    created_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rolepanel_panels_guild
    ON rolepanel_panels (guild_id, created_at DESC);

CREATE TABLE IF NOT EXISTS welcome_settings (
    guild_id       INTEGER PRIMARY KEY,
    channel_id     INTEGER,
    join_message   TEXT    NOT NULL,
    leave_message  TEXT    NOT NULL,
    auto_role_ids  TEXT    NOT NULL DEFAULT '[]',
    enabled        INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket_panels (
    message_id        INTEGER PRIMARY KEY,
    guild_id          INTEGER NOT NULL,
    channel_id        INTEGER NOT NULL,
    category_id       INTEGER,
    support_role_ids  TEXT    NOT NULL DEFAULT '[]',
    counter           INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL UNIQUE,
    user_id    INTEGER NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'open',
    created_at TEXT    NOT NULL,
    closed_at  TEXT,
    closed_by  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tickets_guild_user
    ON tickets (guild_id, user_id, status);

CREATE TABLE IF NOT EXISTS polls (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    author_id  INTEGER NOT NULL,
    title      TEXT    NOT NULL,
    options    TEXT    NOT NULL,
    multiple   INTEGER NOT NULL DEFAULT 0,
    anonymous  INTEGER NOT NULL DEFAULT 0,
    ended      INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS poll_votes (
    message_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    option_id  TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    PRIMARY KEY (message_id, user_id, option_id)
);

CREATE TABLE IF NOT EXISTS reminders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER,
    channel_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    content    TEXT    NOT NULL,
    due_at     TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    sent_at    TEXT,
    canceled   INTEGER NOT NULL DEFAULT 0,
    message_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_reminders_due
    ON reminders (due_at);
CREATE INDEX IF NOT EXISTS idx_reminders_user
    ON reminders (user_id, sent_at, canceled);

CREATE TABLE IF NOT EXISTS tags (
    guild_id   INTEGER NOT NULL,
    name       TEXT    NOT NULL,
    content    TEXT    NOT NULL,
    author_id  INTEGER NOT NULL,
    uses       INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (guild_id, name)
);

CREATE TABLE IF NOT EXISTS afk_states (
    guild_id INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    reason   TEXT    NOT NULL,
    since    TEXT    NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS giveaways (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    host_id    INTEGER NOT NULL,
    prize      TEXT    NOT NULL,
    winners    INTEGER NOT NULL DEFAULT 1,
    ends_at    TEXT    NOT NULL,
    ended      INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_giveaways_due
    ON giveaways (ended, ends_at);

CREATE TABLE IF NOT EXISTS giveaway_entries (
    message_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    created_at TEXT    NOT NULL,
    PRIMARY KEY (message_id, user_id)
);
"""

# v4: UX 改良（チケット担当者・ウェルカム Embed・DM リマインダー・抽選の条件/当選履歴）と
# Web ダッシュボードの設定変更監査ログ。
SCHEMA_V4 = """
ALTER TABLE tickets ADD COLUMN claimed_by INTEGER;
ALTER TABLE tickets ADD COLUMN claimed_at TEXT;

ALTER TABLE welcome_settings ADD COLUMN embed_title TEXT;
ALTER TABLE welcome_settings ADD COLUMN embed_color INTEGER;

ALTER TABLE reminders ADD COLUMN dm INTEGER NOT NULL DEFAULT 0;
ALTER TABLE reminders ADD COLUMN completed_at TEXT;

ALTER TABLE giveaways ADD COLUMN required_role_id INTEGER;
ALTER TABLE giveaways ADD COLUMN winner_ids TEXT NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS dashboard_audit_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER,
    actor      TEXT    NOT NULL,
    action     TEXT    NOT NULL,
    detail     TEXT    NOT NULL DEFAULT '{}',
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dashboard_audit_logs_guild
    ON dashboard_audit_logs (guild_id, created_at DESC);

CREATE TABLE IF NOT EXISTS command_stats (
    day      TEXT    NOT NULL,
    guild_id INTEGER NOT NULL,
    command  TEXT    NOT NULL,
    success  INTEGER NOT NULL DEFAULT 0,
    failure  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, guild_id, command)
);
CREATE INDEX IF NOT EXISTS idx_command_stats_guild
    ON command_stats (guild_id, day DESC);
"""

# v5: 投票の自動締切（`ends_at`）と AFK のメンション件数（`mention_count`）。
SCHEMA_V5 = """
ALTER TABLE polls ADD COLUMN ends_at TEXT;

ALTER TABLE afk_states ADD COLUMN mention_count INTEGER NOT NULL DEFAULT 0;
"""

# v6: 送信に失敗したリマインダーの再試行時刻（失敗した項目が後続を占有しないように）。
SCHEMA_V6 = """
ALTER TABLE reminders ADD COLUMN next_attempt_at TEXT;
"""

# v7: 送信失敗の再試行回数（上限で打ち切る）。
SCHEMA_V7 = """
ALTER TABLE reminders ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0;
"""

# v8: 一般向けコマンドの応答を実行した本人だけに表示する設定（`/setup`・Web から切り替え）。
SCHEMA_V8 = """
ALTER TABLE guild_settings ADD COLUMN ephemeral_public_commands INTEGER NOT NULL DEFAULT 0;
"""

# v9: Web ダッシュボードのサーバーサイドセッション。
#
# 以前はセッション本体（ギルド一覧・アクセストークン・CSRF）を 1 つの Cookie に入れていたが、
# 管理サーバーが多いユーザーでは Cookie がブラウザの上限（約 4KB）を超えて黙って捨てられ、
# OAuth 承認後になぜか `/login` へ戻されていた。セッション本体は DB に置き、
# Cookie には短い `session_id` だけを持たせる。
SCHEMA_V9 = """
CREATE TABLE IF NOT EXISTS web_sessions (
    session_id   TEXT    PRIMARY KEY,
    user_id      TEXT    NOT NULL,
    name         TEXT    NOT NULL,
    avatar       TEXT,
    guilds_json  TEXT    NOT NULL DEFAULT '[]',
    access_token TEXT,
    csrf         TEXT    NOT NULL,
    dev          INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_web_sessions_expires
    ON web_sessions (expires_at);
CREATE INDEX IF NOT EXISTS idx_web_sessions_user
    ON web_sessions (user_id);

CREATE TABLE IF NOT EXISTS app_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# v10: 監査ログに「誰が（user_id）」「開発ログインか」を残す（表示名は変えられるため）。
SCHEMA_V10 = """
ALTER TABLE dashboard_audit_logs ADD COLUMN actor_id TEXT;
ALTER TABLE dashboard_audit_logs ADD COLUMN dev INTEGER NOT NULL DEFAULT 0;
"""

# v11: Jev AI モデレーション（ギルド単位の opt-in 設定・月次予算の仮予約／実精算・判定ログ）。
#
# - AI 監視はギルドごとに明示的に ON にしたときだけ動く（既定 OFF）。
# - AI 専用ドライランは既定 ON（判定ログだけ残し、削除・処罰はしない）。
# - 予算は「仮予約（reserved）→ API → 条件付き UPDATE で実精算」とし、通信中に DB ロックを持たない。
SCHEMA_V11 = """
ALTER TABLE guild_settings ADD COLUMN ai_moderation_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE guild_settings ADD COLUMN ai_dry_run INTEGER NOT NULL DEFAULT 1;
ALTER TABLE guild_settings ADD COLUMN ai_excluded_channel_ids TEXT NOT NULL DEFAULT '[]';
ALTER TABLE guild_settings ADD COLUMN ai_gray_threshold INTEGER NOT NULL DEFAULT 40;
ALTER TABLE guild_settings ADD COLUMN ai_out_threshold INTEGER NOT NULL DEFAULT 70;
ALTER TABLE guild_settings ADD COLUMN ai_gray_heat REAL NOT NULL DEFAULT 3.0;
ALTER TABLE guild_settings ADD COLUMN ai_out_heat REAL NOT NULL DEFAULT 8.0;
ALTER TABLE guild_settings ADD COLUMN ai_out_action TEXT NOT NULL DEFAULT 'timeout';
ALTER TABLE guild_settings ADD COLUMN ai_min_confidence REAL NOT NULL DEFAULT 0.6;

CREATE TABLE IF NOT EXISTS ai_usage_cycles (
    cycle_key     TEXT    PRIMARY KEY,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    estimated_usd REAL    NOT NULL DEFAULT 0,
    stopped_at    TEXT,
    updated_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_reservations (
    reservation_id         TEXT    PRIMARY KEY,
    cycle_key              TEXT    NOT NULL,
    guild_id               INTEGER,
    reserved_input_tokens  INTEGER NOT NULL,
    reserved_usd           REAL    NOT NULL,
    status                 TEXT    NOT NULL DEFAULT 'reserved',
    actual_input_tokens    INTEGER,
    actual_usd             REAL,
    created_at             TEXT    NOT NULL,
    expires_at             TEXT    NOT NULL,
    settled_at             TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_reservations_status
    ON ai_reservations (status, expires_at);
CREATE INDEX IF NOT EXISTS idx_ai_reservations_cycle
    ON ai_reservations (cycle_key, status);

CREATE TABLE IF NOT EXISTS ai_detections (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    channel_id   INTEGER,
    message_id   INTEGER,
    score        INTEGER NOT NULL,
    category     TEXT    NOT NULL,
    confidence   REAL    NOT NULL,
    band         TEXT    NOT NULL,
    action       TEXT    NOT NULL,
    heat         REAL    NOT NULL DEFAULT 0,
    dry_run      INTEGER NOT NULL DEFAULT 0,
    model        TEXT    NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms   INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_detections_guild
    ON ai_detections (guild_id, created_at DESC);
"""


# v12: 詳細監査ログ（`logging`）。ギルドごとの明示 opt-in（既定 OFF）と、
# 記録したイベントの保持期間（1〜30 日、既定 14 日）。
#
# - 設定されていないギルドは 1 行も作らない（DB 記録もログ送信もしない）。
# - メッセージ本文は `record_content` が ON のときだけ保存する（既定 OFF）。
SCHEMA_V12 = """
CREATE TABLE IF NOT EXISTS audit_log_config (
    guild_id             INTEGER PRIMARY KEY,
    enabled              INTEGER NOT NULL DEFAULT 0,
    log_channel_id       INTEGER,
    excluded_channel_ids TEXT    NOT NULL DEFAULT '[]',
    record_content       INTEGER NOT NULL DEFAULT 0,
    retention_days       INTEGER NOT NULL DEFAULT 14,
    updated_at           TEXT    NOT NULL,
    updated_by           INTEGER,
    last_warning_at      TEXT,
    last_warning         TEXT,
    last_warning_notified_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_log_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    event_type  TEXT    NOT NULL,
    actor_id    INTEGER,
    actor_name  TEXT,
    target_id   INTEGER,
    target_name TEXT,
    channel_id  INTEGER,
    message_id  INTEGER,
    content     TEXT,
    detail      TEXT    NOT NULL DEFAULT '{}',
    created_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_log_events_guild
    ON audit_log_events (guild_id, created_at DESC);
"""


# v13: レベル・XP（`levels`）。ギルドごとの明示 opt-in（既定 OFF）と、XP・レベル・
# 報酬ロール。
#
# - 設定行が無い・OFF のギルドは `level_users` に行を作らない（メッセージ受信時も
#   メモリバッファへ加算しない）。
# - XP はメッセージごとに即時コミットせず、メモリ上のバッファからまとめて書き込む。
# - レベルアップで付与する報酬ロールは `level_pending_rewards` に残し、付与に成功（または
#   確定した不適格）するまで再開できるようにする（シャットダウンで取りこぼさない）。
SCHEMA_V13 = """
CREATE TABLE IF NOT EXISTS level_config (
    guild_id             INTEGER PRIMARY KEY,
    enabled              INTEGER NOT NULL DEFAULT 0,
    cooldown_seconds     INTEGER NOT NULL DEFAULT 60,
    excluded_channel_ids TEXT    NOT NULL DEFAULT '[]',
    notify_channel_id    INTEGER,
    notify_enabled       INTEGER NOT NULL DEFAULT 0,
    xp_min               INTEGER NOT NULL DEFAULT 15,
    xp_max               INTEGER NOT NULL DEFAULT 25,
    updated_at           TEXT    NOT NULL,
    updated_by           INTEGER
);

CREATE TABLE IF NOT EXISTS level_users (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    xp         INTEGER NOT NULL DEFAULT 0,
    level      INTEGER NOT NULL DEFAULT 0,
    messages   INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_level_users_rank
    ON level_users (guild_id, xp DESC);

CREATE TABLE IF NOT EXISTS level_rewards (
    guild_id   INTEGER NOT NULL,
    level      INTEGER NOT NULL,
    role_id    INTEGER NOT NULL,
    created_at TEXT    NOT NULL,
    created_by INTEGER,
    PRIMARY KEY (guild_id, level)
);

CREATE TABLE IF NOT EXISTS level_pending_rewards (
    guild_id        INTEGER NOT NULL,
    user_id         INTEGER NOT NULL,
    level           INTEGER NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    last_attempt_at TEXT,
    PRIMARY KEY (guild_id, user_id, level)
);
CREATE INDEX IF NOT EXISTS idx_level_pending_rewards_guild
    ON level_pending_rewards (guild_id, user_id);
"""


# v14: スティッキーメッセージ（`sticky`）。ギルドごとの明示 opt-in（既定 OFF）と、
# チャンネルごとの本文・投稿済みメッセージ ID・一時停止。
#
# - 設定行が無い・OFF のギルドはメッセージを受信しても何もしない。
# - 新着のたびに貼り直さないよう、デバウンスと再投稿間隔の下限をギルド単位で持つ。
# - `last_message_id` は、いまチャンネルに貼ってある 1 件。再起動後もこれを使って
#   古い 1 件を消してから貼り直す（重複したスティッキーを残さない）。
# - `paused_reason` は自動で停止した理由（権限不足など）。手動の一時停止では NULL。
# - `pending_since` は送信の直前に記録する「送信中」の印。送信の途中でプロセスが止まっても、
#   再起動後にチャンネルの直近メッセージと照合して投稿 ID を引き継げるようにする。
SCHEMA_V14 = """
CREATE TABLE IF NOT EXISTS sticky_config (
    guild_id             INTEGER PRIMARY KEY,
    enabled              INTEGER NOT NULL DEFAULT 0,
    debounce_seconds     INTEGER NOT NULL DEFAULT 5,
    min_interval_seconds INTEGER NOT NULL DEFAULT 20,
    updated_at           TEXT    NOT NULL,
    updated_by           INTEGER
);

CREATE TABLE IF NOT EXISTS sticky_messages (
    guild_id        INTEGER NOT NULL,
    channel_id      INTEGER NOT NULL,
    content         TEXT    NOT NULL,
    paused          INTEGER NOT NULL DEFAULT 0,
    paused_reason   TEXT,
    pending_since   TEXT,
    last_message_id INTEGER,
    last_posted_at  TEXT,
    post_count      INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    created_by      INTEGER,
    updated_at      TEXT    NOT NULL,
    updated_by      INTEGER,
    PRIMARY KEY (guild_id, channel_id)
);
CREATE INDEX IF NOT EXISTS idx_sticky_messages_guild
    ON sticky_messages (guild_id, created_at);
"""


# v15: 送信中の印に「送信した本文」を持たせる。
#
# - 送信の直前に `pending_content` へ実際に送る本文を保存する。照合は登録の現在の本文では
#   なくこの本文と比べる（送信後に `/sticky set` で本文を変えても、以前の送信を見失わない）。
SCHEMA_V15 = """
ALTER TABLE sticky_messages ADD COLUMN pending_content TEXT;
"""


# v16: サーバー構成バックアップの拡張（第 1 弾）。
#
# - 既存の `backups` の行はそのまま読めるよう、追加する列はすべて既定値か NULL 許容にする。
#   `kind` は既存行を `manual` として扱う（`NOT NULL DEFAULT 'manual'`）。
# - `payload_hash` / `schema_version` / 件数 / サイズは、作成時に記録するメタ情報。
#   古い行では NULL になり、読むときに payload からハッシュを導出する（services/backup.py）。
# - `backup_config` はギルドごとの定期自動保存の設定（既定 OFF・既定 24 時間・下限 6 時間）。
#   `last_skip_at` / `last_skip_reason` は、自動保存を見送った理由（手動枠で満杯・変更なし）を
#   設定状態として残すためのもの。
SCHEMA_V16 = """
ALTER TABLE backups ADD COLUMN kind TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE backups ADD COLUMN created_by INTEGER;
ALTER TABLE backups ADD COLUMN payload_hash TEXT;
ALTER TABLE backups ADD COLUMN schema_version INTEGER;
ALTER TABLE backups ADD COLUMN role_count INTEGER;
ALTER TABLE backups ADD COLUMN channel_count INTEGER;
ALTER TABLE backups ADD COLUMN size_bytes INTEGER;
CREATE TABLE IF NOT EXISTS backup_config (
    guild_id          INTEGER PRIMARY KEY,
    auto_enabled      INTEGER NOT NULL DEFAULT 0,
    interval_hours    INTEGER NOT NULL DEFAULT 24,
    last_auto_at      TEXT,
    last_auto_hash    TEXT,
    last_skip_at      TEXT,
    last_skip_reason  TEXT,
    updated_at        TEXT    NOT NULL,
    updated_by        INTEGER
);
"""


# v19: 分散スパム（クロスユーザー連投）検知時の一時スローモード。
# 元の秒数・実際に設定した秒数・復元予定時刻を残し、再起動後も自動復元できるようにする。
SCHEMA_V19 = """
CREATE TABLE IF NOT EXISTS channel_guards (
    channel_id        INTEGER PRIMARY KEY,
    guild_id          INTEGER NOT NULL,
    original_delay    INTEGER NOT NULL DEFAULT 0,
    applied_delay     INTEGER NOT NULL DEFAULT 0,
    active            INTEGER NOT NULL DEFAULT 0,
    applied_at        TEXT,
    restore_at        TEXT,
    last_trigger_at   TEXT NOT NULL
);
"""

# v17: 不正 Bot 追加・外部 Bot/Webhook 監視（`bot_guard`）。ギルドごとの明示 opt-in（既定 OFF）。
#
# - `anti_bot_add_enabled` / `bot_webhook_guard_enabled` はギルドが明示的に ON にしたときだけ動く。
# - `allowed_bot_ids` / `allowed_webhook_ids` は正規の Bot・Webhook の許可リスト（既定は空）。
# - `webhook_auto_delete_enabled` は「許可リスト外・2 回以上の違反・ON」の 3 条件が揃ったときだけ
#   Webhook 本体を自動削除する許可フラグ（既定 OFF）。
# - `bot_guard_exempt_channel_ids` は監視しないチャンネル（スレッドは親チャンネルも照合する）。
# - `bot_guard_events` は Bot 追加・Webhook 違反の履歴（再追加の判定と監査に使う）。
SCHEMA_V17 = """
ALTER TABLE guild_settings ADD COLUMN anti_bot_add_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE guild_settings ADD COLUMN allowed_bot_ids TEXT NOT NULL DEFAULT '[]';
ALTER TABLE guild_settings ADD COLUMN bot_webhook_guard_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE guild_settings ADD COLUMN webhook_auto_delete_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE guild_settings ADD COLUMN allowed_webhook_ids TEXT NOT NULL DEFAULT '[]';
ALTER TABLE guild_settings ADD COLUMN bot_guard_exempt_channel_ids TEXT NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS bot_guard_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    actor_id   INTEGER,
    target_id  INTEGER NOT NULL,
    channel_id INTEGER,
    message_id INTEGER,
    detail     TEXT    NOT NULL DEFAULT '',
    dry_run    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_guard_events_target
    ON bot_guard_events (guild_id, kind, target_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_bot_guard_events_message
    ON bot_guard_events (guild_id, message_id) WHERE message_id IS NOT NULL;
"""


# v18: スターボード（`starboard`）。ギルドごとの明示 opt-in（既定 OFF）と、
# 転載先・絵文字・しきい値、転載対象チャンネルの明示許可、スターの記録、転載の記録。
#
# - 設定行が無い・OFF のギルドは、リアクションを受けても 1 行も作らない。
# - 転載対象は `starboard_channels` に許可されたチャンネルだけ（転載先自身は自動で外す）。
# - 誰が星を付けたかを `starboard_stars` に 1 行ずつ残す（自己スター・Bot は記録しない）。
#   `reaction_type` は通常リアクションとスーパーリアクションの区別（同じ人の 1 票として
#   数えつつ、片方だけ外したときに票を消さないため）。
# - 転載は 1 メッセージにつき 1 件。`board_message_id` が NULL の間は「送信中」で、
#   送信できたら条件付き UPDATE で ID を記録する（二重投稿を防ぐ）。
# - `claim_token` は送信を確保した 1 本だけが記録・取り消しできるようにする所有トークン
#   （古い送信が、取り直した新しい確保を消さない）。
# - `attempt_at` は**実際に送信を試みた時刻**（確保では動かさない）。再起動後に「前回の
#   送信が届いたか」を履歴で確かめる範囲の基準にする。`pending_channel_id` はそのときの
#   転載先（転載先を変えたあとに、別のチャンネルを探して二重に送らないため）。
SCHEMA_V18 = """
CREATE TABLE IF NOT EXISTS starboard_config (
    guild_id         INTEGER PRIMARY KEY,
    enabled          INTEGER NOT NULL DEFAULT 0,
    board_channel_id INTEGER,
    emoji            TEXT    NOT NULL DEFAULT '⭐',
    threshold        INTEGER NOT NULL DEFAULT 3,
    updated_at       TEXT    NOT NULL,
    updated_by       INTEGER
);

CREATE TABLE IF NOT EXISTS starboard_channels (
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    added_at   TEXT    NOT NULL,
    added_by   INTEGER,
    PRIMARY KEY (guild_id, channel_id)
);
CREATE INDEX IF NOT EXISTS idx_starboard_channels_guild
    ON starboard_channels (guild_id, added_at);

CREATE TABLE IF NOT EXISTS starboard_stars (
    guild_id          INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    user_id           INTEGER NOT NULL,
    emoji             TEXT    NOT NULL,
    reaction_type     TEXT    NOT NULL DEFAULT 'normal',
    created_at        TEXT    NOT NULL,
    PRIMARY KEY (guild_id, source_message_id, user_id, emoji, reaction_type)
);
CREATE INDEX IF NOT EXISTS idx_starboard_stars_message
    ON starboard_stars (guild_id, source_message_id, emoji);

CREATE TABLE IF NOT EXISTS starboard_entries (
    guild_id          INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    source_channel_id INTEGER NOT NULL,
    board_channel_id  INTEGER,
    board_message_id  INTEGER,
    author_id         INTEGER NOT NULL,
    star_count        INTEGER NOT NULL DEFAULT 0,
    claim_token       TEXT,
    attempt_at        TEXT,
    pending_channel_id INTEGER,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL,
    PRIMARY KEY (guild_id, source_message_id)
);
CREATE INDEX IF NOT EXISTS idx_starboard_entries_guild
    ON starboard_entries (guild_id, created_at DESC);
"""


# v20: ロールパネルごとの専用短縮 ID（ギルド内で一意）。
#
# - `/rolepanel add` などが長いメッセージ ID ではなく `3` のような短い ID で操作できるようにする。
# - 既存パネルはギルドごとに作成順（`created_at` → `rowid`）で `1, 2, 3...` を自動採番する。
# - `UNIQUE (guild_id, short_id)` で、別ギルドの同じ番号とは衝突せず、同じギルド内の重複は
#   保存できないようにする（検索は必ず `guild_id` と複合で行う）。
# - 列は NOT NULL のため既定値 0 を付けているが、新規保存は必ず採番した値を入れる
#   （0 のままの行が 2 つできると一意索引で弾かれる＝黙って重複しない）。
SCHEMA_V20 = """
ALTER TABLE rolepanel_panels ADD COLUMN short_id INTEGER NOT NULL DEFAULT 0;

UPDATE rolepanel_panels
   SET short_id = (
       SELECT COUNT(*)
         FROM rolepanel_panels AS earlier
        WHERE earlier.guild_id = rolepanel_panels.guild_id
          AND (
              earlier.created_at < rolepanel_panels.created_at
              OR (earlier.created_at = rolepanel_panels.created_at AND earlier.rowid <= rolepanel_panels.rowid)
          )
   );

CREATE UNIQUE INDEX IF NOT EXISTS idx_rolepanel_panels_short_id
    ON rolepanel_panels (guild_id, short_id);
"""

# v21: 安全モード復元で作った項目の対応（サーバー構成バックアップ第 3 段階）。
#
# 復元で新しく作ったロール・チャンネルは Discord 側の ID がバックアップと変わるため、
# 「バックアップのどの ID を、実際のどの ID として作ったか」を残す。再実行ではこの
# 対応で同じ項目を既存として更新し、同じ名前で二重に作らない（冪等な復元）。
# バックアップの削除時に対応も消す（行を残さない）。
SCHEMA_V21 = """
CREATE TABLE IF NOT EXISTS backup_restore_links (
    guild_id         INTEGER NOT NULL,
    backup_id        INTEGER NOT NULL,
    kind             TEXT    NOT NULL,
    backup_target_id INTEGER NOT NULL,
    live_id          INTEGER NOT NULL,
    created_at       TEXT    NOT NULL,
    PRIMARY KEY (guild_id, backup_id, kind, backup_target_id)
);
CREATE INDEX IF NOT EXISTS idx_backup_restore_links_live
    ON backup_restore_links (guild_id, live_id);
"""

# v22: チケットパネルのタイトル・説明文を編集できるようにする（UX 改善④）。
#
# - 既定は空文字で、空のときは Cog 側が既定の文面（`services.tickets.DEFAULT_PANEL_*`）を表示する。
# - 既存パネルは空のまま移行され、見た目は今までと同じ。
SCHEMA_V22 = """
ALTER TABLE ticket_panels ADD COLUMN title TEXT NOT NULL DEFAULT '';
ALTER TABLE ticket_panels ADD COLUMN description TEXT NOT NULL DEFAULT '';
"""


# v23: 認証パネル（Verify Panel）。
#
# - `verify_settings` はギルドごとに 1 件（1 サーバー 1 パネル）。投稿先（`channel_id`）と、
#   実際にパネルがある場所（`message_id` / `posted_channel_id`）を分けて持ち、投稿先を変えても
#   古いパネルの掃除ができるようにする。
# - `verified_role_id` は認証成功時に付けるロール。`unverified_role_id` は任意で、
#   認証時に外すロール（未認証ロールを運用しているサーバー向け）。
# - `verify_challenges` は計算問題の出題と正解（ユーザーごとに 1 件・再出題で上書き）。
#   問題を差し替えても挑戦回数と期限は引き継ぎ、`settings_version` で出題後の設定変更を検知する。
SCHEMA_V23 = """
CREATE TABLE IF NOT EXISTS verify_settings (
    guild_id           INTEGER PRIMARY KEY,
    enabled            INTEGER NOT NULL DEFAULT 0,
    mode               TEXT    NOT NULL DEFAULT 'button',
    channel_id         INTEGER,
    message_id         INTEGER,
    posted_channel_id  INTEGER,
    verified_role_id   INTEGER,
    unverified_role_id INTEGER,
    title              TEXT    NOT NULL DEFAULT '',
    description        TEXT    NOT NULL DEFAULT '',
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL,
    updated_by         INTEGER
);

CREATE TABLE IF NOT EXISTS verify_challenges (
    guild_id         INTEGER NOT NULL,
    user_id          INTEGER NOT NULL,
    question         TEXT    NOT NULL,
    answer           TEXT    NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    settings_version TEXT    NOT NULL DEFAULT '',
    created_at       TEXT    NOT NULL,
    expires_at       TEXT    NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_verify_challenges_expires
    ON verify_challenges (expires_at);
"""


# v24: 自動ボイスチャンネル（Temp Voice）。
#
# - `tempvoice_settings` はギルドごとに 1 件。ハブ VC（入室すると部屋ができる VC）・作成先の
#   カテゴリ・コントロールパネルの投稿先・部屋名のテンプレート・既定の人数制限・同時部屋数の
#   上限・空室の自動削除・起動時の孤児掃除を持つ。既定は OFF（明示 opt-in）。
# - `temp_voice_channels` は「いま生きている部屋」の記録（ロック・非表示にする前の
#   `@everyone` と部屋主の権限の値を `saved_overwrites` に残し、解除したら元へ戻す）。パネルのメッセージ ID から部屋を
#   引けるようにし（`custom_id` に動的な値を埋めない）、再起動後もボタンが動くようにする。
# - `(guild_id, owner_id)` の一意索引で 1 人 1 部屋を DB でも守る（Cog のロックをすり抜けても
#   2 つ目の部屋を登録できない）。部屋を消すときは、Discord の削除が成功（または NotFound）を
#   確かめてから行を消す（消せなかったときは行を残して再試行できる）。
SCHEMA_V24 = """
CREATE TABLE IF NOT EXISTS tempvoice_settings (
    guild_id           INTEGER PRIMARY KEY,
    enabled            INTEGER NOT NULL DEFAULT 0,
    hub_channel_id     INTEGER,
    category_id        INTEGER,
    panel_channel_id   INTEGER,
    name_template      TEXT    NOT NULL DEFAULT '{user} の部屋',
    default_user_limit INTEGER NOT NULL DEFAULT 0,
    max_rooms          INTEGER NOT NULL DEFAULT 20,
    delete_when_empty  INTEGER NOT NULL DEFAULT 1,
    cleanup_on_startup INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL,
    updated_by         INTEGER,
    -- 削除した日時（行は残す。削除前に開いた画面の世代照合を無効にするため）。
    deleted_at         TEXT
);

CREATE TABLE IF NOT EXISTS temp_voice_channels (
    channel_id         INTEGER PRIMARY KEY,
    guild_id           INTEGER NOT NULL,
    owner_id           INTEGER NOT NULL,
    hub_channel_id     INTEGER,
    control_channel_id INTEGER,
    control_message_id INTEGER,
    name               TEXT    NOT NULL DEFAULT '',
    user_limit         INTEGER NOT NULL DEFAULT 0,
    locked             INTEGER NOT NULL DEFAULT 0,
    hidden             INTEGER NOT NULL DEFAULT 0,
    saved_overwrites   TEXT    NOT NULL DEFAULT '{}',
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_temp_voice_channels_owner
    ON temp_voice_channels (guild_id, owner_id);
CREATE INDEX IF NOT EXISTS idx_temp_voice_channels_guild
    ON temp_voice_channels (guild_id, created_at);
"""


# v25: 定期アナウンス（毎日・毎週の決まった時刻に自動投稿する）。
#
# - 1 行 = 1 つのアナウンス。`guild_id` + `name` で一意（同じ名前を二重に作らない）。
# - `schedule` は正規形の文字列（`daily 09:00` / `weekly mon 09:00`）、`timezone` は
#   IANA 名（既定 `Asia/Tokyo`）。時刻はこのタイムゾーンで解釈し、次回は `next_run_at`
#   （UTC の ISO 8601）に持つ。夏時間は `zoneinfo` で毎回計算し直す。
# - `last_slot` は「送信した回」の時刻（UTC の ISO 8601。例: `2026-12-15T00:00:00+00:00`）。
#   送信の前にこの列を条件付き UPDATE で確保する（冪等キー）ため、ループの重複・
#   再起動・Web からの同時操作でも同じ回を二度投稿しない。
# - 既定は停止（`enabled = 0`）。ギルドの管理者が明示的に ON にしたときだけ投稿する。
SCHEMA_V25 = """
CREATE TABLE IF NOT EXISTS announcements (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    name         TEXT    NOT NULL,
    channel_id   INTEGER NOT NULL,
    schedule     TEXT    NOT NULL,
    timezone     TEXT    NOT NULL DEFAULT 'Asia/Tokyo',
    title        TEXT    NOT NULL DEFAULT '',
    content      TEXT    NOT NULL,
    enabled      INTEGER NOT NULL DEFAULT 0,
    next_run_at  TEXT,
    last_slot    TEXT,
    last_sent_at TEXT,
    sent_count   INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT    NOT NULL DEFAULT '',
    created_by   INTEGER,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    updated_by   INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_announcements_guild_name
    ON announcements (guild_id, name);
CREATE INDEX IF NOT EXISTS idx_announcements_due
    ON announcements (enabled, next_run_at);
"""


# v26: 定期アナウンスの設定世代と「送信済みの回」の重複記録を防ぐ。
#
# - `revision` は設定の世代（作成時 1、設定を変えるたびに +1）。送信の権利を確保した
#   とき（`claim_slot`）の世代を、送信の記録（`mark_sent`）と失敗の記録（`mark_error`）の
#   条件にも使う。`next_run_at` や `last_slot` を変えない本文・見出し・名前だけの編集の後に、
#   編集前から走っていた送信の結果が新しい設定を上書きしない。
# - `last_sent_slot` は「最後に送信を記録した回」（ローカルの予定時刻）。`mark_sent` の条件に
#   入れて同じ回を二度数えないようにする（`sent_count` の二重計上を防ぐ）。
SCHEMA_V26 = """
ALTER TABLE announcements ADD COLUMN revision INTEGER NOT NULL DEFAULT 1;
ALTER TABLE announcements ADD COLUMN last_sent_slot TEXT;
"""

# v27: 警告の累積オート処置（Warn Escalation）。
#
# - `warn_rules` は 1 行 = 1 つの段階（しきい値）。`guild_id` + `threshold` で一意
#   （同じ段階を 2 つ作らず、発動するルールを 1 つに決められる）。
# - `window_days` は警告を数える期間（0 は全期間、1〜365 は直近 N 日）。
# - `action` は `timeout` / `kick` / `ban`、`duration_seconds` はタイムアウトの長さ
#   （キック・BAN では 0）。`enabled` の既定は 0（明示的に ON にしたものだけ発動する）。
# - `revision` は設定の世代（作成時 1、設定を変えるたびに +1）。Web の同時編集を検知する。
# - `warn_rule_firings` は発動の記録。`UNIQUE (guild_id, rule_id, user_id)`（`status != 'failed'`
#   の部分索引）で **同じルールを同じ人に二度発動しない**（同時に警告が来ても 1 件だけが確保できる）。
#   確保（`claimed`）→ 実行結果（`applied` / `skipped` / `failed` / `uncertain`）を同じ行に残す。
#   部分索引の条件 `WHERE status != 'failed'` には `claimed` / `applied` / `skipped` とともに
#   **`uncertain`（結果不明）も含まれる**。これは、Discord の処置が成立している可能性がある結果不明の
#   段階を二度確保させず、自動再試行しないようにする意図（警告のたびにやり直して二重処置・DM の重複を
#   起こさない）。自動でやり直してよいのは「Discord に飛んでいないことが確実な失敗」だけなので、
#   `failed`（Bot の権限不足・より長いタイムアウト中・REST の一時的な失敗など）だけを索引の対象外にし、
#   次の警告でもう一度だけ試せるようにする。
SCHEMA_V27 = """
CREATE TABLE IF NOT EXISTS warn_rules (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id         INTEGER NOT NULL,
    threshold        INTEGER NOT NULL,
    window_days      INTEGER NOT NULL DEFAULT 0,
    action           TEXT    NOT NULL,
    duration_seconds INTEGER NOT NULL DEFAULT 0,
    reason           TEXT    NOT NULL DEFAULT '',
    enabled          INTEGER NOT NULL DEFAULT 0,
    fire_count       INTEGER NOT NULL DEFAULT 0,
    last_fired_at    TEXT,
    revision         INTEGER NOT NULL DEFAULT 1,
    created_by       INTEGER,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    updated_by       INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_warn_rules_threshold
    ON warn_rules (guild_id, threshold);
CREATE TABLE IF NOT EXISTS warn_rule_firings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id         INTEGER NOT NULL,
    rule_id          INTEGER NOT NULL,
    user_id          INTEGER NOT NULL,
    threshold        INTEGER NOT NULL,
    warn_count       INTEGER NOT NULL,
    action           TEXT    NOT NULL,
    duration_seconds INTEGER NOT NULL DEFAULT 0,
    status           TEXT    NOT NULL,
    reason           TEXT    NOT NULL DEFAULT '',
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_warn_rule_firings_once
    ON warn_rule_firings (guild_id, rule_id, user_id)
    WHERE status != 'failed';
CREATE INDEX IF NOT EXISTS idx_warn_rule_firings_recent
    ON warn_rule_firings (guild_id, created_at);
-- 警告のたびに引く「そのユーザーの発動」（`fired` の判定・履歴）を索引で絞る。
CREATE INDEX IF NOT EXISTS idx_warn_rule_firings_user
    ON warn_rule_firings (guild_id, user_id, rule_id);
"""


# v28: `/setup` 司令塔（作成したロール・チャンネルの ID 記録と、部分適用で残った理由）。
#
# v27 は警告の累積オート処置（`warn_rules` / `warn_rule_firings`）が先に使い、main に取り込まれている。
# スキーマの版は「最後に適用した DDL」の番号なので、後から入る `/setup` の分は v28 にする
# （同じ 27 を 2 つ持つと、勝った側だけが適用されて片方のテーブルが作られない）。
# `setup_assets` は名前ではなく ID で「`/setup` が作ったもの」を持ち、プリフライトで
# 残っているかを確認する。`setup_blocked` は保存できなかった項目と理由をギルド単位で残し、
# チェックリストに「要手動対応」として出す。更新は 2 通りで、`merge_blocked()` は**今回の保存で
# 扱った項目だけ**を置き換え（触っていない項目の理由は残し、保存できた項目の理由は消す）、
# `set_blocked()` だけがすべて置き換える。
SCHEMA_V28 = """
CREATE TABLE IF NOT EXISTS setup_assets (
    guild_id   INTEGER NOT NULL,
    kind       TEXT    NOT NULL,
    asset_id   INTEGER NOT NULL,
    name       TEXT    NOT NULL DEFAULT '',
    created_at TEXT    NOT NULL,
    created_by INTEGER,
    PRIMARY KEY (guild_id, kind, asset_id)
);
CREATE TABLE IF NOT EXISTS setup_blocked (
    guild_id   INTEGER NOT NULL,
    item_key   TEXT    NOT NULL,
    reason     TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (guild_id, item_key)
);
"""


# v29: サーバー防衛レーダー（第 1 弾・自サーバー内シグナル集約と確信度バンド設定）。
#
# - `radar_settings` はギルドごとに 1 件。既定は **無効（`enabled = 0`）＋シャドウ運用
#   （`shadow_mode = 1`）** で、明示的に ON にしたサーバーだけが動く。シグナルの重みは
#   JSON（`{"new_account": {"weight": 25, "enabled": true}, ...}`）で持ち、キーの追加
#   （第 2 弾以降のシグナル）で列を増やさずに済ませる。`revision` は設定の世代で、
#   Discord パネル / Web の同時編集を検知する。
# - `radar_bands` は 低 / 中 / 高 の 1 行ずつ（`PRIMARY KEY (guild_id, band)`）。しきい値・
#   動作・継続時間・自動解除・Mod 承認・通知先を持つ。**キック / BAN は持たない**（第 1 弾の
#   安全側の原則。処置はキューから Mod が手動で行う）。
# - `radar_incidents` は「同一ユーザー・同一時間窓」で 1 件に集約する
#   （`UNIQUE (guild_id, user_id, window_key)`）。同じ参加が二重に評価されても（再起動・
#   イベントの再送）インシデントを増やさず、`radar_evidence` に証拠を追記するだけにする。
#   キューに投稿したメッセージの ID を持ち、`custom_id` に動的な値を埋めずに
#   `message_id` からインシデントを引けるようにする（再起動後もボタンが動く）。
# - `radar_evidence` は根拠の 1 行 1 シグナル（点数・説明・出典・有効期限）。
#   `incident_id` で引き、時間減衰（`DECAY_SECONDS`）を反映した点数をインシデントへ書き戻す。
# - `radar_join_events` は**生の事実**（アカウント年齢・同時参加数など）を残し、Web の
#   シミュレーションプレビューが新しい重みを当て直せるようにする（`UNIQUE (guild_id,
#   user_id, joined_at)` で同じ参加を二度数えない）。
# - `radar_audit_logs` はパネル / Web からの設定変更とキューの判断の監査ログ。
# - `radar_releases` は時間付きの隔離（`auto_release`）の解除予定。再起動しても
#   `due_releases()` で期限到来分を拾えるよう DB に残し、解除できたものだけ `done` にする。
SCHEMA_V29 = """
CREATE TABLE IF NOT EXISTS radar_settings (
    guild_id         INTEGER PRIMARY KEY,
    enabled          INTEGER NOT NULL DEFAULT 0,
    shadow_mode      INTEGER NOT NULL DEFAULT 1,
    preset           TEXT    NOT NULL DEFAULT 'standard',
    exempt_role_ids  TEXT    NOT NULL DEFAULT '[]',
    log_channel_id   INTEGER,
    notify_role_ids  TEXT    NOT NULL DEFAULT '[]',
    grace_seconds    INTEGER NOT NULL DEFAULT 600,
    signal_weights   TEXT    NOT NULL DEFAULT '{}',
    category_caps    TEXT    NOT NULL DEFAULT '{}',
    revision         INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    updated_by       INTEGER
);
CREATE TABLE IF NOT EXISTS radar_bands (
    guild_id             INTEGER NOT NULL,
    band                 TEXT    NOT NULL,
    enabled              INTEGER NOT NULL DEFAULT 1,
    threshold            INTEGER NOT NULL,
    action               TEXT    NOT NULL,
    duration_seconds     INTEGER,
    auto_release         INTEGER NOT NULL DEFAULT 1,
    require_mod_approval INTEGER NOT NULL DEFAULT 0,
    notify_channel_id    INTEGER,
    PRIMARY KEY (guild_id, band)
);
CREATE TABLE IF NOT EXISTS radar_incidents (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id         INTEGER NOT NULL,
    user_id          INTEGER NOT NULL,
    window_key       TEXT    NOT NULL,
    score            INTEGER NOT NULL DEFAULT 0,
    band             TEXT    NOT NULL DEFAULT 'none',
    status           TEXT    NOT NULL DEFAULT 'open',
    queued           INTEGER NOT NULL DEFAULT 0,
    shadow           INTEGER NOT NULL DEFAULT 1,
    action           TEXT    NOT NULL DEFAULT 'log_only',
    duration_seconds INTEGER,
    facts            TEXT    NOT NULL DEFAULT '{}',
    signals          TEXT    NOT NULL DEFAULT '[]',
    feedback         TEXT,
    feedback_by      INTEGER,
    decided_by       INTEGER,
    decided_at       TEXT,
    channel_id       INTEGER,
    message_id       INTEGER,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_radar_incidents_window
    ON radar_incidents (guild_id, user_id, window_key);
CREATE INDEX IF NOT EXISTS idx_radar_incidents_queue
    ON radar_incidents (guild_id, status, queued, created_at);
CREATE INDEX IF NOT EXISTS idx_radar_incidents_message
    ON radar_incidents (message_id);
CREATE TABLE IF NOT EXISTS radar_evidence (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id  INTEGER NOT NULL,
    guild_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    signal       TEXT    NOT NULL,
    points       INTEGER NOT NULL DEFAULT 0,
    detail       TEXT    NOT NULL DEFAULT '',
    source       TEXT    NOT NULL DEFAULT '',
    expires_at   TEXT,
    created_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_radar_evidence_incident
    ON radar_evidence (incident_id, created_at);
CREATE TABLE IF NOT EXISTS radar_join_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    joined_at  TEXT    NOT NULL,
    facts      TEXT    NOT NULL DEFAULT '{}',
    created_at TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_radar_join_events_once
    ON radar_join_events (guild_id, user_id, joined_at);
CREATE INDEX IF NOT EXISTS idx_radar_join_events_recent
    ON radar_join_events (guild_id, created_at);
CREATE TABLE IF NOT EXISTS radar_releases (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    incident_id INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    action      TEXT    NOT NULL,
    role_id     INTEGER,
    release_at  TEXT    NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'pending',
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_radar_releases_due
    ON radar_releases (status, release_at);
CREATE INDEX IF NOT EXISTS idx_radar_releases_incident
    ON radar_releases (incident_id);
CREATE TABLE IF NOT EXISTS radar_audit_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    action     TEXT    NOT NULL,
    actor_id   INTEGER,
    actor_name TEXT    NOT NULL DEFAULT '',
    summary    TEXT    NOT NULL DEFAULT '',
    changes    TEXT    NOT NULL DEFAULT '[]',
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_radar_audit_logs_recent
    ON radar_audit_logs (guild_id, created_at);
"""


# v30: 匿名意見箱・目安箱（投票・承認ステータス・自動スレッド対応）。
SCHEMA_V30 = """
CREATE TABLE IF NOT EXISTS suggestion_settings (
    guild_id         INTEGER PRIMARY KEY,
    channel_id       INTEGER,
    log_channel_id   INTEGER,
    auto_thread      INTEGER NOT NULL DEFAULT 1,
    anonymous        INTEGER NOT NULL DEFAULT 1,
    cooldown_seconds INTEGER NOT NULL DEFAULT 60,
    updated_at       TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS suggestions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER,
    message_id INTEGER,
    thread_id  INTEGER,
    author_id  INTEGER NOT NULL,
    content    TEXT    NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'open',
    staff_note TEXT,
    staff_id   INTEGER,
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_suggestions_guild_status
    ON suggestions (guild_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_suggestions_message
    ON suggestions (message_id);

CREATE TABLE IF NOT EXISTS suggestion_votes (
    suggestion_id INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    vote          INTEGER NOT NULL,
    PRIMARY KEY (suggestion_id, user_id),
    FOREIGN KEY (suggestion_id) REFERENCES suggestions (id) ON DELETE CASCADE
);
"""


# v31: ロールパネルの同時編集を検知するための更新時刻。
# 既存行は作成時刻で埋め、Web の保存時に画面を開いた時点の値と照合する。
SCHEMA_V31 = """
ALTER TABLE rolepanel_panels ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';
UPDATE rolepanel_panels SET updated_at = created_at WHERE updated_at = '';
"""


# v32: サーバー防衛レーダー 第 2 弾 Phase A（サーバー間 opt-in 共有ネットワークの土台）。
# 受信・送信は別フラグでどちらも既定 OFF。報告元ギルドは一方向ハッシュのみ保持し、
# TTL・時間減衰・撤回・異議申立て・監査ログを SQLite 内で完結検証する。
SCHEMA_V32 = """
CREATE TABLE IF NOT EXISTS radar_network_settings (
    guild_id INTEGER PRIMARY KEY,
    subscribe_enabled INTEGER NOT NULL DEFAULT 0,
    publish_enabled INTEGER NOT NULL DEFAULT 0,
    consent_version TEXT NOT NULL DEFAULT '',
    consented_by INTEGER,
    consented_at TEXT,
    max_external_points INTEGER NOT NULL DEFAULT 25,
    min_corroboration_guilds INTEGER NOT NULL DEFAULT 2,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS radar_network_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    source_hash TEXT NOT NULL,
    category TEXT NOT NULL,
    severity INTEGER NOT NULL,
    confidence REAL NOT NULL,
    bucket_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    UNIQUE (user_id, source_hash, category, bucket_key)
);

CREATE INDEX IF NOT EXISTS idx_radar_network_signals_user
    ON radar_network_signals (user_id, status);
CREATE INDEX IF NOT EXISTS idx_radar_network_signals_expires
    ON radar_network_signals (expires_at);

CREATE TABLE IF NOT EXISTS radar_network_appeals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER NOT NULL,
    submitted_by INTEGER NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    resolved_by INTEGER,
    resolved_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY (signal_id) REFERENCES radar_network_signals (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_radar_network_appeals_signal
    ON radar_network_appeals (signal_id, status);

CREATE TABLE IF NOT EXISTS radar_network_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    actor_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    target_id INTEGER,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_radar_network_audit_guild
    ON radar_network_audit_logs (guild_id, created_at);
"""


# v33: 緊急ロックダウン（`/panic`）と Discord 純正 Incident Actions（招待の一時停止・DM 制限）の連携。
# ギルド単位の opt-in 設定（既定 OFF）と期限（1〜24 時間、既定 24 時間）を guild_settings に追加し、
# lockdowns にはそのロックダウンで Moriq が適用した項目・期限・未解除の項目を JSON で記録する。
SCHEMA_V33 = """
ALTER TABLE guild_settings ADD COLUMN panic_incident_actions_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE guild_settings ADD COLUMN panic_incident_actions_hours INTEGER NOT NULL DEFAULT 24;
ALTER TABLE lockdowns ADD COLUMN incident_actions TEXT NOT NULL DEFAULT '{}';
"""

SCHEMA_V34 = """
CREATE TABLE IF NOT EXISTS sticky_role_settings (
    guild_id INTEGER PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'selected',
    role_ids TEXT NOT NULL DEFAULT '[]',
    excluded_role_ids TEXT NOT NULL DEFAULT '[]',
    retention_days INTEGER NOT NULL DEFAULT 30,
    updated_at TEXT,
    updated_by INTEGER
);

CREATE TABLE IF NOT EXISTS sticky_role_snapshots (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role_ids TEXT NOT NULL DEFAULT '[]',
    saved_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_sticky_role_snapshots_expires
    ON sticky_role_snapshots (expires_at);
"""

# v35: サーバー統計カウンター（チャンネル名にメンバー数・オンライン数・Bot 数などを自動表示）。
# ギルド単位の opt-in 設定（既定 OFF・更新間隔 15 分・最短 10 分）と、1 ギルド最大 5 個のカウンター。
SCHEMA_V35 = """
CREATE TABLE IF NOT EXISTS counter_config (
    guild_id         INTEGER PRIMARY KEY,
    enabled          INTEGER NOT NULL DEFAULT 0,
    interval_seconds INTEGER NOT NULL DEFAULT 900,
    revision         INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT    NOT NULL,
    updated_by       INTEGER
);

CREATE TABLE IF NOT EXISTS stat_counters (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id        INTEGER NOT NULL,
    channel_id      INTEGER NOT NULL,
    kind            TEXT    NOT NULL,
    template        TEXT    NOT NULL,
    enabled         INTEGER NOT NULL DEFAULT 1,
    last_value      INTEGER,
    last_name       TEXT,
    last_checked_at TEXT,
    last_edit_at    TEXT,
    last_error      TEXT,
    failure_count   INTEGER NOT NULL DEFAULT 0,
    auto_disabled   INTEGER NOT NULL DEFAULT 0,
    created_by      INTEGER,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    UNIQUE (guild_id, channel_id)
);
CREATE INDEX IF NOT EXISTS idx_stat_counters_guild
    ON stat_counters (guild_id, id);
"""

# v36: NGワードフィルタ（Step 1-⑤）。ギルド単位の設定（既定 OFF・処置の種類・除外ロール/CH）と、
# 登録した単語・フレーズ・正規表現（照合キーつき）を保存する。
SCHEMA_V36 = """
CREATE TABLE IF NOT EXISTS ngword_settings (
    guild_id INTEGER PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    action TEXT NOT NULL DEFAULT 'delete',
    excluded_role_ids TEXT NOT NULL DEFAULT '[]',
    excluded_channel_ids TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT,
    updated_by INTEGER
);

CREATE TABLE IF NOT EXISTS ngword_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'word',
    pattern TEXT NOT NULL,
    match_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ngword_entries_key
    ON ngword_entries (guild_id, kind, match_key);

CREATE INDEX IF NOT EXISTS idx_ngword_entries_guild
    ON ngword_entries (guild_id, id);
"""


# v37: チケットの自動クローズ（無反応 N 時間で事前通知 → 猶予 M 時間後に自動クローズ）。
#
# - `ticket_autoclose_settings` はギルドごとに 1 件の opt-in 設定（既定 OFF）。
#   `inactivity_hours`（無反応とみなす時間・既定 48）と `grace_hours`（事前通知から閉じるまでの
#   猶予・既定 24）は 1〜720 時間にクランプする。`revision` は Web の同時編集を検知する世代
#   （保存のたびに +1）。
# - `tickets.last_activity_at` は最後に誰か（作成者・スタッフ）がメッセージを送った時刻。
#   既存行は NULL で移行し、判定では `COALESCE(last_activity_at, created_at)` を使う。
# - `tickets.autoclose_warned_at` は事前通知を送った時刻。活動があればリセットする。
# - `tickets.autoclose_state` は自動クローズの進行状態（`''` 通常 / `closing` 終了処理中 /
#   `pending_delete` 閉じたあとチャンネル削除待ち）。`autoclose_claimed_at` は終了処理の予約時刻
#   （手動の「閉じる」と同じチケットを二重に終了しないための照合に使う）。
# - `tickets.autoclose_retry_at` はスキップ後の再試行時刻（同じチケットが毎周期で枠を埋めない）。
SCHEMA_V37 = """
CREATE TABLE IF NOT EXISTS ticket_autoclose_settings (
    guild_id         INTEGER PRIMARY KEY,
    enabled          INTEGER NOT NULL DEFAULT 0,
    inactivity_hours INTEGER NOT NULL DEFAULT 48,
    grace_hours      INTEGER NOT NULL DEFAULT 24,
    revision         INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT    NOT NULL DEFAULT '',
    updated_by       INTEGER
);

ALTER TABLE tickets ADD COLUMN last_activity_at TEXT;
ALTER TABLE tickets ADD COLUMN autoclose_warned_at TEXT;
ALTER TABLE tickets ADD COLUMN autoclose_state TEXT NOT NULL DEFAULT '';
ALTER TABLE tickets ADD COLUMN autoclose_claimed_at TEXT;
ALTER TABLE tickets ADD COLUMN autoclose_retry_at TEXT;

CREATE INDEX IF NOT EXISTS idx_tickets_autoclose_due
    ON tickets (status, autoclose_state);
"""


# v38: Anti-Nuke の追加トリガー（Webhook 作成・削除 / メンバー Prune / 危険なロール権限の付与 /
# 招待削除 / サーバー設定変更）。既定は検知＋通知のみで、自動処罰はギルド単位の明示 opt-in（既定 OFF）。
SCHEMA_V38 = """
ALTER TABLE guild_settings ADD COLUMN antinuke_extra_detection_enabled INTEGER NOT NULL DEFAULT 1;
ALTER TABLE guild_settings ADD COLUMN antinuke_extra_punish_enabled INTEGER NOT NULL DEFAULT 0;
"""


# v39: 招待トラッカー（Step 2-⑨）。ギルド単位の opt-in 設定（既定 OFF）・招待コードと uses のキャッシュ・
# 参加 1 件ごとの帰属結果を保存する。
# - `invite_tracker_settings`: ON/OFF（既定 0）・通知先の非公開ログチャンネル（任意）・
#   `fake_days`（この日数以内に退出したら Fake として数える・既定 1・1〜30）・
#   `new_account_days`（この日数未満で作られたアカウントを新規アカウントの参考指標にする・既定 7・0 で無効・0〜90）・
#   `baseline_untrusted`（取得失敗や OFF の間に増えた使用数を帰属に使わないための印。次の成功時に基準を作り直す）・
#   Web とコマンドの同時編集を検出する `revision`・最終変更者。
# - `invite_cache`: ギルドの招待コードごとの最後の `uses`（差分で使用された招待を特定する）。
#   キャッシュに無い招待・キャッシュが空のときは推測で帰属しない（unknown）。
# - `invite_uses`: 参加 1 件ごとの記録。`resolution` は `invite`（招待コードを特定）/
#   `vanity`（バニティ URL）/ `unknown`（特定できない。理由を `resolution_detail` に保存）。
#   `state` は `regular`（在籍）/ `left`（退出）/ `fake`（fake_days 以内の短期離脱）。
SCHEMA_V39 = """
CREATE TABLE IF NOT EXISTS invite_tracker_settings (
    guild_id          INTEGER PRIMARY KEY,
    enabled           INTEGER NOT NULL DEFAULT 0,
    log_channel_id    INTEGER,
    fake_days          INTEGER NOT NULL DEFAULT 1,
    new_account_days   INTEGER NOT NULL DEFAULT 7,
    baseline_untrusted INTEGER NOT NULL DEFAULT 0,
    revision           INTEGER NOT NULL DEFAULT 0,
    updated_at         TEXT    NOT NULL,
    updated_by         INTEGER
);

CREATE TABLE IF NOT EXISTS invite_cache (
    guild_id      INTEGER NOT NULL,
    code          TEXT    NOT NULL,
    inviter_id    INTEGER,
    inviter_name  TEXT,
    uses          INTEGER NOT NULL DEFAULT 0,
    max_uses      INTEGER NOT NULL DEFAULT 0,
    max_age       INTEGER NOT NULL DEFAULT 0,
    temporary     INTEGER NOT NULL DEFAULT 0,
    channel_id    INTEGER,
    created_at    TEXT,
    updated_at    TEXT    NOT NULL,
    PRIMARY KEY (guild_id, code)
);

CREATE TABLE IF NOT EXISTS invite_uses (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id             INTEGER NOT NULL,
    user_id              INTEGER NOT NULL,
    user_name            TEXT,
    account_created_at   TEXT,
    invite_code          TEXT,
    inviter_id           INTEGER,
    inviter_name         TEXT,
    resolution           TEXT    NOT NULL DEFAULT 'unknown',
    resolution_detail    TEXT    NOT NULL DEFAULT '',
    new_account          INTEGER NOT NULL DEFAULT 0,
    state                TEXT    NOT NULL DEFAULT 'regular',
    joined_at            TEXT    NOT NULL,
    left_at              TEXT,
    created_at           TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_invite_uses_guild_joined
    ON invite_uses (guild_id, joined_at DESC);
CREATE INDEX IF NOT EXISTS idx_invite_uses_guild_user
    ON invite_uses (guild_id, user_id, state);
CREATE INDEX IF NOT EXISTS idx_invite_uses_guild_inviter
    ON invite_uses (guild_id, inviter_id, state);
-- 1 人が在籍中（regular）に持てる記録は 1 件だけ（重複した参加イベントでランキングが膨らまないようにする）。
CREATE UNIQUE INDEX IF NOT EXISTS idx_invite_uses_active
    ON invite_uses (guild_id, user_id) WHERE state = 'regular';
"""


# v40: ボタン式ロールパネル（`style` / `revision`）と期限付きロール（Temp Role）。
#
# - `rolepanel_panels.style` はパネルの操作方式（`select`＝既存のセレクト式 / `button`＝
#   ロールごとに 1 ボタン）。既存のパネルは `select` で移行する。
# - `rolepanel_panels.revision` は設定を変更するたびに +1 する楽観ロックの世代
#   （Web とコマンドの同時編集を検知する）。
# - `temp_role_settings` はギルドごとの期限付きロール設定（既定 OFF の opt-in）。
#   `max_days` は付与できる最大期間（1〜365 日）、`revision` は保存のたびに +1。
# - `temp_roles` は期限付きロールの付与記録。`status` は `active`（有効）/
#   `revoked`（剥離済み）/ `failed`（剥離の再試行上限に達した）/ `cancelled`（取り消し済み）。
#   `attempts` / `last_error` / `next_attempt_at` は剥離に失敗したときの再試行と記録に使う。
SCHEMA_V40 = """
ALTER TABLE rolepanel_panels ADD COLUMN style TEXT NOT NULL DEFAULT 'select';
ALTER TABLE rolepanel_panels ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS temp_role_settings (
    guild_id   INTEGER PRIMARY KEY,
    enabled    INTEGER NOT NULL DEFAULT 0,
    max_days   INTEGER NOT NULL DEFAULT 365,
    revision   INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL DEFAULT '',
    updated_by INTEGER
);

CREATE TABLE IF NOT EXISTS temp_roles (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id        INTEGER NOT NULL,
    user_id         INTEGER NOT NULL,
    role_id         INTEGER NOT NULL,
    granted_by      INTEGER NOT NULL,
    granted_at      TEXT    NOT NULL,
    expires_at      TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'active',
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    next_attempt_at TEXT,
    last_error      TEXT    NOT NULL DEFAULT '',
    revoked_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_temp_roles_due
    ON temp_roles (status, expires_at);
CREATE INDEX IF NOT EXISTS idx_temp_roles_guild
    ON temp_roles (guild_id, status, expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_temp_roles_active_unique
    ON temp_roles (guild_id, user_id, role_id) WHERE status = 'active';
"""


# v41: NGワードの Discord 純正 AutoMod 同期（Step 2-⑥）。
#
# - `ngword_automod` はギルドごとに 1 件（既定 OFF）。
#   `enabled` は自動同期の opt-in（NGワードの追加・削除・除外の変更時に自動で同期する）。
#   `updated_at` は設定（自動同期 ON/OFF）の世代で、Web の同時編集の検知に使う。
#   `rule_id` は Bot が作成した専用 AutoMod ルールの ID（行が無ければ未作成）。
#   `last_synced_at` / `last_attempt_at` / `synced_count` / `skipped_count` /
#   `skipped_detail`（スキップ理由ごとの件数と例の JSON）は最後に成功した同期の結果、
#   `last_error` は最後の失敗理由。同期結果の記録では `updated_at` を変えない（設定の世代を
#   同期で進めない）。
SCHEMA_V41 = """
CREATE TABLE IF NOT EXISTS ngword_automod (
    guild_id        INTEGER PRIMARY KEY,
    enabled         INTEGER NOT NULL DEFAULT 0,
    rule_id         INTEGER,
    last_synced_at  TEXT,
    last_attempt_at TEXT,
    synced_count    INTEGER NOT NULL DEFAULT 0,
    skipped_count   INTEGER NOT NULL DEFAULT 0,
    skipped_detail  TEXT    NOT NULL DEFAULT '[]',
    last_error      TEXT,
    updated_at      TEXT,
    updated_by      INTEGER
);
"""


# v42: キーワード自動応答（Auto-Responder / Step 3-⑫）。
#
# - `autoresponder_settings` はギルドごとに 1 件（既定 OFF・明示 opt-in）。
#   `enabled` が OFF の間はメッセージ判定をほぼ行わない。`cooldown_seconds` は同じルール・
#   同じチャンネル/ユーザーへの連続返信を抑える秒数（既定 10・0〜3600 にクランプ）。
#   `excluded_role_ids` / `excluded_channel_ids` は対象外、`required_role_ids` は空なら
#   誰でも・設定するとそのいずれかを持つメンバーだけが対象。
#   `revision` は設定・ルールを変更するたびに +1 する楽観ロックの世代。
# - `autoresponder_rules` は 1 ルール 1 行。`trigger_type` は `exact` / `contains` /
#   `startswith` / `regex`（安全な正規表現だけ）。`trigger` は表示用、`match_key` は
#   照合用に正規化したトリガー。`reply` は返信本文（`{user}` などの変数に対応）。
#   `hits` は実際に返信した回数（ドライラン中は数えない）。
SCHEMA_V42 = """
CREATE TABLE IF NOT EXISTS autoresponder_settings (
    guild_id             INTEGER PRIMARY KEY,
    enabled              INTEGER NOT NULL DEFAULT 0,
    cooldown_seconds     INTEGER NOT NULL DEFAULT 10,
    excluded_role_ids    TEXT    NOT NULL DEFAULT '[]',
    excluded_channel_ids TEXT    NOT NULL DEFAULT '[]',
    required_role_ids    TEXT    NOT NULL DEFAULT '[]',
    revision             INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT    NOT NULL DEFAULT '',
    updated_by           INTEGER
);

CREATE TABLE IF NOT EXISTS autoresponder_rules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    trigger_type TEXT    NOT NULL DEFAULT 'contains',
    trigger      TEXT    NOT NULL,
    match_key    TEXT    NOT NULL,
    reply        TEXT    NOT NULL,
    enabled      INTEGER NOT NULL DEFAULT 1,
    hits         INTEGER NOT NULL DEFAULT 0,
    created_by   INTEGER,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    updated_by   INTEGER
);

CREATE INDEX IF NOT EXISTS idx_autoresponder_rules_guild
    ON autoresponder_rules (guild_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_autoresponder_rules_unique
    ON autoresponder_rules (guild_id, trigger_type, match_key);
"""


# v43: チケットの事前フォーム（作成前に質問して回答をチケットへ保存）と、Web ダッシュボードからの
# スタッフ返信（ギルド単位の opt-in・既定 OFF）。
#
# - `ticket_panels.form_questions` は「チケットを作成」ボタンを押したときに出す質問の JSON 配列
#   （最大 5 問。`label` / `style`（short|paragraph）/ `required` / `max_length` / `placeholder`）。
#   空配列（既定）は質問なし＝従来どおりボタンですぐ作成する。
# - `ticket_panels.revision` は設定を変更するたびに +1 する楽観ロックの世代（Web の同時編集を検知する）。
# - `tickets.form_answers` はチケット作成時に回答した内容の JSON 配列（`label` / `answer`）。
#   チケットチャンネル（非公開）の初回 Embed と Transcript にだけ表示する。
# - `ticket_web_reply_settings` はギルドごとに 1 件の opt-in 設定（既定 OFF）。`revision` は
#   Web の同時編集を検知する世代。有効なギルドだけが Web ダッシュボードから返信を送れる。
SCHEMA_V43 = """
ALTER TABLE ticket_panels ADD COLUMN form_questions TEXT NOT NULL DEFAULT '[]';
ALTER TABLE ticket_panels ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;

ALTER TABLE tickets ADD COLUMN form_answers TEXT NOT NULL DEFAULT '[]';

CREATE TABLE IF NOT EXISTS ticket_web_reply_settings (
    guild_id   INTEGER PRIMARY KEY,
    enabled    INTEGER NOT NULL DEFAULT 0,
    revision   INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL DEFAULT '',
    updated_by INTEGER
);
"""


SCHEMA_V44 = """
ALTER TABLE audit_log_config ADD COLUMN event_categories TEXT NOT NULL DEFAULT '[]';
"""


# v45: Web 認証（Step 3-⑭ 第 1 弾）。
#
# - `verify_web_requests` は Web 認証の待ちリクエスト（ギルド＋ユーザーが主キー。1 人 1 件）。
#   `token_hash` は短命（10 分）・1 回限りのトークンの SHA-256 ハッシュ（生のトークンは保存しない）。
#   `settings_version` は発行時の認証設定の世代（設定が変わったら古いリンクで認証させない）。
#   `requested_at` / `expires_at` は発行時刻とリンクの有効期限。IP アドレス・端末情報は保存しない。
#   認証完了・一括承認・却下・退出・無効化で行を消す。
#   `claimed_at` は Web 認証ページの送信を 1 件だけ予約する時刻（処理中は他の送信を拒否し、
#   失敗したら NULL に戻して再試行できるようにする）。
SCHEMA_V45 = """
CREATE TABLE IF NOT EXISTS verify_web_requests (
    guild_id         INTEGER NOT NULL,
    user_id          INTEGER NOT NULL,
    token_hash       TEXT    NOT NULL UNIQUE,
    settings_version TEXT    NOT NULL DEFAULT '',
    requested_at     TEXT    NOT NULL,
    expires_at       TEXT    NOT NULL,
    claimed_at       TEXT,
    PRIMARY KEY (guild_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_verify_web_requests_expires
    ON verify_web_requests (expires_at);
CREATE INDEX IF NOT EXISTS idx_verify_web_requests_guild_requested
    ON verify_web_requests (guild_id, requested_at);
"""


# v46: イベント募集（RSVP / 定員・キャンセル待ち / 開始前リマインド — Step 3-⑪ 第 1 弾）。
#
# - `event_settings` はギルドごとに 1 件の opt-in 設定（既定 OFF）。`enabled` が OFF の間は
#   イベントの作成と新規の参加を受け付けない（取消だけはできる）。`reminder_minutes` は
#   既定の開始前リマインド（0 で無効・0〜1440 分）をギルドの既定値として持ち、イベントごとに
#   上書きできる。`timezone` は入力された開始日時（タイムゾーンの無い文字列）を解釈する
#   IANA 名（既定 `Asia/Tokyo`）。`revision` は設定を変更するたびに +1 する楽観ロックの世代。
# - `events` は 1 イベント 1 行。`message_id` は募集を投稿したメッセージ（一意・NULL 許容）。
#   `starts_at` は UTC の ISO 8601。`capacity` は定員（0 = 無制限）。`status` は
#   `open`（受付中）/ `closed`（締切・開始時刻の経過で自動）/ `cancelled`（中止）。
#   `reminded_at` は開始前リマインドを送った時刻（1 回だけ送るための目印。開始時刻を変えたら
#   未送信に戻す）。`reminder_sent_count` は分割送信したリマインドのうち、先頭から何人の参加者に
#   送り終えたか（2000 文字を超える大人数イベントの途中失敗で、送信済みの人を重ねてメンション
#   しないための進捗）。`display_pending` は募集メッセージの表示更新が失敗して未反映の印（20 秒ごとの
#   ループが成功するまで再試行する）。`revision` は変更のたびに +1 する楽観ロックの世代（Web と
#   コマンドの同時編集を検知する）。`cancelled_at` / `cancelled_by` は中止した時刻と実行者。
# - `event_rsvps` は 1 イベント × 1 人 1 行。`state` は `going`（参加）/ `maybe`（仮参加）/
#   `waitlist`（定員超過のキャンセル待ち）。定員に空きができたら `created_at` の古い順に
#   1 人ずつ `going` へ繰り上げる。
SCHEMA_V46 = """
CREATE TABLE IF NOT EXISTS event_settings (
    guild_id         INTEGER PRIMARY KEY,
    enabled          INTEGER NOT NULL DEFAULT 0,
    reminder_minutes INTEGER NOT NULL DEFAULT 15,
    timezone         TEXT    NOT NULL DEFAULT 'Asia/Tokyo',
    revision         INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT    NOT NULL DEFAULT '',
    updated_by       INTEGER
);

CREATE TABLE IF NOT EXISTS events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id         INTEGER NOT NULL,
    channel_id       INTEGER NOT NULL,
    message_id       INTEGER,
    host_id          INTEGER NOT NULL,
    title            TEXT    NOT NULL,
    description      TEXT    NOT NULL DEFAULT '',
    starts_at        TEXT    NOT NULL,
    capacity         INTEGER NOT NULL DEFAULT 0,
    reminder_minutes INTEGER NOT NULL DEFAULT 15,
    reminder_sent_count INTEGER NOT NULL DEFAULT 0,
    display_pending  INTEGER NOT NULL DEFAULT 0,
    status           TEXT    NOT NULL DEFAULT 'open',
    reminded_at      TEXT,
    closed_at        TEXT,
    cancelled_at     TEXT,
    cancelled_by     INTEGER,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    revision         INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_events_guild
    ON events (guild_id, starts_at);
CREATE INDEX IF NOT EXISTS idx_events_status
    ON events (status, starts_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_message_unique
    ON events (message_id) WHERE message_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS event_rsvps (
    event_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    state      TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (event_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_event_rsvps_event_state
    ON event_rsvps (event_id, state, created_at);
"""


MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, SCHEMA_V1),
    (2, SCHEMA_V2),
    (3, SCHEMA_V3),
    (4, SCHEMA_V4),
    (5, SCHEMA_V5),
    (6, SCHEMA_V6),
    (7, SCHEMA_V7),
    (8, SCHEMA_V8),
    (9, SCHEMA_V9),
    (10, SCHEMA_V10),
    (11, SCHEMA_V11),
    (12, SCHEMA_V12),
    (13, SCHEMA_V13),
    (14, SCHEMA_V14),
    (15, SCHEMA_V15),
    (16, SCHEMA_V16),
    (17, SCHEMA_V17),
    (18, SCHEMA_V18),
    (19, SCHEMA_V19),
    (20, SCHEMA_V20),
    (21, SCHEMA_V21),
    (22, SCHEMA_V22),
    (23, SCHEMA_V23),
    (24, SCHEMA_V24),
    (25, SCHEMA_V25),
    (26, SCHEMA_V26),
    (27, SCHEMA_V27),
    (28, SCHEMA_V28),
    (29, SCHEMA_V29),
    (30, SCHEMA_V30),
    (31, SCHEMA_V31),
    (32, SCHEMA_V32),
    (33, SCHEMA_V33),
    (34, SCHEMA_V34),
    (35, SCHEMA_V35),
    (36, SCHEMA_V36),
    (37, SCHEMA_V37),
    (38, SCHEMA_V38),
    (39, SCHEMA_V39),
    (40, SCHEMA_V40),
    (41, SCHEMA_V41),
    (42, SCHEMA_V42),
    (43, SCHEMA_V43),
    (44, SCHEMA_V44),
    (45, SCHEMA_V45),
    (46, SCHEMA_V46),
)


def clamp_limit(value: int | float | str | None, *, default: int = 50, maximum: int = 200) -> int:
    """一覧取得の `limit` を実用範囲に丸める（SQLite の `LIMIT -1`＝無制限を避ける）。

    Bot・Web からは整数（フォーム由来なら数値文字列）で渡される。数値にならない値（`None` など）は
    `default` に戻す。
    """
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(number, maximum))


def _statements(sql: str) -> list[str]:
    """マイグレーション SQL を 1 文ずつに分ける（`executescript()` は自動でトランザクション化しないため）。"""
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""
    if buffer.strip():
        statements.append(buffer.strip())
    return statements


# `pragma()` で受け付ける名前（SQL へ文字列を直接埋め込むため、許可制にする）。
_ALLOWED_PRAGMAS: frozenset[str] = frozenset({"journal_mode", "busy_timeout", "foreign_keys"})


def _locked_by_caller(fn: str) -> str:
    """トランザクション内から呼ばれたときのエラー文（ハングさせない）。"""
    return f"トランザクション内では {fn}() を呼べません。transaction() の外（コミット後）で実行してください。"


class Database:
    """SQLite への非同期アクセスをまとめる唯一の入口。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        # 接続は 1 本を全サービスで共有するため、トランザクションの排他も接続単位で行う。
        # （モジュールごとの asyncio.Lock では、別サービスが同じ接続で BEGIN / commit できてしまう）
        self._write_lock = asyncio.Lock()
        # トランザクションを開いている実行文脈（transaction() のネスト・子タスクを検出）。
        # 値そのものではなく「今も開いているトランザクション」の印を共有し、終了時に
        # 印を無効化する。そうしないと、ブロック内で作って終了後に動く子タスクが
        # 引き継いだ文脈のせいで永久に拒否されてしまう。
        # 値は（印, そのトランザクションを開いたタスク）。子タスクと区別するためにタスクも持つ。
        self._tx_context: ContextVar[tuple[object, asyncio.Task[Any] | None] | None] = ContextVar(
            f"database-tx-{id(self)}", default=None
        )
        self._active_tx: set[object] = set()
        # このタスクが今持っている読み取りの印（ネストした read() をそのまま通すため）。
        self._read_context: ContextVar[tuple[object, asyncio.Task[Any] | None] | None] = ContextVar(
            f"database-read-{id(self)}", default=None
        )
        # このプロセスで実行中の確認メッセージ（`message.id`）。
        # プロセス停止で残った `executing` と、今も動いている処置を区別するために使う。
        self.active_claims: set[int] = set()
        # 実行中の確認ごとの所有者（`claim_token`）。古いハンドラが、別の取得の保護を
        # 解除しないようにするために持つ。
        self.active_owners: dict[int, str] = {}

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database.connect() を先に呼んでください。")
        return self._conn

    @property
    def connected(self) -> bool:
        return self._conn is not None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        try:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA busy_timeout=5000;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await conn.commit()
            self._conn = conn
            await self.migrate()
            # セッション秘密・アクセストークンを含む DB は所有者だけ読めるようにする。
            self._restrict_permissions()
        except BaseException:
            # 初期化の途中で失敗したら接続を閉じ、未接続の状態に戻す。
            self._conn = None
            await conn.close()
            raise

    def _restrict_permissions(self) -> None:
        """DB ファイル（と WAL / shared-memory）を 0600 にする。"""
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self.path}{suffix}")
            with suppress(OSError):
                if target.exists():
                    os.chmod(target, 0o600)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def migrate(self) -> None:
        """未適用のマイグレーションを適用する。

        各版の DDL と `schema_version` の更新を 1 つのトランザクションで実行する。
        途中で停止しても列の追加だけが残らず、再起動時に同じ DDL を再実行して
        `duplicate column name` で起動不能になることを防ぐ。
        """
        for version, sql in MIGRATIONS:
            async with self.transaction() as conn:
                # 書き込みロックを取った後に版を読み直す（別プロセスが先に適用した分を二重実行しない）。
                try:
                    cursor = await conn.execute("SELECT version FROM schema_version LIMIT 1")
                    row = await cursor.fetchone()
                    await cursor.close()
                    current = int(row["version"]) if row else 0
                except sqlite3.OperationalError:
                    current = 0  # 初回起動（schema_version は v1 で作る）
                if version <= current:
                    continue
                for statement in _statements(sql):
                    await conn.execute(statement)
                await conn.execute("DELETE FROM schema_version")
                await conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))

    def _in_transaction(self) -> bool:
        """今の実行文脈（親・子タスク）が進行中のトランザクションの中にいるか。"""
        entry = self._tx_context.get()
        return entry is not None and entry[0] in self._active_tx

    def _owns_transaction(self) -> bool:
        """今のタスク自身がトランザクションを開いているか（子タスクは False）。"""
        entry = self._tx_context.get()
        if entry is None or entry[0] not in self._active_tx:
            return False
        return entry[1] is asyncio.current_task()

    def _owns_read(self) -> bool:
        """今のタスク自身が読み取りのロックを持っているか（子タスクは False）。"""
        entry = self._read_context.get()
        return entry is not None and entry[1] is asyncio.current_task()

    async def schema_version(self) -> int:
        if self._in_transaction():
            raise RuntimeError(_locked_by_caller("schema_version"))
        async with self._write_lock:
            await self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            cursor = await self.conn.execute("SELECT version FROM schema_version LIMIT 1")
            row = await cursor.fetchone()
            await cursor.close()
            return int(row["version"]) if row else 0

    async def pragma(self, name: str) -> str:
        """PRAGMA の値を文字列で返す（テスト・診断用）。"""
        if name not in _ALLOWED_PRAGMAS:
            raise ValueError(f"参照できない PRAGMA です: {name}")
        if self._in_transaction():
            raise RuntimeError(_locked_by_caller("pragma"))
        async with self._write_lock:
            cursor = await self.conn.execute(f"PRAGMA {name};")  # noqa: S608 - 許可制の名前のみ
            row = await cursor.fetchone()
            await cursor.close()
            return str(row[0]) if row else ""

    async def backup_to(self, target: str | Path) -> Path:
        """WAL 中の DB を一貫性のある 1 ファイルへ複製する（`VACUUM INTO`）。

        独立した接続（読み取り専用）で実行する。`VACUUM INTO` は自分の読み取りトランザクションの
        時点で一貫したコピーを作るため、共有接続の書き込みロックを長く占有する必要がない。
        共有ロックを取ると、判断用の読み取り（`read()`）が大きい DB のバックアップ完了まで
        待ってしまう（メッセージ処理・Web の応答が止まる）。
        トランザクションの中からは呼べない（同じタスクの `VACUUM` は失敗するため）。
        """
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if self._in_transaction():
            raise RuntimeError(_locked_by_caller("backup_to"))
        if str(self.path) == ":memory:":
            # ファイルでない DB は別の接続から見えないので、共有接続で実行する
            # （この経路だけは `db.read()` の呼び出しを待たせる。本番はファイル DB のみ）。
            async with self._write_lock:
                await self.conn.execute("VACUUM INTO ?", (str(target),))
                await self.conn.commit()
            return target
        conn = await aiosqlite.connect(self.path)
        try:
            pragma = await conn.execute("PRAGMA busy_timeout=5000;")
            await pragma.close()
            cursor = await conn.execute("VACUUM INTO ?", (str(target),))
            await cursor.close()
            await conn.commit()
        finally:
            await conn.close()
        return target

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """接続単位で排他した書き込みトランザクション（`BEGIN IMMEDIATE` 〜 commit / rollback）。

        接続は全サービスで 1 本を共有するため、`BEGIN` から `commit()` までをロックで
        直列化しないと、別サービスの `BEGIN` が失敗したり、別サービスの `commit()` /
        `rollback()` が進行中の書き込みを確定・破棄してしまう。

        同じタスクの中で `transaction()` や `write()` を再び呼ぶと、非再入ロックで
        永久に停止する。それを避けるため、ネストを検出したら即座に `RuntimeError` にする
        （サービスを組み合わせる呼び出し側の誤りをその場で見つける）。
        所有者は contextvar で子タスクにも伝わるので、親のトランザクション中に
        子タスクから DB を書きに行ってもロック待ちにならず即エラーになる。
        `pragma()` / `schema_version()` / `backup_to()` も同じ理由でブロック内から
        呼ぶと即 `RuntimeError` になる。

        注意: このブロック内で commit() するサービス関数を呼ぶと、その書き込みは
        ロールバックできない。トランザクション内では commit しない生 SQL だけを使う。
        """
        if self._in_transaction():
            # 同じタスクのネストも、親のトランザクション中の子タスクもここで止める。
            raise RuntimeError(
                "transaction() を同じ実行文脈でネストできません（write() も同様）。"
                "子タスクからは親のトランザクションが終わってから実行してください。"
            )
        async with self._write_lock:
            conn = self.conn
            marker = object()
            self._active_tx.add(marker)
            token = self._tx_context.set((marker, asyncio.current_task()))
            try:
                # `BEGIN` の待機中にキャンセルされると、aiosqlite はキューにある BEGIN を
                # 実行してしまうことがある。開始からロールバックまでを try に入れる。
                await conn.execute("BEGIN IMMEDIATE")
                yield conn
            except BaseException:
                await conn.rollback()
                raise
            else:
                try:
                    await conn.commit()
                except BaseException:
                    # commit に失敗したらトランザクションを閉じ、以後の BEGIN を失敗させない。
                    with suppress(Exception):
                        await conn.rollback()
                    raise
            finally:
                self._active_tx.discard(marker)
                self._tx_context.reset(token)

    @asynccontextmanager
    async def read(self) -> AsyncIterator[aiosqlite.Connection]:
        """書き込みと排他した読み取り（未コミットの書き込みを見ない）。

        接続は 1 本を共有しているため、他のコルーチンが `transaction()` の中でまだ commit して
        いない書き込みは、同じ接続の SELECT から見えてしまう（SQLite は同じ接続の未確定の
        変更を読む）。判断に使う読み取りをここで行うと、書き込みが終わる（commit / rollback）
        まで待ってから読むので、あとで取り消される値を判断に使わない。

        すでにトランザクションの中（同じ実行文脈）から呼ばれたときは、そのトランザクションの
        変更を読むのが正しいので、ロックを取らずに接続を返す（取ると停止する）。
        """
        if self._owns_transaction():
            # トランザクションを開いた本人は、その変更を読むのが正しい。
            yield self.conn
            return
        if self._in_transaction():
            # トランザクション中の子タスク。ロックを待つと親を待って止まるので、明確に断る。
            raise RuntimeError(
                "トランザクション内の子タスクから read() は呼べません。"
                "親のトランザクションが終わってから実行してください。"
            )
        if self._owns_read():
            # 同じタスクのネストした読み取り（ロックは再入できない）。
            yield self.conn
            return
        async with self._write_lock:
            token = self._read_context.set((object(), asyncio.current_task()))
            try:
                yield self.conn
            finally:
                self._read_context.reset(token)

    async def write(self, sql: str, parameters: Sequence[Any] = ()) -> int:
        """1 文だけの書き込みを、他サービスのトランザクションと排他した状態で実行する。"""
        async with self.transaction() as conn:
            cursor = await conn.execute(sql, parameters)
            return cursor.rowcount
