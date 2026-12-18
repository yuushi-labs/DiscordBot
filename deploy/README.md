# deploy/ — Raspberry Pi での運用資産

Moriq（DiscordBot）を Raspberry Pi で常時稼働させるための起動・ログ・バックアップ・監視の例です。
どれも「たたき台」ではなく、そのまま置けば動く設定にしてあります。パスを変えたときは、
各ファイルの先頭コメントにある箇所をそろえて直してください。

| ファイル | 内容 |
| --- | --- |
| [`discordbot.service`](discordbot.service) | systemd のサービスユニット例（`.env` 読み込み・`Restart=on-failure`・セキュリティ強化） |
| [`logrotate-discordbot`](logrotate-discordbot) | `/var/log/discordbot/*.log`（本体・cron のログ）の週次ローテーション例 |
| [`backup.sh`](backup.sh) | `VACUUM INTO` による SQLite の一貫バックアップ（Bot を止めない・`quick_check` 付き・世代管理・0600） |
| [`backup-cron.example`](backup-cron.example) | 上のバックアップを毎日 1 回動かす cron 例 |
| [`healthcheck.sh`](healthcheck.sh) | systemd の状態・Web の応答・（任意で）`/api/status` の `ready` を見る死活監視 |
| [`healthcheck-cron.example`](healthcheck-cron.example) | 上の監視を 10 分おきに動かす cron 例 |
| [`auto-update.sh`](auto-update.sh) | `origin/main` の更新を確認し、あればバックアップ→取得→依存更新→構文チェック→再起動→ヘルスチェックまで自動で行う自動デプロイ（CD。失敗時は元コミットへ自動ロールバック） |
| [`auto-update-cron.example`](auto-update-cron.example) | 上の自動デプロイを毎日 3 回（4:00 / 12:00 / 20:00）動かす cron 例 |
| [`REHEARSAL_LOG.md`](REHEARSAL_LOG.md) | 実機（または同等のステージング）で初期導入・systemd 再起動・更新・バックアップ復元・死活監視を演習した結果と**復旧所要時間**を記録するテンプレート（自動テストの成功は実機実績として書かない） |

---

## 1. 前提と配置

想定する構成です。`/opt/discordbot` 以外に置く場合は、`discordbot.service` の
`WorkingDirectory` / `ExecStart` / `ReadWritePaths` と README の各コマンドを読み替えてください。

| 項目 | 値 |
| --- | --- |
| リポジトリ | `/opt/discordbot`（`git clone`） |
| Python | 3.11 以上（Raspberry Pi OS Bookworm の 3.11 を想定） |
| 仮想環境 | `/opt/discordbot/.venv` |
| 実行ユーザー | `discordbot`（ログイン不可のシステムユーザー） |
| 設定 | `/opt/discordbot/.env`（0600。コミットしない） |
| データ | `/opt/discordbot/data/discordbot.db`（SQLite・WAL） |
| バックアップ | `/opt/discordbot/data/backups/discordbot-YYYYmmdd-HHMMSS.db`（0700 のディレクトリに 0600 で保存） |
| ログ | `/var/log/discordbot/discordbot.log` |

```bash
# 1) 実行ユーザー（初回だけ）
sudo useradd --system --create-home --shell /usr/sbin/nologin discordbot

# 2) リポジトリを置く（公開リポジトリなので認証は不要。`/update` の git pull もこのままで動く）
sudo git clone https://github.com/yuushi-labs/DiscordBot.git /opt/discordbot
sudo chown -R discordbot:discordbot /opt/discordbot

# 3) 仮想環境と依存（discordbot ユーザーで作る。root で作ると .venv が書き込めず `/update` が失敗する）
sudo -u discordbot python3 -m venv /opt/discordbot/.venv
sudo -u discordbot /opt/discordbot/.venv/bin/pip install -r /opt/discordbot/requirements.txt -c /opt/discordbot/constraints.txt

# 4) 設定ファイル（DISCORD_TOKEN と、Web を使うなら OAuth2 の 4 項目を入れる）
sudo -u discordbot cp /opt/discordbot/.env.example /opt/discordbot/.env
sudo -u discordbot chmod 600 /opt/discordbot/.env
sudo -u discordbot nano /opt/discordbot/.env

# 5) 手で 1 回動かして、起動することを確かめる（Ctrl+C で止める）
sudo -u discordbot bash -lc 'cd /opt/discordbot && .venv/bin/python main.py'
```

