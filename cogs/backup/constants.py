"""`cogs.backup` の定数（上限・種別・状態の名前）。

値は `services/backup.py` の上限・種別と対応する。ここを変えるときは
`tests/` の上限まわりのテストと `cogs/README.md` も同じ PR で更新する。
"""

from __future__ import annotations

AUTO_CHECK_HOURS = 1
# 削除確認 Button の状態（`view_states` の種別）。
DELETE_KIND = "backup_delete"
# 復元確認（Button → Modal）の状態（`view_states` の種別）。
RESTORE_KIND = "backup_restore"
# 復元確認の有効期限（秒）。View 自体は永続（timeout=None）にし、押されたときに
# 保存した期限を確かめる（再起動で View が死なないという規約と、短時間で失効させる
# 確認の両方を満たすため）。
RESTORE_TTL_SECONDS = 600
# 復元で Discord API に渡す監査理由。
RESTORE_REASON = "サーバー構成バックアップの復元（/backup restore）"
# 結果の Embed・監査記録に並べる失敗・注意点の上限（多すぎても読めないため）。
RESTORE_FAILURE_LIMIT = 5
RESTORE_NOTE_LIMIT = 5
# `/backup show` でロール名を並べるときの上限（Embed の 1 フィールド 1024 文字対策）。
SHOW_ROLE_LIMIT = 15
SHOW_ROLE_BUDGET = 1000
# 一覧の 1 ページに出す件数（旧バージョンで増えた分もページで全部たどれるようにする）。
LIST_PAGE_SIZE = 10
# 一覧の Embed の合計文字数の目安。
LIST_EMBED_BUDGET = 4000
# `/backup` のサブコマンド（プレフィックスの打ち間違い案内と一致をテストで確認する）。
BACKUP_SUBCOMMANDS = ("create", "list", "show", "preview", "diff", "restore", "delete", "auto")
# `/backup preview` の Embed に並べる件数の上限（1024 文字 / 25 フィールド / 6000 文字対策）。
PREVIEW_NAME_LIMIT = 10
PREVIEW_UPDATE_LIMIT = 8
PREVIEW_STRIP_LIMIT = 10
PREVIEW_EMBED_BUDGET = 5200

# 復元で作成できるチャンネル種別（バックアップの `type` と同じ文字列）。
RESTORE_CREATABLE_KINDS = frozenset({"category", "text", "news", "voice", "stage_voice", "forum", "media"})
# トピック・低速モードを持つ種別（それ以外に渡すと Discord 側で無視されるが、意図を明確にする）。
RESTORE_TEXT_KINDS = frozenset({"text", "news", "forum", "media"})
RESTORE_VOICE_KINDS = frozenset({"voice", "stage_voice"})
