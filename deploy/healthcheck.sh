#!/usr/bin/env bash
# Moriq の死活監視（cron から定期実行する想定）。
#
# 使い方:
#   deploy/healthcheck.sh          # 結果を 1 行出す（正常なら ok、異常なら理由）
#   deploy/healthcheck.sh --quiet  # 正常時は何も出さない（cron のメールを異常時だけにする）
#
# 環境変数:
#   UNIT               systemd のユニット名（既定 discordbot。CHECK_UNIT=no で確認しない）
#   WEB_HOST / WEB_PORT  待ち受け（未指定なら .env の値、次に 127.0.0.1:8080）
#   HEALTHCHECK_COOKIE Web のログイン Cookie（`session_id=...`）。設定すると /api/status の
#                      `ready`（Bot が Discord に接続済みか）まで確認する
#   HEALTHCHECK_TIMEOUT 1 回の HTTP 待ち秒数（既定 5）
#
# 見ているもの:
#   1) systemd のユニットが動いているか（`systemctl is-active`）
#   2) Web ダッシュボードが応答するか（`/login` が 200）
#   3) Cookie があるときは `/api/status` の `ready` が true か
#
# `/api/status` はログイン必須（未ログインは 401）なので、Cookie 無しでは 401 を
# 「Web は生きている（認証が要るだけ）」と解釈する。Bot の接続状態まで見たいときは、
# ブラウザの Cookie から `session_id` を控えて HEALTHCHECK_COOKIE に入れる
# （値は秘密。cron の環境変数や 0600 の env ファイルで渡す）。
#
# 終了コード: 0 = 正常 / 1 = 異常（cron の MAILTO で通知する）。
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd "${SCRIPT_DIR}/.." && pwd)

QUIET=0
for arg in "$@"; do
    case "${arg}" in
        -q | --quiet) QUIET=1 ;;
        -h | --help)
            sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            printf '不明な引数: %s（--quiet だけ使えます）\n' "${arg}" >&2
            exit 2
            ;;
    esac
done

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

UNIT=${UNIT:-discordbot}
WEB_HOST=${WEB_HOST:-$(read_env_key WEB_HOST)}
WEB_HOST=${WEB_HOST:-127.0.0.1}
WEB_PORT=${WEB_PORT:-$(read_env_key WEB_PORT)}
WEB_PORT=${WEB_PORT:-8080}
TIMEOUT=${HEALTHCHECK_TIMEOUT:-5}
COOKIE=${HEALTHCHECK_COOKIE:-}
BASE_URL="http://${WEB_HOST}:${WEB_PORT}"

# 0.0.0.0 で待ち受けているときは、そのままでは接続できないので 127.0.0.1 で見る。
case "${WEB_HOST}" in
    0.0.0.0 | :: | "[::]") BASE_URL="http://127.0.0.1:${WEB_PORT}" ;;
esac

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
        [ "${state}" = "active" ] || fail "systemd の ${UNIT} が active ではありません（${state:-unknown}）。journalctl -u ${UNIT} -n 50 を確認してください"
    fi
fi

# --- 2) Web ダッシュボードの応答 -----------------------------------------
# curl が無い環境（最小構成の Raspberry Pi OS Lite など）でも動くよう urllib で代用する。
http_status() {
    local url="$1" cookie="${2:-}"
    if command -v curl >/dev/null 2>&1; then
        if [ -n "${cookie}" ]; then
            curl -s -o /dev/null -m "${TIMEOUT}" -w '%{http_code}' -H "Cookie: ${cookie}" "${url}" || true
        else
            curl -s -o /dev/null -m "${TIMEOUT}" -w '%{http_code}' "${url}" || true
        fi
        return 0
    fi
    python3 - "${url}" "${cookie}" "${TIMEOUT}" <<'PY' || true
import sys
import urllib.error
import urllib.request

url, cookie, timeout = sys.argv[1], sys.argv[2], float(sys.argv[3])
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

code=$(http_status "${BASE_URL}/login")
case "${code}" in
    200) ;;
    000 | "") fail "Web ダッシュボードが応答しません（${BASE_URL}/login）。systemctl status ${UNIT} と WEB_HOST / WEB_PORT を確認してください" ;;
    *) fail "Web ダッシュボードが想定外の応答です（${BASE_URL}/login → HTTP ${code}）" ;;
esac

# --- 3) Bot の接続状態（Cookie があるときだけ）----------------------------
if [ -n "${COOKIE}" ]; then
    code=$(http_status "${BASE_URL}/api/status" "${COOKIE}")
    case "${code}" in
        200) ;;
        401) fail "/api/status が 401 を返しました（HEALTHCHECK_COOKIE の Session が期限切れです。ログインし直して Cookie を入れ替えてください）" ;;
        000 | "") fail "/api/status が応答しません（${BASE_URL}/api/status）" ;;
        *) fail "/api/status が想定外の応答です（HTTP ${code}）" ;;
    esac
    status_json=$(
        if command -v curl >/dev/null 2>&1; then
            curl -s -m "${TIMEOUT}" -H "Cookie: ${COOKIE}" "${BASE_URL}/api/status" || true
        else
            python3 - "${BASE_URL}/api/status" "${COOKIE}" "${TIMEOUT}" <<'PY' || true
import sys
import urllib.request

url, cookie, timeout = sys.argv[1], sys.argv[2], float(sys.argv[3])
request = urllib.request.Request(url, headers={"Cookie": cookie})
with urllib.request.urlopen(request, timeout=timeout) as response:
    sys.stdout.write(response.read().decode("utf-8", "replace"))
PY
        fi
    )
    ready=$(python3 - "${status_json}" <<'PY' || printf 'unknown'
import json
import sys

try:
    payload = json.loads(sys.argv[1])
except Exception:
    print("unknown")
else:
    print("true" if payload.get("ready") is True else "false")
PY
)
    [ "${ready}" = "true" ] || fail "Bot が Discord に接続していません（/api/status の ready=${ready}）。journalctl -u ${UNIT} -n 50 を確認してください"
fi

if [ "${QUIET}" -eq 0 ]; then
    printf 'ok: %s %s（unit=%s, ready=%s）\n' "${BASE_URL}" "$(date '+%Y-%m-%d %H:%M:%S')" "${UNIT}" \
        "$([ -n "${COOKIE}" ] && printf '確認済み' || printf '未確認')"
fi
exit 0
