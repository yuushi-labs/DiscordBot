# 実機リハーサル記録（REHEARSAL_LOG）

Raspberry Pi 実機（または実機と同等のステージング）で、**初期導入・systemd の再起動・更新（手動／自動）・
バックアップと復元・死活監視**を演習した結果を記録するためのテンプレートです。手順の正本は
[`deploy/README.md`](README.md) です。

## 記入ルール（先に読むこと）

- ここに書くのは、**実際に実機（または同等のステージング）で操作して確かめた結果**だけです。
  自動テスト・CI・モックでの検証が成功したことは、実機の実績として書かないでください。
  （例: `tests/test_deploy_scripts.py` はシェルスクリプトを一時リポジトリとモックで検証するもので、
  実機の systemd・Discord 接続・時刻・SD カードを保証しません。）
- まだ実施していない演習は「未実施」と明記し、推測で埋めない。
- 実施したら、**実施日・実施者・対象コミット（SHA）・結果（OK / NG / N/A）・所要時間・復旧所要時間**を残す。
  NG だった場合も、症状・ログの該当行・手順のどこで詰まったかを残す（手順書の改善材料になる）。
- 秘密情報（`DISCORD_TOKEN`・`DISCORD_CLIENT_SECRET`・`SESSION_SECRET`・`JEV_API_KEY` の値、
  Cookie の値、`HEALTHCHECK_COOKIE`）はここに書かない。ID・パス・時刻・結果だけを書く。
- 演習の途中で本番データを壊さないよう、**復元の演習はコピーした環境か、直前のバックアップを確保したうえで**行う。
  主な確認コマンドは [`deploy/README.md`](README.md) に載っているものを使う。

---

## 0. 実施サマリ

| 項目 | 記入内容 |
| --- | --- |
| 実施日（開始〜終了） | 未実施（YYYY-MM-DD HH:MM 〜 HH:MM） |
| 実施者 | |
| 実施環境 | Raspberry Pi 4B / 実機以外のステージング（どちらかを選んで明記） |
| 機材・OS・Python | Raspberry Pi OS（バージョン: 　　　　 ）／ `python3 --version` の結果: 　　　　 |
| 対象コミット | `git -C /opt/discordbot rev-parse HEAD` → 　　　　 （実施前）／ 　　　　 （実施後） |
| 構成 | Web: 有効（待ち受け: `127.0.0.1:8080` ／ リバースプロキシ経由）／無効。バックアップ保存先: `data/backups` ／ 外付け: 　　　　 |
| 対象 DB | `data/discordbot.db`（サイズ: 　　　　／ スキーマ版: 　　　　） |
| 総合結果 | 未実施（OK / NG / 一部 NG） |
| 復旧所要時間（停止〜`ready` 復帰） | 未計測（　　　 分 　　 秒） |
| 演習中に直したこと（手順書・スクリプト） | |

> **現在の状態**: 未実施（このテンプレートを用意した時点では、実機での導入・更新・復元演習は行っていない）。
> 実施したら上の「未実施」を消し、下の各節を埋める。

---

## 1. 初期導入（`deploy/README.md` 1〜2 章）

手順: 実行ユーザー `discordbot` 作成 → `/opt/discordbot` へ clone → `.venv` 作成と `pip install -r requirements.txt -c constraints.txt` →
`.env` を `0600` で作成し `DISCORD_TOKEN`（Web を使うなら OAuth2 の 4 項目）を設定 → 手動起動で確認 →
ログディレクトリ作成 → `discordbot.service` を root 所有で配置 → `systemctl enable --now discordbot` →
`logrotate-discordbot`・`backup-cron.example`・`healthcheck-cron.example` を配置 → 1 回ずつ確認。