`WEB_HOST` は既定の `127.0.0.1` のままにしてください。外に出すときは、リバースプロキシ
（Cloudflare Tunnel など）の後ろに置きます。詳しくは [`web/README.md`](../web/README.md)。

### 権限の前提（読んでおくこと）

`/update` が `git pull` と `pip install` を行うため、**リポジトリは実行ユーザー `discordbot` が
書き込める**状態にしています。つまり、Bot のプロセスが乗っ取られると `/opt/discordbot/deploy/`
の中身も書き換えられ得ます。systemd・logrotate・cron は root 権限で動くものなので、次の節の
とおり **`sudo install`（root 所有・0644）でコピーし、コピーの前に中身を確認**してください。
気になる場合は、更新を手元（別マシン）で行い、ユニットの `ReadWritePaths` からリポジトリを外します
（「更新する」の B と最後の注記）。

---

## 2. systemd へ登録する

```bash
# ログの置き場所を先に作る（`StandardOutput=append:` は起動時にファイルを開くため、
# 初回起動の前にディレクトリとファイルを実行ユーザー所有で用意しておく）
sudo install -d -o discordbot -g discordbot -m 750 /var/log/discordbot
sudo install -o discordbot -g discordbot -m 640 /dev/null /var/log/discordbot/discordbot.log

# root 所有のユニットとして置く（コピー元がサービスアカウントから書き換えられていないか、先に確認する）
sudo install -o root -g root -m 644 /opt/discordbot/deploy/discordbot.service /etc/systemd/system/discordbot.service
sudo systemctl daemon-reload
sudo systemctl enable --now discordbot

# 状態と起動ログ
systemctl status discordbot
journalctl -u discordbot -n 50 --no-pager
tail -f /var/log/discordbot/discordbot.log
```

- ユニットは `Restart=on-failure` です。`main.py` の `/restart` `/update` は
  **終了コード 42（異常終了扱い）でプロセスを終えて systemd に再起動させる**設計なので、
  この組み合わせで自己再起動が動きます（`Restart=always` に変えても動きますが、
  正常終了で止められなくなります）。
- `StartLimitIntervalSec=300` / `StartLimitBurst=5` により、5 分間に 5 回落ちると
  それ以上は再起動しません（壊れた `.env` などで無限に再起動しないため）。
  `systemctl status` に `start-limit-hit` が出ていたら、原因を直してから
  `sudo systemctl reset-failed discordbot && sudo systemctl start discordbot`。
- 設定を変えたときは `sudo systemctl daemon-reload` を忘れずに。
- `.env` はユニットの `EnvironmentFile` ではなく、アプリ自身（`config/settings.py` の `load_dotenv()`）が
  読みます。`EnvironmentFile` は行末コメントを値に含めてしまい、手動起動（`python main.py`）と
  `DB_PATH` などが食い違うためです。`WorkingDirectory=/opt/discordbot` があるので、
  どちらの起動方法でも同じ `.env` を同じ規則で読みます。
- 止めるときは `sudo systemctl stop discordbot`（`Restart=on-failure` なので、
  正常終了した停止は再起動されません）。

### ログのローテーション

ユニットは `/var/log/discordbot/discordbot.log` へ追記します（`LogsDirectory=` が
ディレクトリを作り、所有権を実行ユーザーに合わせます）。週次でローテーションする例:

