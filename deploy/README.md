# deploy/ — Raspberry Pi での運用資産

Moriq（DiscordBot）を Raspberry Pi で常時稼働させるための起動・ログ・バックアップ・監視の例です。
どれも「たたき台」ではなく、そのまま置けば動く設定にしてあります。パスを変えたときは、
各ファイルの先頭コメントにある箇所をそろえて直してください。

| ファイル | 内容 |
| --- | --- |
| [`discordbot.service`](discordbot.service) | systemd のサービスユニット例（`.env` 読み込み・`Restart=on-failure`・セキュリティ強化） |
| [`logrotate-discordbot`](logrotate-discordbot) | `/var/log/discordbot/discordbot.log` の週次ローテーション例 |
| [`backup.sh`](backup.sh) | `VACUUM INTO` による SQLite の一貫バックアップ（Bot を止めない・`quick_check` 付き・世代管理） |
| [`backup-cron.example`](backup-cron.example) | 上のバックアップを毎日 1 回動かす cron 例 |
| [`healthcheck.sh`](healthcheck.sh) | systemd の状態・Web の応答・`/api/status` の `ready` を見る死活監視 |
| [`healthcheck-cron.example`](healthcheck-cron.example) | 上の監視を 10 分おきに動かす cron 例 |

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
| バックアップ | `/opt/discordbot/data/backups/discordbot-YYYYmmdd-HHMMSS.db` |
| ログ | `/var/log/discordbot/discordbot.log` |

```bash
# 1) 実行ユーザー（初回だけ）
sudo useradd --system --create-home --shell /usr/sbin/nologin discordbot

# 2) リポジトリを置く（公開リポジトリなので認証は不要。`/update` の git pull もこのままで動く）
sudo git clone https://github.com/yuushi-labs/DiscordBot.git /opt/discordbot
sudo chown -R discordbot:discordbot /opt/discordbot

# 3) 仮想環境と依存（discordbot ユーザーで作る。root で作ると .venv が書き込めず `/update` が失敗する）
sudo -u discordbot python3 -m venv /opt/discordbot/.venv
sudo -u discordbot /opt/discordbot/.venv/bin/pip install -r /opt/discordbot/requirements.txt

# 4) 設定ファイル（DISCORD_TOKEN と、Web を使うなら OAuth2 の 4 項目を入れる）
sudo -u discordbot cp /opt/discordbot/.env.example /opt/discordbot/.env
sudo -u discordbot chmod 600 /opt/discordbot/.env
sudo -u discordbot nano /opt/discordbot/.env

# 5) 手で 1 回動かして、起動することを確かめる（Ctrl+C で止める）
sudo -u discordbot bash -lc 'cd /opt/discordbot && .venv/bin/python main.py'
```

`WEB_HOST` は既定の `127.0.0.1` のままにしてください。外に出すときは、リバースプロキシ
（Cloudflare Tunnel など）の後ろに置きます。詳しくは [`web/README.md`](../web/README.md)。

---

## 2. systemd へ登録する

```bash
sudo cp /opt/discordbot/deploy/discordbot.service /etc/systemd/system/discordbot.service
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
- 止めるときは `sudo systemctl stop discordbot`（`Restart=on-failure` なので、
  正常終了した停止は再起動されません）。

### ログのローテーション

ユニットは `/var/log/discordbot/discordbot.log` へ追記します（`LogsDirectory=` が
ディレクトリを作り、所有権を実行ユーザーに合わせます）。週次でローテーションする例:

```bash
sudo cp /opt/discordbot/deploy/logrotate-discordbot /etc/logrotate.d/discordbot
sudo logrotate --debug /etc/logrotate.d/discordbot   # 構文と対象ファイルの確認
```

systemd の `append:` はファイルを開いたまま書き続けるため、設定は `copytruncate` です
（名前を変える方式だと新しいファイルに切り替わりません）。コピーと切り詰めの間の数行は
失われ得ます。ログを 1 行も落としたくない場合は、ユニットの `LogsDirectory` と
`StandardOutput` / `StandardError` の 3 行を消して journald に集約してください
（`journalctl` が自前でローテーションします）。

---

## 3. 更新する

本番の更新は 2 通りです。

**A. Bot から（推奨・ふだんの運用）** — Discord で Bot オーナーが実行します。

- `/update`（`.!update`）: `git pull --ff-only` → `requirements*.txt` が変わっていれば
  `pip install` → `.env.example` に増えたキーだけを `.env` へ追記 → 自動で再起動。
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
sudo -u discordbot /opt/discordbot/.venv/bin/pip install -r /opt/discordbot/requirements.txt
sudo systemctl start discordbot
journalctl -u discordbot -n 50 --no-pager
```

- ローカルに未コミットの変更があると `git pull --ff-only` は失敗します。
  `/update` のエラー Embed にも案内が出ます（`git stash` か `git commit`）。
- 依存を入れる前に再起動すると `ModuleNotFoundError` で落ち、`start-limit-hit` になります。
  その場合は上の手順で依存を入れてから `sudo systemctl reset-failed discordbot`。

---

## 4. バックアップと復元

`deploy/backup.sh` は `sqlite3` の `VACUUM INTO` で、**Bot を止めずに**一貫した複製を作ります。
WAL（`-wal` / `-shm`）を手でコピーする方式と違い、書き込み中でも壊れません。

