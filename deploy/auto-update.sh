#!/usr/bin/env bash
# Moriq の自動デプロイ（CD）。cron から 1 日 3 回実行し、origin/main に更新があれば
# 「バックアップ → 取得 → 依存更新 → 構文チェック → 再起動 → ヘルスチェック」を自動で行う。
#
# 使い方:
#   deploy/auto-update.sh           # リモートを確認し、更新があれば適用する（cron から使う）
#   deploy/auto-update.sh --help    # この説明を表示する
#
# 動作:
#   - 排他ロック（flock、無い環境では mkdir）で多重実行を防ぐ（別の実行中なら何もせず終了コード 0）。
#   - `git fetch <REMOTE> <BRANCH>` で更新を確認し、HEAD と同じなら 1 行だけ出して終了（再起動しない）。
#   - 更新があれば deploy/backup.sh があれば実行 → `git pull --ff-only` → requirements.txt が
#     変わっていれば venv の pip で更新 → compileall で構文チェック → systemd を再起動 →
#     deploy/healthcheck.sh で正常化を待つ。
#   - どの段階でも失敗したら元のコミットへ `git reset --hard` で戻し、必要な再起動と再確認を行う。
#
# 環境変数:
#   UNIT                 systemd ユニット名（既定 discordbot）
#   REMOTE / BRANCH      fetch 先（既定 origin / main）
#   PYTHON               依存更新・構文チェックに使う Python（既定 <repo>/.venv/bin/python）
#   SYSTEMCTL            systemctl コマンド（既定 systemctl）
#   USE_SUDO             1 なら再起動に sudo を使う（既定 1。root 実行時は使わない）
#   SUDO                 再起動に使う sudo のコマンド（既定 sudo。常に -n 付きで呼ぶ。1 語のコマンド名だけ）
#   HEALTHCHECK_SCRIPT   再起動後の確認スクリプト（既定 deploy/healthcheck.sh。無ければ is-active）
#   HEALTHCHECK_TIMEOUT  再起動後に正常化を待つ秒数（既定 60）
#   HEALTHCHECK_INTERVAL 確認の間隔秒（既定 3）
#   AUTO_UPDATE_BACKUP   0 なら更新前のバックアップを省略（既定 1。deploy/backup.sh があれば実行）
#   AUTO_UPDATE_LOCK     排他ロックのファイル（既定 <repo>/data/.auto-update.lock）
#   GIT_TIMEOUT          git コマンド 1 回の上限秒（既定 120。0 は制限なし）
#   BACKUP_TIMEOUT       backup.sh 1 回の上限秒（既定 630）
#   PIP_TIMEOUT          pip install 1 回の上限秒（既定 600）
#   CHECK_TIMEOUT        compileall 構文チェック 1 回の上限秒（既定 120）
#   （タイムアウトは timeout コマンドがある環境でだけ効く）
#
# 終了コード: 0 = 更新なし・更新成功（別の実行中でスキップした場合を含む） / 1 = 失敗（ロールバックを含む）
# （説明はここまで）
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd "${SCRIPT_DIR}/.." && pwd)

UNIT=${UNIT:-discordbot}
REMOTE=${REMOTE:-origin}
BRANCH=${BRANCH:-main}
PYTHON=${PYTHON:-${REPO_DIR}/.venv/bin/python}
SYSTEMCTL=${SYSTEMCTL:-systemctl}
USE_SUDO=${USE_SUDO:-1}
HEALTHCHECK_SCRIPT=${HEALTHCHECK_SCRIPT:-${SCRIPT_DIR}/healthcheck.sh}
HEALTHCHECK_TIMEOUT=${HEALTHCHECK_TIMEOUT:-60}
HEALTHCHECK_INTERVAL=${HEALTHCHECK_INTERVAL:-3}
AUTO_UPDATE_BACKUP=${AUTO_UPDATE_BACKUP:-1}
AUTO_UPDATE_LOCK=${AUTO_UPDATE_LOCK:-${REPO_DIR}/data/.auto-update.lock}
GIT_TIMEOUT=${GIT_TIMEOUT:-120}
BACKUP_TIMEOUT=${BACKUP_TIMEOUT:-630}
PIP_TIMEOUT=${PIP_TIMEOUT:-600}
CHECK_TIMEOUT=${CHECK_TIMEOUT:-120}

# 状態（ロールバック用）。main() で設定する。
PREV_SHA=""
NEW_SHA=""
REQUIREMENTS_CHANGED=0
RESTARTED=0
HEALTHCHECK_ERROR=""
LOCKDIR_CREATED=""

now() { date '+%Y-%m-%d %H:%M:%S'; }
log() { printf '[%s] 自動更新: %s\n' "$(now)" "$1"; }
fail() {
    printf '[%s] 自動更新失敗: %s\n' "$(now)" "$1" >&2
    exit 1
}