```bash
sudo install -o root -g root -m 644 /opt/discordbot/deploy/logrotate-discordbot /etc/logrotate.d/discordbot
sudo logrotate --debug /etc/logrotate.d/discordbot   # 構文と対象ファイルの確認
```

systemd の `append:` はファイルを開いたまま書き続けるため、設定は `copytruncate` です
（名前を変える方式だと新しいファイルに切り替わりません）。コピーと切り詰めの間の数行は
失われ得ます。ログを 1 行も落としたくない場合は、ユニットの `LogsDirectory` と
`StandardOutput` / `StandardError` の 3 行を消して journald に集約してください
（`journalctl` が自前でローテーションします）。

---

## 3. 更新する

本番の更新は 3 通りです。

**A. Bot から（推奨・ふだんの運用）** — Discord で Bot オーナーが実行します。

- `/update`（`.!update`）: `git pull --ff-only` → `requirements*.txt` / `constraints.txt` が変わっていれば
  `pip install -r requirements.txt -c constraints.txt` → `.env.example` に増えたキーだけを `.env` へ追記 → 自動で再起動。
- `/restart`（`.!restart`）: Web ダッシュボードも閉じてから再起動。

`/update` はリポジトリ配下に書き込むため、ユニットでは `ReadWritePaths=/opt/discordbot` と
しています。コードの更新を手元（別マシン）で行いたい場合は、次のように絞ってください。

```ini
ReadWritePaths=/opt/discordbot/data /opt/discordbot/.venv
```

**B. 手で（`/update` が失敗したとき・大きい変更のとき）**

```bash
sudo systemctl stop discordbot
sudo -u discordbot git -C /opt/discordbot pull --ff-only
sudo -u discordbot /opt/discordbot/.venv/bin/pip install -r /opt/discordbot/requirements.txt -c /opt/discordbot/constraints.txt
sudo systemctl start discordbot
journalctl -u discordbot -n 50 --no-pager
```

- ローカルに未コミットの変更があると `git pull --ff-only` は失敗します。
  `/update` のエラー Embed にも案内が出ます（`git stash` か `git commit`）。
- 依存を入れる前に再起動すると `ModuleNotFoundError` で落ち、`start-limit-hit` になります。
  その場合は上の手順で依存を入れてから `sudo systemctl reset-failed discordbot`。

**C. Raspberry Pi 内の cron による自動デプロイ（CD）** — 毎日 3 回、更新を確認して自動で適用します。

`deploy/auto-update.sh` を cron から 1 日 3 回（4:00 / 12:00 / 20:00）動かします。流れは次のとおりです。

1. 排他ロック（`flock`、無い環境では `mkdir`）を取り、別の実行中なら何もせず終了します。
2. `git fetch origin main` で更新を確認し、`HEAD` と同じなら 1 行だけログに出して終了します（再起動しません）。
3. 更新があれば `deploy/backup.sh` で更新前の DB バックアップを取ります（失敗したら更新を中止）。
4. `git pull --ff-only origin main` → `requirements.txt` / `constraints.txt` が変わっていれば変更前のバージョンを `pip freeze` で控えてから
   `.venv` の pip で更新（`constraints.txt` があれば `-c constraints.txt` でバージョンを固定）→ `compileall` で構文チェック → `systemd` の `discordbot` を再起動 →
   `deploy/healthcheck.sh --unit <UNIT>` と Bot のログ（既定 `/var/log/discordbot/discordbot.log`）に
   再起動後の「ログインしました」が現れることで Discord 接続まで確認します（正常になるまで最大 60 秒待つ）。
   ログファイルが読めない環境では `healthcheck.sh` の確認だけにします（Cookie の期限には依存しません）。
