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
#   - 更新があれば deploy/backup.sh があれば実行 → `git pull --ff-only` → requirements.txt / constraints.txt が
#     変わっていれば変更前のバージョンを控えてから venv の pip で更新（constraints.txt があれば `-c` で固定）→ compileall で構文チェック →
#     systemd を再起動 → deploy/healthcheck.sh（--unit 付き）と Bot ログの「ログインしました」で
#     Discord 接続まで確認する。
#   - どの段階でも失敗したら元のコミットへ `git reset --hard` で戻し（依存は変更前のスナップショットで
#     戻す）、必要な再起動と再確認を行う。別の更新で HEAD が変わっていたらロールバックしない。
#
# 環境変数:
#   UNIT                 systemd ユニット名（既定 discordbot）
#   REMOTE / BRANCH      fetch 先（既定 origin / main）
#   PYTHON               依存更新・構文チェックに使う Python（既定 <repo>/.venv/bin/python）
#   SYSTEMCTL            systemctl コマンド（既定 systemctl）
#   USE_SUDO             1 なら再起動に sudo を使う（既定 1。root 実行時は使わない）
#   SUDO                 再起動に使う sudo のコマンド列（空白区切り。未指定・空なら `sudo -n`。doas なら SUDO=doas）
#   HEALTHCHECK_SCRIPT   再起動後の確認スクリプト（既定 deploy/healthcheck.sh。無ければ is-active）
#                        `--quiet --unit <UNIT>` 付きで呼ぶ
#   HEALTHCHECK_TIMEOUT  再起動後に正常化を待つ秒数（既定 60）
#   HEALTHCHECK_INTERVAL 確認の間隔秒（既定 3。1 以上）
#   READY_LOG_FILE       Discord 接続確認に使う Bot のログ（既定 /var/log/discordbot/discordbot.log。
#                        読めない環境ではログでの確認をしない）
#   READY_PATTERN        再起動後にログへ現れることを待つ文字列（既定 ログインしました）
#   AUTO_UPDATE_BACKUP   0 なら更新前のバックアップを省略（既定 1。deploy/backup.sh があれば実行）
#   AUTO_UPDATE_LOCK     排他ロックのファイル（既定 <repo>/data/.auto-update.lock）
#   PIP_SNAPSHOT_FILE    変更前の pip freeze の控え（既定 <repo>/data/.auto-update-pip-freeze.txt）
#   GIT_TIMEOUT          git コマンド 1 回の上限秒（既定 120。0 は制限なし）
#   BACKUP_TIMEOUT       backup.sh 1 回の上限秒（既定 630）
#   PIP_TIMEOUT          pip install 1 回の上限秒（既定 600）
#   CHECK_TIMEOUT        compileall 構文チェック 1 回の上限秒（既定 120）
#   （タイムアウトは timeout コマンドがある環境でだけ効く。0 は制限なし）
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
READY_LOG_FILE=${READY_LOG_FILE:-/var/log/discordbot/discordbot.log}
READY_PATTERN=${READY_PATTERN:-ログインしました}
AUTO_UPDATE_BACKUP=${AUTO_UPDATE_BACKUP:-1}
AUTO_UPDATE_LOCK=${AUTO_UPDATE_LOCK:-${REPO_DIR}/data/.auto-update.lock}
PIP_SNAPSHOT_FILE=${PIP_SNAPSHOT_FILE:-${REPO_DIR}/data/.auto-update-pip-freeze.txt}
GIT_TIMEOUT=${GIT_TIMEOUT:-120}
BACKUP_TIMEOUT=${BACKUP_TIMEOUT:-630}
PIP_TIMEOUT=${PIP_TIMEOUT:-600}
CHECK_TIMEOUT=${CHECK_TIMEOUT:-120}

# 状態（ロールバック用）。main() で設定する。
PREV_SHA=""
NEW_SHA=""
REQUIREMENTS_CHANGED=0
RESTARTED=0
PIP_SNAPSHOT_READY=0
HEALTHCHECK_ERROR=""
READY_LOG_OFFSET=""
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
# 確認の間隔は 0 だと busy loop になるため 1 以上の整数を必須にする（タイムアウトの 0 = 制限なしとは別）。
if ! [[ "${HEALTHCHECK_INTERVAL}" =~ ^[0-9]+$ ]] || [ "$((10#${HEALTHCHECK_INTERVAL}))" -lt 1 ]; then
    printf 'HEALTHCHECK_INTERVAL は 1 以上の整数で指定してください: %s\n' "${HEALTHCHECK_INTERVAL}" >&2
    exit 2