for arg in "$@"; do
    case "${arg}" in
        -h | --help)
            sed -n '2,/^# （説明はここまで）/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            printf '不明な引数: %s（このスクリプトは引数なしで使います。--help を参照）\n' "${arg}" >&2
            exit 2
            ;;
    esac
done

case "${HEALTHCHECK_TIMEOUT}" in
    "" | *[!0-9]*)
        printf 'HEALTHCHECK_TIMEOUT は 0 以上の整数で指定してください: %s\n' "${HEALTHCHECK_TIMEOUT}" >&2
        exit 2
        ;;
esac
case "${HEALTHCHECK_INTERVAL}" in
    "" | *[!0-9]*)
        printf 'HEALTHCHECK_INTERVAL は 1 以上の整数で指定してください: %s\n' "${HEALTHCHECK_INTERVAL}" >&2
        exit 2
        ;;
esac
[ "${HEALTHCHECK_INTERVAL}" -ge 1 ] || {
    printf 'HEALTHCHECK_INTERVAL は 1 以上で指定してください: %s\n' "${HEALTHCHECK_INTERVAL}" >&2
    exit 2
}
case "${GIT_TIMEOUT}" in
    "" | *[!0-9]*)
        printf 'GIT_TIMEOUT は 0 以上の整数で指定してください: %s\n' "${GIT_TIMEOUT}" >&2
        exit 2
        ;;
esac
for timeout_name in BACKUP_TIMEOUT PIP_TIMEOUT CHECK_TIMEOUT; do
    timeout_value=${!timeout_name}
    case "${timeout_value}" in
        "" | *[!0-9]*)
            printf '%s は 0 以上の整数で指定してください: %s\n' "${timeout_name}" "${timeout_value}" >&2
            exit 2
            ;;
    esac
done

# 再起動に使う sudo。既定は `sudo -n`（パスワードを聞かれたら失敗させる。cron で止まらないように）。
# root で動かすときと USE_SUDO=0（テストなど）のときは付けない。
if [ "${USE_SUDO}" != "0" ] && [ "$(id -u)" -ne 0 ]; then
    USE_SUDO=1
else
    USE_SUDO=0
fi
SUDO=${SUDO:-sudo}

# timeout コマンドがあれば 1 回の上限秒数を付けて実行する（0 は GNU timeout の「制限なし」）。
run_with_timeout() {
    local seconds="$1"
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout "${seconds}" "$@"
    else
        "$@"
    fi
}

# git はロケールに依存させない（`git pull` の判定やエラーメッセージを安定させる）し、
# 認証を聞かれて cron が止まらないよう GIT_TERMINAL_PROMPT=0 にする。
run_git() {
    run_with_timeout "${GIT_TIMEOUT}" env LC_ALL=C LANG=C GIT_TERMINAL_PROMPT=0 git -C "${REPO_DIR}" "$@"
}

# 再起動など root 権限が要る systemctl 呼び出し。
systemctl_root() {
    if [ "${USE_SUDO}" = "1" ]; then
        "${SUDO}" -n "${SYSTEMCTL}" "$@"
    else
        "${SYSTEMCTL}" "$@"
    fi
}

restart_service() {
    systemctl_root restart "${UNIT}"
}

# 再起動後、ヘルスチェックが通るまで最大 HEALTHCHECK_TIMEOUT 秒待つ。
# deploy/healthcheck.sh があればそれを使い（systemd・Web・任意で /api/status）、無ければ is-active だけを見る。
wait_healthy() {
    local deadline=$((SECONDS + HEALTHCHECK_TIMEOUT))
    local output=""
    while :; do
        if [ -n "${HEALTHCHECK_SCRIPT}" ] && [ -f "${HEALTHCHECK_SCRIPT}" ]; then
            if output=$(UNIT="${UNIT}" bash "${HEALTHCHECK_SCRIPT}" --quiet 2>&1); then
                return 0
            fi
        else
            output=$("${SYSTEMCTL}" is-active "${UNIT}" 2>&1 || true)
            if [ "${output}" = "active" ]; then
                return 0
            fi
        fi
        if [ "${SECONDS}" -ge "${deadline}" ]; then
            HEALTHCHECK_ERROR=${output}
            return 1
        fi
        sleep "${HEALTHCHECK_INTERVAL}"
    done
}