5. どの段階でも失敗したら、元のコミットへ `git reset --hard` で戻し（依存は変更前の `pip freeze` の控えで戻し）、
   再起動済みなら戻した版で再起動して再度確認します。`git pull` が途中で失敗したときも作業ツリーを元の
   コミットに戻します。別の更新（Discord の `/update` など）で HEAD が変わっていたらロールバックはせず、
   その旨をログに出して止まります。結果（更新 / ロールバック / 失敗理由）は `/var/log/discordbot/auto-update.log` に残ります。

再起動に `sudo -n systemctl restart discordbot` を使うため、`discordbot` ユーザーに restart と
reset-failed だけを許す sudoers の設定が要ります（パスワードを聞かれると cron では止まるので、
`-n` で即失敗させています）。

```bash
# 1) 再起動の許可（systemctl のパスは `command -v systemctl` で確認。通常 /usr/bin/systemctl）
sudo install -o root -g root -m 440 /dev/null /etc/sudoers.d/discordbot-autoupdate
sudo visudo -f /etc/sudoers.d/discordbot-autoupdate
#   次の 1 行を書く:
#   discordbot ALL=(root) NOPASSWD: /usr/bin/systemctl restart discordbot, /usr/bin/systemctl reset-failed discordbot
sudo -l -U discordbot            # 許可されたコマンドを確認

# 2) 手で 1 回動かす（更新が無ければ「更新なし」の 1 行で終わる）
sudo -u discordbot /opt/discordbot/deploy/auto-update.sh

# 3) 毎日 4:00 / 12:00 / 20:00 に登録
sudo install -o root -g root -m 644 /opt/discordbot/deploy/auto-update-cron.example /etc/cron.d/discordbot-autoupdate

# 4) ログを見る
tail -n 20 /var/log/discordbot/auto-update.log
```

- 更新前に取るバックアップも `deploy/backup.sh` の保存先・世代管理（`KEEP=14`）に入ります。
  日次のバックアップ（4:17）とは別に最大 3 回/日 増えるので、同じ 14 世代の中に含まれます。
- ローカルに未コミットの変更があると、自動デプロイは何もせず失敗します（変更を消さないため）。
  先に `git status` を確認して `git stash` か `git commit` してください。
- 自動デプロイをやめるときは `sudo rm /etc/cron.d/discordbot-autoupdate`（`/update` はそのまま使えます）。

**手動ロールバック**（自動ロールバックもできなかったとき・手で戻したいとき）:

```bash
sudo systemctl stop discordbot
sudo -u discordbot git -C /opt/discordbot log --oneline -5          # 戻したいコミット（SHA）を確認
sudo -u discordbot git -C /opt/discordbot reset --hard <戻したいSHA>
# constraints.txt が無い（制約導入前の）コミットへ戻す場合にも対応する
sudo -u discordbot bash -c 'cd /opt/discordbot && if [ -f constraints.txt ]; then .venv/bin/pip install -r requirements.txt -c constraints.txt; else .venv/bin/pip install -r requirements.txt; fi'
sudo systemctl reset-failed discordbot
sudo systemctl start discordbot
sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh
```

- `constraints.txt` を導入したコミットを、制約をまだ知らない旧版の `/update` や `deploy/auto-update.sh` で初めて取り込むと、依存の宣言ファイルが変わらないため旧処理は `pip install` を実行しません。Raspberry Pi では一度だけ `sudo -u discordbot /opt/discordbot/.venv/bin/pip install -r /opt/discordbot/requirements.txt -c /opt/discordbot/constraints.txt` を手動で実行して固定バージョンを入れてから Bot を起動してください（以降は新しい更新処理が自動で `-c constraints.txt` を付けます）。

---

## 4. バックアップと復元

`deploy/backup.sh` は `sqlite3` の `VACUUM INTO` で、**Bot を止めずに**一貫した複製を作ります。
WAL（`-wal` / `-shm`）を手でコピーする方式と違い、書き込み中でも壊れません。