| # | 確認項目 | 結果（OK / NG / N/A） | 所要時間・時刻 | メモ（ログの該当行・つまずき） |
| --- | --- | --- | --- | --- |
| 1-1 | `discordbot` ユーザーを作成できた | 未実施 | | |
| 1-2 | `git clone` と `git rev-parse HEAD` ができた（対象 SHA を 0 節に記入） | 未実施 | | |
| 1-3 | `.venv` に `pip install -r requirements.txt -c constraints.txt` が成功した（`constraints.txt` が使われた） | 未実施 | | |
| 1-4 | `.env` を `0600` で用意し、`DISCORD_TOKEN` が設定された（値は書かない） | 未実施 | | |
| 1-5 | 手動起動（`sudo -u discordbot bash -lc 'cd /opt/discordbot && .venv/bin/python main.py'`）で起動し、ログに「ログインしました」が出た | 未実施 | | |
| 1-6 | ログディレクトリ `/var/log/discordbot`（`750`・ファイル `640`）と `discordbot.service` を配置し、`systemctl enable --now discordbot` で active になった | 未実施 | | |
| 1-7 | `systemctl status discordbot` が active、`journalctl -u discordbot -n 50` にエラーが無い | 未実施 | | |
| 1-8 | `/var/log/discordbot/discordbot.log` に追記され、`logrotate --debug /etc/logrotate.d/discordbot` が通る | 未実施 | | |
| 1-9 | `deploy/backup-cron.example` を `/etc/cron.d/discordbot-backup` に配置し、手動 1 回でバックアップができた（4 章も参照） | 未実施 | | |
| 1-10 | Web を使う場合: `/login` が 200、Discord OAuth2 でログインでき、`/api/status` が `ready: true` を返した | 未実施 | | |
| 1-11 | `deploy/healthcheck.sh` が成功した（既定は systemd と `/login` まで。`WEB_ENABLED=false` なら systemd のみ。Discord 接続の `ready` は 6-3 で Cookie 付きまたはログイン後の `/api/status` で確認） | 未実施 | | |

---

## 2. systemd の操作・再起動（`deploy/README.md` 2 章）

| # | 確認項目 | 結果 | 所要時間・時刻 | メモ |
| --- | --- | --- | --- | --- |
| 2-1 | `sudo systemctl restart discordbot` で再起動し、ログに「ログインしました」が出た | 未実施 | | |
| 2-2 | `sudo systemctl stop discordbot` → `start` で正常に戻った（停止は再起動されない） | 未実施 | | |
| 2-3 | Discord の `/restart`（Bot オーナー）で終了コード 42 経由の再起動が動き、Web も戻った | 未実施 | | |
| 2-4 | 意図的に起動失敗を起こしたとき `start-limit-hit` になり、原因を直して `reset-failed` → `start` で復帰できた（任意） | 未実施 | | |
| 2-5 | 再起動後に永続 View（例: `/setup` のダッシュボード、ロールパネル）が反応した | 未実施 | | |

---

## 3. 更新（`deploy/README.md` 3 章）

### 3-A. 手動更新（B. 手で）

| # | 確認項目 | 結果 | 所要時間・時刻 | メモ |
| --- | --- | --- | --- | --- |
| 3A-1 | `stop` → `git pull --ff-only` → `pip install -r requirements.txt -c constraints.txt` → `start` で更新できた | 未実施 | | |
| 3A-2 | 更新後のコミット SHA とログの「ログインしました」を確認した | 未実施 | | |
| 3A-3 | 取り込み先と**衝突する**未コミットの変更があるとき `git pull --ff-only` が失敗することを確認した（任意。衝突しない変更では失敗しない。未コミットの変更を無条件に拒否するのは 3C-6 の自動デプロイ） | 未実施 | | |

### 3-B. Bot からの更新（`/update`・A. 推奨）

| # | 確認項目 | 結果 | 所要時間・時刻 | メモ |
| --- | --- | --- | --- | --- |
| 3B-1 | Discord で `/update` を実行し、「すでに最新」または「更新された」が正しく返った | 未実施 | | |
| 3B-2 | 更新があった場合、`pip install`（変更時のみ）・`.env` の不足キー追記・再起動が行われ、戻ってきた | 未実施 | | |
| 3B-3 | 失敗時（例: 依存の失敗を起こした場合）に再起動せず、日本語の理由が返った（任意） | 未実施 | | |

### 3-C. 自動デプロイ（`deploy/auto-update.sh`・C）

事前に `/etc/sudoers.d/discordbot-autoupdate`（`systemctl restart discordbot` と `reset-failed` のみ許可）を設定し、`sudo -l -U discordbot` で確認する。