fi
for timeout_name in GIT_TIMEOUT BACKUP_TIMEOUT PIP_TIMEOUT CHECK_TIMEOUT; do
    timeout_value=${!timeout_name}
    case "${timeout_value}" in
        "" | *[!0-9]*)
            printf '%s は 0 以上の整数で指定してください: %s\n' "${timeout_name}" "${timeout_value}" >&2
            exit 2
            ;;
    esac
done

# 再起動に使う sudo コマンド列。既定は `sudo -n`（パスワードを聞かれたら失敗させる。cron で止まらないように）。
# doas など別のコマンドにしたいときは `SUDO=doas` のように空白区切りで指定する（パスに空白を含む場合は不可）。
# root で動かすときと USE_SUDO=0（テストなど）のときは付けない。
if [ "${USE_SUDO}" != "0" ] && [ "$(id -u)" -ne 0 ]; then
    USE_SUDO=1
else
    USE_SUDO=0
fi
SUDO=${SUDO:-sudo -n}
SUDO_ARGS=()
if [ "${USE_SUDO}" = "1" ] && [ -n "${SUDO}" ]; then
    read -r -a SUDO_ARGS <<< "${SUDO}" || true
fi

# timeout コマンドがあれば 1 回の上限秒数を付けて実行する（0 は GNU timeout の「制限なし」）。
# タイムアウトやシグナル終了のときは、理由が分かるよう stderr に 1 行足す。
run_with_timeout() {
    local seconds="$1"
    shift
    if ! command -v timeout >/dev/null 2>&1; then
        "$@"
        return $?
    fi
    local status=0
    timeout "${seconds}" "$@" || status=$?
    if [ "${status}" -eq 124 ]; then
        printf '（%s 秒でタイムアウトしました）\n' "${seconds}" >&2
    elif [ "${status}" -gt 128 ]; then
        printf '（シグナル %s で終了しました）\n' "$((status - 128))" >&2
    fi
    return "${status}"
}

# git はロケールに依存させない（`git pull` の判定やエラーメッセージを安定させる）し、
# 認証を聞かれて cron が止まらないよう GIT_TERMINAL_PROMPT=0 にする。
run_git() {
    run_with_timeout "${GIT_TIMEOUT}" env LC_ALL=C LANG=C GIT_TERMINAL_PROMPT=0 git -C "${REPO_DIR}" "$@"
}

# 再起動など root 権限が要る systemctl 呼び出し。
systemctl_root() {
    if [ "${#SUDO_ARGS[@]}" -gt 0 ]; then
        "${SUDO_ARGS[@]}" "${SYSTEMCTL}" "$@"
    else
        "${SYSTEMCTL}" "$@"
    fi
}

restart_service() {
    systemctl_root restart "${UNIT}"
}