**運用基準**: DB の日次バックアップは **毎日 1 回（`backup-cron.example` の 4:17）・14 世代**（既定 `KEEP=14`）を
正式な基準とします。`auto-update.sh` が更新前に取るバックアップも同じ保存先・同じ 14 世代に含まれます
（日次 1 回に加えて更新時にも取るので、更新が多い日は 14 世代が直近分に置き換わります）。
日次バックアップの cron は自動デプロイとは別に必ず入れてください。

```bash
# 手で 1 回（引数に DB を渡すと .env や DB_PATH より優先される）
sudo -u discordbot /opt/discordbot/deploy/backup.sh
sudo -u discordbot /opt/discordbot/deploy/backup.sh /opt/discordbot/data/discordbot.db

# 毎日 4:17 に自動で（cron）
sudo install -o root -g root -m 644 /opt/discordbot/deploy/backup-cron.example /etc/cron.d/discordbot-backup
```

- 保存先の既定は `data/backups/`（0700）、残す世代は 14 件（`KEEP=30 deploy/backup.sh` で変更）。
  ファイルは 0600 で作り、DB 本体と同じ「実行ユーザーだけが読める」状態にします。
  `data/` は Git 管理外なので、履歴に混ざりません。
- 同じ保存先で cron と手動が重なっても、一時ファイル名は一意で、保存先ごとのロック
  （`flock`、無い環境では `mkdir`）で直列化します。世代の並べ替えは日時と連番を数値で見ます。
- SD カード故障に備えるなら、`BACKUP_DIR` を USB メモリや NAS に向けてください
  （`BACKUP_DIR=/mnt/usb/moriq` を cron の行頭に書くか、環境変数で渡す）。外付け先も
  他のユーザーから読めない場所にし、持ち出し得る媒体なら暗号化（LUKS など）も検討してください。
- 失敗したときは理由を 1 行 stderr に出して終了コード 1 で終わります（「cron の MAILTO」参照）。

**復元（Bot を止めてから、途中で失敗したら止まる形で行います）**

```bash
set -e   # どこかで失敗したら、以降の削除・起動を行わない

BACKUP=/opt/discordbot/data/backups/discordbot-20261215-041700.db
LIVE=/opt/discordbot/data/discordbot.db

sudo test -f "${BACKUP}"                       # 控えがあるか
sudo -u discordbot python3 - "${BACKUP}" <<'PY'  # 控えが壊れていないか（0600 なので同じユーザーで。ok 以外なら停止）
import pathlib, sqlite3, sys
con = sqlite3.connect(pathlib.Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True)
try:
    ok = con.execute("PRAGMA quick_check").fetchone()
finally:
    con.close()
sys.exit(0 if ok and ok[0] == "ok" else 1)
PY

sudo systemctl stop discordbot
# いまの DB を退避（戻せるようにする。WAL も一緒に退避する）。
# DB ごと消えている場合は退避するものが無いので、そのときだけ飛ばす。
if sudo test -e "${LIVE}"; then
    sudo -u discordbot mv "${LIVE}" "${LIVE}.before-restore"
fi
sudo -u discordbot sh -c "test -f '${LIVE}-wal' && mv '${LIVE}-wal' '${LIVE}.before-restore-wal' || true"
sudo -u discordbot sh -c "test -f '${LIVE}-shm' && mv '${LIVE}-shm' '${LIVE}.before-restore-shm' || true"

# 同じファイルシステム上で組み立ててから置き換える（書きかけの DB で起動しない）
sudo -u discordbot cp "${BACKUP}" "${LIVE}.restoring"
sudo -u discordbot chmod 600 "${LIVE}.restoring"
sudo -u discordbot mv "${LIVE}.restoring" "${LIVE}"

sudo systemctl start discordbot
journalctl -u discordbot -n 30 --no-pager
```

古い WAL（`-wal` / `-shm`）を残したまま起動すると、復元した DB に古い差分が混ざります。
上の手順は退避してから起動するので、必要なら `.before-restore*` を消してください。