# 更新に失敗したときは元のコミット（PREV_SHA）へ戻し、再起動済みなら戻した版で再起動・確認まで行う。
rollback_and_exit() {
    local reason="$1"
    log "失敗: ${reason}"
    log "ロールバックします: ${NEW_SHA:0:7} -> ${PREV_SHA:0:7}"
    if ! run_git reset --hard "${PREV_SHA}" >/dev/null 2>&1; then
        fail "ロールバック（git reset --hard ${PREV_SHA}）にも失敗しました。手で確認してください: ${reason}"
    fi
    if [ "${REQUIREMENTS_CHANGED}" -eq 1 ] && [ -f "${REPO_DIR}/requirements.txt" ]; then
        if ! run_with_timeout "${PIP_TIMEOUT}" "${PYTHON}" -m pip install --disable-pip-version-check -r "${REPO_DIR}/requirements.txt" >/dev/null 2>&1; then
            if [ "${RESTARTED}" -eq 1 ]; then
                fail "ロールバック後の依存パッケージを元に戻せませんでした（venv と ${PREV_SHA:0:7} を手で確認してください）: ${reason}"
            fi
            log "注意: ロールバック後の依存パッケージを元に戻せませんでした（再起動前なので Bot はそのまま動いています）"
        fi
    fi
    if [ "${RESTARTED}" -eq 0 ]; then
        log "ロールバック完了: ${PREV_SHA:0:7}（再起動前だったため Bot はそのまま動いています）"
        exit 1
    fi
    # 新バージョンが連続で落ちて start-limit-hit になっていても、戻した版を起動できるようにする。
    systemctl_root reset-failed "${UNIT}" >/dev/null 2>&1 || true
    if ! restart_service; then
        fail "ロールバック後の再起動にも失敗しました（${PREV_SHA:0:7}）。手で確認してください: ${reason}"
    fi
    if wait_healthy; then
        log "ロールバック成功: ${PREV_SHA:0:7} で稼働しています"
    else
        fail "ロールバック後のヘルスチェックにも失敗しました（${PREV_SHA:0:7}）。手で確認してください: ${reason} / ${HEALTHCHECK_ERROR:-}"
    fi
    exit 1
}