| # | 確認項目 | 結果 | 所要時間・時刻 | メモ（`/var/log/discordbot/auto-update.log` の行） |
| --- | --- | --- | --- | --- |
| 3C-1 | 更新が無いとき、1 行だけログを出して終了し、再起動しなかった | 未実施 | | |
| 3C-2 | 更新があるとき、更新前バックアップ → `git pull` → 依存更新（`-c constraints.txt`）→ `compileall` → 再起動 → ヘルスチェック → ログの「ログインしました」確認まで進んだ（対象 SHA: 　　　　→ 　　　　） | 未実施 | | |
| 3C-3 | 失敗を起こしたとき（ステージングで失敗するコミット／依存を使う等）、元コミットへロールバックし、再起動・ヘルスチェックまで復帰した（元 SHA・戻した理由を記録） | 未実施 | | |
| 3C-4 | 別の更新で HEAD が変わっていた場合など、無条件に `git reset --hard` しない条件で停止した（任意） | 未実施 | | |
| 3C-5 | `/etc/cron.d/discordbot-autoupdate` を配置し、cron から同じ挙動になった（手動実行と同じログ形式） | 未実施 | | |
| 3C-6 | `/opt/discordbot` に未コミットの変更があるとき、自動デプロイは変更を消さずに失敗して終了した（任意） | 未実施 | | |

---

## 4. バックアップ（`deploy/README.md` 4 章）

| # | 確認項目 | 結果 | 所要時間・時刻 | メモ |
| --- | --- | --- | --- | --- |
| 4-1 | `sudo -u discordbot /opt/discordbot/deploy/backup.sh` が成功し、`data/backups/discordbot-YYYYmmdd-HHMMSS.db` ができた（ファイル名・サイズ） | 未実施 | | |
| 4-2 | バックアップのディレクトリが `0700`・ファイルが `0600` だった | 未実施 | | |
| 4-3 | `PRAGMA quick_check` が `ok` を返した（`deploy/README.md` の検証コマンド） | 未実施 | | |
| 4-4 | 世代管理（既定 `KEEP=14`）が動き、古い控えが整理された | 未実施 | | |
| 4-5 | cron（毎日 4:17・`/etc/cron.d/discordbot-backup`）から 1 回動き、`backup.log` に残った | 未実施 | | |
| 4-6 | 同時実行（cron と手動）でもロックで直列化され、壊れたファイルができなかった（任意） | 未実施 | | |
| 4-7 | 外付け保存先（`BACKUP_DIR`）を使う場合、その保存先に書け、他のユーザーから読めない権限だった | 未実施 | | |

---

## 5. 復元（`deploy/README.md` 4 章・いちばん大事な演習）

演習手順は [`deploy/README.md`](README.md) 4 章の「復元」をそのまま使う（`set -e` → 控えの存在と `quick_check` →
`systemctl stop` → 現在の DB・WAL・SHM を `.before-restore*` に退避 → 控えを `.restoring` にコピーして `chmod 600` → `mv` で差し替え → `start` → ログ確認）。
**復旧所要時間は「停止を実行した時刻」から「`/api/status` が `ready: true` に戻った（または Bot のログインを確認した）時刻」まで**を秒単位で測る。
DB の控えには、通常は Web セッションの暗号鍵（`.env` の `SESSION_SECRET` / DB と同じディレクトリの `.session_secret`＝既定 `data/.session_secret`）は含まれない。鍵ファイルを書けない環境では `app_meta` にフォールバックして DB に含まれる。ログイン状態を戻す場合は起動前に鍵も保全・復元し、戻さない場合は全員再ログインになることを 5-11 で確認する。インシデント対応で控えを戻す場合は、起動前に `web_sessions` を削除するか `SESSION_SECRET` をローテーションする（[`docs/SECURITY_OPERATIONS.md`](../docs/SECURITY_OPERATIONS.md) 4.3）。