- **Web のログイン状態と鍵**: DB の控えには `web_sessions` は含まれますが、そのアクセストークンの暗号鍵（`.env` の `SESSION_SECRET`、または未設定なら DB と同じディレクトリの `.session_secret`＝既定 `data/.session_secret`・`0600`）は通常 DB に含まれません。SD カード故障などで鍵も失うと新しい鍵が生成され、復元したセッションではトークンを復号できないため、**Web は全員再ログイン**になります（設定・履歴・監査ログは戻ります）。
  - ログイン状態も戻したい場合は、DB の控えと組で鍵を安全に保全し、**サービスを起動する前に**同じ鍵を置いてください（上の復元手順は `systemctl start` まで行うため、起動後に置いた場合は `sudo systemctl restart discordbot` で読み込み直す）。
  - 例外として、鍵ファイルを書き込めない環境（読み取り専用など）では `services/sessions.py` の `resolve_secret()` が鍵を DB の `app_meta` に保存して起動を続けます（警告ログあり）。この場合、鍵は DB の控えに含まれ、復元した DB でも同じ鍵が使われます（そのぶん控えが漏えいするとアクセストークンも復号され得るため、控えの管理を厳しくしてください）。鍵がどちらにあるかは、起動ログの警告の有無や DB の `app_meta` テーブルの `session_secret` 行で確認できます。
  - **インシデント対応で DB の控えを戻すとき**は、失効させたセッションが控えから戻って再び有効になるのを防ぐため、**起動する前に** `web_sessions` を削除するか `SESSION_SECRET` をローテーションしてください（詳細は [`docs/SECURITY_OPERATIONS.md`](../docs/SECURITY_OPERATIONS.md) 4.3）。
  - 鍵と DB を同じ媒体に置くと、その媒体の漏えい時にアクセストークンまで復号され得る点に注意してください。

Discord のサーバー構成（ロール・チャンネル等）のバックアップ／復元は、DB とは別に
Bot の `/backup`（`/backup create` `preview` `restore`）で行います。こちらは
「Bot の DB が壊れた／消えた」とき用の控えです。

---

## 5. 死活監視

`deploy/healthcheck.sh` は次の 3 つを見ます。

1. `systemctl is-active discordbot`（ユニットが動いているか）
2. `GET /login` が 200（Web ダッシュボードが応答するか）
3. `HEALTHCHECK_COOKIE` があるときは `GET /api/status` の `ready` が `true`（Bot が Discord に接続済みか）

`WEB_ENABLED=false`（Web を起動しない設定）のときは、1) の systemd だけを見ます
（Web の接続拒否で毎回 NG にしないため。`config/settings.py` と同じ真偽の解釈）。

`/api/status` はログイン必須（未ログインは 401）です。ログインの Cookie 名は
**`pickle_dashboard`** で、値は `s2.<セッション ID>.<署名>` の形です（ブラウザの開発者ツール →
Application → Cookies で名前と値をそのままコピー）。Cookie 無しでは `/login` の 200 だけを見ます。

```bash
# 手で 1 回（正常なら 1 行、異常なら理由を出して終了コード 1）
sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh
sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh --quiet   # 正常時は無言
```

**Cookie は秘密なので、`/etc/cron.d` に直接書かないでください**（そのファイルは誰でも読めます）。
スクリプトは `--env-file`（既定 `/etc/discordbot/healthcheck.env`）を読みます。ただし
**cron が読む既定の env ファイルには Cookie を置かず**、診断用は別ファイルに分けます
（cron が Cookie を読むと、12 時間後に正常な Bot でも 401 で NG になり続けるため）。

