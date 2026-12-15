#!/usr/bin/env bash
# Moriq の SQLite（data/discordbot.db）を一貫した複製として保存する定期バックアップ。
#
# 使い方:
#   deploy/backup.sh                 # 既定の DB（.env の DB_PATH、無ければ data/discordbot.db）を data/backups/ へ
#   deploy/backup.sh /path/to.db     # DB を明示する
#   BACKUP_DIR=/mnt/usb/backups KEEP=30 deploy/backup.sh
#
# 環境変数:
#   DB_PATH     対象の DB（未指定なら .env の DB_PATH、次に data/discordbot.db）
#   BACKUP_DIR  保存先（未指定なら .env の BACKUP_DIR、次に <リポジトリ>/data/backups）
#   KEEP        残す世代数（既定 14。古いものから消す）
#
# 仕組み:
#   `sqlite3` の `VACUUM INTO` を使う。WAL 運用中でも Bot／Web を止めずに、書き込み中の
#   状態を含まない 1 ファイルの複製ができる（コピー中に書き込まれても壊れない）。
#   複製は一時ファイルに作り、`PRAGMA quick_check` で壊れていないことを確かめてから
#   本来の名前へ rename する（途中で失敗した半端なファイルをバックアップと取り違えない）。
#   失敗したときは終了コード 1 で終わる（cron の MAILTO で気づける）。
#
# 復元は Bot を止めてから行う（deploy/README.md「バックアップと復元」）。
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd "${SCRIPT_DIR}/.." && pwd)

# .env から KEY の値だけを読む（最後の定義を採用し、前後の空白とクォートを外す）。
read_env_key() {
    local key="$1" file="${REPO_DIR}/.env" line value
    [ -f "${file}" ] || return 0
    line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=" "${file}" | tail -n 1 || true)
    [ -n "${line}" ] || return 0
    value=${line#*=}
    value=$(printf '%s' "${value}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
    value=${value#\"}; value=${value%\"}
    value=${value#\'}; value=${value%\'}
    printf '%s' "${value}"
}

DB_PATH=${DB_PATH:-$(read_env_key DB_PATH)}
DB_PATH=${DB_PATH:-data/discordbot.db}
BACKUP_DIR=${BACKUP_DIR:-$(read_env_key BACKUP_DIR)}
BACKUP_DIR=${BACKUP_DIR:-${REPO_DIR}/data/backups}
KEEP=${KEEP:-14}

case "${DB_PATH}" in
    /*) ;;
    *) DB_PATH="${REPO_DIR}/${DB_PATH}" ;;
esac
case "${BACKUP_DIR}" in
    /*) ;;
    *) BACKUP_DIR="${REPO_DIR}/${BACKUP_DIR}" ;;
esac

now=$(date '+%Y-%m-%d %H:%M:%S')
fail() {
    printf '[%s] バックアップ失敗: %s\n' "${now}" "$1" >&2
    exit 1
}

[ -f "${DB_PATH}" ] || fail "DB が見つかりません: ${DB_PATH}（DB_PATH か .env を確認してください）"
command -v python3 >/dev/null 2>&1 || fail "python3 が見つかりません"

mkdir -p "${BACKUP_DIR}" || fail "保存先を作れません: ${BACKUP_DIR}"

stamp=$(date '+%Y%m%d-%H%M%S')
# 同じ秒に 2 回動いたとき（手動実行と cron が重なった等）は別名にする。
dest="${BACKUP_DIR}/discordbot-${stamp}.db"
n=1
while [ -e "${dest}" ]; do
    dest="${BACKUP_DIR}/discordbot-${stamp}-${n}.db"
    n=$((n + 1))
done
tmp="${dest}.tmp"

# 途中で止まったときに半端な一時ファイルを残さない。
trap 'rm -f "${tmp}"' EXIT

python3 - "${DB_PATH}" "${tmp}" <<'PY' || fail "VACUUM INTO に失敗しました（ディスクの空きと DB の状態を確認してください）"
import sqlite3
import sys

src, dst = sys.argv[1], sys.argv[2]
# 読み取り専用で開く（バックアップが DB を書き換えないことを保証する）。
con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
try:
    con.execute("VACUUM INTO ?", (dst,))
finally:
    con.close()
PY

python3 - "${tmp}" <<'PY' || fail "複製した DB が壊れています（quick_check が ok 以外）"
import sqlite3
import sys

con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
try:
    result = con.execute("PRAGMA quick_check").fetchone()
finally:
    con.close()
if not result or result[0] != "ok":
    sys.exit(1)
PY

size=$(wc -c < "${tmp}")
[ "${size}" -gt 0 ] || fail "複製した DB が空です"
mv -f "${tmp}" "${dest}"
trap - EXIT

# 古い世代を消す（新しい順に KEEP 件だけ残す）。
removed=0
if [ "${KEEP}" -gt 0 ] 2>/dev/null; then
    # ファイル名は日時順に並ぶので、名前の降順で KEEP 件を飛ばした分を消す。
    while IFS= read -r old; do
        [ -n "${old}" ] || continue
        rm -f -- "${old}"
        removed=$((removed + 1))
    done <<EOF
$(ls -1 "${BACKUP_DIR}"/discordbot-*.db 2>/dev/null | grep -v '\.tmp$' | sort -r | tail -n +$((KEEP + 1)) || true)
EOF
fi

printf '[%s] バックアップ完了: %s (%s バイト, 古い %s 件を削除)\n' \
    "$(date '+%Y-%m-%d %H:%M:%S')" "${dest}" "${size}" "${removed}"