```bash
# 手で 1 回
sudo -u discordbot /opt/discordbot/deploy/backup.sh

# 毎日 4:17 に自動で（cron）
sudo cp /opt/discordbot/deploy/backup-cron.example /etc/cron.d/discordbot-backup
sudo chmod 644 /etc/cron.d/discordbot-backup
```

- 保存先の既定は `data/backups/`、残す世代は 14 件（`KEEP=30 deploy/backup.sh` で変更）。
  `data/` は Git 管理外なので、履歴に混ざりません。
- SD カード故障に備えるなら、`BACKUP_DIR` を USB メモリや NAS に向けてください
  （`BACKUP_DIR=/mnt/usb/moriq sudo -u discordbot -E ...` のように環境変数で渡すか、
  cron の行頭に `BACKUP_DIR=/mnt/usb/moriq` を書く）。
- 失敗時は終了コード 1 で終わり、cron の `MAILTO` にメールします。

**復元（Bot を止めてから行います）**

```bash
sudo systemctl stop discordbot
sudo -u discordbot cp -a /opt/discordbot/data/discordbot.db /opt/discordbot/data/discordbot.db.before-restore
sudo -u discordbot cp /opt/discordbot/data/backups/discordbot-20261215-041700.db /opt/discordbot/data/discordbot.db
# WAL の残骸を消す（消さないと古い WAL が新しい DB に混ざる）
sudo rm -f /opt/discordbot/data/discordbot.db-wal /opt/discordbot/data/discordbot.db-shm
sudo systemctl start discordbot
```

Discord のサーバー構成（ロール・チャンネル等）のバックアップ／復元は、DB とは別に
Bot の `/backup`（`/backup create` `preview` `restore`）で行います。こちらは
「Bot の DB が壊れた／消えた」とき用の控えです。

---

## 5. 死活監視

`deploy/healthcheck.sh` は次の 3 つを見ます。

1. `systemctl is-active discordbot`（ユニットが動いているか）
2. `GET /login` が 200（Web ダッシュボードが応答するか）
3. `HEALTHCHECK_COOKIE` を設定したときは `GET /api/status` の `ready` が `true`
   （Bot が Discord に接続済みか）

`/api/status` はログイン必須（未ログインは 401）なので、Cookie 無しでは 401 を
「Web は生きている（認証が要るだけ）」と解釈します。Bot の接続状態まで見たいときは、
Web にログインしたブラウザの Cookie から `session_id` の値を控えて
`HEALTHCHECK_COOKIE="session_id=..."` を渡してください（値は秘密。cron の環境変数や
0600 の env ファイルで渡し、リポジトリには書かない）。

```bash
# 手で 1 回（正常なら 1 行、異常なら理由を出して終了コード 1）
sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh
sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh --quiet   # 正常時は無言

# 10 分おきに（cron）
sudo cp /opt/discordbot/deploy/healthcheck-cron.example /etc/cron.d/discordbot-healthcheck
sudo chmod 644 /etc/cron.d/discordbot-healthcheck
```

外部の外形監視（UptimeRobot など）を使う場合は、`WEB_PUBLIC_URL` の `/login` を
監視対象にするのがいちばん軽い方法です（ログイン不要で 200 を返す唯一の画面）。

---

## 6. 困ったとき

| 症状 | 見るところ |
| --- | --- |
| 起動直後に落ちる | `journalctl -u discordbot -n 100 --no-pager`、`systemctl status discordbot`。`.env` の `DISCORD_TOKEN` 漏れ・`ROLE` の誤りが多い |
| `start-limit-hit` | 5 分間に 5 回落ちた。原因を直して `sudo systemctl reset-failed discordbot` |
| `/update` が「失敗」と言う | リポジトリの書き込み権限（`sudo chown -R discordbot:discordbot /opt/discordbot`）、未コミットの変更、`git status` |
| Web にログインできない | `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET` / `DISCORD_REDIRECT_URI` の 3 つが Developer Portal の Redirects と一致しているか。`WEB_PUBLIC_URL` と Cookie 属性 |
| 時刻がずれる（`/announce` の送信時刻・ログ） | `timedatectl`。Raspberry Pi は起動直後に時計が狂いやすい。`sudo timedatectl set-ntp true` |
| データが見えない・書き込めない | `ls -l /opt/discordbot/data`、`ProtectSystem` / `ReadWritePaths` の設定 |
| ログが増えない（ファイル出力） | `LogsDirectory` の行を消していないか、`/var/log/discordbot` の所有権 |

---

## 7. 位置づけと、まだ足りないもの

- このディレクトリは**起動・運用のたたき台**で、アプリの仕様（[`SPEC.md`](../SPEC.md)）には
  影響しません。設定の正本は `.env` と `config/settings.py` です。
- Dockerfile / docker-compose は用意していません。想定は Raspberry Pi 上の venv + systemd で、
  Bot と Web は 1 プロセス（`python main.py`）で動くため、コンテナ化しても得るものが少ないためです。
- デプロイの自動化（GitHub Actions から Raspberry Pi へ）は未対応です。今は `/update` か
  上の「更新する」の手順で行います。
- 依存の lock ファイル（`pip freeze` や `uv.lock`）は未導入です。再現性を上げたいときは
  `pip freeze > requirements.lock.txt` を Raspberry Pi 上で作って管理してください。