```bash
sudo install -d -o root -g root -m 755 /etc/discordbot

# 1) cron が読む設定（秘密なし。UNIT / WEB_HOST / WEB_PORT などを変えたいときだけ）
sudo install -o discordbot -g discordbot -m 600 /dev/null /etc/discordbot/healthcheck.env

# 2) 手元の診断用（Cookie 入り。cron からは参照しない）
sudo install -o discordbot -g discordbot -m 600 /dev/null /etc/discordbot/healthcheck-cookie.env
sudo -u discordbot nano /etc/discordbot/healthcheck-cookie.env   # HEALTHCHECK_COOKIE="pickle_dashboard=s2.…"

# 診断（Cookie あり）は明示的に 2) を渡す
sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh --env-file /etc/discordbot/healthcheck-cookie.env

# 10 分おきに（cron）。cron.d 側にも env ファイルにも秘密を置かない
sudo install -o root -g root -m 644 /opt/discordbot/deploy/healthcheck-cron.example /etc/cron.d/discordbot-healthcheck
```

- Cookie を使う確認は **12 時間で切れます**（Web のセッションの既定の有効期限）。切れると
  401 になり「セッションが切れています」と出るので、Cookie の入れ替えが必要です。
  そのため、Cookie 付きの確認は「いま手元で Bot の接続まで見たいとき」向けとし、
  cron の常時監視は 1) と 2)（systemd と `/login`）で回すのがおすすめです
  （`healthcheck-cron.example` は Cookie 無し・既定の env ファイルだけを読む設定で配っています）。
- `ready` は Bot が 20 秒ごとに更新する状態スナップショットの**鮮度**（90 秒を超えて更新が
  途絶えたら `stale: true`・実効 `ready: false`）と**ゲートウェイ接続**（WebSocket が閉じていれば
  `gateway_connected: false`・`ready: false`）を反映した実効値です。古い `ready: true` を
  返し続けないため、`healthcheck.sh` も `stale` を「Bot の状態が古くなっています」と区別して
  失敗にします。最終的な判断は `systemctl status` とログ（`/var/log/discordbot/discordbot.log`
  と `journalctl -u discordbot`）も見てください。アプリの標準出力・標準エラーはファイルへ
  出しているため、Python のトレースバックは `journalctl` ではなく **ファイル側**にあります。
- Cookie はループバック（`127.0.0.1` / `::1`）宛てにだけ送ります。ループバック以外へ送るには
  `HEALTHCHECK_ALLOW_REMOTE=1` を明示し、HTTPS の前段（リバースプロキシ）越しにしてください。
  Cookie はプロセスの引数に置かず（`curl --config -` の標準入力・環境変数）、他のユーザーから
  見えないようにしています。
- 外部の外形監視（UptimeRobot など）を使う場合は、`WEB_PUBLIC_URL` の `/login` を
  監視対象にするのがいちばん軽い方法です（ログイン不要で 200 を返す唯一の画面）。

### 失敗に気づくには（cron のメール）

`backup.sh` / `healthcheck.sh` は、失敗したときだけ stderr に理由を 1 行出します。cron の例の
既定は **標準出力も標準エラーもログファイルへ**（`backup.log` / `healthcheck.log`、logrotate の
対象）です。メールで受け取りたいときは `MAILTO` に宛先を書いたうえで、cron 行の `2>&1` を外すと
標準エラーだけが cron に残り、失敗時だけメールが届きます（`MAILTO=""` のままでは送られません）。
Raspberry Pi にメールの仕組み（MTA）が無い場合は、次のどれかで気づけるようにしてください。

- `/var/log/discordbot/backup.log`・`healthcheck.log`・`auto-update.log` をたまに見る（既定の運用）。
- 外部の外形監視サービスで `/login` を監視する。
- `systemd` の `OnFailure=` で別ユニット（通知スクリプト）を起動する。

---

## 6. 困ったとき

