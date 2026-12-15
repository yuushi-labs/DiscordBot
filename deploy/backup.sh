#!/usr/bin/env bash
# Moriq の SQLite（data/discordbot.db）を一貫した複製として保存する定期バックアップ。
#
# 使い方:
#   deploy/backup.sh                 # 既定の DB（.env の DB_PATH、無ければ data/discordbot.db）を data/backups/ へ
#   deploy/backup.sh /path/to.db     # DB を明示する（DB_PATH より優先）
#   BACKUP_DIR=/mnt/usb/backups KEEP=30 deploy/backup.sh
#
# 環境変数:
#   DB_PATH     対象の DB（引数が無いとき。未指定なら .env の DB_PATH、次に data/discordbot.db）
#   BACKUP_DIR  保存先（未指定なら .env の BACKUP_DIR、次に <リポジトリ>/data/backups）
#   KEEP        残す世代数（既定 14。0 を指定すると世代を削除しない）
#
# 仕組み:
#   `sqlite3` の `VACUUM INTO` を使う。WAL 運用中でも Bot／Web を止めずに、書き込み中の
#   状態を含まない 1 ファイルの複製ができる（コピー中に書き込まれても壊れない）。
#   複製は mkstemp 相当の一意な一時ファイルに作り、`PRAGMA quick_check` で壊れていないことを
#   確かめてから本来の名前へ rename する（途中で失敗した半端なファイルをバックアップと
#   取り違えない）。同じ保存先で cron と手動が重なっても、一時ファイル名は衝突しない
#   ようにし、保存先ごとのロックで直列化する。
#
#   ディレクトリ 0700・ファイル 0600（umask 077）で作る。DB 本体が 0600 なのに、控えだけが
#   他のローカルユーザーから読める、ということが起きないようにするため。
#
# 復元は Bot を止めてから行う（deploy/README.md「バックアップと復元」）。
#
# 終了コード: 0 = 成功 / 1 = 失敗（理由は stderr に 1 行。cron の MAILTO で気づける）
set -euo pipefail
umask 077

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
    # 引用符の外にある「空白 + #」以降はコメント（python-dotenv と同じ）。
    # 全体が引用符で囲まれているときは、引用符の中の # を値として残す。
    case "${value}" in
        \"*\" | \'*\') ;;
        *)
            value=${value%%[[:space:]]#*}
            value=$(printf '%s' "${value}" | sed -e 's/[[:space:]]*$//')
            ;;
    esac
    value=${value#\"}; value=${value%\"}
    value=${value#\'}; value=${value%\'}
    printf '%s' "${value}"
}

# 引数は「DB のパス」を 1 つだけ受ける（想定外の引数は取り違えの元なので失敗させる）。
DB_ARG=""
for arg in "$@"; do
    case "${arg}" in
        -h | --help)
            sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        -*)
            printf '不明なオプション: %s（引数は DB のパスだけです。--help を参照）\n' "${arg}" >&2
            exit 2
            ;;
        *)
            [ -z "${DB_ARG}" ] || { printf '引数は 1 つだけです（DB のパス）: %s\n' "$*" >&2; exit 2; }
            DB_ARG=${arg}
            ;;
    esac
done

# 優先順位: 引数 > 環境変数 DB_PATH > .env の DB_PATH > data/discordbot.db
DB_PATH=${DB_ARG:-${DB_PATH:-$(read_env_key DB_PATH)}}
DB_PATH=${DB_PATH:-data/discordbot.db}
BACKUP_DIR=${BACKUP_DIR:-$(read_env_key BACKUP_DIR)}
BACKUP_DIR=${BACKUP_DIR:-${REPO_DIR}/data/backups}
KEEP=${KEEP:-14}
# KEEP は 0 以上の整数だけを受ける（`abc` や `1.5` を後工程で失敗させると、控えは作れたのに
# cron には失敗と見える。作る前に弾く）。0 は「世代を消さない」。
case "${KEEP}" in
    "" | *[!0-9]*)
        printf 'KEEP は 0 以上の整数で指定してください: %s\n' "${KEEP}" >&2
        exit 2
        ;;
