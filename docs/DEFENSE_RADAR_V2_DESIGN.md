# サーバー防衛レーダー 第 2 弾 設計書（サーバー間 opt-in 共有ネットワーク）

> ステータス: 設計ドラフト（実装着手前）
> 前提: 第 1 弾（`services/defense_radar.py`・`cogs/radar.py`・`/guilds/{id}/radar`・スキーマ v29）の安全原則をそのまま継承する。

## 1. 目的と非目標

### 目的
複数のサーバーで同時に発生している荒らし・レイド・スパムアカウントの兆候を、**明示的に同意（opt-in）したサーバー間だけ**で安全に共有し、第 1 弾のローカル採点に「外部根拠（減衰付き）」を 1 シグナルとして加えられるようにする。

### 非目標（絶対にやらないこと）
- 既定での自動参加・自動送信（**必ずギルド単位の明示 opt-in・既定 OFF**）
- 共有シグナル単体を理由とした自動キック・自動 BAN（第 1 弾と同じく動作は `log_only` / `queue` / `extra_verify` / `quarantine` / `timeout` まで）
- メッセージ本文・添付ファイル・チャンネル名・他サーバー名の共有（メタデータ最小化）
- 期限切れのない永久ブラックリスト（**必ず有効期限 TTL と時間減衰を持たせる**）
- 異議申立て・取り消し手段のない一方向フラグ

---

## 2. 安全原則（第 1 弾との整合）

| 原則 | 内容 |
| --- | --- |
| 明示同意（opt-in） | 受信（`subscribe_enabled`）と送信（`publish_enabled`）を**別フラグ・どちらも既定 OFF** にする |
| シャドウ運用 | 共有シグナル導入直後も `shadow_mode = 1`（既定）で記録・可視化から始める |
| 根拠の最小化 | 共有するのは「対象ユーザー ID」「根拠カテゴリ」「重大度（1〜3）」「発生時刻」「有効期限」「確認状態」のみ。本文やサーバー識別子は伏せる |
| 誤検知・毒入れ対策 | 1 サーバーの単独報告だけではスコア上限を低く抑え、**独立した複数サーバー（k >= 2）での確認**または信頼重み付きで段階反映する |
| 決定論的な有効期限 | 既定 TTL は **7 日（低） / 14 日（中） / 30 日（高）**。期間経過後は自動失効し、再評価時にも加算しない |
| 取り消し・異議申立て | 報告元サーバーの撤回、および対象ユーザー / 管理者の異議申立て（`appeal`）で即時凍結・解除できるようにする |

---

## 3. データモデル案（実装時にスキーマ v31+ で追加）

1. `radar_network_settings`
   - `guild_id`（PK）
   - `subscribe_enabled`（INTEGER, 既定 0）— 外部シグナルを採点に取り込むか
   - `publish_enabled`（INTEGER, 既定 0）— 自サーバーの確認済みインシデントを匿名化して共有するか
   - `consent_version`（TEXT）— 同意した規約バージョン
   - `consented_by`（INTEGER）— 同意操作した管理者 ID
   - `consented_at`（TEXT）— 同意日時（ISO 8601 UTC）
   - `max_external_points`（INTEGER, 既定 25）— 外部シグナル全体のカテゴリ上限（単独暴走防止）
   - `min_corroboration_guilds`（INTEGER, 既定 2）— 採点に強く反映する最小確認サーバー数
   - `updated_at`（TEXT）

2. `radar_network_signals`
   - `id`（AUTOINCREMENT PK）
   - `user_id`（INTEGER, INDEX）
   - `source_hash`（TEXT）— 報告元ギルドの一方向ハッシュ（**他サーバーに生ギルド ID を見せない**）
   - `category`（TEXT）— `raid_join` / `spam_burst` / `phishing_link` / `ban_evasion_suspected`
   - `severity`（INTEGER, 1〜3）
   - `confidence`（REAL, 0.0〜1.0）
   - `status`（TEXT）— `active` / `retracted` / `disputed` / `expired`
   - `created_at`（TEXT）
   - `expires_at`（TEXT, INDEX）
   - `UNIQUE (user_id, source_hash, category, bucket_key)`（同一時間窓の重複報告を冪等集約）

3. `radar_network_appeals`
   - `id`（AUTOINCREMENT PK）
   - `signal_id`（INTEGER, FK → `radar_network_signals.id`）
   - `submitted_by`（INTEGER）
   - `reason`（TEXT）
   - `status`（TEXT）— `pending` / `accepted` / `rejected`
   - `resolved_by`（INTEGER）
   - `resolved_note`（TEXT）
   - `created_at`（TEXT）
   - `resolved_at`（TEXT）

4. `radar_network_audit_logs`
   - 同意・撤回・送信・異議判断をすべて記録し、管理者が Web / Discord から追跡可能にする。

---

## 4. 採点への統合ルール

- 既存のローカルカテゴリ（アカウント / 参加速度 / 認証 / 履歴）とは別に **`external_network` カテゴリ**を追加する。
- 計算式:
  - 各 `active` シグナルについて `expires_at > now` のみ対象（`disputed` は原則 0 点扱い・管理者キューへの参考注記のみ）。
  - 24 時間〜7 日の時間減衰を適用。
  - **1 サーバー単独**の報告は上限 10 点まで（単独誤検知で隔離 / タイムアウトに到達させない）。
  - 全体上限は `max_external_points`（既定 25 点）。
- 優先順位は第 1 弾と同一（`antiraid` ロックダウン ＞ `verify` ＞ 防衛レーダー ＞ `warn_rules`）。

---

## 5. UI・コマンド設計（Discord / Web 対称）

### Discord
- `/radar network status` — 参加状況（受信 / 送信）・同意版・上限・直近件数
- `/radar network optin` / `optout`（管理者のみ・確認ボタン付き）— 受信 / 送信を個別に切り替え
- `/radar network retract <incident_id>`（管理者のみ）— 自サーバー発信シグナルの撤回
- `/radar network appeal <signal_id> <reason>` — 異議申立て登録

### Web ダッシュボード
- `/guilds/{guild_id}/radar` に「共有ネットワーク（第 2 弾）」セクションを追加（同意チェック・受信/送信トグル・上限スライダー・直近シグナル・異議申立て管理）

---

## 6. 段階導入ロードマップ

1. **Phase A（ローカル擬似ネットワーク検証）**: 同一 SQLite 内で複数テストギルド間の送信→減衰採点→撤回→異議申立てを一貫テスト（既定 OFF・`shadow_mode`）。
2. **Phase B（管理 UI + 監査ログ）**: Web / Discord 両方の opt-in / opt-out・撤回・異議画面と権限チェックを整備。
3. **Phase C（限定トライアル運用）**: 明示同意した 2〜3 サーバーのみで 2 週間シャドウ運用し、誤検知率・解除率を検証してから本運用を判断。

---

## 7. 未決事項（実装前に決めること）
- 信頼重み（長期運用・誤検知の少ないサーバーをどう段階評価するか）
- 異議申立ての最終審査主体（Bot オーナー審査か、複数サーバー管理者の合議か）
- 単一インスタンス外（別 Bot インスタンス間）への将来の API 公開要否