| 症状 | 見るところ |
| --- | --- |
| 起動直後に落ちる | `tail -n 100 /var/log/discordbot/discordbot.log`、`systemctl status discordbot`、`journalctl -u discordbot -n 50`（起動・停止の記録）。`.env` の `DISCORD_TOKEN` 漏れ・`ROLE` の誤りが多い |
| `start-limit-hit` | 5 分間に 5 回落ちた。原因を直して `sudo systemctl reset-failed discordbot` |
| `/update` が「失敗」と言う | リポジトリの書き込み権限（`sudo chown -R discordbot:discordbot /opt/discordbot`）、未コミットの変更、`git status` |
| Web にログインできない | `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET` / `DISCORD_REDIRECT_URI` の 3 つが Developer Portal の Redirects と一致しているか。`WEB_PUBLIC_URL` と Cookie 属性 |
| 時刻がずれる（`/announce` の送信時刻・ログ） | `timedatectl`。Raspberry Pi は起動直後に時計が狂いやすい。`sudo timedatectl set-ntp true` |
| データが見えない・書き込めない | `ls -l /opt/discordbot/data`、`ProtectSystem` / `ReadWritePaths` の設定 |
| ログが増えない（ファイル出力） | `LogsDirectory` の行を消していないか、`/var/log/discordbot` の所有権 |
| バックアップが「失敗」と言う | `df -h`（空き容量）、`ls -l /opt/discordbot/data/backups`、`sqlite3 … "PRAGMA quick_check;"` |
| 死活監視が 401 を返す | `HEALTHCHECK_COOKIE` の期限切れ（12 時間）か Cookie 名の誤り（`pickle_dashboard`） |
| 自動デプロイが動かない・ロールバックした | `/var/log/discordbot/auto-update.log`、`sudo -l -U discordbot`（sudoers）、`/etc/cron.d/discordbot-autoupdate`、`git -C /opt/discordbot status` |

---

## 7. 位置づけと、まだ足りないもの

- このディレクトリは**起動・運用の資産**で、アプリの仕様（[`SPEC.md`](../SPEC.md)）には
  影響しません。設定の正本は `.env` と `config/settings.py` です。
- **実機でのリハーサル（初期導入・systemd 再起動・手動／自動更新・バックアップと復元・死活監視）はまだ実施していません。**
  手順はこの README、記録先は [`REHEARSAL_LOG.md`](REHEARSAL_LOG.md) です。自動テスト
  （`tests/test_deploy_scripts.py` 等）はシェルスクリプトを一時リポジトリとモックで検証するもので、
  実機の systemd・Discord 接続・SD カードの挙動を保証するものではありません。演習したら、結果と
  復旧所要時間（停止〜`ready` 復帰）・ログイン状態の復元可否を記録してください。秘密情報の管理・ローテーション・
  インシデント対応は [`docs/SECURITY_OPERATIONS.md`](../docs/SECURITY_OPERATIONS.md) を参照してください。
- Dockerfile / docker-compose は用意していません。想定は Raspberry Pi 上の venv + systemd で、
  Bot と Web は 1 プロセス（`python main.py`）で動くため、コンテナ化しても得るものが少ないためです。
- Raspberry Pi 内の cron からの自動デプロイ（`deploy/auto-update.sh`、毎日 3 回）は対応しています。
  GitHub Actions からの push 型デプロイは未対応です。手動の `/update` と上の「更新する」の手順もそのまま使えます。
- 依存バージョンの固定は [`constraints.txt`](../constraints.txt)（推移的依存まで含めた解決済みバージョン）で行います。`requirements.txt` / `requirements-dev.txt` は直接依存の範囲指定のまま、インストール時は `pip install -r requirements.txt -c constraints.txt` のように `-c` を付けます。`/update` と `deploy/auto-update.sh` も `constraints.txt` があれば自動で `-c` を付け、`constraints.txt` だけが変わった更新でも依存を入れ直します。`constraints.txt` は `uv pip compile --universal --python-version 3.11 requirements.txt requirements-dev.txt --no-emit-package pip -o constraints.txt` で生成し、更新時は requirements*.txt と一緒にコミットします。
