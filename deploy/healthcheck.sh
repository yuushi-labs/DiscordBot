#!/usr/bin/env bash
# Moriq の死活監視（cron から定期実行する想定）。
#
# 使い方:
#   deploy/healthcheck.sh              # 結果を 1 行出す（正常なら ok、異常なら理由）
#   deploy/healthcheck.sh --quiet      # 正常時は何も出さない（cron のメールを異常時だけにする）
#   deploy/healthcheck.sh --env-file /etc/discordbot/healthcheck.env
#   deploy/healthcheck.sh --unit discordbot   # ユニット名を明示（env ファイルの UNIT より優先）
#
# 環境変数（--env-file で読むファイルに書いてもよい）:
#   UNIT                 systemd のユニット名（既定 discordbot。CHECK_UNIT=no で確認しない）
#                        --unit が指定されたらそちらが優先（環境ファイルの値で上書きさせない）
#   WEB_HOST / WEB_PORT  待ち受け（未指定なら .env の値、次に 127.0.0.1:8080）
#   HEALTHCHECK_COOKIE   Web のログイン Cookie（`pickle_dashboard=s2.…` の全体）
#   HEALTHCHECK_ALLOW_REMOTE  1 のとき、ループバック以外の宛先にも Cookie を送る
#   HEALTHCHECK_TIMEOUT 1 回の HTTP 待ち秒数（既定 5）
#
# 見ているもの:
#   1) systemd のユニットが動いているか（`systemctl is-active`）
#   2) Web ダッシュボードが応答するか（`/login` が 200）
#   3) HEALTHCHECK_COOKIE があるときは `/api/status` の実効 `ready` が true か
#      （スナップショットの鮮度切れは `stale`、ゲートウェイ切断は `ready: false` で失敗する）
#
# 注意:
#   - `/api/status` はログイン必須（未ログインは 401）。ログインの Cookie 名は
#     `pickle_dashboard` で、値は `s2.<セッション ID>.<署名>`（ブラウザの開発者ツールで
#     名前と値をそのままコピーする）。Web のセッションは 12 時間で切れるので、
#     Cookie を使う確認は「いま手元で見たいとき」向け。cron の常時監視は 1) と 2) で足りる。
#   - Cookie は秘密。`/etc/cron.d` のような誰でも読める場所に書かず、0600 の env ファイルか
#     実行ユーザーの crontab に入れる（README「死活監視」）。cron が読む既定の env ファイルには
#     置かず、診断用は `--env-file /etc/discordbot/healthcheck-cookie.env` のように分ける。
#   - `ready` は Bot が 20 秒ごとに更新する状態とゲートウェイ接続を反映した実効値。
#     更新が 90 秒を超えて途絶えると `stale: true`・`ready: false` になる（古い ready を
#     返し続けない）。最終的な判断は systemd の状態とログ（`journalctl -u discordbot`）も見る。
#
# 終了コード: 0 = 正常 / 1 = 異常（cron の MAILTO で通知する）
# （説明はここまで）
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd "${SCRIPT_DIR}/.." && pwd)

QUIET=0
UNIT_OVERRIDE=""
ENV_FILE=${HEALTHCHECK_ENV_FILE:-/etc/discordbot/healthcheck.env}
while [ "$#" -gt 0 ]; do
    case "$1" in
        -q | --quiet) QUIET=1 ;;
        --env-file)
            [ "$#" -ge 2 ] || { printf -- '--env-file にはパスが必要です\n' >&2; exit 2; }
            ENV_FILE=$2
            shift
            ;;
        --unit)
            [ "$#" -ge 2 ] || { printf -- '--unit にはユニット名が必要です\n' >&2; exit 2; }
            UNIT_OVERRIDE=$2
            shift
            ;;
        -h | --help)
            if grep -q '^# （説明はここまで）$' "${BASH_SOURCE[0]}"; then
                sed -n '2,/^# （説明はここまで）$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            else
                printf 'deploy/healthcheck.sh（--quiet / --env-file / --unit が使えます）\n'
            fi
            exit 0
            ;;
        *)
            printf '不明な引数: %s（--quiet / --env-file / --unit だけ使えます）\n' "$1" >&2
            exit 2
            ;;
    esac
    shift
done

# 秘密（Cookie など）は 0600 の env ファイルから読む。無ければ環境変数のまま。
if [ -n "${ENV_FILE}" ] && [ -r "${ENV_FILE}" ]; then
    set -a
    # shellcheck disable=SC1090
    . "${ENV_FILE}"
    set +a
fi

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