# 再起動の直前にログの末尾位置を控える（この後に足された「ログインしました」だけを接続済みの印にする）。
capture_ready_log_offset() {
    READY_LOG_OFFSET=""
    if [ -n "${READY_LOG_FILE}" ] && [ -r "${READY_LOG_FILE}" ]; then
        local size
        size=$(wc -c < "${READY_LOG_FILE}" 2>/dev/null || printf '0')
        size=${size//[[:space:]]/}
        case "${size}" in
            "" | *[!0-9]*) size=0 ;;
        esac
        READY_LOG_OFFSET=$((10#${size}))
    fi
}

# 再起動後に Bot が Discord へ接続したか（ログに READY_PATTERN が現れたか）を確かめる。
# ログファイルが読めない環境では確認をスキップする（Cookie の期限に依存せず接続まで見るため）。
ready_log_ready() {
    # 起動時点で読めなかった場合と同じく、途中で読めなくなった場合もログ確認はしない（healthcheck に任せる）。
    if [ -z "${READY_LOG_OFFSET}" ] || [ ! -r "${READY_LOG_FILE}" ]; then
        return 0
    fi
    local size
    size=$(wc -c < "${READY_LOG_FILE}" 2>/dev/null || printf '')
    size=${size//[[:space:]]/}
    case "${size}" in
        "" | *[!0-9]*) return 0 ;;
    esac
    size=$((10#${size}))
    local offset=${READY_LOG_OFFSET}
    if [ "${size}" -lt "${offset}" ]; then
        # ログがローテーションされた（copytruncate の切り詰め、または新しいファイルへの入れ替え）。
        # 新しいファイルの中身は切り詰め・入れ替え以降の書き込みだけなので、先頭から探してよい。
        offset=0
    fi
    tail -c +"$((offset + 1))" "${READY_LOG_FILE}" 2>/dev/null | grep -qF -- "${READY_PATTERN}"
}

# 再起動後、ヘルスチェックと接続確認が通るまで最大 HEALTHCHECK_TIMEOUT 秒待つ。
# deploy/healthcheck.sh があれば `--quiet --unit <UNIT>` で使い（systemd・Web・任意で /api/status）、
# 無ければ is-active だけを見る。どちらの場合も Bot ログの接続確認（ready_log_ready）を併せて見る。
wait_healthy() {
    local deadline=$((SECONDS + HEALTHCHECK_TIMEOUT))
    local output=""
    local healthy=0
    local log_error=""
    while :; do
        healthy=0
        if [ -n "${HEALTHCHECK_SCRIPT}" ] && [ -f "${HEALTHCHECK_SCRIPT}" ]; then
            if output=$(bash "${HEALTHCHECK_SCRIPT}" --quiet --unit "${UNIT}" 2>&1); then
                healthy=1
            fi
        else
            output=$("${SYSTEMCTL}" is-active "${UNIT}" 2>&1 || true)
            if [ "${output}" = "active" ]; then
                healthy=1
            fi
        fi
        if [ "${healthy}" -eq 1 ]; then
            if ready_log_ready; then
                return 0
            fi
            log_error="Bot のログ（${READY_LOG_FILE}）に再起動後の「${READY_PATTERN}」が現れません"
        fi
        if [ "${SECONDS}" -ge "${deadline}" ]; then
            if [ "${healthy}" -eq 1 ]; then
                HEALTHCHECK_ERROR=${log_error}
            else
                HEALTHCHECK_ERROR=${output}
            fi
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
    # 別の更新（Discord の /update など）で HEAD が進んでいたら、その更新を消さないよう何もしない。
    local current_sha
    current_sha=$(run_git rev-parse HEAD 2>/dev/null || true)
    if [ "${current_sha}" != "${NEW_SHA}" ] && [ "${current_sha}" != "${PREV_SHA}" ]; then
        fail "ロールバックを中止しました: HEAD が別の更新で ${current_sha:0:7} に変わっています（${NEW_SHA:0:7} と ${PREV_SHA:0:7} を手で確認してください）: ${reason}"
    fi
    local rollback_dirty
    if ! rollback_dirty=$(run_git status --porcelain --untracked-files=no 2>&1); then
        fail "ロールバック前の git status に失敗しました: ${rollback_dirty} / ${reason}"
    fi
    if [ -n "${rollback_dirty}" ]; then
        fail "ロールバックを中止しました: 作業ツリーに別の変更があります（手で確認してください）: ${reason}"
    fi
    if ! run_git reset --hard "${PREV_SHA}" >/dev/null 2>&1; then
        fail "ロールバック（git reset --hard ${PREV_SHA}）にも失敗しました。手で確認してください: ${reason}"
    fi
    if [ "${REQUIREMENTS_CHANGED}" -eq 1 ]; then
        # 変更前の正確なバージョン（pip freeze）があればそれを、無ければ元の requirements.txt を使う。
        local restore_file=""
        if [ "${PIP_SNAPSHOT_READY}" -eq 1 ] && [ -s "${PIP_SNAPSHOT_FILE}" ]; then
            restore_file="${PIP_SNAPSHOT_FILE}"
        elif [ -f "${REPO_DIR}/requirements.txt" ]; then
            restore_file="${REPO_DIR}/requirements.txt"
        fi
        if [ -n "${restore_file}" ]; then
            local restore_args=(-r "${restore_file}")
            if [ "${restore_file}" = "${REPO_DIR}/requirements.txt" ] && [ -f "${REPO_DIR}/constraints.txt" ]; then
                restore_args+=(-c "${REPO_DIR}/constraints.txt")
            fi
            if ! run_with_timeout "${PIP_TIMEOUT}" "${PYTHON}" -m pip install --disable-pip-version-check "${restore_args[@]}" >/dev/null 2>&1; then
                if [ "${RESTARTED}" -eq 0 ]; then
                    fail "ロールバック後の依存パッケージを元に戻せませんでした（再起動前なので Bot は動いています。控え: ${PIP_SNAPSHOT_FILE}）: ${reason}"
                fi
                fail "ロールバック後の依存パッケージを元に戻せませんでした（venv と ${PREV_SHA:0:7} を手で確認してください。控え: ${PIP_SNAPSHOT_FILE}）: ${reason}"
            fi
        fi
        rm -f "${PIP_SNAPSHOT_FILE}" 2>/dev/null || true
    fi
    if [ "${RESTARTED}" -eq 0 ]; then
        log "ロールバック完了: ${PREV_SHA:0:7}（再起動前だったため Bot はそのまま動いています）"
        exit 1
    fi
    # 新バージョンが連続で落ちて start-limit-hit になっていても、戻した版を起動できるようにする。
    systemctl_root reset-failed "${UNIT}" >/dev/null 2>&1 || true
    capture_ready_log_offset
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
        # PID は一時ファイルに書いてから rename する（途中で切れたファイルを残さない）。
        if printf '%s\n' "$$" > "${lockdir}/pid.tmp" 2>/dev/null; then
            mv -f "${lockdir}/pid.tmp" "${lockdir}/pid" 2>/dev/null || true
        fi
        LOCKDIR_CREATED="${lockdir}"
        trap '[ -n "${LOCKDIR_CREATED}" ] && rm -rf "${LOCKDIR_CREATED}" 2>/dev/null || true' EXIT
        # 捕まえられる終了シグナルでも EXIT トラップでロックを片付ける（SIGKILL は次回の古いロック判定）。
        trap 'exit 129' HUP
        trap 'exit 130' INT
        trap 'exit 143' TERM
    fi

    # 前回異常終了で残った変更前スナップショットは使わない（ロックを持っているので消してよい）。
    rm -f "${PIP_SNAPSHOT_FILE}" 2>/dev/null || true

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
            fail "更新前のバックアップに失敗したため更新を中止しました: ${backup_out}"
        fi
        log "更新前のバックアップを取得しました"
    fi

    local pull_out
    if ! pull_out=$(run_git pull --ff-only "${REMOTE}" "${BRANCH}" 2>&1); then
        # pull が途中で失敗して作業ツリーだけ変わっている場合に備え、確認した時点のコミットへ戻す。
        local after_failed_pull
        after_failed_pull=$(run_git rev-parse HEAD 2>/dev/null || true)
        if [ "${after_failed_pull}" = "${prev_sha}" ] || [ "${after_failed_pull}" = "${remote_sha}" ]; then
            # この pull が動かし得るのは prev_sha / remote_sha だけ。別のコミットなら触らない。
            run_git reset --hard "${prev_sha}" >/dev/null 2>&1 || true
        fi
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
    if printf '%s\n' "${changed}" | grep -qx -e "requirements.txt" -e "constraints.txt"; then
        REQUIREMENTS_CHANGED=1
    fi

    if [ ! -x "${PYTHON}" ] && ! command -v "${PYTHON}" >/dev/null 2>&1; then
        rollback_and_exit "実行に使う Python が見つかりません: ${PYTHON}"
    fi

    if [ "${REQUIREMENTS_CHANGED}" -eq 1 ]; then
        if [ ! -f "${REPO_DIR}/requirements.txt" ]; then
            log "requirements.txt が無いため依存パッケージの更新をスキップしました"
        else
            # ロールバックで正確に元へ戻せるよう、変更前のインストール済みバージョンを控える。
            if run_with_timeout "${PIP_TIMEOUT}" "${PYTHON}" -m pip freeze --disable-pip-version-check > "${PIP_SNAPSHOT_FILE}" 2>/dev/null && [ -s "${PIP_SNAPSHOT_FILE}" ]; then
                chmod 600 "${PIP_SNAPSHOT_FILE}" 2>/dev/null || true
                PIP_SNAPSHOT_READY=1
            else
                rm -f "${PIP_SNAPSHOT_FILE}" 2>/dev/null || true
                log "注意: 変更前の依存バージョンを控えられませんでした（ロールバック時は requirements.txt で戻します）"
            fi
            local pip_args=(-r "${REPO_DIR}/requirements.txt")
            if [ -f "${REPO_DIR}/constraints.txt" ]; then
                pip_args+=(-c "${REPO_DIR}/constraints.txt")
            fi
            local pip_out
            if ! pip_out=$(run_with_timeout "${PIP_TIMEOUT}" "${PYTHON}" -m pip install --disable-pip-version-check "${pip_args[@]}" 2>&1); then
                rollback_and_exit "依存パッケージの更新（pip install）に失敗しました: ${pip_out}"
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
            rollback_and_exit "構文チェック（compileall）に失敗しました: ${check_out}"
        fi
        log "構文チェック OK"
    fi

    capture_ready_log_offset
    RESTARTED=1
    if ! restart_service; then
        rollback_and_exit "systemd の再起動（${SYSTEMCTL} restart ${UNIT}）に失敗しました"
    fi
    log "再起動しました: ${UNIT}"

    if ! wait_healthy; then
        rollback_and_exit "再起動後のヘルスチェックに失敗しました: ${HEALTHCHECK_ERROR:-}"
    fi
    rm -f "${PIP_SNAPSHOT_FILE}" 2>/dev/null || true
    log "更新完了: ${BRANCH} ${PREV_SHA:0:7} -> ${NEW_SHA:0:7}（ヘルスチェック OK）"
    exit 0
}

main "$@"