| # | 確認項目 | 結果 | 時刻・所要時間 | メモ |
| --- | --- | --- | --- | --- |
| 5-1 | 使った控え: ファイル名 `discordbot-　　　　　　　　.db`・取得日時 | 未実施 | | |
| 5-2 | 控えの `PRAGMA quick_check` が `ok` だった | 未実施 | | |
| 5-3 | Bot を止め、現在の DB（と `-wal` / `-shm`）を `.before-restore*` に退避できた | 未実施 | | |
| 5-4 | 控えを `.restoring` → `chmod 600` → `mv` で差し替えられた | 未実施 | | |
| 5-5 | 起動してログに「ログインしました」が出て、古い WAL が混ざらない状態で戻った | 未実施 | | |
| 5-6 | **復旧所要時間（停止〜`ready` 復帰）**: 　　　 分 　　 秒（時刻: 　　　　:　　 → 　　　　:　　 ）。`ready` は診断用 Cookie 付き healthcheck（`--env-file /etc/discordbot/healthcheck-cookie.env`）またはログイン後の `/api/status` で確認する（既定の `healthcheck.sh` は systemd と `/login` まで） | 未計測 | | |
| 5-7 | 起動後 `deploy/healthcheck.sh`（既定は systemd と `/login`）が成功し、Cookie 付き healthcheck またはログイン後の `/api/status` で `ready` が `true` だった（Web 有効時） | 未実施 | | |
| 5-8 | データの抜き取り確認: ギルド設定（例: `/setup` のダッシュボード）、`/history`、詳細監査ログの件数が控えと整合した | 未実施 | | |
| 5-9 | 復元後に不要になった `.before-restore*` の扱いを決め、残すなら権限（`0600`）を確認した | 未実施 | | |
| 5-10 | DB が完全に消えている場合の手順（退避をスキップして新規に置く）も確認した（任意） | 未実施 | | |
| 5-11 | Web のログイン状態を確認した: (a) 通常（鍵が DB の外）— 鍵（`SESSION_SECRET` または DB と同じディレクトリの `.session_secret`）を**起動前に**戻した場合は既存セッションが維持され、戻さない・失った場合は全員が再ログインになる。(b) 鍵ファイルを書けない環境では `app_meta` にフォールバックし、DB の復元で鍵も戻る。(c) インシデント対応で戻す場合は、起動前に `web_sessions` を削除するか `SESSION_SECRET` をローテーションし、失効済みセッションが再び有効にならない（[`docs/SECURITY_OPERATIONS.md`](../docs/SECURITY_OPERATIONS.md) 4.3） | 未実施 | | |

---

## 6. 死活監視（`deploy/README.md` 5 章）

| # | 確認項目 | 結果 | 時刻 | メモ |
| --- | --- | --- | --- | --- |
| 6-1 | `sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh` が正常時 1 行（`--quiet` は無言）で exit 0 | 未実施 | | |
| 6-2 | `systemctl stop discordbot` 中に NG になり、理由（ユニットが inactive 等）を返した | 未実施 | | |
| 6-3 | `HEALTHCHECK_COOKIE` を `--env-file /etc/discordbot/healthcheck-cookie.env` で渡したとき `/api/status` の `ready` まで確認できた（期限は 12 時間） | 未実施 | | |
| 6-4 | `systemctl restart` 直後にスナップショットが古い・ゲートウェイ未接続の間は `stale`／`ready: false` になり、接続後に `true` へ戻った | 未実施 | | |
| 6-5 | `/etc/cron.d/discordbot-healthcheck`（10 分おき）から動き、`healthcheck.log` に残った | 未実施 | | |

---

## 7. 任意: セキュリティ運用の演習（[`docs/SECURITY_OPERATIONS.md`](../docs/SECURITY_OPERATIONS.md) 3〜4 章）

秘密のローテーションやインシデント初動を実機で演習した場合に記録する（演習では新しい鍵を実際に有効化し、
旧鍵が無効になったことを確認する。本番の秘密を不用意に無効化しないよう、演習用の値を使えるならそうする）。

| # | 演習項目 | 結果 | 所要時間・時刻 | メモ（旧値が無効になった確認など） |
| --- | --- | --- | --- | --- |
| 7-1 | `DISCORD_TOKEN` の再生成 → `.env` 更新 → 再起動 → ログイン確認 | 未実施 | | |
| 7-2 | `SESSION_SECRET` のローテーション → 全 Web セッションが無効になり再ログインできた | 未実施 | | |
| 7-3 | Web セッションの一括失効（`DELETE FROM web_sessions;` → 再ログイン） | 未実施 | | |
| 7-4 | インシデント初動の机上演習（連絡・初動フロー・記録テンプレートの記入） | 未実施 | | |

---

## 8. 演習で見つかった問題と手順書への反映

| # | 見つかった問題（症状・再現手順） | 直したもの（手順書・スクリプト・テスト） | 反映した PR / コミット | 状態（対応済み / 未対応） |
| --- | --- | --- | --- | --- |
| 1 | | | | |

---

## 9. 完了確認（記入者サイン）

- [ ] 実施した演習の行に結果（OK / NG / N/A）・時刻・所要時間を記入した（未実施の行は「未実施」のままにした）
- [ ] 復旧所要時間（停止〜`ready` 復帰）を 0 節と 5-6 に記入した
- [ ] 秘密情報・Cookie の値をこのファイルに書いていない
- [ ] 自動テストの成功を実機の実績として書いていない
- [ ] 問題が見つかった場合、8 節に記録した

実施者: 　　　　　　　　　　　　　実施日: 　　　　-　　　-　　　　