UNIT=${UNIT_OVERRIDE:-${UNIT:-discordbot}}
LOG_FILE=${HEALTHCHECK_LOG_FILE:-/var/log/discordbot/discordbot.log}
# Web を起動しない設定（WEB_ENABLED=false など、config/settings.py の _env_bool と同じ解釈）なら、
# Web の確認はしない（接続拒否で毎回 NG にしない）。
WEB_ENABLED=${WEB_ENABLED:-$(read_env_key WEB_ENABLED)}
WEB_ENABLED=${WEB_ENABLED:-true}
# `_env_bool()` と同じく、前後の空白を除いてから小文字にする（`" true "` も有効）。
WEB_ENABLED=$(printf '%s' "${WEB_ENABLED}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]')
case "${WEB_ENABLED}" in
    1 | true | yes | on) WEB_ENABLED=1 ;;
    "") WEB_ENABLED=1 ;;
    *) WEB_ENABLED=0 ;;
esac
WEB_HOST=${WEB_HOST:-$(read_env_key WEB_HOST)}
WEB_HOST=$(printf '%s' "${WEB_HOST}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
WEB_HOST=${WEB_HOST:-127.0.0.1}
WEB_PORT=${WEB_PORT:-$(read_env_key WEB_PORT)}
WEB_PORT=$(printf '%s' "${WEB_PORT}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
# `config/settings.py` と同じく、数字でない値は 8080 に読み替える（`int(port) if port.isdigit() else 8080`）。
case "${WEB_PORT}" in
    "" | *[!0-9]*) WEB_PORT=8080 ;;
esac
TIMEOUT=${HEALTHCHECK_TIMEOUT:-5}
COOKIE=${HEALTHCHECK_COOKIE:-}
ALLOW_REMOTE=${HEALTHCHECK_ALLOW_REMOTE:-0}

# 待ち受けアドレスから接続先の URL を作る。ワイルドカードは 127.0.0.1 で見て、
# IPv6 のリテラル（::1 など）は URL の作法どおり [ ] で囲む。
HOST_FOR_URL=${WEB_HOST}
IS_LOOPBACK=0
case "${WEB_HOST}" in
    0.0.0.0) HOST_FOR_URL="127.0.0.1"; IS_LOOPBACK=1 ;;
    "::" | "[::]") HOST_FOR_URL="[::1]"; IS_LOOPBACK=1 ;;
    127.*)
        # 127.0.0.0/8 のリテラルだけをループバック扱いにする（`127.evil.example.com` のような
        # 名前は、解決先が外でもここを通ってしまうため除く）。
        case "${WEB_HOST}" in
            *[!0-9.]*) ;;
            *) IS_LOOPBACK=1 ;;
        esac
        ;;
    "::1" | "[::1]") HOST_FOR_URL="[::1]"; IS_LOOPBACK=1 ;;
    *:*)
        bare=${WEB_HOST#\[}
        bare=${bare%\]}
        HOST_FOR_URL="[${bare}]"
        ;;

esac
BASE_URL="http://${HOST_FOR_URL}:${WEB_PORT}"

fail() {
    if [ "${QUIET}" -eq 0 ]; then
        printf 'NG: %s\n' "$1"
    fi
    printf '[%s] Moriq 死活監視 NG: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >&2
    exit 1
}

# --- 1) systemd のユニット ------------------------------------------------
if [ "${CHECK_UNIT:-yes}" != "no" ]; then
    if command -v systemctl >/dev/null 2>&1; then
        state=$(systemctl is-active "${UNIT}" 2>/dev/null || true)
        [ "${state}" = "active" ] || fail "systemd の ${UNIT} が active ではありません（${state:-unknown}）。ログ（${LOG_FILE} と journalctl -u ${UNIT}）を確認してください"
    fi
fi

# --- 2) Web ダッシュボードの応答 -----------------------------------------
# Cookie はプロセスの引数（他のユーザーから見える）に置かない。
# curl は標準入力の設定（--config -）で、urllib のフォールバックは環境変数で渡す。
http_status() {
    local url="$1" cookie="${2:-}"
    if command -v curl >/dev/null 2>&1; then
        if [ -n "${cookie}" ]; then
            printf 'header = "Cookie: %s"\n' "${cookie}" |
                curl -s -o /dev/null -m "${TIMEOUT}" --proto '=http,https' -w '%{http_code}' --config - "${url}" || true
        else
            curl -s -o /dev/null -m "${TIMEOUT}" --proto '=http,https' -w '%{http_code}' "${url}" || true
        fi
        return 0
    fi
    HEALTHCHECK_REQUEST_COOKIE="${cookie}" python3 - "${url}" "${TIMEOUT}" <<'PY' || true
import os
import sys
import urllib.error
import urllib.request

url, timeout = sys.argv[1], float(sys.argv[2])
cookie = os.environ.get("HEALTHCHECK_REQUEST_COOKIE", "")
request = urllib.request.Request(url, headers={"Cookie": cookie} if cookie else {})
try:
    with urllib.request.urlopen(request, timeout=timeout) as response:
        print(response.status)
except urllib.error.HTTPError as error:
    print(error.code)
except Exception:
    print("000")
PY
}