esac
KEEP=$((10#${KEEP}))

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

[ -f "${DB_PATH}" ] || fail "DB が見つかりません: ${DB_PATH}（引数・DB_PATH・.env を確認してください）"
command -v python3 >/dev/null 2>&1 || fail "python3 が見つかりません"

mkdir -p -m 700 "${BACKUP_DIR}" || fail "保存先を作れません: ${BACKUP_DIR}"
# 既にあるディレクトリが緩いときは絞る（中身のファイルは 0600 で作る）。
chmod 700 "${BACKUP_DIR}" 2>/dev/null || true

# 同じ保存先で cron と手動が重なったときは、名前の選択から公開・世代整理まで直列化する。
LOCK_FILE="${BACKUP_DIR}/.backup.lock"
if command -v flock >/dev/null 2>&1; then
    exec 9>"${LOCK_FILE}"
    flock -w 600 9 || fail "別のバックアップが実行中で、ロックを取れませんでした（${LOCK_FILE}）"
else
    # flock が無い環境向けの簡易ロック（mkdir は原子的）。
    lockdir="${LOCK_FILE}.d"
    tries=0
    until mkdir "${lockdir}" 2>/dev/null; do
        tries=$((tries + 1))
        [ "${tries}" -lt 600 ] || fail "別のバックアップが実行中で、ロックを取れませんでした（${lockdir}）"
        sleep 1
    done
fi

# EXIT トラップは 1 つだけ（bash は後から設定したものが前のものを置き換える）。
# ロックを取った直後に設定し、一時ファイルの作成に失敗してもロックを残さない。
tmp=""
cleanup() {
    if [ -n "${tmp}" ]; then
        rm -f "${tmp}"
    fi
    if [ -n "${lockdir:-}" ]; then
        rmdir "${lockdir}" 2>/dev/null || true
    fi
}
trap cleanup EXIT

stamp=$(date '+%Y%m%d-%H%M%S')
# 一時ファイルは一意な名前で作る（同じ秒に 2 本走っても互いを消さない）。
tmp=$(mktemp "${BACKUP_DIR}/.discordbot-${stamp}-XXXXXX.tmp") || fail "一時ファイルを作れません: ${BACKUP_DIR}"

# 公開名は日時。同じ秒に複数作られたときは -1, -2 ... を付ける（世代整理で数値として扱う）。
dest="${BACKUP_DIR}/discordbot-${stamp}.db"
n=1
while [ -e "${dest}" ]; do
    dest="${BACKUP_DIR}/discordbot-${stamp}-${n}.db"
    n=$((n + 1))
done

# `file:...` の URI はパスをそのまま埋めると `#` `?` `%` で別のファイルを指すので、
# Python 側で as_uri() を使って正しくエスケープする。
python3 - "${DB_PATH}" "${tmp}" <<'PY' || fail "VACUUM INTO に失敗しました（ディスクの空きと DB の状態を確認してください）"
import pathlib
import sqlite3
import sys

src, dst = sys.argv[1], sys.argv[2]
uri = pathlib.Path(src).resolve().as_uri() + "?mode=ro"
# 読み取り専用で開く（バックアップが DB を書き換えないことを保証する）。
con = sqlite3.connect(uri, uri=True)
try:
    con.execute("VACUUM INTO ?", (dst,))
finally:
    con.close()
PY

python3 - "${tmp}" <<'PY' || fail "複製した DB が壊れています（quick_check が ok 以外）"
import pathlib
import sqlite3
import sys

uri = pathlib.Path(sys.argv[1]).resolve().as_uri() + "?mode=ro"
con = sqlite3.connect(uri, uri=True)
try:
    result = con.execute("PRAGMA quick_check").fetchone()
finally:
    con.close()
if not result or result[0] != "ok":
    sys.exit(1)
PY

chmod 600 "${tmp}" || fail "複製の権限を絞れません: ${tmp}"
size=$(wc -c < "${tmp}")
[ "${size}" -gt 0 ] || fail "複製した DB が空です"
mv -f "${tmp}" "${dest}"
tmp=""
trap - EXIT
if [ -n "${lockdir:-}" ]; then
    rmdir "${lockdir}" 2>/dev/null || true
fi

# 古い世代を消す。名前の日時と連番を数値として並べ替える（文字列の降順では
# `discordbot-20261215-1.db` が `discordbot-20261215.db` より前に来て、新しい方を消し得る）。
removed=$(python3 - "${BACKUP_DIR}" "${KEEP}" <<'PY'
import pathlib
import re
import sys

backup_dir, keep = pathlib.Path(sys.argv[1]), int(sys.argv[2])
if keep <= 0:
    print(0)
    raise SystemExit(0)
pattern = re.compile(r"^discordbot-(\d{8}-\d{6})(?:-(\d+))?\.db$")
entries = []
for path in backup_dir.iterdir():
    match = pattern.match(path.name)
    if match is None:
        continue
    entries.append((match.group(1), int(match.group(2) or 0), path))
entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
removed = 0
errors = []
for _stamp, _seq, path in entries[keep:]:
    try:
        path.unlink()
    except FileNotFoundError:
        # 同時に走った別の実行が先に消した分は、整理できたものとして扱う。
        removed += 1
    except OSError as error:
        # 権限や読み取り専用などで消せない。控えは作れているので消さずに残し、呼び出し元へ失敗を返す。
        errors.append(f"{path.name}: {error.strerror or error}")
    else:
        removed += 1
print(removed)
if errors:
    print("古い世代を削除できませんでした: " + "; ".join(errors), file=sys.stderr)
    raise SystemExit(1)
PY
) || {
    printf '[%s] バックアップは作成しましたが、古い世代を削除できませんでした（保存先の権限と空き容量を確認してください）: %s\n' \
        "$(date '+%Y-%m-%d %H:%M:%S')" "${BACKUP_DIR}" >&2
    exit 1
}

printf '[%s] バックアップ完了: %s (%s バイト, 古い %s 件を削除)\n' \
    "$(date '+%Y-%m-%d %H:%M:%S')" "${dest}" "${size}" "${removed}"