main() {
    command -v git >/dev/null 2>&1 || fail "git が見つかりません"
    [ -d "${REPO_DIR}/.git" ] || fail "Git リポジトリが見つかりません: ${REPO_DIR}"
    case "${AUTO_UPDATE_BACKUP}" in
        0 | 1) ;;
        *)
            printf 'AUTO_UPDATE_BACKUP は 0 か 1 で指定してください: %s\n' "${AUTO_UPDATE_BACKUP}" >&2
            exit 2
            ;;
    esac

    # 排他ロック（多重実行防止）。cron 同士や手動実行が重なったら、後から来た方は何もせず終わる。
    local lock_parent
    lock_parent=$(dirname "${AUTO_UPDATE_LOCK}")
    mkdir -p "${lock_parent}" || fail "ロック用のディレクトリを作れません: ${lock_parent}"
    if command -v flock >/dev/null 2>&1; then
        exec 9>"${AUTO_UPDATE_LOCK}" || fail "ロックファイルを開けません: ${AUTO_UPDATE_LOCK}"
        if ! flock -n 9; then
            log "別の自動更新が実行中のためスキップしました"
            exit 0
        fi
    else
        # flock が無い環境向けの簡易ロック（mkdir は原子的）。SIGKILL などで残った古いロックは、
        # 書き残した PID が生きているか（無ければ作成から 1 分以上経ったか）で判定して片付ける。
        lockdir="${AUTO_UPDATE_LOCK}.d"
        if ! mkdir "${lockdir}" 2>/dev/null; then
            stale=0
            owner_pid=$(cat "${lockdir}/pid" 2>/dev/null || true)
            if [ -n "${owner_pid}" ]; then
                kill -0 "${owner_pid}" 2>/dev/null || stale=1
            elif [ -n "$(find "${lockdir}" -maxdepth 0 -mmin +1 2>/dev/null || true)" ]; then
                stale=1
            fi
            if [ "${stale}" -eq 1 ] && rm -rf "${lockdir}" 2>/dev/null && mkdir "${lockdir}" 2>/dev/null; then
                :
            else
                log "別の自動更新が実行中のためスキップしました"
                exit 0
            fi
        fi
        printf '%s\n' "$$" > "${lockdir}/pid" 2>/dev/null || true
        LOCKDIR_CREATED="${lockdir}"
        trap '[ -n "${LOCKDIR_CREATED}" ] && rm -rf "${LOCKDIR_CREATED}" 2>/dev/null || true' EXIT
    fi

    # ローカルに未コミットの変更があると pull が失敗するので、先に気づいて止める（自動では消さない）。
    local dirty
    if ! dirty=$(run_git status --porcelain --untracked-files=no 2>&1); then
        fail "git status に失敗しました: ${dirty}"
    fi
    if [ -n "${dirty}" ]; then
        fail "リポジトリに未コミットの変更があるため更新しません（git status を確認してください）"
    fi

    local fetch_out
    if ! fetch_out=$(run_git fetch "${REMOTE}" "${BRANCH}" 2>&1); then
        fail "git fetch ${REMOTE} ${BRANCH} に失敗しました: ${fetch_out}"
    fi
    local prev_sha remote_sha
    if ! prev_sha=$(run_git rev-parse HEAD 2>&1); then
        fail "現在のコミットを取得できません: ${prev_sha}"
    fi
    if ! remote_sha=$(run_git rev-parse FETCH_HEAD 2>&1); then
        fail "取得先のコミットを確認できません: ${remote_sha}"
    fi

    if [ "${prev_sha}" = "${remote_sha}" ]; then
        log "更新なし（${BRANCH} ${prev_sha:0:7}）"
        exit 0
    fi
    log "更新を検出: ${BRANCH} ${prev_sha:0:7} -> ${remote_sha:0:7}"

    # 更新前の DB バックアップ（deploy/backup.sh があれば）。失敗したら更新しない（安全側）。
    if [ "${AUTO_UPDATE_BACKUP}" = "1" ] && [ -f "${SCRIPT_DIR}/backup.sh" ]; then
        local backup_out
        if ! backup_out=$(run_with_timeout "${BACKUP_TIMEOUT}" bash "${SCRIPT_DIR}/backup.sh" 2>&1); then
            fail "更新前のバックアップに失敗したため更新を中止しました（${BACKUP_TIMEOUT} 秒でタイムアウトの可能性）: ${backup_out}"
        fi
        log "更新前のバックアップを取得しました"
    fi

    local pull_out
    if ! pull_out=$(run_git pull --ff-only "${REMOTE}" "${BRANCH}" 2>&1); then
        fail "git pull --ff-only に失敗しました: ${pull_out}"
    fi
    PREV_SHA=${prev_sha}
    if ! NEW_SHA=$(run_git rev-parse HEAD 2>&1); then
        fail "更新後のコミットを取得できません: ${NEW_SHA}"
    fi
    if [ "${NEW_SHA}" = "${PREV_SHA}" ]; then
        log "更新なし（${BRANCH} ${PREV_SHA:0:7}）"
        exit 0
    fi
    log "コードを更新しました: ${PREV_SHA:0:7} -> ${NEW_SHA:0:7}"

    local changed
    changed=$(run_git diff --name-only "${PREV_SHA}" "${NEW_SHA}" 2>/dev/null) || changed=""
    if printf '%s\n' "${changed}" | grep -qx "requirements.txt"; then
        REQUIREMENTS_CHANGED=1
    fi

    if [ ! -x "${PYTHON}" ] && ! command -v "${PYTHON}" >/dev/null 2>&1; then
        rollback_and_exit "実行に使う Python が見つかりません: ${PYTHON}"
    fi

    if [ "${REQUIREMENTS_CHANGED}" -eq 1 ]; then
        if [ ! -f "${REPO_DIR}/requirements.txt" ]; then
            log "requirements.txt が無いため依存パッケージの更新をスキップしました"
        else
            local pip_out
            if ! pip_out=$(run_with_timeout "${PIP_TIMEOUT}" "${PYTHON}" -m pip install --disable-pip-version-check -r "${REPO_DIR}/requirements.txt" 2>&1); then
                rollback_and_exit "依存パッケージの更新（pip install）に失敗しました（${PIP_TIMEOUT} 秒でタイムアウトの可能性）: ${pip_out}"
            fi
            log "依存パッケージを更新しました"
        fi
    fi

    local targets=()
    local target
    for target in main.py cogs services web config; do
        if [ -e "${REPO_DIR}/${target}" ]; then
            targets+=("${REPO_DIR}/${target}")
        fi
    done
    if [ "${#targets[@]}" -gt 0 ]; then
        local check_out
        if ! check_out=$(run_with_timeout "${CHECK_TIMEOUT}" "${PYTHON}" -m compileall -q "${targets[@]}" 2>&1); then
            rollback_and_exit "構文チェック（compileall）に失敗しました（${CHECK_TIMEOUT} 秒でタイムアウトの可能性）: ${check_out}"
        fi
        log "構文チェック OK"
    fi

    RESTARTED=1
    if ! restart_service; then
        rollback_and_exit "systemd の再起動（${SYSTEMCTL} restart ${UNIT}）に失敗しました"
    fi
    log "再起動しました: ${UNIT}"

    if ! wait_healthy; then
        rollback_and_exit "再起動後のヘルスチェックに失敗しました: ${HEALTHCHECK_ERROR:-}"
    fi
    log "更新完了: ${BRANCH} ${PREV_SHA:0:7} -> ${NEW_SHA:0:7}（ヘルスチェック OK）"
    exit 0
}

main "$@"