# 本文が要る確認（/api/status）は同じ方針で Cookie を引数に置かない。
http_body() {
    local url="$1" cookie="$2"
    if command -v curl >/dev/null 2>&1; then
        printf 'header = "Cookie: %s"\n' "${cookie}" |
            curl -s -m "${TIMEOUT}" --proto '=http,https' --config - "${url}" || true
        return 0
    fi
    HEALTHCHECK_REQUEST_COOKIE="${cookie}" python3 - "${url}" "${TIMEOUT}" <<'PY' || true
import os
import sys
import urllib.request

url, timeout = sys.argv[1], float(sys.argv[2])
cookie = os.environ.get("HEALTHCHECK_REQUEST_COOKIE", "")
request = urllib.request.Request(url, headers={"Cookie": cookie})
with urllib.request.urlopen(request, timeout=timeout) as response:
    sys.stdout.write(response.read().decode("utf-8", "replace"))
PY
}

if [ "${WEB_ENABLED}" -eq 1 ]; then
    code=$(http_status "${BASE_URL}/login")
    case "${code}" in
        200) ;;
        000 | "") fail "Web ダッシュボードが応答しません（${BASE_URL}/login）。systemctl status ${UNIT} と WEB_HOST / WEB_PORT を確認してください" ;;
        *) fail "Web ダッシュボードが想定外の応答です（${BASE_URL}/login → HTTP ${code}）" ;;
    esac
else
    web_note="Web 無効（WEB_ENABLED=false）"
fi

# --- 3) Bot の接続状態（Cookie があるときだけ）----------------------------
ready_note="未確認"
if [ "${WEB_ENABLED}" -eq 0 ]; then
    ready_note="未確認"
elif [ -n "${COOKIE}" ]; then
    if [ "${IS_LOOPBACK}" -eq 0 ] && [ "${ALLOW_REMOTE}" != "1" ]; then
        # ループバック以外へ Cookie を平文で送らない（必要なら HTTPS の前段か ALLOW_REMOTE=1）。
        ready_note="未確認（ループバック以外の宛先には Cookie を送らない）"
    else
        code=$(http_status "${BASE_URL}/api/status" "${COOKIE}")
        case "${code}" in
            200) ;;
            401) fail "/api/status が 401 を返しました（HEALTHCHECK_COOKIE のセッションが切れています。Web にログインし直し、Cookie \`pickle_dashboard\` の値を入れ替えてください。既定の有効期限は 12 時間）" ;;
            000 | "") fail "/api/status が応答しません（${BASE_URL}/api/status）" ;;
            *) fail "/api/status が想定外の応答です（HTTP ${code}）" ;;
        esac
        status_json=$(http_body "${BASE_URL}/api/status" "${COOKIE}")
        ready=$(python3 - "${status_json}" <<'PY' || printf 'unknown'
import json
import sys

try:
    payload = json.loads(sys.argv[1])
except Exception:
    print("unknown")
else:
    if payload.get("ready") is True:
        print("true")
    elif payload.get("stale") is True:
        age = payload.get("age_seconds")
        print("stale:" + (str(age) if age is not None else "unknown"))
    else:
        print("false")
PY
)
        case "${ready}" in
            true) ;;
            stale:*)
                age=${ready#stale:}
                fail "Bot の状態が古くなっています（/api/status の stale=true・最終更新から ${age} 秒）。Bot が停止・ハングしていないかログ（${LOG_FILE} と journalctl -u ${UNIT}）を確認してください"
                ;;
            *)
                fail "Bot が Discord に接続していません（/api/status の ready=${ready}）。ログ（${LOG_FILE} と journalctl -u ${UNIT}）を確認してください"
                ;;
        esac
        ready_note="確認済み"
    fi
fi

if [ "${QUIET}" -eq 0 ]; then
    extra=""
    if [ -n "${web_note:-}" ]; then
        extra=", ${web_note}"
    fi
    printf 'ok: %s %s（unit=%s, ready=%s%s）\n' "${BASE_URL}" "$(date '+%Y-%m-%d %H:%M:%S')" "${UNIT}" "${ready_note}" "${extra}"
fi
exit 0
