# cogs/ — Cogs 機能・コマンド一覧カタログ

**このリポジトリの Cogs 構成をひと目で分かるようにするカタログです。**

> 第 1 弾（コア土台・オーナー Cog・`/setup`・管理・荒らし対策）、第 2 弾（ページ制 `/help`・ロールパネル・ウェルカム・チケット・投票・リマインダー・タグ・AFK・抽選・便利ツール・情報統計）、第 3 弾（人気 Bot の口コミを踏まえた UX 改良と Web ダッシュボード）、第 9 弾（レベル・XP `levels`）・第 10 弾（スティッキーメッセージ `sticky`）・第 11 弾の第 1 段階（サーバー構成バックアップ `backup`）・バックアップ第 2 段階（ドライラン差分表示）・バックアップ第 3 段階（安全モード復元）・第 11 弾の第 2 段階（不正 Bot 追加・外部 Bot/Webhook 監視 `bot_guard`）・第 13 弾（スターボード `starboard`）・第 15 弾（認証パネル `verify`）・第 16 弾（自動ボイスチャンネル `tempvoice`）・第 17 弾（タグ・抽選の Web 化と定期アナウンス `announce`）・第 18 弾（警告の累積オート処置 `/warnrule`）・第 19 弾（`/setup` 司令塔 第 1 弾＝機能チェックリスト・一括プリフライト・部分適用）に合わせて更新済み。`cogs/` を変更したら、**同一コミット / PR 内で**このファイルを更新してください（[`../AGENTS.md`](../AGENTS.md) 第 2 章・厳守）。

## 目的

- 「どのファイルに、どの機能が、どのコマンドとして入っているか」を常に正確に保つ。
- 新しい機能を足す人が、既存のコマンドや `custom_id` と衝突しないかを確認できるようにする。
- 永続 View を持つ Cog（再起動後もボタンが動くもの）を把握できるようにする。

## 更新ルール

1. `cogs/` 配下のファイル・コマンド・永続 View を**追加・変更・削除**したら、**同一コミット / PR 内で**このファイルを更新する。
2. ファイルを追加したら「一覧表」に行を足し、「Cog 詳細」にセクションを作る。
3. コマンドを追加・改名・削除したら、「所属コマンド」欄と Cog 詳細の「コマンド」表を両方直す。
4. 永続 View の `custom_id` を変えたら、「永続View」欄と Cog 詳細の「永続 View」表を直し、移行手順を PR に書く。

---

## 一覧表

| ファイルパス | 機能概要 | 所属コマンド（ハイブリッド・オーナー専用含む） | 永続View | 備考 |
| --- | --- | --- | --- | --- |
| `cogs/ui.py` | 共通 UI ヘルパー（Embed ビルダー・権限チェック・理由の保存/表示・返信の共通化） | なし | なし | Cog ではない共通モジュール。`hybrid_command` / `hybrid_group` / `group_command` は discord.py の同名デコレータへそのまま委譲する型付け用ラッパー（登録・同期の挙動は変えない）、`bot_client` / `bot_db` は `interaction.client` を Bot 本体として扱う型付け用ヘルパー（実行時は同じオブジェクト）。Embed の色分け・切り詰め・`moderator_only` / `ensure_moderator` / `ensure_action`（操作別権限）/ `ensure_setup_operator` / `store_reason` / `display_reason` / `personal_reply`（ギルド設定 `ephemeral_public_commands` が ON ならスラッシュ実行の返信を実行者だけに表示）/ `ephemeral_public_enabled` / `private_log_channel_problem`（`@everyone` が閲覧できる公開チャンネルをログ送信先として拒否する共通判定）/ `fetch_private_log_channel`（送信直前に宛先を取り直して同じ判定をする）を提供。付与可否の `role_assign_problem` は、ロール全体の危険権限に加えて **チャンネル権限の上書き**（`channel_overwrite_entries` / `role_channel_overwrite_problem`。非公開チャンネルの `view_channel`・チャンネル内の危険権限）も検出する。`guild_validation_snapshot` にはチャンネルごとの `private`（`@everyone` が閲覧できないか）・`nsfw`・`restricted`（ロール/メンバー単位で「チャンネルを見る」を拒否している人がいるか。`channel_has_view_deny`）と、権限監査（`services/perm_audit`）が使うサーバーの基本設定 `verification_level` / `explicit_content_filter` / `mfa_level`（小文字の識別子・未取得は `None`）を含め、Web のログチャンネル・スターボードの転載元の検証と権限監査に使う |
| `cogs/owner.py` | オーナー専用: Cog のロード / アンロード / リロード・同期・再起動・自己更新 | `/cog list` `/cog load` `/cog unload` `/cog reload` `/sync` `/restart` `/update`（`@commands.is_owner()`） | なし | 依存: discord.py の extension API・`services/update`。`/restart` `/update` は Web（8080）を閉じてから `main.restart_process()` で再起動。`/update` は `git pull` 後に `.env.example` に増えた項目だけを `.env` へ追記（既存値は不変・画面とログにはキー名だけ） |
| `cogs/help.py` | ジャンル別ページ制ヘルプ（Button＋Select で切り替え、ジャンル内もページ分割）＋キーワード検索＋権限バッジ＋見る人の権限による絞り込み | `/help [genre] [query]` | あり（前へ / 目次 / 次へ Button・ジャンル Select・検索結果の「目次へ」Button） | 既定 `help` は `help_command=None` で無効化済み。表示はロード中のコマンドから自動生成。各コマンドに `👑 オーナー` / `🛡️ 管理者` / `👤 全員` のバッジを付ける |
| `cogs/setup/` | `/setup` の 7 ページ設定（Page 1〜7）と機能チェックリスト＋一括プリフライト（司令塔 第 1 弾） | `/setup` | あり（Page 1〜7・旧ダッシュボード互換・チェックリスト・ウェルカム設定・数値詳細 Modal） | 依存: `services/guild_settings`・`services/setup_sessions`・`services/setup_apply`（部分適用の保存規則）・`services/setup_catalog`（機能カタログ＝完了の定義）・`services/setup_preflight`（一括診断）・`services/setup_state`（作成した ID と保存できなかった理由）・`services/backup`・`services/levels`・`services/welcome`・`services/logging`（変更の監査記録）・`services/settings_validation`（数値詳細 Modal の入力検証と AI しきい値の検証を Web・保存層と共有）。Page 7 の「📋 機能チェックリスト」で 16 機能の状態（完了 / 未設定 / 意図的OFF / 権限不足 / 要手動対応）と「🩺 一括プリフライト」（Bot の権限・ロール階層・ログチャンネルの非公開性・作成したものの有無）を確認できる。保存は**部分適用**で、適用できない項目があっても他は保存し、できなかった項目と理由を `setup_blocked` に残す。スラッシュ実行時は設定画面を ephemeral（本人だけに表示）で送り、プレフィックス実行時は全員に表示されるため Page 1・Page 7 に表示範囲の注意喚起を表示する。ephemeral 中は Page 6 の数値詳細 Modal 保存後の再描画（`fetch_message`）ができないため「開き直すと最新表示」の案内になる（保存自体は成功する）。Page 7 の集計・一括プリフライトは投稿の実在確認をせず（未確認として出し、実在確認はチェックリストを開いたときだけ。チケットパネルは最後の 1 件まで確認し、1 件でも投稿・チャンネルが欠けていれば要手動対応）、保存の結果は画面の描き直しより先に返す。保留になった項目の理由は、**その画面で選び直した項目**（`_edited_keys`）だけを解除の根拠にする（`_goto()` の現在値の補完だけでは消さない）。 構成: `cogs/setup/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`constants.py`・`embeds.py`・`sessions.py`・`validation.py`・`apply.py`・`orchestrator.py`・`catalog.py`・`paging.py`・`urls.py`・`views_wizard.py`・`views_ai.py`・`views_pages.py`・`views_checklist.py`・`views_welcome.py`）。 |
| `cogs/admin/` | 管理: モデレーション・履歴・監査ログ・AI モデレーションの状態/切替・警告の累積オート処置（Warn Escalation） | `/warn` `/warnrule` `/timeout` `/kick` `/ban` `/unban` `/purge` `/slowmode` `/lock` `/unlock` `/history` `/ai` | あり（BAN / Kick / purge / lock の確認 Button・理由 Modal） | 依存: `services/moderation`・`services/view_state`・`services/ai_moderation`・`services/warn_escalation`。`/ai` は状態と当サイクルの使用額を表示し、`on` / `off` / `dryrun_on` / `dryrun_off` は管理者（Administrator）のみ。`/warnrule` は警告の累積ルール（しきい値・対象期間・処置・ON/OFF）を管理し、`/warn` の記録後に条件を満たす 1 ルールを自動で処置する。構成: `cogs/admin/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`base.py`・`constants.py`・`records.py`・`validation.py`・`confirm.py`・`views.py`・`moderation.py`・`channels.py`・`ai.py`・`warn_rules.py`・`escalation.py`・`audit_log.py`） |
| `cogs/suggestions.py` | 匿名意見箱・目安箱（投票・承認ステータス・自動スレッド・常設パネル） | `/suggest setup` `/suggest panel` `/suggest send` `/suggest status` `/suggest list`（`.!suggest` は本文をエコーせずメッセージを削除してスラッシュ専用案内のみ） | あり（`moriq:suggest:open` / `moriq:suggest:up` / `moriq:suggest:down`） | 依存: `services/suggestions`。匿名設定時は公開 Embed・一覧に投稿者名を表示しない。プレフィックス実行（`.!suggest ...`）はグループ側で遮断し、送信内容を保存・投稿・エコーせず、可能ならメッセージを削除して送信者メンション付きでスラッシュ専用を案内する |
| `cogs/backup/` | サーバー構成バックアップ: スナップショットの作成・一覧・詳細・削除・復元プレビュー（ドライラン差分）・**安全モード復元**と定期自動保存（最大3枠・既定OFF） | `.!backup`（引数なし＝create）`/backup create` `list` `show` `preview` `diff` `restore` `delete` `auto status` `auto toggle` `auto interval` | あり（削除・復元の確認 Button・復元 ID 入力 Modal） | 依存: `services/backup`・`services/view_state`・`services/logging`（作成・削除・設定変更・自動保存・復元の監査記録）。作成・一覧・詳細・プレビュー・定期設定は `manage_guild`、削除と復元は**サーバーオーナー限定**（実行直前の再確認＋確認 Button）。1 時間ごとの `tasks.loop` で期限到来ギルドだけ自動保存。手動は自動で消さず、3 枠が手動で埋まれば見送り（理由を設定状態・監査記録に残す）。`preview`/`diff` は `services/backup.build_preview()` の純粋計算だけで、サーバーにも DB にも書き込まない。 構成: `cogs/backup/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`base.py`・`constants.py`・`formatting.py`・`values.py`・`preview.py`・`embeds.py`・`restore.py`・`views.py`・`audit.py`・`commands_snapshot.py`・`commands_restore.py`・`commands_auto.py`・`auto_save.py`） |
| `cogs/logging.py` | 詳細監査ログ: ギルドごとの明示 opt-in（既定 OFF）で、削除・編集・参加/退出・処罰・構成変更・Bot 設定変更を非公開ログチャンネルへ記録。**追加イベント種別（既定 OFF）**は `voice`（VC 入退室・移動・マイク/スピーカー/画面共有）・`thread`（スレッド／フォーラム）・`emoji`（絵文字・スタンプ）・`invite`（招待）・`nickname`（ニックネーム変更）・`scheduled_event`（予定イベント）で、ギルドが ON にした種別だけを記録する（本文は保存しない） | `.!logging`（引数なし）`/logging status` `toggle` `channel` `content` `retention` `exclude` `include` `categories` `category` `test`（すべて `administrator`） | なし | 依存: `services/logging`・`services/guild_settings` は使わず詳細監査ログの設定のみ。ログ送信先は `@everyone` が閲覧できるチャンネルを拒否し、送信直前にも再確認（公開なら送らず警告）。本文は既定 OFF。1 時間ごとに保持期限のクリーンアップ。実行者照合は厳密一致 1 件のみ（複数候補・取得上限は `actor_note` に理由を残して未特定、招待は招待コードで照合、VC の移動・退出は本人かモデレーターかを区別できないため推測せず未特定）。`/logging exclude` `/logging include` はテキスト・ボイスなどの `GuildChannel` を受け付ける（カテゴリは拒否）。アーカイブ済みのスレッドは `on_raw_thread_update` / `on_raw_thread_delete` で拾い、キャッシュ済みのコールバックと重複させない |
| `cogs/levels.py` | レベル・XP: メッセージで XP を貯めてレベルアップ。ランキング（`/rank` `/leaderboard`）とレベルに応じた報酬ロール | `.!levels`（引数なし）`/levels status` `toggle` `cooldown` `xprange` `channel` `notify` `reward`（`type:list|add|remove`）`addxp` `setxp` `reset`（すべて `administrator`）／`/rank [member]` `/leaderboard [page]`（全員） | あり（XP リセットの確認 Button） | 依存: `services/levels`・`services/role_validation`・`services/view_state`・`services/logging`（報酬スキップの監査記録）。ギルドごとの opt-in（既定 OFF）。メッセージごとに DB へ書かず、20 秒ごとと `cog_unload()` でまとめて書き込む。報酬ロールは付与のたびに危険権限・Bot 階層・`managed`/`@everyone`・予約ロールを再検証 |
| `cogs/sticky/` | スティッキーメッセージ: チャンネルの下部に残る固定メッセージ。新着のたびにデバウンスと再投稿間隔の下限を守って貼り直す | `.!sticky`（引数なし）`/sticky status` `toggle` `set` `remove` `list` `interval` `pause` `resume`（すべて `administrator`） | あり（削除の確認 Button） | 依存: `services/sticky`・`services/view_state`・`services/logging`（管理操作の監査記録）。ギルドごとの opt-in（既定 OFF）。チャンネルごとのロックとタスクで二重投稿を防ぎ、貼り直した ID を DB に永続化。チャンネル削除・権限喪失時は自動で停止（理由を記録）。Embed 投稿のため `リンクの埋め込み` 権限も投稿前に確認する。送信はすべて `AllowedMentions.none()`。Web ダッシュボードからの登録・本文変更・再開・解除は `web_sync` / `web_delete`（`/sticky` と同じ貼り直しの予約・投稿削除）を通す。構成: `cogs/sticky/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`base.py`・`constants.py`・`formatting.py`・`messages.py`・`views.py`・`cache.py`・`reconcile.py`・`posting.py`・`admin_actions.py`・`web.py`・`responses.py`・`settings.py`・`commands.py`） |
| `cogs/sticky_roles.py` | スティッキーロール: 退出→再参加したメンバーに、許可されたロールを自動で復元する（既定 OFF） | `/stickyroles`（パネル）`/stickyroles status` `toggle` `mode` `allow` `exclude` `retention` `restore`（すべて `manage_guild`。対象ロールの設定・有効化・手動復元は `manage_roles` と Bot の `manage_roles` も確認） | あり（ON/OFF Button `stickyroles:toggle`） | 依存: `services/sticky_roles`・`services/guild_settings`・`services/logging`（`sticky_role_admin_action` / `sticky_role_restore`）。ギルドごとの opt-in（既定 OFF）。`selected`（対象ロールだけ）/`all_safe`（除外ロールを除く安全なロールすべて）の 2 モードと保持日数（1〜90 日）。`@everyone`・`managed`・Bot の最上位ロール以上・危険な権限・危険なチャンネル上書き・予約ロール（管理者/Mod・除外・隔離）は設定・保存・復元のすべてで再検証して復元しない。隔離中・タイムアウト中のメンバーは退出時に保存しない（処置逃れの防止）。期限付きロール（`temp_roles` に有効・失敗中の記録がある役割）は保存・復元しない（期限を無視した復元を防ぐ）。`Forbidden`・HTTP エラー・削除済みロールでも再参加処理を落とさず警告ログと監査ログに残す（一時的な失敗・隔離による中断分は再試行用に保存し直し、`/stickyroles restore` でやり直せる）。`all_safe` の有効化・有効中の切替・手動復元は管理者または Bot 以上の階層の実行者に限る。1 時間ごとに期限切れの保存を掃除する |
| `cogs/temp_roles.py` | 期限付きロール（Temp Role）: メンバーに期限付きでロールを付与し、期限が来たら 20 秒ごとのループで自動剥離する（既定 OFF） | `/role`（案内）`/role temp` `/role temp status` `/role temp toggle` `/role temp maxdays` `/role temp add` `/role temp remove` `/role temp list` | なし（期限切れはバックグラウンドの `tasks.loop` で処理） | 依存: `services/temp_roles`・`services/guild_settings`・`services/logging`（`temp_role_admin_action` / `temp_role_granted` / `temp_role_revoked` / `temp_role_expire_failed`）。ギルドごとの opt-in（既定 OFF）。付与の直前に危険な権限・`@everyone`・`managed`・Bot の最上位ロール以上・チャンネル権限の上書き・実行者より上のロール・予約ロール（管理者/Mod・除外・隔離）を再検証する。期間は 1 分〜ギルドの最大期間（1〜365 日）。剥離に失敗したら記録して間隔を空けて再試行し、上限（48 回・最大 1 時間間隔で約 45 時間）で `failed` として残す（Web の「もう一度剥離する」・`/role temp remove`・`/role temp add` から再試行できる）。機能を OFF にしても付与済みの記録の期限切れ剥離は続ける。付与・取り消し・期限切れ剥離は (ギルド, ユーザー, ロール) 単位のロックで直列化し、実行者・Bot・対象メンバーの階層も確認する。期限付きロールはスティッキーロールの保存・復元の対象外。`web/routes/roles.py`（`/guilds/{id}/roles`）と同じ設定を共有 |
| `cogs/starboard.py` | スターボード: リアクション（既定 ⭐）を集めたメッセージを、指定した転載先チャンネルへ Embed で紹介する | `.!starboard`（引数なし）`/starboard status` `toggle` `channel` `threshold` `emoji` `allow` `disallow` `list`（すべて `administrator`） | なし（確認ボタンを使わない） | 依存: `services/starboard`・`services/logging`（設定・管理操作の監査記録）。ギルドごとの opt-in（既定 OFF）。転載対象は明示許可制で、許可の設定時・リアクション受信時・転載の実行直前に公開（`@everyone` が閲覧可能）かつ非 NSFW かを検証。自己スターと Bot は数えず、転載は 1 メッセージ 1 件（メッセージ単位ロック＋DB の確保 → 記録）。送信はすべて `AllowedMentions.none()` |
| `cogs/counters.py` | サーバー統計カウンター: チャンネル名にメンバー数・オンライン数・Bot 数などを自動表示する（既定 OFF・1 ギルド最大 5 個・最短 10 分間隔） | `.!counter`（引数なし）`/counter list` `add` `remove` `toggle` `update`（すべて `manage_guild`） | なし（確認ボタンを使わない） | 依存: `services/counters`・`services/logging`（管理操作・自動停止の監査記録）。ギルドごとの明示 opt-in（既定 OFF）。値が変わったときだけ `channel.edit` を呼び、同じチャンネルへの編集は前回から 10 分経つまで見送る（レート制限厳守）。429/HTTP エラー・`Forbidden` は記録して次回に回し、連続 3 回失敗したら自動停止する。`web/routes/counters.py`（`/guilds/{id}/counters`）と同じ設定を共有 |
| `cogs/invites.py` | 招待トラッカー: 誰の招待コードで誰が参加したかを記録し、招待者ランキング・Fake/退出を集計する（既定 OFF） | `.!invites`（引数なし）`/invites status` `toggle` `settings` `who` `leaderboard` `reset`（`status` / `toggle` / `settings` / `reset` は `manage_guild`、`who` / `leaderboard` は全員） | あり（リセットの確認 Button `invites:reset:confirm` / `invites:reset:cancel`） | 依存: `services/invites`・`services/view_state`・`services/logging`（`invite_admin_action`）。ギルドごとの明示 opt-in（既定 OFF）。OFF の間は `guild.invites()` の取得も DB 保存もしない。起動時・サーバー参加時・招待作成/削除で招待コードと `uses` をキャッシュし、参加時は最新の招待一覧との `uses` 差分で帰属（推測しない: 権限不足・レート制限・キャッシュ欠落・複数候補・一時招待の消失は unknown、バニティ URL は vanity）。退出時は `fake_days` 以内なら Fake。Bot 参加時（`on_guild_join`）に設定の始め方（まず `/setup`）の案内を1回送る（システムチャンネル優先で、`channel.permissions_for(me)` により閲覧・送信・埋め込み権限を確認し、書けないチャンネルは飛ばす。送れるチャンネルがなければ無言でスキップ。トラッカー OFF でも送る）。ログ通知は設定した非公開テキストチャンネルだけ（`AllowedMentions.none()`）。`web/routes/invites.py`（`/guilds/{id}/invites`）と同じ設定を共有 |
| `cogs/perm_audit.py` | 権限監査スコア: サーバーのロール・チャンネル権限の上書き・基本設定（検証レベル・露骨なコンテンツフィルタ・2FA 要件）・Bot の権限と階層を読み取り専用で診断し、0〜100 点・ランク A〜D・重大度付きの改善提案を表示する | `/audit`（引数なし＝要約）`/audit permissions`（`detail` で全項目とヒント） | なし（確認ボタン・書き込みなし） | 依存: `services/perm_audit`・`services/guild_settings`・`services/logging`（詳細監査ログの送信先の公開チェック用に設定を読むだけ）・`cogs.ui.guild_validation_snapshot`。`manage_guild`（または管理者）限定、スラッシュ実行は実行者だけに表示（ephemeral）。**権限や設定は一切変更しない**（自動修正なし）。管理者権限の実人数は `count_admin_members()` で数える（Web の `/guilds/{id}/audit` と `main.web_action` の `perm_audit.member_counts` で共通）。Web `/guilds/{id}/audit` と同じ `services/perm_audit.analyze()` を使う |
| `cogs/antiraid/` | 荒らし対策: Heat 式アンチスパム（ソルト対策・分散スパム）・NGワードフィルタ（日本語の崩し書き正規化つき。既定 OFF）・JoinGate・`/panic`（Discord 純正 Incident Actions の招待一時停止・DM 制限に対応）・Anti-Nuke（追加トリガー: Webhook 作成・削除 / Prune / 危険なロール権限の付与 / 招待削除 / サーバー設定変更。既定は検知＋通知のみ）・不正な Bot 追加/外部 Bot・Webhook 監視 | `/panic on` `/panic off` `/panic incident` `/antiraid status` `/antinuke` `/antibot` `/filter status` `/filter toggle` `/filter action` `/filter add` `/filter remove` `/filter list` `/filter test` `/filter exclude` `/filter automod status` `/filter automod sync` `/filter automod toggle` `/filter automod remove` | あり（検知ログの誤検知解除 Button・緊急ロックダウン確認/解除パネル） | 依存: `services/heat`・`antispam`・`ngword`・`ngword_automod`・`raid`・`antinuke`・`bot_guard`・`detections`・`lockdown`・`slowmode`・`view_state`・`punishment_notice`。処罰時は対象へ理由付き DM。隔離ロールの付与直前にも危険権限・チャンネル上書き・Bot 階層を再検証し、不適合ならタイムアウトで代用。不正な Bot 追加は監査ログの対象 ID 一致（今回の参加時刻以降）で実行者を特定し、オーナー・管理者（`administrator` / `manage_guild`）・管理者/Mod ロール・除外ロールだけを正規として通す。許可外の Bot 本体は実行者を特定できなくても停止し、実行者へのタイムアウト・ロール剥離は特定できたときだけ行う。NGワードフィルタはギルド単位の opt-in（既定 OFF）で、単語・フレーズ（200 語まで）と正規表現（20 本まで）を日本語の崩し書き正規化つきで照合し、削除のみ／削除＋Heat加算（段階的処置）／削除＋警告を選べる（全体ドライラン中は記録のみ）。構成: `cogs/antiraid/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`base.py`・`constants.py`・`helpers.py`・`embeds.py`・`views_release.py`・`panic.py`・`slowmode_restore.py`・`notifications.py`・`bot_add_guard.py`・`webhook_guard.py`・`actions.py`・`ai_review.py`・`spam.py`・`filter.py`・`automod.py`・`join_guard.py`・`anti_nuke.py`・`commands.py`）。NGワードの単語・フレーズは Discord 純正 AutoMod の KEYWORD ルール（Bot が作成した専用ルールのみ）へ同期できる（opt-in・既定 OFF・`/filter automod`・Web の同じ画面）。
| `cogs/radar.py` | サーバー防衛レーダー（第 1 弾）: 新規参加者のシグナルを根拠付きで集約・スコア化し、確信度バンド（低 / 中 / 高）ごとの動作（記録のみ / 要確認キュー / 追加の認証 / 隔離 / タイムアウト）を設定する | `/radar`（パネル）`/radar panel` `/radar status` `/radar queue` `/radar preset` `/radar shadow` `/radar band`（すべて `manage_guild`） | あり（設定パネル・プリセット Select・要確認キューの承認 / 問題なし / 詳細根拠 Button・バンド編集 Modal） | 依存: `services/defense_radar`・`services/guild_settings`・`services/lockdown`（優先順位）・`services/verify`（優先順位）・`services/logging` は使わず `radar_audit_logs`。**既定は無効（明示 opt-in）＋シャドウ運用**で、シャドウ中は記録・キュー・フィードバックのみ（自動処置なし）。**自動キック / 自動 BAN は無い**。優先順位は `antiraid` ロックダウン ＞ `verify` ＞ 防衛レーダー ＞ 警告エスカレーションで、上の機能が動いている間は証拠の追記だけ。同じユーザー・同じ時間窓は 1 件のインシデントに集約し（一意索引）、隔離 / タイムアウト中は時間を積み増さない。パネル・キューのボタンは `message_id` からインシデントを引く（`custom_id` に動的な値を埋めない）。設定は Web の `/guilds/{id}/radar` と同じ |
| `cogs/rolepanel/` | ロールパネル: セレクト式／ボタン式（1 ロール = 1 ボタン・20 個まで）でロールを付け外しするパネルと設定管理 | `/rolepanel` `/rolepanel create` `/rolepanel add` `/rolepanel remove` `/rolepanel edit` `/rolepanel delete` `/rolepanel repost` `/rolepanel list` | あり（ロール選択セレクト・ボタンスロット 20 個 `rolepanel:button:a`〜`t`・表示更新 Button・所持ロール確認 Button） | 依存: `services/rolepanel`。パネルごとの専用ID（Embed 左下）で操作し、`panel_id` はオートコンプリート対応。操作方式は `select`（既定）と `button` を `create` の `style`・`edit`・Web から切り替えられる（ボタン式は 20 個まで）。複数選択は選んだ全ロールを一括処理。階層不足は「Bot のロールを上へ」と具体的に案内。付与の直前に管理者/除外/隔離ロール・危険権限・チャンネル権限の上書き（非公開チャンネル閲覧など）を再検証して配らない。`create` のロール省略時は実行者限定の `RoleSelect`、確定時に全ロールを再検証。構成: `cogs/rolepanel/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`base.py`・`constants.py`・`helpers.py`・`permissions.py`・`validation.py`・`embeds.py`・`views.py`・`views_buttons.py`・`autocomplete.py`・`locks.py`・`commands_group.py`・`commands_create.py`・`commands_roles.py`・`commands_lifecycle.py`・`views_create.py`・`views_delete.py`・`views_edit.py`） |
| `cogs/verify.py` | 認証パネル（Verify）: 「✅ 認証する」ボタン（または計算問題・Web 認証ページ）で認証済みロールを付与。任意で未認証ロールを剥奪。Web 認証の認証待ちの一覧・一括承認・一括却下 | `/verify` `/verify guide` `/verify setup` `/verify status` `/verify publish` `/verify enable` `/verify disable` `/verify delete` `/verify pending` `/verify bulk_approve` `/verify bulk_reject` | あり（✅ 認証する Button・計算問題の Modal） | 依存: `services/verify`・`services/role_conflicts`・`services/guild_settings`・`services/logging`（認証の成功・拒否・一括処理を記録）・`config.settings.derive_dashboard_url`。ギルドごとの明示 opt-in（既定 OFF）。`button` 方式は押すだけで通る簡易ゲート（Web 画面と SPEC 9.19 に明記）。保存時・付与時の両方で危険な権限・Bot の階層・チャンネル権限の上書き・予約ロールとの重なりを検証し、判断できないときは付与しない（fail-closed）。Web からは Bot のスナップショットで同じ検証を行い、Bot が起動していないときの有効化は拒否する。同一人物の連打は (ギルド, ユーザー) 単位のロックで直列化し、既に持っている場合は何もしない（冪等）。Web からの送信・削除は `web_publish` / `web_delete`（`bot_bridge` の `verify.publish` / `verify.delete`）、Web 認証の完了は `verify.web_complete`、一括処理は `verify.bulk_approve` / `verify.bulk_reject`（管理者を Bot 側でも再確認）。Web の認可後も Bot 側で実行者（`actor_id`）のチャンネル可視性を取り直して確認し、非公開チャンネルは管理者以外に操作させない |
| `cogs/tempvoice/` | 自動ボイスチャンネル（Temp Voice）: ハブ VC に入ると個人専用の VC を作り、部屋主用のコントロールパネル（ロック・非表示・人数制限・部屋名・譲渡・キック）を投稿する | `/tempvoice` `/tempvoice guide` `/tempvoice setup` `/tempvoice status` `/tempvoice enable` `/tempvoice disable` `/tempvoice delete` | あり（コントロールパネルの Button 5・UserSelect 2・Modal 2・削除の確認 Button） | 依存: `services/tempvoice`・`services/logging`（作成・削除・譲渡・操作の監査記録）。ギルドごとの明示 opt-in（既定 OFF）。`(ギルド, ユーザー)` 単位のロック＋DB の一意索引で同時入室の二重生成を防ぎ、既存の部屋があれば移動だけ。1 人 1 部屋・ギルド上限・カテゴリ 50 チャンネル上限・ギルド 500 チャンネル上限を判定し、作れないときは DM で案内。空室はチャンネル単位のロックで削除直前に人数を取り直し、Discord の削除が成功（または NotFound）してから行を消す（ハブ VC は消さない）。`on_ready` で起動時の孤児掃除（1 回だけ・設定で OFF 可。設定や部屋一覧を読めなかったギルドは、次の再接続でそのギルドだけ再試行する）。パネルの投稿先は Bot の投稿権限と部屋主が読めるかを確かめ、投稿先が見られないときは部屋主が見られるチャンネルへ移す。部屋主が退出したら残留メンバーのいちばん早い人へ譲る。ロック・非表示は `@everyone` と部屋主の、Bot が管理する項目（「チャンネルを見る」「接続」「発言」）だけを変え（他の権限は保ち、解除でロック前の値に戻す）、危険な権限は渡さない。`/tempvoice status` の部屋一覧は「チャンネルを管理」を持つ人だけに見せる。Web の `/guilds/{id}/tempvoice` と同じ設定を共有。 構成: `cogs/tempvoice/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`constants.py`・`embeds.py`・`views.py`・`base.py`・`commands.py`・`rooms.py`・`panel.py`・`actions.py`・`overwrites.py`・`cleanup.py`） |
| `cogs/welcome.py` | 入室・退室メッセージ（Embed タイトル・カラー）と自動ロール | `/welcome` `/welcome setup` `/welcome status` | あり（プレビュー・テスト送信・ON/OFF Button） | 依存: `services/welcome`。ライブプレビューとロール階層の警告つき。参加時の付与直前に管理者/除外/隔離ロール・危険権限・チャンネル権限の上書きを再検証して配らない |
| `cogs/tickets/` | サポートチケット: パネル設置（選択式のサポートロール・タイトル編集）・専用チャンネル作成・**事前フォーム（作成前の質問）**・担当者・担当解除・終了＋会話ログ・無反応の自動クローズ（事前通知→猶予後）・**Web ダッシュボードからの返信（`ticket.web_reply`・一覧の閲覧権限確認 `ticket.visible_channels`）** | `/ticket` `/ticket panel` `/ticket edit` `/ticket list` `/ticket add` `/ticket remove` `/ticket unclaim` `/ticket close` `/ticket status` `/ticket autoclose` `/ticket form` `/ticket form show` `/ticket form add` `/ticket form remove` `/ticket form clear` | あり（作成 Button・担当 Button・担当解除 Button・閉じる確認 Button・事前フォーム Modal） | 依存: `services/tickets`・`services/guild_settings`（ログ）。終了時に Markdown の Transcript を添付。送信の直前にログチャンネルの非公開を再確認し、公開なら添付しない。自動クローズは 60 秒間隔の `tasks.loop` と `on_message`（最終活動時刻の更新）で処理し、再起動しても DB から復帰する。事前フォームは Modal を `add_view` に登録せず `on_interaction` で受ける（`tickets:form:submit`）。Web 返信は `main.web_action` の `ticket.web_reply` から呼ぶ。構成: `cogs/tickets/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`base.py`・`constants.py`・`embeds.py`・`helpers.py`・`transcript.py`・`views.py`・`forms.py`・`panel.py`・`autoclose.py`・`web_reply.py`・`commands.py`） |
| `cogs/polls.py` | ボタン式の投票・アンケート（リアルタイム集計・手動/自動締切） | `/poll` | あり（選択肢 5 つ＋自分の投票確認・取り消し・締切 Button・締切の確認 Button） | 依存: `services/polls`・`services/duration`。`duration` 指定で `tasks.loop` が自動締切 |
| `cogs/reminders.py` | リマインダー（SQLite 保存＋`tasks.loop` で通知） | `/remind` `/remind set` `/remind list` `/remind cancel` | あり（通知メッセージの +10分 / +1時間 / 完了 Button） | 依存: `services/reminders`・`services/duration`。DM 指定とチャンネルへのフォールバック |
| `cogs/tags.py` | サーバーごとのカスタムタグ（定型文・FAQ・変数展開） | `/tag` `/tag set` `/tag get` `/tag list` `/tag delete` | あり（一覧から選んで表示する Select） | 依存: `services/tags`。`{user}` `{mention}` `{server}` `{channel}` を展開。Web の機能設定（🏷️ タグ）からも同じ `services/tags` で作成・本文変更・削除ができる（上書き・削除は Bot と同じく登録者本人か `manage_messages`）。`/tag delete` も、モデレーター（`administrator` / `manage_messages`）は無条件・権限のない作者は `expected_author_id` 付き DELETE と結果確認にし、読んだあとに差し替えられていたら消さない |
| `cogs/autorespond.py` | キーワード自動応答（定型文をキーワードに自動返信・既定 OFF・opt-in） | `/autorespond`（状態）`/autorespond status` `toggle` `add` `remove` `list` `cooldown` `exclude` `allow` `test`（`status` `list` `test` は管理者/Mod 以上、変更は `manage_guild`） | なし | 依存: `services/autoresponder`・`services/ngword`・`services/guild_settings`・`services/logging`（`autoresponder_admin_action` / `autoresponder_reply` / `autoresponder_dry_run`）。ギルドごとの opt-in（既定 OFF）。`on_message` で Bot・Webhook・他 Bot・DM・システムメッセージを無視し、1 メッセージ 1 回（最初に一致した有効ルールだけ）・同じルール×同じチャンネル/ユーザーにクールダウン（既定 10 秒・0〜3600 秒）・除外ロール/チャンネル（スレッドは親）・許可ロール・`AllowedMentions.none()`・全体ドライラン中は記録のみ・NGワードに一致する投稿には返信しない。正規表現は `ngword.validate_regex` の ReDoS 静的検査を再利用。設定・ルールは 10 秒キャッシュ（コマンド変更で即失効・Web 変更は最大 10 秒で反映、OFF のギルドはほぼコストゼロ）。`web/routes/autorespond.py`（`/guilds/{id}/autorespond`）と同じ設定を共有 |
| `cogs/afk.py` | AFK（離席中）登録・メンション時の自動返信・解除時の離席時間/メンション件数サマリー | `/afk` | なし | 依存: `services/afk` |
| `cogs/giveaway.py` | 参加ボタン付き抽選（自動締切・当選発表・再抽選・開催中の編集・参加の取り消し） | `/giveaway` `/giveaway start` `/giveaway list` `/giveaway end` `/giveaway edit` `/giveaway reroll` | あり（参加 Button・参加取り消し Button） | 依存: `services/giveaway`・`services/duration`・`services/view_state`。当選確率・必須ロール・既当選者除外の再抽選・DM 通知。Web の機能設定（🎁 抽選）から開始・締切・編集・再抽選ができる（`main.web_action` の `giveaway.create` / `edit` / `end` / `reroll` が同じ処理を呼ぶ。投稿先がこのサーバーのチャンネルか・実行者と Bot が投稿/`embed_links` できるかを Cog 側でも確認し、登録は準備中（`ended = 1`）で行って描画に成功したときだけ `activate()` で開催中にする。描画に失敗したら登録と準備中の投稿を取り消し、削除にも失敗しても締切処理の対象にしない。編集の描画は締切と同じ表示ロックで最新の状態を読み直す） |
| `cogs/event.py` | イベント募集（RSVP）: 参加ボタン付きの募集を投稿し、参加・仮参加・キャンセル待ち（自動繰上げ＋DM）・開始前リマインド・開始時刻での自動締切を行う（既定 OFF） | `.!event` `/event create` `/event list` `/event edit` `/event close` `/event cancel` `/event remind` `/event status` `/event toggle` `/event reminder` `/event timezone` | あり（参加 Button `event:join` / `event:maybe` / `event:leave`・中止の確認 Button `event:cancel:confirm` / `event:cancel:abort`） | 依存: `services/event`・`services/view_state`・`services/logging`（`event_admin_action`）。ギルドごとの明示 opt-in（既定 OFF）。20 秒ごとの `tasks.loop` が開始前リマインド（条件付き UPDATE で 1 回だけ・参加者のみメンション・`roles=False`/`everyone=False`）と自動締切を行う。定員（0 で無制限・1〜100 人）に達した参加はキャンセル待ちに回し、空きが出たら古い順に繰り上げて DM で知らせる。中止の確認は `view_states`（kind `event_cancel`）に保存し `claim()` で二重実行を防ぐ。`web/routes/event.py`（`/guilds/{id}/event`）と同じ設定を共有し、Web の作成・締切・中止・リマインドは `main.web_action` の `event.create` / `event.close` / `event.cancel` / `event.remind` が同じ処理を呼ぶ |
| `cogs/announce.py` | 定期アナウンス: 毎日・毎週の決まった時刻に決まった文面を自動投稿する（既定 OFF・明示 opt-in） | `.!announce` `/announce list` `/announce add` `/announce edit` `/announce toggle` `/announce test` `/announce remove`（設定はすべて `manage_guild`） | あり（削除の確認 Button） | 依存: `services/announce`・`services/view_state`・`services/logging`（投稿・管理操作の監査記録）。時刻はアナウンスごとの IANA タイムゾーンで解釈し、夏時間も `zoneinfo` で毎回計算する。20 秒ごとの `tasks.loop` が期限到来分を送信し、送信の前に `claim_slot()` の条件付き UPDATE で「その回」を確保する（冪等キー。再起動・重複起動でも二度投稿しない）。送信は `AllowedMentions.none()` を明示し、投稿先の権限を送信の直前に確認する。確保の条件と `mark_sent()` / `mark_error()` には設定の世代 `revision` も含め、見出し・名前だけの編集も確保後の読み直しと `channel.send()` 直前の読み直しで反映する（OFF・削除・投稿先の変更なら送らない）。Web の機能設定（📢 定期アナウンス）と同じ設定を共有 |
| `cogs/tools.py` | サイコロ・ランダム選択・コイントス・Modal で Embed 作成／編集 | `/dice` `/choose` `/coinflip` `/embed create` `/embed edit` | あり（Embed 作成フォームを開く Button） | 依存: `services/tools` |
| `cogs/info.py` | 情報・統計（ユーザー・サーバー・アバター・応答速度・Web ダッシュボードの案内） | `/userinfo` `/serverinfo` `/avatar` `/ping` `/dashboard` | なし（`/dashboard` のリンクボタンはその場限りの View） | 依存: `services/info`・`services/moderation`（間接）・`config.settings.derive_dashboard_url` |

- すべてのユーザー向けコマンドはハイブリッド（`/`・`.!`・`@Bot`）で実装している。プレフィックスは **`.!` の 2 文字**。
- **プレフィックス専用の互換コマンド（スラッシュには出ない）**: 機能の ON/OFF を `toggle` に統合したため、次の旧コマンドは `with_app_command=False` のプレフィックス限定で残している。`/help` はこれらを一覧・使い方に出さない（スラッシュに同期されないため）。
  - `.!levels enable` / `.!levels disable` / `.!levels exclude` / `.!levels include` / `.!levels reward_add` / `.!levels reward_remove`
  - `.!logging enable` / `.!logging disable`
  - `.!sticky enable` / `.!sticky disable`
  - `.!starboard enable` / `.!starboard disable`
  - `.!backup auto on` / `.!backup auto off`
- `cogs/` には DB 操作・判定ロジックを書かず、`services/` の関数を呼ぶだけにしている。

---

## Cog 詳細

## cogs/ui.py — 共通 UI ヘルパー

- **機能概要**: Embed ビルダー（成功 = 緑 / 注意 = 黄 / エラー = 赤 / 情報 = 青）と切り詰め、権限チェックを提供する。Cog ではない。
- **ロード方法**: 各 Cog が `from cogs.ui import ...` で利用する（Cog としてロードしない）。
- **依存**: `services/guild_settings`（管理者/Mod ロール判定）、discord.py。
- **コマンド / 永続 View**: なし。
- **型付け用の薄いラッパー**: `hybrid_command` / `hybrid_group` / `group_command` は discord.py の同名デコレータへそのまま委譲する（`commands.hybrid_command` 等の型引数が Cog のメソッドで解けないため）。`bot_client` / `bot_db` は `interaction.client`（`Client` 型）を Bot 本体として扱うためのヘルパーで、実行時は同じオブジェクトを返す。

## cogs/owner.py — オーナー専用

- **機能概要**: Cog の個別ロード・アンロード・リロードと、スラッシュコマンドの同期。オーナー専用の `/restart`・`/update`（自己更新）。
- **ロード方法**: 常時ロード。
- **依存**: discord.py の extension API、`services/update`（`git pull`・`pip install`・`.env` の自動補完）、`services/database`（間接）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/cog list` | ハイブリッド（`/`・`.!`） | Bot オーナー | ロード中の Cog 一覧を Embed で表示 | なし |
| `/cog load` | ハイブリッド | Bot オーナー | 指定 Cog をロード | `name`（必須） |
| `/cog unload` | ハイブリッド | Bot オーナー | 指定 Cog をアンロード | `name`（必須） |
| `/cog reload` | ハイブリッド | Bot オーナー | 指定 Cog をリロード | `name`（必須） |
| `/sync` | ハイブリッド | Bot オーナー | `DEV_GUILD_ID` があればギルド同期、続けてグローバル同期 | なし |
| `/restart` | ハイブリッド | Bot オーナー | 「再起動しています…」を返したあと、Web（8080）を閉じてプロセスを再起動（systemd は exit 42、直実行は `os.execv`） | なし |
| `/update` | ハイブリッド | Bot オーナー | `git pull --ff-only` で最新化。更新があれば `requirements*.txt` の変更を検出して `pip install` し、そのまま再起動。失敗時は理由を返して再起動しない。`.env.example` に増えた項目は `.env` へ追記（既存の値は変更せず、追加したキー名だけを表示） | なし |

- 権限はすべて `@commands.is_owner()`。`has_permissions` では代替していない。

### 永続 View

なし。

## cogs/help.py — ヘルプ

- **機能概要**: コマンドをジャンル（概要・目次 / モデレーション / 設定・監査 / バックアップ・運用 / 荒らし対策 / レーダー / ロール管理 / 認証・案内 / ボイス / レベル・ランキング / 固定メッセージ / スターボード / チケット / 日常の便利 / 投票・抽選・イベント / タグ・自動応答 / 情報・統計 / オーナー / その他）に分け、ジャンルごとの Embed を表示する。ジャンル内はコマンド件数（最大 7 件）とフィールドの合計文字数の両方でページ分割し、タイトルに `🛡️ モデレーション (1/3)` のようなページ表記を出す。ジャンルは Cog 単位で細分化し（旧「サーバー管理」→モデレーション／設定・監査／バックアップ・運用、「便利ツール」→日常の便利／投票・抽選・イベント／タグ・自動応答など）、各ジャンルは最大3ページを目安にする（Cog 単体で3ページになるものは許容し、コマンド単位の分割はしない）。目次のジャンル一覧には短い説明も併記する。Button（前へ / 目次 / 次へ）と Select（ジャンル直接選択）でページを切り替え、「前へ / 次へ」は全ジャンルのサブページを並べた 1 本のページ列をめくる（Select はそのジャンルの 1 ページ目へ）。表示中のページは Embed のタイトルから復元し、ジャンル名を変える前の旧タイトルも別名として受け付ける。表示内容はロード中のハイブリッドコマンドから毎回組み立てるため、Cog を追加すれば自動で反映される。
- **ロード方法**: 常時ロード。`cog_load()` でヘルプの永続 View を `bot.add_view()` に登録する。
- **依存**: `services/guild_settings`（管理者/Mod ロールの判定）と `cogs.ui` の Embed ビルダーのみ。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/help` | ハイブリッド | 全員 | ジャンル別のコマンド一覧・キーワード検索を表示 | `genre`（任意・ジャンルキー）, `query`（任意・検索語） |

- 各コマンドに権限の目安（`👑 オーナー` / `🛡️ 管理者（日本語の権限名）` / `👤 全員`）を表示する。権限名は `cogs.ui.permission_label()` で日本語にし、`manage_guild` などの内部名を出さない。
- 使い方はスラッシュ表記（例: `/poll`）に統一し、プレフィックスの案内はフッターに「プレフィックスは `.!`」とまとめる（行が横に長くなりすぎないようにする）。主要コマンドには実行例を 1 行添え、目次には Web の画面名との用語対応（管理設定 = `/setup` など）も表示する。`/help`（`.!h`）・`/setup`（`.!init`）・`/dashboard`（`.!dash`）・`/rank`（`.!rk`）・`/rolepanel`（`.!rp`）には短いエイリアスも用意する。
- `query` を渡すと、コマンド名・説明・エイリアスに加えてジャンル名・キーからも検索して結果を 1 ページにまとめる（並びは一致度順: 名前完全一致 → エイリアス完全一致 → 名前の一部 → エイリアスの一部 → ジャンル名・キー → 説明の一部。同じ一致度では名前順。要約全文は一般語で大量にヒットするため検索対象にしない）。`.!help チケット` のようにジャンルに無い語を渡した場合も検索として扱い、検索語（`query`）がある場合は最初の引数も検索語の先頭に含める（`.!help チケット 作成` は「チケット 作成」で検索する）。複数語の検索は句全体の一致に加えて「全ての語を含む」コマンドも一致させるため、空白を含む検索語でも説明文の「チケット作成…」等に当たる。`fallback` 付きグループは `/embed create` でも `embed create` でも検索でき、検索結果も 25 フィールド・合計 5,800 文字に収める（省略件数は実際に表示できた件数から数える）。検索結果には通常のページ送りではなく「目次へ」ボタンだけの小さい View を付ける（`custom_id` は目次ボタンと同じ `help:page:home` で、再起動後は登録済みの永続 View が同じ行き先を処理する）。検索 0 件で、見る人の権限では管理者向けコマンドが隠れる場合は、その旨を案内する。
- **実行・同期されるコマンドだけを表示する**: `fallback` のない `HybridGroup` 親（例: `/antiraid` `/backup` `/tag`。スラッシュに同期されず実行できない）は一覧・検索・件数から除外し、サブコマンド（`/antiraid status` など）だけを出す。ただし `.!backup` のようにプレフィックスで実行できるグループは、目次に「`.!` だけで使えるショートカット」としてまとめて案内する（行は作らない）。DM でも同じく全部載せ、DM でも実行できるもの（`.!remind` など）とサーバー専用（`guild_only`、`.!backup` など）を別のフィールドに分けて実行場所を添える。`fallback` 付きのグループ（`/embed create`）は親も表示する。
- **見る人の権限で絞る**: Bot オーナー・サーバーオーナー・管理権限（`ADMIN_PERMISSIONS`）またはギルド設定の管理者/Mod ロールを持つ人には 🛡️ 管理者向けも表示する。一般メンバーには `👤 全員` だけを表示し、`🛡️`・`👑` 系は目次・ジャンル・検索結果から除外する（0 件のジャンルは目次・セレクトからも外す）。**DM はサーバーの権限を判定できないため、コマンドリファレンスとして表示する**（`resolve_viewer()` が `guild is None` のとき `is_guild_owner=True` / `is_admin=True` / `in_guild=False` を返す）。`👑 オーナー` だけは `is_bot_owner` に従うので、Bot オーナー本人は全件、それ以外のユーザーは Bot オーナー専用以外の全件になり、目次の案内文もその範囲（「全コマンド」/「Bot オーナー専用を除く全コマンド」）に合わせる。目次には「サーバー専用のコマンドはサーバー内で実行してください。」を添える（実行者が分からない `user is None` は管理者向けを出さないので、従来どおりの案内だけを出す）。**除外（exempt）ロールは管理者表示の根拠にしない**。`👑 オーナー` 専用は Bot オーナーだけ、`👑 サーバーオーナー` 専用は Bot オーナーとそのサーバーの所有者にだけ表示する（DM はサーバーが分からないため、リファレンス表示として `👑 サーバーオーナー` 専用も一覧には出る。実行できるかはコマンド側の権限チェックで決まる）。これは表示整理で、コマンド側の権限チェックは維持する。
- **押した人の権限で判定し直す**: Button / Select のハンドラは、表示したときの権限ではなく押した人の権限でページ列を作り直す（一度解決した結果は同じ処理内で使い回す）。見えないジャンルを選ばれたらメッセージを編集せず、押した人だけに見えるエラーを返す。権限の読み込みより先に `defer()` で応答を確定し、`edit_original_response` で表示中のメッセージを編集する（3 秒の期限切れ防止・公開範囲は変わらない）。ギルド設定の管理者/Mod ロールの読み込みが 1 秒を超えたときは、そのロールによる管理者表示はしない（Bot オーナー・サーバーオーナー・Discord の管理権限は別途判定したとおり）。`/help` 自体の可視性設定の読み込みも 1 秒で打ち切り、間に合わないときは実行者だけに表示（ephemeral）する。Cog のアンロード後は `HelpRegistry` が closed になり、新しい View を作らず、`/help` の応答は「読み込み直しました」の案内で完了させる。送信（返信・編集）に失敗した View は停止して登録簿から外す。

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `help:page:prev` | Button | なし（表示中の Embed のタイトルからジャンルとサブページを復元） | 前のページへ |
| `help:page:home` | Button | なし | 目次（概要）へ戻る（検索結果では「目次へ」ボタンだけの小さい View が同じ `custom_id` を使う） |
| `help:page:next` | Button | なし | 次のページへ（ジャンルの最終ページなら次のジャンルへ） |
| `help:genre:select` | Select | なし | ジャンルを直接選択してその 1 ページ目へ移動（見えないジャンルは選択肢に出さない） |

## cogs/setup/ — `/setup` 7 ページ設定

- **機能概要**: 1 つのメッセージを編集して **Page 1〜7** を「◀ 前へ / 次へ ▶」で往復する日本語設定画面。進行状態は `message.id` をキーに `setup_sessions` へ保存し、再起動後も続きから再開できる。旧 `DashboardView`（12 ボタン・5 行）は廃止し、機能は 1 つも削らずに各ページへ移植した。スラッシュで `/setup` を開いた場合は本人だけに表示される ephemeral 画面として送る（プレフィックス時は全員に表示。Page 1・Page 7 に注意喚起あり）。
  - **Page 1: 基本** — プリセット選択（ゆるめ / 標準 / 厳格）・お試し監視（ドライラン）ON/OFF・一般コマンドの返信表示（ephemeral）ON/OFF。
  - **Page 2: ログ CH** — 非公開ログチャンネルの選択・`#mod-log` の自動作成。
  - **Page 3: 管理者・除外ロール** — 管理者/Mod ロール・除外ロールの選択。
  - **Page 4: 隔離ロール** — 隔離ロールの選択・自動作成・スキップ。
  - **Page 5: AI 監視** — AI モデレーションの ON/OFF・AI ドライラン・しきい値 Modal・アウト帯の処置・対象外チャンネル。
  - **Page 6: 便利機能** — 数値詳細 Modal・今すぐ構成バックアップ・レベル ON/OFF・ウェルカム設定。このページの操作は押した時点で保存される。
  - **Page 7: 完了 & 機能チェックリスト** — 設定の保存（`✅ 設定を保存して完了`）・一括プリフライト・機能チェックリスト・最初からやり直す・Web ダッシュボードへのリンク。
- **旧ダッシュボードとの互換**: 既に投稿済みの旧メッセージの `setup:dashboard:*` は `LegacyDashboardView`（永続 View）が受け、対応するページ・操作へ案内する。`setup:checklist:dashboard` は「✖ 閉じる」として残し、ephemeral のチェックリストだけを閉じる。
- **ロード方法**: 常時ロード。拡張名は従来どおり `cogs.setup`（パッケージの `cogs/setup/__init__.py` が `setup(bot)` を提供し、`cog.py` の `Setup` Cog を登録する）。`cog_load()` で Page 1〜7・旧ダッシュボード互換・チェックリスト・ウェルカムの全 View を `bot.add_view()` に登録する。
- **依存**: `services/guild_settings`・`services/setup_sessions`・`services/setup_catalog`・`services/setup_preflight`・`services/setup_state`・`services/backup`・`services/levels`・`services/welcome`・`services/logging`・`services/verify`・`services/tempvoice`・`services/starboard`・`services/sticky`・`services/tickets`・`services/announce`（チェックリストの状態読み取り）・`services/tuning`・`services/settings_validation`（数値詳細 Modal・AI しきい値の検証）。

### モジュール構成（機能境界ごとの分割）

| ファイル | 役割 |
| --- | --- |
| `cogs/setup/__init__.py` | 拡張のエントリポイント（`setup(bot)`）と、従来 `cogs.setup` から参照していた名前の再輸出（既存の import・テストとの互換） |
| `cogs/setup/cog.py` | `Setup` Cog（`/setup` コマンド・永続 View の登録と解除） |
| `cogs/setup/constants.py` | ラベル・下書きキー・部分適用の名前（`services/setup_apply` の規則の別名） |
| `cogs/setup/embeds.py` | Embed ビルダー（Page 1〜7・部分適用結果・チェックリスト・一括プリフライト） |
| `cogs/setup/sessions.py` | セッション・下書き変換（`_draft_from_settings` / `_ai_changes`）・保存ロック・記録待ちの作成物・設定変更の監査記録 |
| `cogs/setup/validation.py` | 下書きの検証（ロール・ログチャンネル・ドライラン解除・AI 権限・ウェルカム再開） |
| `cogs/setup/apply.py` | Discord API 適用アダプター（変わった項目だけの保存 `_apply_draft` と部分適用 `_save_draft_partially`） |
| `cogs/setup/orchestrator.py` | 完了処理（`_finish_setup` / `_finish_setup_locked`・エラー表示・部分適用の結果返却と Page 7 再描画） |
| `cogs/setup/catalog.py` | 機能チェックリスト・一括プリフライト用スナップショット（`_catalog_snapshot` / `_build_checklist`・投稿の実在確認） |
| `cogs/setup/paging.py` | 7 ページの組み立て（`render_page`）と「前へ/次へ」の共通ナビゲーション（`show_page`） |
| `cogs/setup/views_wizard.py` | Page 1〜4 の永続 View（プリセット・ログ・ロール・隔離ロール） |
| `cogs/setup/views_ai.py` | Page 5 の永続 View と AI しきい値 Modal |
| `cogs/setup/views_pages.py` | Page 6（便利機能）・Page 7（完了）・旧ダッシュボード互換 View と共有アクション |
| `cogs/setup/views_checklist.py` | 機能チェックリスト・数値詳細 Modal |
| `cogs/setup/views_welcome.py` | ウェルカム設定画面の Modal と永続 View |
| `cogs/setup/urls.py` | Web ダッシュボードの URL 解決（`DASHBOARD_URL` または既定のローカル URL） |

- 依存は上から下へ一方向（`constants` → `embeds` / `sessions` / `validation` → `apply` → `orchestrator` → `catalog` → `paging` → `views_*` → `cog.py` → `__init__.py`）。ウィザード・完了ページ・ウェルカムの相互参照（Page 4 ↔ Page 5、Page 6 ↔ ウェルカム、完了処理 → Page 7 再描画）だけは循環 import を避けるため、その処理を行う関数の中で取り込む。
- 既存の `from cogs.setup import ...` は `cogs/setup/__init__.py` の再輸出でそのまま動く（`DashboardView` は廃止）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/setup` | ハイブリッド | サーバー管理（`manage_guild`） | 未設定なら Page 1、設定済みなら Page 7（完了 & 機能チェックリスト）を表示 | なし |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `setup:preset:relaxed` | Button | `message.id` → `setup_sessions` | Page 1: プリセット「ゆるめ」を選択 |
| `setup:preset:standard` | Button | `message.id` → `setup_sessions` | Page 1: プリセット「標準」を選択 |
| `setup:preset:strict` | Button | `message.id` → `setup_sessions` | Page 1: プリセット「厳格」を選択 |
| `setup:dryrun:toggle` | Button | `message.id` → `setup_sessions` | Page 1: ドライラン ON/OFF を切替 |
| `setup:preset:ephemeral` | Button | `message.id` → `setup_sessions` | Page 1: 一般コマンドの返信を実行した人だけに表示する設定を ON/OFF（Page 7 の保存で確定） |
| `setup:preset:next` | Button | `message.id` → `setup_sessions` | Page 1 → Page 2 |
| `setup:log:select` | ChannelSelect | `message.id` → `setup_sessions` | Page 2: ログチャンネルを選択（テキスト限定） |
| `setup:log:create` | Button | `message.id` → `setup_sessions` | Page 2: `#mod-log` を自動作成して設定 |
| `setup:log:back` | Button | `message.id` → `setup_sessions` | Page 2 → Page 1 |
| `setup:log:next` | Button | `message.id` → `setup_sessions` | Page 2 → Page 3 |
| `setup:role:admin` | RoleSelect | `message.id` → `setup_sessions` | Page 3: 管理者/Mod ロールを選択 |
| `setup:role:exempt` | RoleSelect | `message.id` → `setup_sessions` | Page 3: 除外ロールを選択（空可） |
| `setup:roles:back` | Button | `message.id` → `setup_sessions` | Page 3 → Page 2 |
| `setup:roles:next` | Button | `message.id` → `setup_sessions` | Page 3 → Page 4 |
| `setup:role:quarantine` | RoleSelect | `message.id` → `setup_sessions` | Page 4: 隔離ロールを選択（任意） |
| `setup:quarantine:create` | Button | `message.id` → `setup_sessions` | Page 4: 隔離ロールを自動作成 |
| `setup:quarantine:back` | Button | `message.id` → `setup_sessions` | Page 4 → Page 3 |
| `setup:quarantine:skip` | Button | `message.id` → `setup_sessions` | Page 4: 隔離ロールを未設定にして Page 5 へ |
| `setup:quarantine:finish` | Button | `message.id` → `setup_sessions` | Page 4: 隔離ロールを残して Page 5 へ |
| `setup:ai:toggle` | Button | `message.id` → `setup_sessions` | Page 5: AI 監視の ON/OFF（サーバー単位・既定 OFF） |
| `setup:ai:dryrun` | Button | `message.id` → `setup_sessions` | Page 5: AI 専用ドライラン（既定 ON）の ON/OFF |
| `setup:ai:thresholds` | Button | `message.id` → `setup_sessions` | Page 5: しきい値 Modal（`setup:ai:modal`）を開く |
| `setup:ai:modal` | Modal（永続ではない） | なし | Page 5: グレー/アウト帯しきい値・Heat 加算・確信度下限の入力 |
| `setup:ai:action` | Select | `message.id` → `setup_sessions` | Page 5: アウト帯の処置（削除 / 警告 / タイムアウト） |
| `setup:ai:channels` | ChannelSelect | `message.id` → `setup_sessions` | Page 5: AI の対象外にするチャンネルを選択 |
| `setup:ai:back` | Button | `message.id` → `setup_sessions` | Page 5 → Page 4 |
| `setup:ai:finish` | Button | `message.id` → `setup_sessions` | Page 5 → Page 6（保存は Page 7） |
| `setup:features:numbers` | Button | なし（Modal を開いた元メッセージ ID を Modal に渡す） | Page 6: 数値詳細 Modal（`setup:numbers:modal`）を開く。保存後は元メッセージを直接更新する |
| `setup:features:backup` | Button | なし | Page 6: 構成スナップショットを即時保存（`services/backup.create_snapshot()`。3 枠・2MB 上限を守る） |
| `setup:features:levels` | Button | なし（都度 `level_config` を読む） | Page 6: レベル機能の ON/OFF（`/levels toggle` と同じく**管理者限定**。レベル Cog のロック・キャッシュ・OFF 時のバッファ破棄を通し、変更前後を返す） |
| `setup:features:welcome` | Button | なし（都度 `welcome_settings` を読む） | Page 6: ウェルカム設定画面（`WelcomeSetupView`）を開く |
| `setup:features:back` | Button | `message.id` → `setup_sessions` | Page 6 → Page 5 |
| `setup:features:next` | Button | `message.id` → `setup_sessions` | Page 6 → Page 7 |
| `setup:finish:save` | Button | `message.id` → `setup_sessions` | Page 7: 有効値（現在の設定＋下書きの変更）で必須項目を確認し、部分適用で保存して Page 7 を再描画 |
| `setup:finish:preflight` | Button | なし（読み取りのみ） | Page 7: 一括プリフライトを**実行者だけに見える形（ephemeral）**で開く |
| `setup:finish:checklist` | Button | なし（都度、各機能の設定とギルドのライブ状態を読む） | Page 7: 機能チェックリスト（`ChecklistView`）を**実行者だけに見える形（ephemeral）**で開く |
| `setup:finish:back` | Button | `message.id` → `setup_sessions` | Page 7 → Page 6 |
| `setup:finish:restart` | Button | `message.id` → `setup_sessions` | Page 7: 最初からやり直す（Page 1 へ） |
| `setup:checklist:preflight` | Button | なし（読み取りのみ） | 一括プリフライトを実行（Bot の権限・ロール階層・ログチャンネルの非公開性・作成したロール/チャンネルの有無）。何も変更しない |
| `setup:checklist:refresh` | Button | なし（読み取りのみ） | 設定を読み直してチェックリストを更新 |
| `setup:checklist:dashboard` | Button | なし | チェックリストを閉じる（ephemeral のメッセージだけを削除し、元の `/setup` は残す。旧ダッシュボード時代の `custom_id` を互換のため維持） |
| `setup:welcome:toggle` | Button | なし（都度 `welcome_settings` を読む） | ウェルカムの ON/OFF（応答に「OFF → ON」の形で変更前後）。自動付与ロールがある状態で再開するには `manage_roles` と対象ロールより上の階層が必要 |
| `setup:welcome:channel` | ChannelSelect | なし | ウェルカムの通知チャンネルを設定（テキスト限定・Bot の閲覧/送信/埋め込みリンク権限を確認） |
| `setup:welcome:message` | Button | なし | 文面編集 Modal（`setup:welcome:modal`）を開く |
| `setup:welcome:modal` | Modal（**固定 custom_id なし**・インスタンスごとに一意・300 秒で失効） | なし | 入室・退室メッセージの文面。変更した項目だけを保存し、`services/welcome` の検証を通す |
| `setup:welcome:back` | Button | なし | Page 6（便利機能）へ戻る |
| `setup:numbers:modal` | Modal（永続ではない） | なし | Heat 配点・減衰・しきい値の上書き |
| `setup:dashboard:numbers` | Button | なし（都度取得） | 旧ダッシュボード互換: 数値詳細 Modal を開く |
| `setup:dashboard:backup` | Button | なし | 旧ダッシュボード互換: 構成スナップショットを即時保存 |
| `setup:dashboard:preset` | Button | `message.id` → `setup_sessions` | 旧ダッシュボード互換: Page 1 へ |
| `setup:dashboard:log` | Button | `message.id` → `setup_sessions` | 旧ダッシュボード互換: Page 2 へ |
| `setup:dashboard:roles` | Button | `message.id` → `setup_sessions` | 旧ダッシュボード互換: Page 3 へ |
| `setup:dashboard:quarantine` | Button | `message.id` → `setup_sessions` | 旧ダッシュボード互換: Page 4 へ |
| `setup:dashboard:ai` | Button | `message.id` → `setup_sessions` | 旧ダッシュボード互換: Page 5 へ |
| `setup:dashboard:ephemeral` | Button | なし（都度 `guild_settings` を読む） | 旧ダッシュボード互換: 返信の表示を ON/OFF して Page 1 へ |
| `setup:dashboard:levels` | Button | なし（都度 `level_config` を読む） | 旧ダッシュボード互換: レベル ON/OFF を切り替えて Page 6 へ |
| `setup:dashboard:welcome` | Button | なし（都度 `welcome_settings` を読む） | 旧ダッシュボード互換: ウェルカム設定画面を開く |
| `setup:dashboard:checklist` | Button | なし | 旧ダッシュボード互換: 機能チェックリストを ephemeral で開く |
| `setup:dashboard:restart` | Button | `message.id` → `setup_sessions` | 旧ダッシュボード互換: 最初からやり直して Page 1 へ |
| （なし） | Link Button | なし | Page 7 / 旧ダッシュボード互換: 🌐 Web で開く（`DASHBOARD_URL` または既定のローカル URL。リンクボタンは `custom_id` を持たない） |

- Page 1〜7 の Button・Select は押下のたびに `ensure_setup_operator` で権限を検証する。全体設定（ロール・ログチャンネル・しきい値・バックアップ）を変えるため、**`manage_guild`（または管理者）だけ**が操作できる（設定済みの Mod ロールだけでは操作できない）。
- **ページ移動は自由**: 「◀ 前へ / 次へ ▶」は設定を保存せず、**ページを変える項目だけ**を下書き（`setup_sessions`）へマージし、更新後の最新 draft で次のページを描く（下書き全体を送り返して別の操作の変更を消さない）。Page 6/7 は描画前に `defer()` して 3 秒制限を避ける。保存・描画に失敗したときは画面を進めず、再試行を促す赤 Embed を返す。
- **Page 7 は有効値を表示**: 完了ページは現在の設定に**未保存の下書き変更だけ**を重ねた有効値（`_settings_base` 基準）を表示し、「⚠️ 未保存の変更」欄で保存前であることを示す。部分保存の再試行では、必須項目が下書きに無ければ既存の設定で満たしているかを確認する。
- **Page 6 は即時保存**: 数値詳細・構成バックアップ・レベル ON/OFF・ウェルカム設定は、押した時点で保存される（Page 1〜5 の下書きとは独立）。Page 7 の保存は、Page 1〜5 の下書きを部分適用する。
- **旧ダッシュボードの互換**: 既に投稿済みのメッセージは `LegacyDashboardView` が `setup:dashboard:*` を受け、対応するページ・操作へ案内する。`setup:checklist:dashboard` は「✖ 閉じる」として残し、ephemeral のチェックリストだけを閉じる（元の `/setup` は残す）。
- ロール選択は、参照用（管理者/Mod・除外）は `@everyone`・`managed`・実行者より上のロールを拒否し（危険権限は許可）、隔離ロール（実際に付与する）は Bot の階層・`managed`・危険権限も検証する。予約ロール（管理者/Mod・除外・隔離）と自動付与・パネルロールの重なり、および隔離ロールと管理者/Mod・除外の兼用は保存時に拒否する。未変更の項目は保存を止めない。
- **ログチャンネルは非公開限定**: Page 2 の選択・`#mod-log` 自動再利用・保存（Bot と Web）のすべてで、`@everyone` が閲覧できる（または権限を確認できない）チャンネルを拒否する。判定は `cogs/ui.py` の `private_log_channel_problem()`（監査ログ・チケットと共通）。保存時は検証した基準を `log_channel_checked_against` として渡し、書き込みトランザクション内の最新値と違えば書かない（並行して直された値を古い値で戻さない）。
- **機能チェックリストと一括プリフライト（司令塔 第 1 弾）**: この画面は**実行者だけに見える（ephemeral）**。ロール名・非公開チャンネル名が入るため、共有の完了ページ（Page 7）には件数の集計だけを出す。分類ごとに 1 フィールドへまとめ、1 フィールドの上限（950 文字）を超える場合は `(1/2)` のように分割する。1 項目は 300 文字で切るが、**「できなかった理由」と「始め方」の長さを先に確保**し、ロール名などの詳細を残りの長さに収める（長いロール名で理由・始め方が消えない）。カタログは `services/setup_catalog.py`（Discord 非依存）にあり、必須 / 任意・状態・必要権限・始め方を返す。状態は **5 種類**で、「未設定」（まだ一度も設定していない）と「意図的OFF」（設定したうえで OFF）を別に数える。**ON の機能はいま動くかまで見る**。確認できなかったもの（投稿の取得失敗など）は削除と区別して理由に添える。読めなかったもの（ギルド設定・作成物の記録・保存できなかった理由）は「未設定」「記録なし」と混ぜず、チェックリストに「⚠️ 確認できなかったもの」として出す。プリフライトの結果（権限不足・要手動対応）は該当する機能へ結び付けて出し、`setup_blocked` の理由は「要手動対応」として残る。どちらも**読み取りのみ**で、Discord にも DB にも書き込まない（認証パネルのメッセージ確認だけは Discord の読み取り API を使い、確認できなければ状態を変えない）。
- **部分適用**: 保存の規則（どの項目をどのまとまりで保存するか・保存結果の照合・保留理由の確定）は `services/setup_apply.py`（Discord 非依存）に置き、Cog はライブの権限検証と画面の描画に専念する。書き込みの対象は**画面を開いた時点の設定（ベースライン）との差分 1 回だけ**で決め、まとまりごとの読み直しは検証と同時更新の検出にだけ使う（開いている間の別の管理者の変更を巻き戻さない）。保存は `_save_draft_partially()` で「ロール群 → ログチャンネル → 基本設定（プリセット・ドライラン）→ AI」の順にまとまり単位で保存する。1 つのまとまりが権限不足・ロールの消失・重なり・同時更新で失敗しても他は保存し、**後続のまとまりの読み直しが例外になっても、先に確定した結果は失わない**。保存の適用から失敗理由の確定までは**ギルド単位のロック**で直列化し、理由を残す直前に最新の設定を読み直して、**すでに保存されている項目の失敗理由は残さない**。理由は `setup_state.merge_blocked()` にギルド単位で残す（今回扱った項目だけ置き換え、触っていない項目の理由は残す）。**理由を残せなかった場合は結果 Embed でその失敗を明記し**、チェックリストに残るとは案内しない。**一部だけ保存できなかったときは下書きを置き換えて失敗した項目だけを残す**。基準（`_settings_base` / `_ai_base`）も保存後の値で置き直す。「🔁 最初からやり直す」と新規の `/setup` も、古い基準を引き継がず開始時点の値を基準にする。保存した項目は既存の `_apply_draft()`（変わった項目だけを保存する冪等性・同時更新を上書きしない）をそのまま通す。ドライラン解除は管理者限定とし、**ロール群を適用した後の設定**で隔離ロールを再検証する。
- **作成したものは ID で記録**: `#mod-log` と隔離ロールを `/setup` が作成したときは `setup_assets` に ID で記録し（名前の変更で見失わない）、プリフライトで残っているかを確認する。記録だけ失敗したときは作成物の ID をセッションに控えて画面で知らせ、**次の保存で記録をやり直す**（セッションに控えられたかを確かめ、控えられなかったときは「自動で直る」と案内しない。同名の既存資産を一律に「Bot が作成した」とは記録しない）。控えが残っている間はセッションを消さない。
- 数値詳細 Modal は個数・有限性・非負・しきい値の昇順を検証し、不正値なら保存せず既存設定を維持する。
- `/setup` の初回は View なしで送信し、セッション保存後に View を付ける（操作と状態のずれを防ぐ）。チャンネル／ロール作成の前には `defer` する。

## cogs/admin/ — 管理

- **機能概要**: モデレーション（警告・タイムアウト・キック・BAN・BAN 解除・一括削除・低速モード・ロック）、履歴照会、監査ログ（メッセージ削除/編集・参加/退出・チャンネル/ロール変更）、AI モデレーション（Jev AI）の状態表示と切替、警告の累積オート処置（`/warnrule`。`/warn` の記録後にルールを 1 つ発動する）。構成バックアップは `cogs/backup/` へ分離した。
- **ロード方法**: 常時ロード。拡張名は従来どおり `cogs.admin`（パッケージの `cogs/admin/__init__.py` が `setup(bot)` を提供し、`cog.py` の `Admin` Cog を登録する）。`cog_load()` で確認 View を `bot.add_view()` に登録する。
- **依存**: `services/moderation`・`services/view_state`・`services/guild_settings`・`services/tuning`・`services/ai_moderation`・`services/warn_escalation`・`services/logging`（`warn_escalation` の監査記録）。

### モジュール構成（機能境界ごとの分割）

| ファイル | 役割 |
| --- | --- |
| `cogs/admin/__init__.py` | 拡張のエントリポイント（`setup(bot)`）と、従来 `cogs.admin` から参照していた名前の再輸出（既存の import・テストとの互換） |
| `cogs/admin/cog.py` | `Admin` Cog（Mixin の合成・確認 View の登録と解除・終了時の必須の記録の待ち合わせ） |
| `cogs/admin/base.py` | Mixin 間で呼び合うメソッド・属性の型宣言（`if TYPE_CHECKING:` のみ。実行時は空の土台） |
| `cogs/admin/constants.py` | 確認の種類（`CONFIRM_KINDS`）・削除ログの色・終了処理の待ち時間（`FINALIZE_DRAIN_TIMEOUT`） |
| `cogs/admin/records.py` | 処罰履歴・処罰ログの記録と、処置後の必須の記録を守るヘルパー（`_complete_mandatory` / `_settle_quietly`） |
| `cogs/admin/validation.py` | purge のチャンネル・権限の再検証と、警告ルールの処置別権限（`escalation_target_problem` / `escalation_bot_permission_problem` / `warn_rule_permission_problem`） |
| `cogs/admin/confirm.py` | 確認 Embed（`confirm_embed`）と理由入力 Modal（`ReasonModal`） |
| `cogs/admin/views.py` | BAN / Kick / 一括削除 / ロックの永続 View と、実行時の状態遷移（`_claim` / `_finish` / `_fail`） |
| `cogs/admin/moderation_commands.py` | `ModerationMixin`（警告・タイムアウト・キック・BAN・BAN 解除・一括削除・履歴・処罰ログ） |
| `cogs/admin/channels.py` | `ChannelsMixin`（低速モード・ロック・ロック解除） |
| `cogs/admin/ai.py` | `AiModerationMixin`（`/ai`） |
| `cogs/admin/warn_rules.py` | `WarnRulesMixin`（`/warnrule` の一覧・追加・変更・ON/OFF・削除と監査記録） |
| `cogs/admin/escalation.py` | `WarnEscalationMixin`（警告の累積オート処置の確保・再検証・処置・記録・通知） |
| `cogs/admin/audit_log.py` | `AuditLogMixin`（メッセージ削除/編集・参加/退出・チャンネル/ロール変更の監査ログ） |

- 依存は上から下へ一方向（`constants` / `base` → `records` / `validation` → `confirm` → `views` → 各 Mixin → `cog.py` → `__init__.py`）。Mixin 同士は import せず、`self` 経由で呼び合う（相互の型は `base.py` の `if TYPE_CHECKING:` で宣言する）。
- `custom_id`・公開シンボル・コマンド名・動作は分割前と変えていない。既存の `from cogs.admin import ...` は `cogs/admin/__init__.py` の再輸出でそのまま動く。
- `cogs/admin/__init__.py` の再輸出は読み取り専用の別名で、本体は各サブモジュールのグローバルを見る。テストで `monkeypatch` するときは実体を定義しているサブモジュール（`cogs.admin.records` / `cogs.admin.validation` / `cogs.admin.views` / `cogs.admin.warn_rules` / `cogs.admin.escalation` / `cogs.admin.cog` など）を差し替える（`cogs.admin.<名前>` を差し替えても動作は変わらない）。
- サービスモジュール `services.moderation` の再輸出を同名サブモジュールで上書きしないよう、モデレーションコマンドのモジュールは `moderation_commands.py` にしている。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/ai` | ハイブリッド | 表示はサーバーの全メンバー（`guild_only`）。`on`/`off`/`dryrun_on`/`dryrun_off` は `administrator` のみ | AI 監視の状態・しきい値・当サイクルの使用額（`$x.xx / $4.70`）を表示し、切替も行う | `action`（任意） |
| `/warn` | ハイブリッド | 管理者/Mod ロール or `manage_guild`/`administrator`（対象は実行者・Bot より下） | 警告を記録し本人へ DM 通知 | `member`（必須）, `reason`（任意） |
| `/timeout` | ハイブリッド | 管理者/Mod ロール＋**実行者とBotの `moderate_members`**（実行者が対象より上位のときだけ） | タイムアウトを付与（28 日上限にクランプ） | `member`（必須）, `minutes`（必須）, `reason`（任意） |
| `/kick` | ハイブリッド | `kick_members`＋Bot 権限 | 確認 Button 付きキック | `member`（必須）, `reason`（任意） |
| `/ban` | ハイブリッド | `ban_members`＋Bot 権限 | 確認 Button 付き BAN | `member`（必須）, `reason`（任意） |
| `/unban` | ハイブリッド | `ban_members`＋Bot 権限 | BAN 解除 | `user`（必須）, `reason`（任意） |
| `/purge` | ハイブリッド | `manage_messages`＋Bot 権限 | 確認 Button 付き一括削除（最大 100 件） | `count`（必須）, `member`（任意） |
| `/slowmode` | ハイブリッド | `manage_channels`＋Bot 権限 | 低速モード設定（0〜21600 秒） | `seconds`（必須）, `channel`（任意） |
| `/lock` | ハイブリッド | `manage_channels`＋Bot 権限 | 確認 Button 付きロック | `channel`（任意） |
| `/unlock` | ハイブリッド | `manage_channels`＋Bot 権限 | ロック解除 | `channel`（任意） |
| `/history` | ハイブリッド | 管理者/Mod ロール or `manage_guild`/`administrator` | メンバーの処罰履歴を表示 | `member`（必須） |
| `/warnrule` | ハイブリッド（グループ・`invoke_without_command`。`fallback` がないためスラッシュには出ません） | 管理者/Mod ロール | ルールの一覧と最近の発動（ドライラン中はその旨も表示） | なし |
| `/warnrule list` | ハイブリッド | 管理者/Mod ロール | 登録済みルールの一覧（番号・ON/OFF・しきい値・処置・理由）と、別欄に直近の発動を最大 5 件（対象のメンションと結果不明の理由を含むため、**スラッシュ実行では実行者だけに表示**し、プレフィックス実行は通常返信） | なし |
| `/warnrule add` | ハイブリッド | `manage_guild`＋その処置の権限（timeout = `moderate_members` / kick = `kick_members` / ban = `ban_members`） | ルールの追加（既定 OFF） | `threshold` `action` `duration` `window` `reason` |
| `/warnrule edit` | ハイブリッド | `manage_guild`＋変更後の処置の権限（同上） | 指定した項目だけ変更（同時編集は `revision` で検知） | `rule_id` ほか任意 |
| `/warnrule toggle` | ハイブリッド | `manage_guild`＋現在の処置の権限（同上） | ON / OFF（応答に「変更前 → 変更後」） | `rule_id` `state`（省略で反転） |
| `/warnrule remove` | ハイブリッド | `manage_guild`＋削除するルールの処置の権限（同上） | ルールの削除（発動の記録は残す。明示した `revision` がその世代と一致するときだけ、省略時はコマンドが読み取った世代から変わっていないときだけ削除） | `rule_id` `revision`（任意） |

- 破壊的操作は確認 Button を出し、理由は Modal でも入力できる。実行時はコマンドと同じ操作別の Discord 権限（BAN = `ban_members` / Kick = `kick_members` / 一括削除 = `manage_messages` / ロック = `manage_channels`）を `ensure_action` で再検証する。
- 確認状態は `view_states` の `payload.status` を `pending` → `executing` / `canceled` へ原子的に遷移させ、実行とキャンセルを排他する。失敗時は `pending` に戻して再試行できる。実行中のまま残った確認（プロセス停止など）は起動時に `interrupted`（結果不明）へ移し、二重処置せず「結果を確認してください」と案内する。状態の確保より先に `defer()` する（`defer` の失敗で `executing` を残さない）。
- 理由はエスケープせず保存し、Embed 表示時だけ `display_reason` でエスケープする。理由を Modal で変えたときは確認 Embed も更新する。
- `/purge` は確認メッセージより前の投稿だけを対象にし、`member` 省略時も全メッセージを削除する（`check` を常に呼べる関数にする）。1 件ずつ削除して削除済み件数を `view_states` に保存し、途中で失敗しても再試行で確認した件数を超えて削除しない。履歴の検索は `PURGE_SCAN_LIMIT` 件で打ち切り、打ち切ったことを結果に表示する。
- `/lock`・`/unlock`・`/panic` は `@everyone` の既存上書きを保ち、`send_messages` だけを変更／復元する。
- BAN・Kick の成功時もログチャンネルへ理由付きの処罰ログを送る。処罰は頻度が低いので、送信の直前に `fetch_private_log_channel()` で宛先を Discord から取り直し、`@everyone` から閲覧できないことを確認する（公開・削除済み・判定不能なら送らずに警告ログだけ残す）。削除・編集などメッセージごとの監査ログは API 呼び出しを増やさないよう、キャッシュの権限で同じ判定をする（`cogs/logging.py` の送信直前チェックと同じ）。`cog_unload()` では確認 View を `stop()` する。
- `/warn` は履歴の保存自体が主処理なので、保存に失敗したときは DM も成功表示もせず、保存失敗と再試行を案内する。
- **警告の累積オート処置（Warn Escalation）**: `/warn` で警告を記録したあと（本人への DM のあと）、`services/warn_escalation.plan()` で条件を満たす**未発動**のルールのうち、いちばん高いしきい値（同点は重い処置）を 1 つだけ選び、`claim()` で確保できた 1 件だけがタイムアウト・キック・BAN を行う（同時の警告でも二重処置しない。`claim()` はルールを読み直し、選んだあとの OFF・変更・削除では発動しない）。対象側の安全保護は `escalation_target_problem()`（サーバー所有者・Bot 自身・Bot アカウント・Bot 以上/同位のロール・管理者/Mod ロール・除外ロール・`administrator` / `manage_guild` 権限 → **処置しない**）と `escalation_bot_permission_problem()`（Bot の権限不足 → 実行しない）で行い、処置の直前にメンバーを取り直して判定する（fail-closed）。Web からは Bot のスナップショットで同じ検証を行い、Bot が起動していないときの有効化は拒否する。見送り・失敗の理由は `finish()` で記録し、失敗は `MAX_ATTEMPTS`（2 回）で打ち切り、中断した `claimed` は 15 分後に**結果不明**（自動ではやり直さない）として確定する。処置の直前にメンバーと保護設定を取り直し、予告 DM のあとにも設定・ルール・対象を確かめ直す。ドライランへの切替・ルールの OFF/変更で中止した段階は確保を取り消して次の警告でやり直せる（試行枠も消費しない）。タイムアウトは既存の長いものを短くしない。ルールの変更（`/warnrule`・Web）には処置ごとの Discord 権限（`moderate_members` / `kick_members` / `ban_members`）も要求し、変更は `warn_rule_admin_action` として監査する。ギルドがドライラン中は確保もせず、予定だけを応答と監査に出す。**処置の直前の `recheck()` の成功を「処置開始」の確定点**とし、その直後に Web 等で `dry_run=True` へ切り替わっても**開始済みのその 1 件は実行され得る**（次の `/warn` からは新しい設定で止まり、確保もしない）。`recheck()` から処置 API の応答までの間は DB のロックを保持しない（Discord API の I/O は数秒待つことがあり、Web の保存やほかの `/warn` を詰まらせないため。一貫性は「同じ読み取りで確かめる」「`claim()` で 1 件に絞る」「結果を `finish()` で必ず残す」で守る）。**`recheck()` は管理者/Mod ロール・除外ロールも同じ読み取りで返し**、取得済みのメンバーと突き合わせ直す（保護設定を読んだあと・最終確認までの間に Web で除外ロールが追加されたら見送る）。メンバー取得の一時失敗で見送ったときの応答は、試行が `MAX_ATTEMPTS` に達していたら「次の警告でやり直します」と言わない（`attempts_used()`）。**`uncertain`（結果不明）を手動で別のステータスへ書き換える UI は持たない**: `uncertain` のまま履歴に残し、運用者が Discord 側のタイムアウト・退出・BAN の状態と `/history` を見て必要に応じて手動で対応する。処置は `punishments` にも残し（`moderator_id` は NULL＝自動）、処罰ログと本人への DM（キック・BAN は処置の前）にも記録する。**確定後の順序は「処置 → 処罰履歴 → 発動 `applied` → 処罰ログ → 詳細監査ログ → 任意の処置後 DM」で固定**する（処罰ログは確定済みの処置の必須の記録なので、詳細監査ログ・処置後 DM の `await` より先に残す。発動の確定は `_commit_escalation()`、詳細監査ログと結果不明の通知は `_announce_escalation()` に分け、必須の記録のあとに回す。**確定と処罰ログは `_finalize_applied()` にまとめてタスクに載せ、`_complete_mandatory()` でキャンセルを後回しにして完了させる**（`finished` は両方が済んでから立てる。確定の `await` 中でも処罰ログの `await` 中でも、中断で `claimed` が残ったり `applied` なのにログが欠けたりせず、二重処置・二重ログも起きない）。監査ログの最中や処置後 DM の待ち中に `asyncio.CancelledError` が起きても、自動処置の処罰ログと `applied` は失われない。失われるのは `/warn` の応答と、そこから先の任意の後続処理（詳細監査ログの待ち中に中断したときの処置後 DM、および監査ログ・処置後 DM のどちらで中断しても そのあとに続く `/warn` 本来の警告の処罰ログ）。キック・BAN はサーバーから外れると DM を送れないため予告 DM だけを処置の前に送り、処置後の DM は持たない）。**本人への DM（初回の警告・予告・処置後）は best-effort**: `discord.HTTPException` に加えて `TimeoutError`・`OSError`（`ConnectionError` を含む）・`aiohttp.ClientError`（`ServerDisconnectedError` など、`OSError` でも `HTTPException` でもない通信エラー）も捕まえてログに残し、送れなかったことを `/warn` の応答に出す（DM の失敗で処置・履歴・監査ログを止めない。`asyncio.CancelledError` だけは再送出）。処置のどこで失敗しても **警告の記録そのものは壊さない**（応答に 1 行添えるだけ）。

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `admin:ban:execute` | Button | `message.id` → `view_states`（kind `ban_confirm`） | BAN を実行 |
| `admin:ban:reason` | Button | `message.id` → `view_states` | 理由入力 Modal を開く |
| `admin:ban:cancel` | Button | `message.id` → `view_states` | BAN をキャンセル |
| `admin:kick:execute` | Button | `message.id` → `view_states`（kind `kick_confirm`） | キックを実行 |
| `admin:kick:reason` | Button | `message.id` → `view_states` | 理由入力 Modal を開く |
| `admin:kick:cancel` | Button | `message.id` → `view_states` | キックをキャンセル |
| `admin:purge:execute` | Button | `message.id` → `view_states`（kind `purge_confirm`） | 一括削除を実行 |
| `admin:purge:cancel` | Button | `message.id` → `view_states` | 一括削除をキャンセル |
| `admin:lock:execute` | Button | `message.id` → `view_states`（kind `lock_confirm`） | ロックを実行 |
| `admin:lock:cancel` | Button | `message.id` → `view_states` | ロックをキャンセル |
| `admin:reason:modal` | Modal（永続ではない） | `message.id` をインスタンスで保持 | BAN / キックの理由入力 |

### 備考

- 監査ログの出力先は `/setup` Step 2 で設定した `log_channel_id` と共通。未設定なら何も送らない。
- チャンネル作成・削除に加え、チャンネル変更（名前・トピック・カテゴリ・位置・低速モード・NSFW）とロール作成・削除・変更（名前・色・権限）も記録する。

## cogs/logging.py — 詳細監査ログ

- **機能概要**: ギルドごとに明示的に ON にしたときだけ、サーバー内の出来事を非公開のログチャンネルへ記録する。対象はメッセージ削除 / 一括削除 / 編集（Bot の投稿は除く）、メンバー参加 / 退出 / キック / BAN / BAN 解除 / タイムアウト / ロール変更、チャンネルとロールの作成・削除・変更、Bot 設定変更。
- **ロード方法**: 常時ロード。`on_ready` で 1 時間ごとの保持期限クリーンアップを開始する（初回は起動時クリーンアップを兼ねる）。再起動後も設定は SQLite から読むため、ボタン等の永続 View は持たない。
- **依存**: `services/logging`。判定・DB 操作はすべて `services/logging.py` にあり、Cog は Discord イベントの受信・Embed の組み立て・コマンドだけを持つ。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `.!logging`（引数なし） | ハイブリッド（引数なしは `.!` のみ。スラッシュは `status` を使う） | `administrator` | 設定と保存件数を表示 | なし |
| `/logging status` | ハイブリッド | `administrator` | 設定・保存中の記録数・直近の警告を表示 | なし |
| `/logging toggle [state]` | ハイブリッド | `administrator` | 監査ログの ON/OFF を切替（`state` 省略で反転。ON は送信先未設定・公開チャンネルを拒否）。応答は「OFF → ON」の形で変更前後を明記 | `state`（任意） |
| `.!logging enable` / `.!logging disable` | プレフィックスのみ（互換用。`with_app_command=False`） | `administrator` | 旧コマンドの後方互換。同じ処理を `state:on` / `state:off` として実行 | なし |
| `/logging channel` | ハイブリッド | `administrator` | ログ送信先を設定（非公開のテキストチャンネルのみ） | `channel`（必須） |
| `/logging content` | ハイブリッド | `administrator` | 削除・編集された本文を記録するか（既定 `False`） | `enabled`（必須・bool） |
| `/logging retention` | ハイブリッド | `administrator` | 保持日数（1〜30 日） | `days`（必須） |
| `/logging exclude` | ハイブリッド | `administrator` | 監視から除外するチャンネルを追加 | `channel`（必須） |
| `/logging include` | ハイブリッド | `administrator` | 除外を解除して監視対象に戻す | `channel`（必須） |
| `/logging test` | ハイブリッド | `administrator` | ログ送信先へテスト送信（公開・権限不足は拒否） | なし |

### 安全対策

- **公開チャンネルの拒否**: 送信先は `channel.permissions_for(guild.default_role).view_channel` が `False`（`@everyone` が閲覧できない）ものだけ。カテゴリ・チャンネル上書きの合成結果で判定する。送信の直前にも同じ判定を行い、公開に変わっていたら送信を停止し、`last_warning` に記録してオーナーへ DM（6 時間に 1 回まで。警告文は毎回最新にする）。判定は Bot が保持する最新の権限情報で行うため、Discord 側で公開に変えてから Gateway が権限変更を届けるまでの短い間は古い状態を見る（残余の時間差）。
- **無限ループ防止**: ログ送信先自身は監視対象から常に外す（除外一覧にも二重に保存しない）。
- **本文は既定 OFF**: OFF では投稿者・チャンネル・時刻・メッセージ ID などのメタ情報だけを保存・送信し、本文（`content` / `before_content`）は DB にもログにも残さない。設定は**以後のイベント**に適用され、すでに保存済みの記録は保持期限まで残る（送信済みの Embed も消えない）。
- **キャッシュ外も記録**: メッセージ削除・編集・一括削除は raw イベントで拾うため、Bot の再起動前に投稿された（キャッシュに無い）メッセージもメタ情報だけは記録する（投稿者・本文は「取得できませんでした」と明記）。一括削除の件数は Gateway が通知したメッセージ ID の数を使う。
- **実行者は推測しない**: `guild.audit_logs()` の候補から、対象 ID・時刻（±3 秒）・種別・件数（一括削除）が厳密に一致した 1 件だけを実行者にする。取得は照合の時間窓に絞り、窓内を読み切れなかった場合だけ「不明（未特定）」。退出は本人の操作とは限らない（キックの可能性）ため、実行者は常に未特定にし、BAN → キック → 退出の分類（`services/logging.py` の `classify_member_leave`）だけを使う。権限上書きの変更は `overwrite_create` / `overwrite_update` / `overwrite_delete` で照合し、名前変更と同時の場合は両方の実行者が一致したときだけ記載する。
- **送信と設定変更の排他**: 送信の「設定読み直し → 送信」と、OFF を含む設定の保存をギルドごとの `asyncio.Lock` で直列化し、送信中に OFF が確定して古い ON のまま送るのを防ぐ。
- **メンション無効化**: 送信はすべて `allowed_mentions=discord.AllowedMentions.none()`。Embed に入れる本文・表示名・変更内容は `escape_mentions` / `escape_markdown` を通す。
- **保持期間**: 1〜30 日（既定 14 日）。`record_event()` が記録と同じトランザクションで期限切れを削除し、1 時間ごとの `cleanup_loop`（初回は起動時）が全ギルドを掃除する。
- **設定コマンドの返信は実行者だけに**: `/logging` の設定コマンド（`status`・`toggle`・`channel`・`content`・`retention`・`exclude`・`include`・`categories`・`category`・`test`）は、スラッシュ実行では `ephemeral=True` で保留し、`followup.send(..., ephemeral=True)` で返す（送信先チャンネル名や設定をチャンネルに流さない）。プレフィックス `.!` 実行は Discord の仕様上そのままチャンネルに表示される。

### 永続 View

なし（設定は SQLite に保存し、ボタンを使わない）。

## cogs/levels.py — レベル・XP

- **機能概要**: メッセージで XP を貯めてレベルアップし、ランキングとレベルに応じた報酬ロールを扱う。ギルドごとの明示 opt-in（既定 OFF）で、OFF のギルドではメッセージを受けてもバッファにも DB にも何も書かない。
- **ロード方法**: 常時ロード。`cog_load()` でリセット確認 View を `bot.add_view()` に登録し、`on_ready` で 20 秒ごとのフラッシュを開始する。`cog_unload()` でタスクを止めて未確定の XP を書き出す。
- **依存**: `services/levels`・`services/role_validation`・`services/view_state`・`services/guild_settings`・`services/logging`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/rank` | ハイブリッド | 全員 | レベル・XP・順位・次のレベルまでの進捗を表示 | `member`（任意） |
| `/leaderboard` | ハイブリッド | 全員 | 上位 10 人のランキング（ページ切替） | `page`（任意・既定 1） |
| `.!levels`（引数なし） | ハイブリッド（引数なしは `.!` のみ。スラッシュは `status` を使う） | `administrator` | 現在の設定を表示 | なし |
| `/levels status` | ハイブリッド | `administrator` | 設定・記録人数・報酬ロール数を表示 | なし |
| `/levels toggle [state]` | ハイブリッド | `administrator` | レベル機能の ON/OFF を切替（`state` 省略で反転。OFF は未確定 XP を破棄）。応答は「OFF → ON」の形で変更前後を明記 | `state`（任意） |
| `.!levels enable` / `.!levels disable` | プレフィックスのみ（互換用。`with_app_command=False`） | `administrator` | 旧コマンドの後方互換。同じ処理を `state:on` / `state:off` として実行 | なし |
| `/levels cooldown` | ハイブリッド | `administrator` | XP を加算する間隔（5〜3600 秒） | `seconds`（必須） |
| `/levels xprange` | ハイブリッド | `administrator` | 1 メッセージあたりの XP 範囲（1〜100） | `minimum` `maximum`（必須） |
| `/levels channel` | ハイブリッド | `administrator` | 除外チャンネルのトグル（未除外なら除外に追加、除外中なら対象に戻す）。応答に現在の除外状態を表示 | `channel`（必須） |
| `.!levels exclude` / `.!levels include` | プレフィックスのみ（互換用。`with_app_command=False`） | `administrator` | 旧コマンドの後方互換（追加のみ・解除のみ） | `channel`（必須） |
| `/levels notify` | ハイブリッド | `administrator` | レベルアップの通知先を設定（省略で通知 OFF） | `channel`（任意） |
| `/levels reward` | ハイブリッド | `administrator` | 報酬ロールの一覧（`type:list`・省略時）／追加（`type:add`）／削除（`type:remove`）を 1 コマンドに統合 | `type`（任意・既定 list）, `level`（add/remove で必須）, `role`（add で必須） |
| `.!levels reward_add` / `.!levels reward_remove` | プレフィックスのみ（互換用。`with_app_command=False`） | `administrator` | 旧コマンドの後方互換（`type:add` / `type:remove` と同じ） | `level` `role`（必須） |
| `/levels addxp` | ハイブリッド | `administrator` | XP を加算・減算（レベルが上がれば報酬も付与） | `member` `amount`（必須） |
| `/levels setxp` | ハイブリッド | `administrator` | XP を指定値に置き換え | `member` `amount`（必須） |
| `/levels reset` | ハイブリッド | `administrator` | 確認 Button 付きで XP をリセット（全体 or 1 人） | `member`（任意） |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `levels:reset:confirm` | Button | `message.id` → `view_states`（kind `levels_reset`） | XP のリセットを実行（状態を `pending` → `executing` に原子的に遷移させて二重実行を防ぐ） |
| `levels:reset:cancel` | Button | `message.id` → `view_states` | リセットを中止する |

### 備考

- **opt-in とファーム対策**: 設定行が無い・OFF のギルドではメッセージを受信してもバッファにも DB にも書かない。Bot・Webhook・システムメッセージと Bot コマンド（`.!`・メンション起動）は XP 対象外。クールダウン（既定 60 秒）と除外チャンネル（上限 50 件、スレッドは親に従う）で連投を防ぐ。
- **バッチ化**: メッセージごとに SQLite へコミットせず、メモリの `XPBuffer` に加算して 20 秒ごと・`cog_unload()` 時に 1 トランザクションで書き込む。`/rank`・`/leaderboard` は未確定分も合算して表示する。書込みに失敗した分はバッファへ戻して次の周期で再試行する。
- **報酬ロールの再検証**: 登録時だけでなく付与のたびに `services/role_validation.reward_role_problem()` で危険権限・チャンネル上書き（非公開チャンネルの閲覧）・Bot 階層・`managed`/`@everyone` を確認し、管理者/Mod・除外・隔離ロール（予約ロール）は配らない。不適格・権限不足なら付与をスキップし、警告ログと監査記録（`level_reward_skipped`）を残す。
- **付与待ちの永続化**: レベルアップで付与する報酬は同じトランザクションで `level_pending_rewards` に残し、付与できたら消す。メンバー不在・権限不足は 5 回まで再試行し、起動後も 20 秒ごとのタスクが残りを再開する（シャットダウンで取りこぼさない）。
- **管理操作の記録**: 報酬ロールの設定・削除、XP の編集、リセットは `updated_by` / `updated_at` を更新し、監査ログが ON なら `level_admin_action` に対象と変更前後を残す。
- **メンション**: レベルアップ通知だけ本人へのメンションを許可し（`AllowedMentions(users=True, everyone=False, roles=False)`）、それ以外は `AllowedMentions.none()`。表示名は `escape_mentions` / `escape_markdown` を通す。
- **リセット**: XP とレベルだけを削除し、付与済みの報酬ロールは外さない。押下時は `administrator` を再検証し、`view_states` の状態遷移で二重実行を防ぐ（失敗時は `pending` に戻して再試行できる）。
- **管理コマンドの返信は実行者だけに**: `/levels` の管理コマンド（`status`・`toggle`・`cooldown`・`xprange`・`channel`・`notify`・`reward`・`addxp`・`setxp`・`reset`）は、スラッシュ実行では `ephemeral=True` で保留し、`followup.send(..., ephemeral=True)` で返す（`/levels reset` の確認画面も実行者だけに表示する。`addxp`・`setxp` の対象メンバーへのメンションだけは許可する）。全員向けの `/rank`・`/leaderboard` とプレフィックス `.!` 実行は従来どおり（`ephemeral_public_commands` に従う）。

## cogs/sticky/ — スティッキーメッセージ

- **機能概要**: チャンネルの下部に残る固定メッセージ（スティッキー）を登録し、新着が落ち着いたら貼り直す。ギルドごとの明示 opt-in（既定 OFF）で、OFF のギルドではメッセージを受けてもタイマーを立てない。本文は管理者が設定し、`@everyone` などの誤爆メンションは起きない（`AllowedMentions.none()`）。
- **ロード方法**: 常時ロード。拡張名は従来どおり `cogs.sticky`（パッケージの `cogs/sticky/__init__.py` が `setup(bot)` を提供し、`cog.py` の `Sticky` Cog を登録する）。`cog_load()` で削除確認 View を `bot.add_view()` に登録し、`cog_unload()` で保留中のデバウンスタイマーをすべて取り消す。
- **依存**: `services/sticky`・`services/view_state`・`services/logging`（管理操作の監査記録）・`services/timeutil`。
- **構成**: 機能境界ごとに Mixin を分け、`cog.py` の `Sticky` が合成する（`base.py` は `TYPE_CHECKING` の型だけ、`__init__.py` が従来の `cogs.sticky` の公開名・定数・`setup(bot)` を再輸出する）。

| モジュール | 役割 |
| --- | --- |
| `cogs/sticky/__init__.py` | 拡張のエントリポイント（`setup(bot)`）と、従来 `cogs.sticky` から参照していた名前の再輸出（既存の import・テストとの互換） |
| `cogs/sticky/cog.py` | `Sticky` Cog（Mixin の合成・削除確認 View の登録・保留中タスクの停止） |
| `cogs/sticky/base.py` | Mixin が共有する状態と、Mixin 間で呼び合うメソッドの型宣言（実行時は宣言のみ） |
| `cogs/sticky/constants.py` | キャッシュ TTL・照合の上限・Embed の見出し／フッター・確認の種別（`sticky_remove`） |
| `cogs/sticky/formatting.py` | Embed に出す文字列の整形（`_safe_text` / `_mention_channel` / `_preview`） |
| `cogs/sticky/messages.py` | 本文・Embed の組み立て（`sticky_body_text` / `sticky_embed`）と投稿の照合（`is_sticky_embed` / `message_matches`） |
| `cogs/sticky/views.py` | 削除確認の永続 View（`StickyRemoveView`）と状態の後始末 |
| `cogs/sticky/cache.py` | ギルド設定と登録の短いキャッシュ（`forget_guild` / `_guild_state`） |
| `cogs/sticky/reconcile.py` | 送信途中の印（`pending_since`）の照合と、消えたチャンネルの登録解除 |
| `cogs/sticky/posting.py` | メッセージ受信・デバウンス・貼り直し・ロック／タスク管理・自動停止 |
| `cogs/sticky/admin_actions.py` | 管理操作の監査記録（`record_admin_action`）とスティッキーの削除（`delete_sticky`） |
| `cogs/sticky/web.py` | Web ダッシュボードからの登録・再開・解除（`web_sync` / `web_delete`） |
| `cogs/sticky/responses.py` | 管理向けの返信・保留・確認メッセージの送信と、対象チャンネルの解決 |
| `cogs/sticky/settings.py` | 設定の表示（`_status_embed`）・保存（`_save`）と、設定変更の監査記録 |
| `cogs/sticky/commands.py` | `CommandsMixin`（`/sticky` グループと各サブコマンド・ON/OFF・一時停止／再開） |

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `.!sticky`（引数なし） | ハイブリッド（引数なしは `.!` のみ。スラッシュは `status` を使う） | `administrator` | 現在の設定を表示 | なし |
| `/sticky status` | ハイブリッド | `administrator` | 状態・デバウンス・再投稿間隔・登録数を表示 | なし |
| `/sticky toggle [state]` | ハイブリッド | `administrator` | ON/OFF を切替（`state` 省略で反転。ON は登録済みを貼り直し、OFF は進行中を待って予約取消）。応答は「OFF → ON」の形で変更前後を明記 | `state`（任意） |
| `.!sticky enable` / `.!sticky disable` | プレフィックスのみ（互換用。`with_app_command=False`） | `administrator` | 旧コマンドの後方互換 | なし |
| `/sticky set` | ハイブリッド | `administrator` | チャンネルに固定メッセージを登録・更新（ON ならすぐ貼る） | `text`（必須）`channel`（任意） |
| `/sticky remove` | ハイブリッド | `administrator` | 確認 Button 付きで登録と貼ってあるメッセージを削除 | `channel`（任意） |
| `/sticky list` | ハイブリッド | `administrator` | 登録済みの一覧（本文プレビュー・状態・投稿回数・最終投稿） | なし |
| `/sticky interval` | ハイブリッド | `administrator` | デバウンス（1〜60 秒）と再投稿間隔の下限（10〜3600 秒）を設定 | `debounce` `min_interval`（任意・片方だけでも可） |
| `/sticky pause` | ハイブリッド | `administrator` | 貼り直しを一時停止（チャンネル省略で全チャンネル） | `channel`（任意） |
| `/sticky resume` | ハイブリッド | `administrator` | 一時停止した貼り直しを再開（再開時に貼り直す） | `channel`（任意） |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `sticky:remove:confirm` | Button | `message.id` → `view_states`（kind `sticky_remove`） | 登録と貼ってあるメッセージを削除（状態を `pending` → `executing` に原子的に遷移させて二重実行を防ぐ） |
| `sticky:remove:cancel` | Button | `message.id` → `view_states` | 削除を中止する |

### 備考

- **opt-in とデバウンス**: 設定行が無い・OFF のギルドでは `on_message` で何もしない。ON でも、Bot・Webhook・システムメッセージとスティッキー自身の投稿では再帰しない。新着のたびに即座に貼り直さず、デバウンス（既定 5 秒）＋再投稿間隔の下限（既定 20 秒、最短 10 秒）を守る。新しい新着が来たら前の予約を取り消して待ち直す。
- **二重投稿の防止**: チャンネルごとの `asyncio.Lock` とタスク管理で同じチャンネルの投稿を直列化し、貼り直しの記録は `last_message_id` の compare-and-set（条件付き UPDATE）で行う。別経路が先に投稿した・一時停止された場合は、自分が貼った 1 件を消して取り消す。
- **再起動後**: 貼ってあるメッセージの ID は `sticky_messages.last_message_id` に永続化する。再起動後もこの ID で古い 1 件を消してから貼るため、重複したスティッキーを残さない。古い 1 件が外部で消えていたら `NotFound` を無視して記録を消し、権限不足（`Forbidden`）なら重複を避けて投稿しない。
- **表示**: 投稿はプレーンテキストではなく Embed（見出し「📌 固定メッセージ」・フッター案内）で行い、本文は Embed の説明文に入れる。送信途中の照合は本文（`content`）、または見出し／フッターがスティッキーの Embed（`is_sticky_embed()`）の説明文が一致したときだけ引き継ぐため、Embed 化前に貼った 1 件も見失わず、`/embed` の別投稿と取り違えない。
- **管理操作の記録**: 登録・更新・削除・一時停止は `sticky_config.updated_by` / `updated_at` を更新し、監査ログが ON なら `sticky_admin_action`、設定変更は `settings_update` に残す。
- **メンション**: 送信・返信はすべて `AllowedMentions.none()`（`tests/test_sticky.py` が AST で検査する）。一覧の本文プレビューは `escape_mentions` / `escape_markdown` を通す。
- **本文の更新と世代**: `/sticky set` で本文を変えたら `force` で（最短間隔を守って）貼り直す。登録の世代（`created_at`）を投稿 ID の記録と削除の条件に使い、確認後に作り直された登録を誤って消さない。`/sticky list` は全件を表示する。
- **削除と OFF の順序**: `/sticky remove` は貼ってあるメッセージの削除（`NotFound` は許容）を先に確かめてから登録を消し、消せなければ登録と ID を残して再試行を促す。押下時は、いまロードされている `Sticky` Cog に委譲する。`/sticky disable` は進行中の貼り直しが終わって OFF が確定してから予約を取り消す（後からの ON の予約を消さない）。送信中の 1 件は `cog_unload()` でも完了まで待つ。
- **送信途中の照合**: 送信の直前に `pending_since` を記録し、再起動時（`on_ready`）に同じ本文の自分の投稿を探して投稿 ID を引き継ぐ（送信と記録の間で止まっても二重にしない）。
- **返信の見え方**: 管理向けの返信はスラッシュでは実行者だけに表示し、`.!` 実行では本文プレビューを出さない（非公開チャンネルの本文を公開しない）。`set` は `.!sticky set #ch 本文…` で本文を残り全部受け取る。
- **自動停止**: 送信・管理権限を失った（`Forbidden`・権限判定で不足）チャンネルは自動で一時停止し、`paused_reason` に理由・警告ログ・監査記録（実行者「システム」）を残す。チャンネルが削除されたら（`on_guild_channel_delete`・送信時の `NotFound` で `guild.get_channel()` が None）登録を解除して予約を取り消す。`/sticky resume` は権限を再確認し、足りないチャンネルは一時停止のままにする。
- **パッケージ分割と互換**: `custom_id`・公開シンボル・コマンド名・引数・権限チェック・動作は分割前と変えていない。既存の `from cogs.sticky import ...` は `cogs/sticky/__init__.py` の再輸出でそのまま動く。再輸出は読み取り専用の別名で、本体は各サブモジュールのグローバルを見る。テストで `monkeypatch` するときは実体を定義しているサブモジュール（`cogs.sticky.posting` / `cogs.sticky.commands` / `cogs.sticky.views` など）を差し替える（`cogs.sticky.<名前>` を差し替えても動作は変わらない）。ログは各サブモジュールの logger（`cogs.sticky.posting` など）が出すため、ログを差し替えるときも実体側を見る。

## cogs/backup/ — サーバー構成バックアップ

- **機能概要**: サーバーのチャンネル・ロール・権限のスナップショットを最大 3 枠で保存し、一覧・詳細・削除・復元プレビュー（ドライラン差分）・**安全モード復元（`/backup restore`）** と、ギルドごとの定期自動保存（既定 OFF）を行う。スナップショットの組み立ては `cogs/ui.snapshot_payload()`。対象外はメッセージ履歴・メンバーのロール付与・BAN・招待・Webhook・絵文字。
- **ロード方法**: 常時ロード。`cog_load()` で削除確認 View と復元確認 View を `bot.add_view()` に登録し、`on_ready` で 1 時間ごとの自動保存チェック（`tasks.loop`）を開始する（起動前のテストでは開始しない）。
- **依存**: `services/backup`（判定・DB 操作・枠の管理・期限判定・**復元プラン**）・`services/view_state`（削除・復元の確認状態）・`services/logging`（作成・削除・設定変更・自動保存・復元の監査記録）・`services/timeutil`（`services/backup` 経由）。Cog は Embed・コマンド・確認 View・Modal と、復元プランを Discord API に適用する実行部（`apply_restore_plan()`）を持つ。
- **構成**: 機能境界ごとに Mixin を分け、`cog.py` の `Backup` が合成する（`base.py` は `TYPE_CHECKING` の型だけ、`__init__.py` が従来の `cogs.backup` の公開名・定数・`setup(bot)` を再輸出する）。コマンドは `commands_snapshot.py`（`/backup` グループ・作成・一覧・詳細）・`commands_restore.py`（プレビュー・差分・復元・削除）・`commands_auto.py`（定期自動保存の設定）、定期実行は `auto_save.py`、表示は `formatting.py`・`embeds.py`・`preview.py`、復元の適用は `restore.py`、確認 UI は `views.py`、監査は `audit.py`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `.!backup`（引数なし） | プレフィックスのみ（スラッシュは `/backup create`） | `manage_guild` | `create` と同じ（旧 `/backup` の後継）。知らないサブコマンド（打ち間違い）では保存しない | なし |
| `/backup create` | ハイブリッド | `manage_guild` | 今の構成をスナップショットとして保存（3 枠が埋まっていれば拒否） | なし |
| `/backup list` | ハイブリッド | `manage_guild` | 保存済みの一覧（ID・種別・件数・サイズ・作成日時・作成者）。旧バージョンで 3 件を超える場合はページ送り（1 ページ 10 件） | `page`（任意） |
| `/backup show` | ハイブリッド | `manage_guild` | 1 件の詳細（種別・作成者・ロール/チャンネル数・種別内訳・サイズ・ハッシュ・ロール名） | `backup_id`（必須） |
| `/backup preview`（別名 `/backup diff`） | ハイブリッド | `manage_guild` | 安全モードで復元したときの差分（作成・更新・変更なし・スキップ・危険権限の剥離）を表示。**サーバーにも DB にも書き込まない** | `backup_id`（必須） |
| `/backup restore` | ハイブリッド | **サーバーオーナー限定**（`guild_owner_only("復元")`） | 安全モードで復元。プレビュー → 確認 Button（オーナー本人・10 分で失効）→ **ID 入力の Modal** → 実行直前にオーナー・同一ギルド・二重実行ロックを再検証。既存のロール・チャンネルは削除せず、不足分の作成・ID 一致分の更新・危険権限の剥離だけを行う | `backup_id`（必須） |
| `/backup delete` | ハイブリッド | **サーバーオーナー限定**（`guild_owner_only`） | 確認 Button 付きで削除（実行直前に `guild.owner_id` を再確認） | `backup_id`（必須） |
| `/backup auto status` | ハイブリッド | `manage_guild` | 自動保存の状態・間隔・次回予定・前回の見送り理由・枠 | なし |
| `/backup auto toggle [state]` | ハイブリッド | `manage_guild` | 定期自動保存の ON/OFF を切替（`state` 省略で反転）。応答・監査記録は「OFF → ON」の形で変更前後を明記 | `state`（任意） |
| `.!backup auto on` / `.!backup auto off` | プレフィックスのみ（互換用。`with_app_command=False`） | `manage_guild` | 旧コマンドの後方互換 | なし |
| `/backup auto interval` | ハイブリッド | `manage_guild` | 間隔を 6〜720 時間で変更 | `hours`（必須） |


### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `backup:delete:confirm` | Button | `message.id` → `view_states`（kind `backup_delete`） | バックアップを削除（状態を `pending` → `executing` に原子的に遷移させて二重実行を防ぐ。ギルドとオーナーを再確認） |
| `backup:delete:cancel` | Button | `message.id` → `view_states` | 削除を中止する |
| `backup:restore:confirm` | Button | `message.id` → `view_states`（kind `backup_restore`） | ID 入力の Modal（`backup:restore:id`）を開く。押した人の `guild.owner_id` を毎回検証する |
| `backup:restore:cancel` | Button | `message.id` → `view_states` | 復元を中止する（サーバーは変更しない） |

### 備考

- **3 枠**: 手動（`manual`）と自動（`auto`）の合計が 3 件。手動は自動保存で押し出さず、自動保存は古い自動だけを消す。3 枠すべてが手動なら自動保存を見送り、`backup_config.last_skip_reason`・警告ログ・監査記録（管理ログが ON なら通知）に残す。
- **定期自動保存**: 既定 OFF・既定 24 時間。1 時間ごとに期限到来ギルドだけを処理し、前回と同じ `payload_hash` なら保存しない（確認時刻だけ進める）。見送りからも間隔が経つまで再試行しない。
- **サイズ**: payload は 2MB 上限。超えたら保存を拒否し、自動保存は見送る。
- **監査**: 監査ログが ON なら `backup_create` / `backup_delete` / `backup_settings_update` / `backup_auto_saved` / `backup_auto_skipped` を記録する。管理ログチャンネルへの通知は `@everyone` が閲覧できない非公開チャンネルのときだけ送る。
- **返信の見え方**: 一覧・詳細・設定・プレビューは共通の `personal_reply` を通し、ギルド設定で「一般コマンドの返信を実行した人だけに表示」が ON ならスラッシュ実行では実行者だけに表示する。
- **ドライラン差分（`/backup preview` / `/backup diff`）**: 計算は `services/backup.build_preview()` だけ（`discord`・DB を使わない同期の純粋関数）。作成・更新（何が変わるかの要約つき）・変更なし・スキップ（`managed`・Bot と実行者の階層・`@everyone` の権限強化（チャンネル上書きは許可を落として拒否を維持）・復元されないロール向けの上書き・メンバー個別上書き・種別違い）・危険権限の剥離（ロールとチャンネル上書きの `allow` 側の新規付与分）を、件数と名前で Embed に出す。チャンネルの `topic` は本文を出さず「未設定 → 設定 / 設定 → 未設定 / 変更」とだけ表示し、権限ビット列・生 JSON など秘密値になりうる値は出さない。**実行者が閲覧できないチャンネルは名前を「非公開チャンネル」と伏せる**（`_hidden_channel_ids`。判定できないときも伏せる）。Embed は 1024 文字/25 フィールド/6000 文字に収め、切り詰めたときは「…ほか N 件」とフッターで必ず伝える。他ギルドの ID は `get_snapshot()` と payload の `guild.id` で拒否し、範囲外の ID は SQLite に渡さず「見つかりません」を返す。

- **安全モード復元（`/backup restore`）**: 確認した差分と実行内容を一致させるため、確認時点の復元プランの指紋を保存し、実行直前に作り直したプランと比べる（違えば実行しない）。実行中は `view_state.mark_active()` で中断扱いを防ぐ。プランの指紋は、その計算に使った今の構成も含めて比べる（構成が変われば実行しない）。対応（リンク）を記録できなかったときは作ったばかりの項目を取り消す。 実行内容は `services/backup.build_preview()` が返す復元プラン（`BackupPreview.plan`）にそのまま従うため、`/backup preview` の表示と実際に変わる内容がずれることはない。サーバーオーナーだけが実行でき（`manage_guild`・`administrator` でも不可）、確認 Button → **バックアップ ID の手入力 Modal** → 実行直前の再検証（オーナー移譲・同一ギルド・確認の期限）を経る。ギルドごとの `asyncio.Lock` で二重復元を防ぐ。実行順は ロール → カテゴリ → チャンネル → 権限上書き → 位置調整で、既存のロール・チャンネルは削除せず、不足分の作成と ID 一致分の更新だけを行う（バックアップに無い既存の上書きは残す）。各項目の適用時に Bot の `manage_roles`・`manage_channels` と対象ロールの現在の階層・`managed` をその場で確認する。`managed`・Bot/実行者より上のロール・`@everyone` の権限強化・メンバー個別上書きはスキップし、危険権限（`DANGEROUS_ROLE_PERMISSIONS`）は**バックアップで新しく付く分だけ**をロールとチャンネル上書きの `allow` 側から剥離して名前つきで報告する（既存が持っている分は外さない。新規作成は全部剥離）。1 件失敗しても他を続行し、結果（作成・更新・上書き・位置調整・失敗・スキップ・剥離）を Embed・監査記録（`backup_restore`）に残す。作成した項目は `backup_restore_links` に対応を残すため、再実行では同じものを作り直さず、失敗した分から続きを復元できる（対応先が消えている壊れたリンクは無視して作り直し、対応を記録できなかった作成は取り消す）。`/backup preview` もこの対応を読み替えて表示する。
- **復元の権限上書き**: 新規作成するチャンネルは、作成と同じリクエストで権限上書きを付ける（作った直後に公開される瞬間を作らない）。既存チャンネルへの上書きは作成・更新のあとに `set_permissions()` で 1 件ずつ適用し、バックアップに無い上書きは削除しない。

## cogs/sticky_roles.py — スティッキーロール

- **機能概要**: 退出したメンバーが持っていたロールのうち、許可されたものを DB に保存し、再参加したときに自動で復元する。ギルドごとの明示 opt-in（既定 OFF）。`selected` は `role_ids` に指定したロールだけ、`all_safe` は除外ロール（`excluded_role_ids`）を除く安全なロールすべてを対象にする。
- **ロード方法**: 常時ロード。`cog_load()` で永続 View（`StickyRolesView`）を `bot.add_view()` に登録し、起動後 1 時間ごとの `cleanup_loop` で期限切れの保存（`sticky_role_snapshots`）を掃除する。`on_member_remove` で保存、`on_member_join` で復元する。
- **依存**: `services/sticky_roles`・`services/guild_settings`・`services/logging`（`sticky_role_admin_action` / `sticky_role_restore`）・`cogs.ui`（`role_assign_problem`・`reserved_role_problem` 等）。
- **安全性**: 復元は 1 件ずつ付与の直前に現在のロールで再検証する（`@everyone`・`managed`・Bot の最上位ロール以上・危険な権限・危険なチャンネル上書き・予約ロールを拒否）。隔離ロールを持っている・タイムアウト中のメンバーと Bot は退出時に保存せず（古い保存は消す）、再参加時も復元せずに保存を残す。復元の途中で隔離・タイムアウトになったら残りを中断して保存に戻す。ギルド設定を読めないときは保存も復元もしない（fail-closed、保存は残す）。`Forbidden`・`HTTPException`・削除済みロールはスキップ/失敗として記録し、再参加処理を落とさない。一時的な失敗は再試行用に保存し直す。退出時に残すロールが空でも以前の保存を置き換えて消す（古いロールを戻さない）。画面・応答には非公開チャンネルの名前を出さない（`sticky_roles.public_problem()`）。`all_safe` の有効化・有効中の切替・手動復元は管理者（Administrator）・所有者または Bot の最上位ロール以上の位置のロール（`manage_roles` つき）に限り、`selected` の手動復元は実行者より上のロールをスキップする。保存のたびに期限切れと 2000 件の上限を掃除する。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/stickyroles` | ハイブリッド | `manage_guild` | 設定パネル（Embed＋ON/OFF View） | なし |
| `/stickyroles status` | ハイブリッド | `manage_guild` | 設定・保存件数・復元できない対象ロールを表示 | なし |
| `/stickyroles toggle` | ハイブリッド | `manage_guild`（有効化は `manage_roles` と Bot の `manage_roles`） | ON / OFF の切替 | `state`（`on` / `off`・省略で切替） |
| `/stickyroles mode` | ハイブリッド | `manage_guild`（有効のまま `all_safe` へは `manage_roles`） | 対象モードの切替 | `mode`（`selected` / `all_safe`） |
| `/stickyroles allow` | ハイブリッド | `manage_guild`＋`manage_roles` (Bot も) | 対象ロール（`selected` モード）を設定・解除 | `roles`（メンション/ID/名前。空で解除） |
| `/stickyroles exclude` | ハイブリッド | `manage_guild` | 除外ロールを設定・解除 | `roles`（同上） |
| `/stickyroles retention` | ハイブリッド | `manage_guild` | 保存日数（1〜90 日）を設定 | `days` |
| `/stickyroles restore` | ハイブリッド | `manage_guild`＋`manage_roles` (Bot も) | 保存済みロールをメンバーへ手動復元 | `member` |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `stickyroles:toggle` | Button | メッセージに依存しない（ギルドの設定を読み直す） | 押した人の `manage_guild` を毎回確認して ON/OFF を切り替え、パネルを描き直す |

## cogs/starboard.py — スターボード

- **機能概要**: リアクション（既定 `⭐`）を集めたメッセージを、ギルドごとに指定した転載先チャンネルへ Embed で紹介する。ギルドごとの明示 opt-in（既定 OFF）で、OFF のギルドではリアクションを受けても DB に何も書かない。転載対象は `/starboard allow` で明示許可したチャンネルだけで、自己スターと Bot のリアクションは数えない。
- **ロード方法**: 常時ロード。永続 View は持たない（確認ボタンを使わないため）。
- **依存**: `services/starboard`・`services/logging`（設定・管理操作の監査記録）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `.!starboard`（引数なし） | ハイブリッド（引数なしは `.!` のみ。スラッシュは `status` を使う） | `administrator` | 現在の設定を表示 | なし |
| `/starboard status` | ハイブリッド | `administrator` | 状態・転載先・絵文字・しきい値・転載対象数・転載済み件数を表示 | なし |
| `/starboard toggle [state]` | ハイブリッド | `administrator` | ON/OFF を切替（`state` 省略で反転。ON は転載先と Bot の送信権限を必須確認）。応答は「OFF → ON」の形で変更前後を明記 | `state`（任意） |
| `.!starboard enable` / `.!starboard disable` | プレフィックスのみ（互換用。`with_app_command=False`） | `administrator` | 旧コマンドの後方互換 | なし |
| `/starboard channel` | ハイブリッド | `administrator` | 転載先チャンネルを設定（転載対象からは自動で外す） | `channel`（任意） |
| `/starboard threshold` | ハイブリッド | `administrator` | 転載に必要なスター数（1〜25・既定 3） | `count`（必須） |
| `/starboard emoji` | ハイブリッド | `administrator` | 数えるリアクションの絵文字（既定 `⭐`・カスタム絵文字も可） | `emoji`（必須） |
| `/starboard allow` | ハイブリッド | `administrator` | 転載対象に許可（公開・非 NSFW のテキストチャンネルのみ） | `channel`（任意） |
| `/starboard disallow` | ハイブリッド | `administrator` | 転載対象から外す（転載済みは残す） | `channel`（任意） |
| `/starboard list` | ハイブリッド | `administrator` | 転載対象（転載できるか）と最近の転載を表示 | なし |


### 永続 View

なし（設定は SQLite に保存し、確認ボタンを使わない）。

### 備考

- **opt-in と既定 OFF**: 設定行が無い・OFF のギルドでは、`on_raw_reaction_add` などで何もしない（DB にも書かない）。DM・転載先自身のリアクションも無視する。転載元メッセージの単体削除・一括削除ではスター記録だけを片付ける（転載済みの投稿は残す）。
- **公開・非 NSFW の検証（明示許可制）**: 転載対象は `starboard_channels` に許可されたチャンネルだけ。`/starboard allow` の設定時、リアクションを受けたとき、転載の実行直前に毎回 `@everyone` が閲覧できるか（`permissions_for(guild.default_role).view_channel`）と `channel.nsfw` を確認する。あわせてロール・メンバー単位の上書きで「チャンネルを見る」を拒否している人がいないこと（カテゴリの上書きも含む）を確認する（その人だけが転載先で本文を読めてしまうため）。あとから非公開化・NSFW 化されたチャンネルからは転載しない（記録もしない）。転載先チャンネル自身は許可から自動で外し、無限ループを防ぐ。転載対象のチャンネルが削除されたら許可も外して上限の枠を解放する。
- **自己スター・Bot の除外**: メッセージ投稿者本人のスター、Bot（この Bot 自身を含む）のリアクションは数えない。reactor が分からない（退出済みなど）場合も数えない（fail-closed）。Web からは Bot のスナップショットで同じ検証を行い、Bot が起動していないときの有効化は拒否する。
- **スターの集計**: `starboard_stars` に「誰が付けたか」を 1 行ずつ残す（1 人 1 票。通常とスーパーは種類別の行にし、数えるときは人を重複なく数えるので、片方だけ外しても票は消えない）。Bot 停止中に付いた・外されたスターは記録とずれるため、記録だけでしきい値に届かないときはリアクションから拾い直し、記録が届いているときも転載の直前に一度リアクションから数え直して記録を置き換える（最大 200 人・投稿者と Bot は除外。取得できないときは記録済みの数で判定）。
- **二重投稿の防止**: メッセージ単位の `asyncio.Lock`（追加・取り消し・クリアを届いた順に直列化）と、DB の「確保（`board_message_id` が NULL の行）→ 送信 → 条件付き UPDATE で記録」で、同じメッセージを 2 回転載しない。確保は所有トークン（`claim_token`）を発行し、記録・取り消しはそのトークンを持つ送信だけができる（古い送信が取り直した確保を壊さない）。送信に失敗したら確保を外し、次回に再挑戦する。`CLAIM_STALE_SECONDS` を過ぎた確保は落ちた送信とみなして取り直す。
- **重複の後始末**: 転載を記録したあと、転載先の履歴に同じ元メッセージの転載がほかに残っていないか確かめ、あれば消す（リロード前の送信が遅れて届いた場合の後始末）。転載先を変えていた場合は、前回の転載先に残った重複も片付ける。
- **送信直前の再確認と再起動後の引き継ぎ**: 確保のあと・試行の記録のあと・送信の直前に、OFF・転載先・転載対象・公開／非 NSFW・絵文字としきい値を読み直し、崩れていたら記録を取り消して送らない（送信結果が未確定の確保は消さずに残す）。送信の直前に試行時刻 `attempt_at` と転載先 `pending_channel_id` を記録し、再起動後は**そのときの転載先**の履歴（直近 100 件）から同じ元メッセージの転載を探して投稿 ID を引き継ぐ。履歴を読む権限が無い・読めない・窓を使い切ったときは「無い」と決めつけず送らない（二重を避ける）。転載先が変わっていたら古い転載先へは送らない。転載先には「メッセージ履歴を読む」権限も要求する。
- **ロック内の再確認**: リアクションの追加・取り消し・クリアは、メッセージ単位のロックの中で設定と許可を読み直してから記録する（待っている間に OFF・許可解除されたら記録しない）。票の書き込みは同じトランザクションでも設定を確かめ、取得のあとにはチャンネルの公開・非 NSFW も確かめ直す。転載元メッセージの削除（単体・一括）も同じロックで直列化し、一括削除の書き込みは 1 トランザクションにまとめる。
- **再起動後**: raw イベントで受けるため、再起動前に投稿されたメッセージにも反応する。転載済みかどうかは `starboard_entries` で判断し、記録は永続化される。
- **メンション無効化**: 転載・返信の送信はすべて `AllowedMentions.none()`（`tests/test_starboard.py` が AST で検査する）。本文・表示名は `escape_mentions` / `escape_markdown` と長さ制限（本文 1,500 文字・Embed の各上限）を通す。
- **管理操作の記録**: 設定変更は `starboard_config.updated_by` / `updated_at` を更新し、監査ログが ON なら `settings_update`、許可・解除は `starboard_admin_action` に残す。
- **返信の見え方**: 管理向けの返信はスラッシュでは実行者だけに表示し、`.!` 実行では通常の返信になる。


## cogs/counters.py — サーバー統計カウンター

- **機能概要**: ボイスチャンネル（推奨）などのチャンネル名に、メンバー数・人間のメンバー数・Bot 数・オンライン数・ブースト数・チャンネル数・ロール数を自動表示する。ギルドごとの明示 opt-in（既定 OFF）で、`/counter toggle state:on` か Web ダッシュボードで ON にしたギルドだけ、登録したカウンターの名前を更新する。
- **ロード方法**: 常時ロード。永続 View は持たない（確認ボタンを使わないため）。`cog_load` / `on_ready` で 60 秒ごとの `tasks.loop`（`counter_loop`）を開始し、`cog_unload` で停止する。
- **依存**: `services/counters`・`services/logging`（管理操作・失敗・自動停止の監査記録）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `.!counter`（引数なし） | ハイブリッド（引数なしは `.!` のみ。スラッシュは `list` を使う） | `manage_guild` | 状態と登録済みカウンターの一覧を表示 | なし |
| `/counter list` | ハイブリッド | `manage_guild` | 状態・更新間隔・各カウンターの現在値プレビュー・直近の結果・エラーを表示 | なし |
| `/counter add` | ハイブリッド | `manage_guild`＋`manage_channels`（対象チャンネルの管理権限も確認）＋Bot に `manage_channels` | カウンターを追加（最大 5 個・同じチャンネルは 1 個）。**そのチャンネル名が上書きされる警告**を表示し、ギルドが OFF ならその旨を添える | `channel`（必須）`kind`（必須・7 種類）`template`（任意・既定テンプレート） |
| `/counter remove` | ハイブリッド | `manage_guild` | カウンターを削除（チャンネル名はそのまま残る） | `channel`（必須） |
| `/counter toggle` | ハイブリッド | `manage_guild`＋`manage_channels`（`channel` 指定時はそのチャンネルの管理権限も確認）＋Bot に `manage_channels` | ON/OFF を切替（`channel` 省略でギルド全体、指定でそのカウンターだけ。`state` 省略で反転） | `state`（任意・on/off）`channel`（任意） |
| `/counter update` | ハイブリッド | `manage_guild`＋`manage_channels`（`channel` 指定時はそのチャンネルの管理権限も確認）＋Bot に `manage_channels` | 今すぐ確認・更新する（同じチャンネルへの編集は前回から 10 分経つまで見送る） | `channel`（任意） |

### 永続 View

なし（設定は SQLite に保存し、確認ボタンを使わない）。

### 備考

- **opt-in と既定 OFF**: `counter_config` が無い・OFF のギルドでは、ループも手動更新も何もしない。カウンターを追加しただけではギルド全体は OFF のまま（明示的に ON にする）。
- **レート制限の厳守**: 更新間隔は最短 10 分（既定 15 分・`counter_config.interval_seconds`）。値が変わったときだけ `channel.edit(name=...)` を呼び、同じチャンネルへの編集は前回の編集から 10 分経つまで見送る（`services/counters.edit_cooldown_remaining()`）。ギルドごとのロックでループとコマンドの同時更新を直列化する。1 チャンネルだけを指定した手動更新では、ギルド全体の定期確認の時刻を進めない。
- **名前の比較と Discord の正規化**: テキスト・お知らせ・フォーラムのチャンネルは Discord が名前を正規化（小文字・空白→ハイフン等）して保存する。編集成功時は `channel.edit()` が返した実際の名前を `last_name` に記録し、値が前回と同じで今の名前がその `last_name`（または描画した名前）と一致すれば編集しない。手動で改名された場合は次の確認でカウンターの名前に戻す。
- **現在値プレビュー**: 更新ループが集めた値を `web_stats()` のメモリキャッシュに持ち、`bridge_snapshot` は全ギルドのメンバーを数え直さずにこれだけを `counter_stats` として載せる（値が無いギルドは Web 側で「前回の値」と表示）。
- **失敗と自動停止**: チャンネルの削除・種類違い・Bot の「チャンネルの管理」権限不足・`Forbidden`・`NotFound`・HTTP エラー（429 を含む）はログに記録し、連続失敗回数を数える。3 回連続で失敗したらそのカウンターを自動停止（`enabled=0`・`auto_disabled=1`）し、`/counter toggle` か Web で再開できる（再開で失敗回数とエラーをリセット）。自動停止後に OFF を送っても失敗回数・自動停止・理由は消さない（OFF への変更では診断の手がかりを残し、ON に戻すときだけリセット）。詳細監査ログが ON のギルドでは、最初の失敗と自動停止を `counter_error` として記録する。
- **オンライン数**: キャッシュ（`approximate_presence_count`）に無ければ、オンラインのカウンターがあるギルドで `fetch_guild(with_counts=True)` を 1 回だけ呼ぶ。取得できなければ 0 人と表示せず失敗として記録する。
- **送信・返信**: すべて `allowed_mentions=discord.AllowedMentions.none()`。利用者由来の文字列（エラー・テンプレート）は `_safe_text`（エスケープ）と長さ制限を通す。
- **管理操作の記録**: 追加・削除・ON/OFF・変更は、詳細監査ログが ON のギルドで `counter_admin_action` に記録する（Web は `dashboard_audit_logs` にも残す）。
- **Web との関係**: `web/routes/counters.py`（`/guilds/{id}/counters`）が同じ `services/counters` を使う。Bot 起動中のチャンネル確認は `main.web_action` の `counters.check_channel` がこの Cog の `web_channel_problem()` を呼ぶ。現在値プレビューは `bridge_snapshot` の `counter_stats`（`cogs/ui.counter_stats_snapshot()`）を使う。

## cogs/invites.py — 招待トラッカー

- **機能概要**: 誰の招待コードで誰が参加したかを記録し、招待者ランキング・Fake・退出を集計する。ギルドごとの明示 opt-in（**既定 OFF**）で、OFF のギルドでは `guild.invites()` を呼ばず DB にも保存しない。
- **ロード方法**: 常時ロード。永続 View（`InvitesResetView`・`invites:reset:confirm` / `invites:reset:cancel`）を `cog_load()` で `bot.add_view()` に登録する。`on_ready` で ON のギルドだけ招待キャッシュを用意する（OFF のギルドは触らない）。
- **依存**: `services/invites`・`services/view_state`（リセットの確認）・`services/logging`（管理操作の監査記録）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `.!invites`（引数なし） | ハイブリッド（引数なしは `.!` のみ。スラッシュは `status` を使う） | `manage_guild` | 設定と集計（記録件数・帰属の内訳・在籍/退出/Fake・新規アカウントの参考）を表示 | なし |
| `/invites status` | ハイブリッド | `manage_guild` | 設定と集計を表示 | なし |
| `/invites toggle` | ハイブリッド | `manage_guild` | ON/OFF を切替（`state` 省略で反転）。ON にすると現在の招待一覧でキャッシュを用意する（用意できなければ警告し、次の参加は unknown） | `state`（任意・on/off） |
| `/invites settings` | ハイブリッド | `manage_guild` | 設定を表示・変更（ログ通知チャンネル・Fake 判定日数 1〜30 日・新規アカウント 0〜90 日。0 で無効） | `log_channel`（任意・非公開テキスト）`clear_log_channel`（任意・解除）`fake_days`（任意）`new_account_days`（任意） |
| `/invites who` | ハイブリッド | 全員 | 指定したメンバーの最新の参加記録（招待コード・招待者・判定の理由・参加日時・状態）を表示 | `member`（必須） |
| `/invites leaderboard` | ハイブリッド | 全員 | 招待者ランキング（在籍が多い順・上位 10 人。在籍・合計・退出・Fake・新規アカウント） | なし |
| `/invites reset` | ハイブリッド | `manage_guild` | 招待履歴（参加記録）をリセットする確認を出す。確認 Button を押すまで削除しない（二重押し防止・`view_states` に pending を保存）。招待キャッシュと設定は残す | なし |

### 永続 View

| View | custom_id | 説明 |
| --- | --- | --- |
| `InvitesResetView` | `invites:reset:confirm` / `invites:reset:cancel` | 履歴リセットの確認。押下のたびに `manage_guild` を再検証し、`view_state.claim()` で 1 回だけ実行する。 |

### 備考

- **既定 OFF と軽量動作**: OFF のギルドでは `on_member_join` / `on_member_remove` / `on_invite_create` / `on_invite_delete` / `on_ready` のどれも招待一覧の取得・DB 保存をしない。`on_ready` は ON のギルドだけを対象にする。
- **キャッシュの更新と直列化**: 有効化時（コマンドは `refresh_cache()`、Web は `main.web_action` の `invites.refresh_cache`）・`on_ready`・`on_guild_join`・`on_invite_create`・`on_invite_delete` でキャッシュする。参加・退出・キャッシュ更新は**ギルド単位のロック**で直列化し、古い一覧でキャッシュの `uses` を戻さない（`replace_cache` は残っているコードの `uses` を `max(いまの値, 新しい値)` にする）。参加時は最新の `guild.invites()` を取得して `uses` を比べ、キャッシュを最新の一覧で置き換える。バニティ URL は `guild.vanity_invite()` を別途取得して一覧に足す（取れなければ推測しない）。
- **帰属は推測しない（フェイルセーフ）**: `manage_guild` 権限不足（`no_manage_guild`）・HTTP 429（`rate_limited`）・その他の取得失敗（`fetch_failed`）は招待一覧を取得せず `unknown` として記録し、キャッシュも消さない。キャッシュが空（`cache_miss`）・複数の招待で使用数が増えた（`ambiguous`）・どれも増えていない（`no_delta`）・一時招待などが消えた（`invite_gone`）・招待者不明（`inviter_unknown`）も `unknown`。バニティ URL の使用数が増えたときだけ招待者なしの `vanity` として記録する。キャッシュに無い新しい招待は候補にしない。
- **退出と Fake**: `on_member_remove` で直近の在籍記録（`state='regular'`）を 1 件だけ更新する。参加から `fake_days` 日未満なら `fake`、それ以外は `left`。壊れた参加時刻は `left` として扱う（勝手に Fake と決めつけない）。Bot は記録しない。**参加の記録より先に退出イベントが届いた場合**（招待一覧の取得中に退出した等）は、メンバーごとに 120 秒間だけ覚えておき、参加の記録後に退出として反映する（在籍のまま残さない）。在籍中の同じメンバーの参加イベントが重複しても新しい行を作らない（部分索引 `idx_invite_uses_active` でも 1 人 1 件に保つ）。
- **基準を信用しない印（`baseline_untrusted`）**: 取得に失敗した参加・OFF→ON の切替のあとは、たまった使用数の増分を次の参加に帰属させず、取得できた一覧で基準を作り直す（`baseline_reset`／キャッシュが空なら `cache_miss`）。
- **新規アカウントの参考指標**: アカウント作成から `new_account_days` 未満の参加を `new_account=1` として別に数える（0 で無効）。ランキングの合否には使わない。
- **ログ通知**: `log_channel_id` が設定されているときだけ、参加・退出を Embed で送る。宛先はテキストチャンネルで、送信の直前に `fetch_private_log_channel()` で Discord から取り直して `private_log_channel_problem()`（`@everyone` が閲覧できない非公開チャンネル・Bot の送信/埋め込み権限）を確認する（キャッシュの古い権限で公開チャンネルに送らない）。取得できない・公開・権限不足・送信エラーはログに出さず記録を残す。送信はすべて `AllowedMentions.none()`、利用者由来の文字列は `_safe_text()`（エスケープ）を通す。
- **Web との関係**: `web/routes/invites.py`（`/guilds/{id}/invites`）が同じ `services/invites` を使う。Bot 起動中のログ通知チャンネルの確認は `main.web_action` の `channel.check_private`、有効化時のキャッシュ準備は `invites.refresh_cache` を呼ぶ。Web からの履歴リセットは `services/invites.reset_history()`。

## cogs/antiraid/ — 荒らし対策

- **機能概要**: Heat 式アンチスパム（連投・類似文・大量メンション・絵文字過多・招待/リンク。末尾ソルトを除いた核の類似と、複数人の分散スパム＝クロスユーザー連投を含む）、JoinGate（新規アカウント・アイコン未設定・不審名）、`/panic` 緊急ロックダウン（opt-in で Discord 純正 Incident Actions の招待の一時停止・DM 制限も連携）、Anti-Nuke（監査ログ検知→権限剥奪→オーナー DM。追加トリガーとして Webhook 作成・削除 / Prune / 危険なロール権限の付与 / 招待削除 / サーバー設定変更を既定は検知＋通知のみで扱う）、不正な Bot 追加と外部 Bot・Webhook 投稿の監視（`anti_bot_add_enabled` / `bot_webhook_guard_enabled`・既定 OFF）。
- **NGワードフィルタ**: ギルド単位の opt-in（既定 OFF）で、単語・フレーズ・正規表現に一致する投稿を検知する（単語は `services/ngword.py`、コマンドとメッセージ判定は `filter.py`）。
- **ロード方法**: 常時ロード。拡張名は従来どおり `cogs.antiraid`（パッケージの `cogs/antiraid/__init__.py` が `setup(bot)` を提供し、`cog.py` の `AntiRaid` Cog を登録する）。`cog_load()` で確認 View を `bot.add_view()` に登録し、実行中のまま残った確認を `interrupted` へ移す。
- **依存**: `services/heat`・`services/antispam`・`services/ngword`・`services/ngword_automod`・`services/raid`・`services/antinuke`・`services/bot_guard`・`services/detections`・`services/lockdown`・`services/slowmode`・`services/view_state`・`services/moderation`・`services/guild_settings`・`services/tuning`・`services/logging`（`ngword_admin_action` / `ngword_detection` / `antiraid_antinuke_settings` / `antinuke_detection`）。

### モジュール構成（機能境界ごとの分割）

| ファイル | 役割 |
| --- | --- |
| `cogs/antiraid/__init__.py` | 拡張のエントリポイント（`setup(bot)`）と、従来 `cogs.antiraid` から参照していた名前の再輸出（既存の import・テストとの互換） |
| `cogs/antiraid/cog.py` | `AntiRaid` Cog 本体（状態の初期化・永続 View の登録・定期タスクの開始と解除） |
| `cogs/antiraid/base.py` | Mixin が共有する状態属性と、Mixin 間で呼び合うメソッドの型宣言（実行時は宣言のみ） |
| `cogs/antiraid/constants.py` | Heat の段階ラベル・監視処置の表示名・監査ログの操作マップ（`_AUDIT_ACTIONS` / `_EXTRA_AUDIT_ACTIONS`）・`/antibot` の案内文 |
| `cogs/antiraid/helpers.py` | 共通ヘルパー（単調時計・payload の読み取り・メッセージ判定・ID 解析） |
| `cogs/antiraid/embeds.py` | 通知 Embed ビルダー（個人検知・AI 検知・分散スパム・`/antibot status`・NGワード検知/状態/一覧/テスト・Discord AutoMod 同期の状態/結果） |
| `cogs/antiraid/views_release.py` | 検知ログの「誤検知として解除」永続 View |
| `cogs/antiraid/panic.py` | 緊急ロックダウン（`/panic`・`/panic incident`・確認/解除パネル・権限の復元・解除処理・Incident Actions（招待の一時停止・DM 制限）の適用/解除） |
| `cogs/antiraid/slowmode_restore.py` | 一時スローモードの自動復元タスクと履歴の掃除 |
| `cogs/antiraid/notifications.py` | 共通通知（検知ログの送信・処罰内容の DM・招待コードの取得） |
| `cogs/antiraid/bot_add_guard.py` | 不正な Bot 追加の監視（実行者特定・許可判定・Bot 停止と実行者への処置） |
| `cogs/antiraid/webhook_guard.py` | 外部 Bot・Webhook の投稿監視（強いシグナル・削除・編集の追跡） |
| `cogs/antiraid/actions.py` | 段階的処置（警告・タイムアウト・隔離・キック・BAN）と隔離ロールの付与 |
| `cogs/antiraid/ai_review.py` | AI モデレーション（Jev AI）による補助判定と帯に応じた処置 |
| `cogs/antiraid/spam.py` | アンチスパム（個人単位の Heat 検知・分散スパム検知・AI への委譲） |
| `cogs/antiraid/filter.py` | NGワードフィルタ（`/filter` のコマンドと、メッセージ受信時の判定 `_ngword_review`・検知記録・監査・通知） |
| `cogs/antiraid/automod.py` | NGワードの Discord 純正 AutoMod 同期（`automod_sync` / `automod_remove` / `automod_autosync_after_change`）。Bot が作成した専用ルールだけを編集・削除し、手動ルールには触れない。権限確認（`manage_guild`）・HTTP/Forbidden のフェイルセーフ・結果の記録を担当 |
| `cogs/antiraid/join_guard.py` | アンチレイド（参加急増・JoinGate の判定と処置） |
| `cogs/antiraid/anti_nuke.py` | Anti-Nuke（監査ログの危険操作の検知・ロール剥離・タイムアウト。追加トリガーの分類と誤爆防止、既定は検知＋通知のみ） |
| `cogs/antiraid/commands.py` | `/antibot`・`/antinuke`・`/antiraid status` のハイブリッドコマンド |

- 機能ごとの処理は `*Mixin` クラス（`spam.py` の `AntispamMixin`・`commands.py` の `CommandsMixin` など）に分け、`cog.py` の `AntiRaid` が継承して 1 つの Cog にまとめる。コマンド名・`custom_id`・公開シンボルは分割前と変えていない（`from cogs.antiraid import ...` は `__init__.py` の再輸出でそのまま動く）。
- 機能モジュールは `base.py` の `AntiRaidBase`（共有する状態属性と相互呼び出しの型宣言）を継承する。依存は `base` / `constants` / `helpers` → `embeds` → `views_release` / `panic` / `actions` / `ai_review` / `spam` などの機能モジュール → `cog.py` → `__init__.py` の一方向（`webhook_guard.py` だけ `bot_add_guard.py` の `BotGuardMixin` を継承）。`views_release.py` は Cog の依存を `ReleaseViewCog` Protocol で受けるので `cog.py` との循環 import は無い。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/panic on` | ハイブリッド | `manage_guild`＋Bot `manage_channels` | 確認 Button を出し、承認後に全テキストチャンネルで `@everyone` の送信を停止。ギルドが opt-in していればアクションも設定 | なし |
| `/panic off` | ハイブリッド | `manage_guild`＋Bot `manage_channels` | ロックダウンを解除して権限を復元し、Moriq が設定した招待停止・DM 制限も解除 | なし |
| `/panic incident [action] [value]` | ハイブリッド | `manage_guild` | パニック時の招待一時停止・DM 制限（Discord 純正 Incident Actions）の設定・状態確認・手動解除（`status` / `on` / `off` / `hours <1〜24>` / `clear`） | `action`・`value`（`hours` のときは 1〜24 時間。最大 24 時間にクランプ） |
| `/antiraid status` | ハイブリッド | 管理者/Mod ロール or `manage_guild`/`administrator` | 設定・最近の検知・発動中の一時スローモード・Anti-Nuke 追加トリガーの状態を表示 | なし |
| `/antinuke [action]` | ハイブリッド | `status` は管理者/Mod ロール以上、変更は `administrator` | Anti-Nuke 追加トリガーの状態表示と切替（`status` / `detect_on` / `detect_off` / `punish_on` / `punish_off`） | `action`（省略時は `status`） |
| `/antibot [action] [value]` | ハイブリッド | `status` は管理者/Mod ロール以上、変更は `administrator` | 不正な Bot 追加・外部 Bot/Webhook 監視の状態表示と切替（`on` `off` `webhook_on` `webhook_off` `autodelete_on` `autodelete_off` `allowbot` `unallowbot` `allowwebhook` `unallowwebhook` `exempt` `unexempt`） | `action`・`value`（Bot ID・Webhook ID・`#チャンネル`） |
| `/filter` | ハイブリッド | 管理者/Mod ロール以上 | NGワードフィルタの設定・登録数を表示（引数なしの案内） | なし |
| `/filter status` | ハイブリッド | 管理者/Mod ロール以上 | 状態・処置・ドライラン・登録数・除外ロール/チャンネルを表示 | なし |
| `/filter list` | ハイブリッド | 管理者/Mod ロール以上 | 登録した単語・フレーズ・正規表現の一覧（各 20 件まで。スラッシュは実行者だけに表示） | なし |
| `/filter test` | ハイブリッド | 管理者/Mod ロール以上 | 入力した文章の判定プレビュー（一致した登録・正規化した本文・この設定での動作を表示。実行者だけに表示し、入力は保存しない） | `text`（1000 文字まで） |
| `/filter toggle` | ハイブリッド | 管理者/Mod ロール以上＋`manage_guild` | ON/OFF の切替 | `state`（`on` / `off`・省略で切替） |
| `/filter action` | ハイブリッド | 管理者/Mod ロール以上＋`manage_guild` | 一致したときの処置を設定 | `action`（`delete` 削除のみ / `heat` 削除＋Heat加算 / `warn` 削除＋警告） |
| `/filter add` | ハイブリッド | 管理者/Mod ロール以上＋`manage_guild` | 単語・フレーズ（または正規表現）を追加（プレフィックスでも空白を含むフレーズを 1 語として受け取る） | `word`（1 語 100 文字まで）・`regex`（True なら正規表現） |
| `/filter remove` | ハイブリッド | 管理者/Mod ロール以上＋`manage_guild` | 単語・フレーズ・正規表現を削除（表記ゆれは正規化して照合） | `word` |
| `/filter exclude` | ハイブリッド | 管理者/Mod ロール以上＋`manage_guild` | 除外ロール・除外チャンネルの追加/解除（省略時は現在の状態を表示） | `role`・`channel`・`state`（`on` / `off`・省略で切替） |
| `/filter automod` | ハイブリッド | 管理者/Mod ロール以上 | Discord AutoMod 同期の状態を表示（引数なしの案内。サブコマンドは `status` / `sync` / `toggle` / `remove`） | なし |
| `/filter automod status` | ハイブリッド | 管理者/Mod ロール以上 | 自動同期の ON/OFF・管理ルール ID・同期済み/スキップ件数・最終同期・スキップ理由・最後のエラーを表示 | なし |
| `/filter automod sync` | ハイブリッド | 管理者/Mod ロール以上＋`manage_guild` | NGワードの単語・フレーズを Discord AutoMod（KEYWORD ルール）へ今すぐ同期（正規表現・上限超過はスキップとして件数を表示。手動ルールには触れない） | なし |
| `/filter automod toggle` | ハイブリッド | 管理者/Mod ロール以上＋`manage_guild` | NGワード変更時の自動同期を ON/OFF（ON にすると直ちに 1 回同期。OFF でも管理ルールは残す） | `state`（`on` / `off`・省略で切替） |
| `/filter automod remove` | ハイブリッド | 管理者/Mod ロール以上＋`manage_guild` | Moriq が作成した Discord AutoMod の管理ルールだけを削除（手動ルールには触れない） | なし |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `antiraid:alert:release` | Button | `message.id` → `view_states`（kind `detection_alert`） | 誤検知として解除（先に解除と Heat リセットを確定し、Discord 側のタイムアウト・隔離解除は冪等に実行。失敗した処置はボタンを残して再試行できる。Web ダッシュボードで先に解除済みでも DB の解除記録を確かめて続行し payload に `released: true` を残す。その人により新しい**処置を伴う**検知があるときは、その検知のタイムアウト・隔離を誤って消さないよう処置は解除せず手動確認を案内する） |
| `antiraid:panic:confirm` | Button | `message.id` → `view_states`（kind `panic_confirm`） | 確認後に緊急ロックダウンを開始（復旧情報を先に永続化）。元の権限の取得からロック完了まで `lockdown.guild_lock()` で解除と排他 |
| `antiraid:panic:abort` | Button | `message.id` → `view_states`（kind `panic_confirm`） | 緊急ロックダウンを中止 |
| `antiraid:panic:off` | Button | `message.id` → `view_states`（kind `panic_panel`）＋`lockdowns` | 緊急ロックダウンを解除（失敗したチャンネルは再試行用に保持。解除はギルド単位で排他し、開始時刻の世代が一致する行だけを更新） |

### 備考

- ドライラン中は検知・スコア計算・記録のみ行い、実際の処罰（削除・タイムアウト・隔離・Kick・BAN・権限剥奪）は行わない。
- **管理系設定コマンドの返信は実行者だけに**: `/antibot`・`/antinuke` の設定変更（管理者のみ。権限不足や使い方のエラーを含む）は、スラッシュ実行では `ephemeral=True` で保留し、`followup.send(..., ephemeral=True)` で返す。状態表示（`status`）は従来どおり `personal_reply`（`ephemeral_public_commands` に従う）、プレフィックス `.!` 実行はチャンネルに表示される。
- Anti-Nuke は検知時にオーナーへ DM（失敗時はログチャンネル）で通知する。従来の検知対象はチャンネル/ロールの削除・大量作成、BAN/Kick、メンバー/既存ロールへの管理者権限付与。他の Bot も除外せず検知する（自分自身のみ除外）。通知は実際の処置結果（成功・部分成功・失敗）を表示する。
- **Anti-Nuke 追加トリガー（Step 2-⑩）**: 監査ログから次を検知する（`services/antinuke.py` の `EXTRA_THRESHOLDS`・日本語の `ACTION_LABELS`）。
  - `webhook_create` / `webhook_delete`（3 回 / 10 秒）、`member_prune`（1 回）、`role_perm_grant`（既存ロールへの危険権限（`manage_guild` / `manage_roles` / `manage_channels` / `manage_webhooks` / `ban_members` / `kick_members` / `moderate_members` / `manage_threads` / `mention_everyone`）の新規付与。1 回）、`invite_delete`（5 回 / 10 秒）、`guild_update`（サーバー名・アイコン・バナー・スプラッシュ・バニティ URL の変更。1 回）。`administrator` の新規付与は従来どおり `admin_grant`（処罰対象）として扱う。
  - **既定は「検知＋アラート通知のみ」**（`antinuke_extra_detection_enabled` 既定 ON・`antinuke_extra_punish_enabled` 既定 OFF）。自動処罰（実行者の危険ロール剥奪＋タイムアウト）は opt-in かつドライラン OFF のときだけ行う。お試し監視（ドライラン）中は `action=dry_run`、検知のみは `action=alert_only` として記録する。
  - **誤爆防止**: サーバー所有者・Bot 自身・除外ロール・正規の管理者（`administrator`・管理者/Mod ロール）は追加トリガーの検知の対象にしない（`antinuke.is_trusted_actor()`）。`manage_guild` だけでは信頼に数えない（`guild_update` / `member_prune` / `invite_delete` / `role_perm_grant` は `manage_guild` / `manage_roles` を持つ実行者が行う操作で、信頼に数えると検知が動かないため）。`manage_guild` だけの実行者は検知・通知するが、opt-in でも自動処罰の対象にしない（`alert_only`。`antinuke.can_punish_extra_actor()`）。従来トリガーの扱いは変えない（管理者も対象のまま）。
  - 検知時は `detections`（`rule=antinuke:<action>`・`heat` に回数）と、オーナー DM・非公開ログチャンネルの Embed に**実行者・種別・回数・しきい値・対象**（`role_perm_grant` は新たに付与された危険権限をすべて）を残す。詳細監査ログが ON のギルドでは `audit_log_events` に `antinuke_detection`（実行者・`trigger` / `count` / `threshold` / `target` / `permissions` / `result`）を記録する。
  - 設定は `/antinuke status | detect_on | detect_off | punish_on | punish_off`（変更は `administrator`）と Web の `/guilds/{id}/antiraid`（`POST /antiraid/antinuke-settings`、CSRF・`administrator`・`revision` 必須（古いフォームは `RevisionConflict` で拒否）・変更があるときだけ監査ログ）から行う。
- 自動処置が成功した場合は `punishments` へ履歴を残す。初回違反で BAN まで飛ばず、手前の段階の実績がある場合だけ BAN する。
- **緊急ロックダウンの Incident Actions（SPEC 9.25）**: ギルド単位の opt-in（`guild_settings.panic_incident_actions_enabled`・既定 OFF）と期限（`panic_incident_actions_hours`・1〜24 時間・既定 24 時間）を設定したギルドでは、緊急ロックダウンの開始時に `guild.edit(invites_disabled_until=..., dms_disabled_until=...)` で招待を一時停止しメンバーへの DM を制限する（最大 24 時間にクランプ）。開始時にすでに一時停止・DM 制限中の項目は Moriq の管理にせず、新しく設定した項目だけを `lockdowns.incident_actions` に記録する。解除時は**Moriq が設定した項目だけ**を戻すため、解除の前に `bot.fetch_guild()` で Discord API から読み直した最新の `Guild.invites_paused_until` / `Guild.dms_paused_until` と記録の `until` を照合（1 秒以内の丸め差は許容）し、一致する項目だけを `None` にする（取得できないときは解除せず `pending` を残す）。外部で期限を変更・延長・解除されていた項目は `skipped` に記録して保護を外さず、応答と監査ログに「外部で変更/解除されていたため未解除（スキップ）」と明記する。期限切れの項目は Discord 側で自動解除済みとして記録だけ閉じる。権限不足（`Forbidden`）や HTTP エラーでもチャンネルのロック・解除は止めず、警告ログと応答に失敗理由を明記する（一部の項目だけ失敗したときは、失敗した項目と既存の保護に触れていない旨を分けて書く）。解除で戻せなかった項目は残して再試行でき、チャンネルは戻せて Incident Actions だけ残った場合もロックダウンを有効なまま保持する。詳しい操作は `panic.py` の `_apply_panic_incident_actions()` / `_clear_incident_actions()` / `_clear_incident_actions_for_guild()`。
- **処罰時は対象メンバーへ DM 通知する**（`TIMEOUT` / `QUARANTINE` / `KICK` / `BAN`、ドライラン時は送らない）。DM には「サーバー名・処置内容・検知項目・理由・スタッフへの連絡先」を入れ、Kick / BAN は追放前に送る。DM 拒否（`discord.Forbidden`）や `HTTPException` は握りつぶして処置を続行する（「理由も分からず黙って処罰された」という Wick / Auttaja の不満を潰す）。
- 自サーバーの招待リンクはスパム判定から除外する（招待コードは 5 分キャッシュ）。
- **不正な Bot 追加**: `anti_bot_add_enabled` が ON のギルドで、許可リスト（`allowed_bot_ids`）外の Bot が参加したときだけ動く。監査ログ `bot_add` を少し待ってから読み、対象 ID と時刻（2 分以内）が一致する 1 件だけで実行者を特定する。実行者がオーナー・`administrator`/`manage_guild`・管理者/Mod ロール・除外ロールなら正規として通す。許可外なら Bot をキックし、実行者をタイムアウトして管理ログへ通知する（同じ Bot の再追加は BAN、実行者の危険権限ロールは Bot より下位のものだけ剥離）。実行者を特定できなければ Bot だけを止め、推測で誰かを処罰しない。階層・権限が足りないときも処置せず通知だけにする。ドライラン中は何も実行せずログだけ残す。
- **外部 Bot・Webhook の投稿**: `bot_webhook_guard_enabled` が ON で、除外チャンネル（`bot_guard_exempt_channel_ids`。スレッドは親も照合）でなく、許可リスト（`allowed_webhook_ids` / `allowed_bot_ids`）外の投稿だけを対象にする。消すのは招待リンク・`@everyone`/`@here`・大量メンションの強いシグナルがある投稿だけで、通常のシステム通知や GitHub 連携の投稿は消さない。Webhook 本体の削除は「許可リスト外・同じ Webhook が 2 回以上の違反・`webhook_auto_delete_enabled` が ON」の 3 条件が揃ったときだけ行う。編集（`on_raw_message_edit`。キャッシュ外の投稿・スレッドも含む）でも同じ判定を行い、同じメッセージは違反として 1 回だけ数える。監視していないギルドでは取得せず、履歴閲覧権限が無いチャンネルでも payload が完全なら部分メッセージで削除する。
- 隔離は隔離ロールの付与だけでなく、各テキストチャンネルに当該ロールの拒否上書きを設定する。
- 連投・類似文の判定履歴はプロセス内メモリで保持する（永続 View の状態ではない）。チャンネル単位の履歴（直近 12 秒・最大 50 件）も同じくメモリで、120 秒使われなかったチャンネルは復元タスクのついでに捨てる。
- **ソルト（末尾ランダム文字列）対策**: 本文全体が 0.9 未満でも、末尾の乱数・識別子を除いた核が一致・類似していれば類似文として扱う。短文（核が 10 文字未満）は核比較を行わないため、`おはよう 1` / `おはよう 2` のような挨拶は誤検知しない。両方の投稿からソルトを除けた場合だけ、核 4 文字以上でも同じ文の使い回しとみなす。
- **分散スパム（クロスユーザー連投）**: チャンネル単位の履歴から、10 秒前後（既定 12 秒）に別ユーザーが「核の類似」又は「同じ 1 つの外部リンク（自サーバーの招待を除く）」でつながったときだけ検知する。人数は類似文・他サーバーの招待が 3 人以上、通常の URL は 4 人以上（イベント中に同じ動画リンクを貼るのを誤検知しない）。別々のリンクは足し合わせない。短い同一文（3 人が同じ「草」「おはよう」）は会話として扱い、検知しない。**件数だけでは発火させない**。Heat（`cross_spam` 6.0）は**クラスタに一致した投稿者だけ**に付け、同じ時間帯に普通に会話していた人には付けない。個人単位の処置を確定させた後に加算するので、クラスタの Heat が同じ投稿の処置段階を押し上げることはない。個人単位の判定がまだ終わっていない投稿者への加算は、その判定が終わるまで後回しにする（`_pending_local` を件数で持ち、履歴に載せる前に立て、**個人単位の判定が終わった時点**で解除。通知・スローモード・AI 判定などの後続処理は待たせない。後回し分は `_deferred_cross` に積み、最後の判定が終わった時点で加算）。通知には「加算待ち」として後回しにした人を別に表示し、クールダウン中の人は数えない。同じ顔ぶれ・同じ人への加算は 60 秒間繰り返さない。招待一覧を取得できなかったときは招待での加点をしない。分散スパムでは自動の削除・タイムアウト等は行わず、通知と一時スローモードまで（個人単位の処置は通常の検知に任せる）。
- 外部 Bot・Webhook の監視でも、招待一覧を取得できなかった間は招待を理由に削除せず、警告ログで「招待検知が一時的に無効」であることを知らせる（黙って監視が弱くならないように）。
- **一時スローモード**: 検知したチャンネルの元の秒数と実際に設定した秒数を `channel_guards` に保存し、既定 10 秒へ変更、5 分後に元の秒数へ自動復元する（30 秒周期のタスク。`cog_load()` でも開始するので reload 後も止まらない。再起動後も復元できる）。同じチャンネルでは 10 分間再発動しない。ドライラン中は変更せずログのみ、`channel.permissions_for(me).manage_channels` がない・テキストチャンネル以外・設定に失敗した場合は通知のみにフォールバックする。すでに 10 秒以上に設定されているチャンネルは触らない。復元の判断は `fetch_channel` で取得した最新値で行い（キャッシュは編集直後・再接続で古いことがある）、モデレーターが後から変えた値は上書きしない。取得・編集に失敗したときは記録を残して再試行し、24 時間たっても戻せない場合だけ諦める。チャンネル履歴は待ち合わせの前に記録し、その時点の写しを分散スパム判定に渡す（後から届いた投稿を先に処理しても時間窓がずれず、履歴が押し出されても取りこぼさない）。復元の取得・編集は通信エラー（`OSError`）もガード単位で扱い、他のチャンネルの復元を止めない。
- 分散スパムの通知は View なし（解除ボタンなし）で送る。Heat は投稿者ごとに加算しているため、誤検知の解除は Web ダッシュボードの検知履歴から 1 件ずつ行う。
- **NGワードフィルタ（SPEC 9.28）**: ギルド単位の opt-in（既定 OFF）。メッセージ受信時と編集時（`on_message_edit`。無害な投稿にあとから書き足すすり抜け対策。除外ロール・管理者/Mod・Bot/Webhook は対象外）に `_ngword_review()` が `services/ngword.py` で照合する。フィルタが OFF・除外対象・一致なしなら通常のアンチスパム・AI 判定へ進む。全体ドライラン中と削除のみ（`delete`）のときは、一致しても投稿を履歴・時間窓に残して通常のスパム判定へ続ける（スパムシグナルがあれば Heat 加算される）。`heat`・`warn` の実処置をしたときだけ、同じ投稿で処置を重ねないようスパム判定を打ち切る（履歴・時間窓には残す）。一致した投稿は、設定した処置（`delete` 削除のみ / `heat` 削除＋Heat加算 / `warn` 削除＋警告）で処理する。全体ドライラン（`guild_settings.dry_run`）中は削除・Heat加算・警告をせず、検知の記録（`detections` のルール `ngword`・`action=log_only`・`dry_run=1`）と通知だけを行う。`heat` は `tuning.HEAT_WEIGHTS` の `ngword`（既定 3.0）を加算し、既存の安全策（初回 BAN の禁止・隔離ロールなしならタイムアウトまで）を通す。一致した投稿は Heat が削除しきい値未満でも削除する。**生メッセージ本文は保存しない**（検知ログの Embed には一致した登録語だけを出し、詳細監査ログ `ngword_detection` には一致したワード・種類・処置・ドライランの有無・Heat だけを残す）。同じ人の連続一致では 30 秒間、検知ログチャンネルへの通知を抑える（記録は毎回残す）。除外: 管理者/Mod ロール（`member_is_moderator`）・荒らし対策の除外ロール（`exempt_role_ids`）・Bot/Webhook・フィルタの除外ロール・除外チャンネル（スレッドは親チャンネルも照合）。判定の対象外: コードブロック（閉じられていないものは末尾まで）・カスタム絵文字・メンション。インラインコードは逆引用符でのすり抜けを防ぐため判定する。設定変更は詳細監査ログ `ngword_admin_action`（Web は `dashboard_audit_logs` の `filter.update` / `filter.words_add` / `filter.regex_add` / `filter.entry_remove` にも記録）。通知は検知ログチャンネル（非公開のみ・`private_log_channel_problem`）へ既存の検知ログ（誤検知解除 Button 付き）で送る。
- **NGワードの Discord 純正 AutoMod 同期（SPEC 9.32）**: 9.28 の拡張（Step 2-⑥）。ギルド単位の opt-in（既定 OFF）で、`ngword_entries` の単語・フレーズのうち KEYWORD ルールに載せられるものだけを、Bot が作成した専用ルール（管理タグ `Moriq NGワード（自動同期）`・保存 ID・作成者 = Bot 自身）へ同期する。保存 ID のルールが管理タグ・作成者と一致しなければエラーにして触れず、管理者が手動で作成した既存の AutoMod ルールには一切触れない（読み取りのみ）。ASCII 英数字と半角スペースだけの語は単語単位、それ以外は `*語*` の部分一致に変換し（日本語は Moriq の照合キー＝正規化後の語句。崩し書きの変種は Moriq 側の判定でのみ捕捉することを補足に明記）、正規表現・`*`/`\` を含む語・60 文字超・1 ルールあたり 1000 語の上限超過・重複はスキップ理由ごとに件数と例を記録する（勝手に切り詰めない）。KEYWORD ルールは 6 個まで。除外ロール 20 件・除外チャンネル 50 件を超える場合は切り詰めて有効化せず同期を失敗にする。アクションはブロック文＋非公開の検知ログチャンネルがあるときだけアラート通知。ルールの有効/無効は NGワードフィルタの ON/OFF と全体ドライランに合わせ（ドライラン ON の間は無効）、同期できる語が 0 件なら自分の管理ルールだけ削除する。削除時に Discord 上へ管理ルールが無ければ保存状態（ルール ID・件数）を片付ける。`manage_guild` 不足・HTTP/429 エラー・ルール上限は NGワード本体を変えずに理由を `last_error` に残して安全に失敗する。自動同期が ON のときは、単語の追加・削除・除外の変更・フィルタの ON/OFF の後に同期し（コマンドの応答に結果の一行を添える。Discord の REST 呼び出しで 3 秒を超えないよう先に defer する）、ON にしたときは直ちに 1 回同期する。全体ドライラン・ログチャンネル・管理者/除外ロールの変更（`/setup` と Web の管理設定）でも同期し直す。コマンドは `/filter automod status|sync|toggle|remove`（`cogs/antiraid/automod.py`）、Web は `/guilds/{id}/filter` の「🤖 Discord AutoMod 同期」カード（`main.web_action` の `ngword.automod_sync` / `ngword.automod_remove` 経由で同じ Cog の処理を呼ぶ）。

## cogs/radar.py — サーバー防衛レーダー

- **機能概要**: 新規参加者のリスクシグナル（アカウント年齢・プロフィール未設定・同時参加/参加急増・認証の失敗・このサーバーでの過去の処分）を根拠付きで集約し、0〜100 のスコアと確信度バンド（低 / 中 / 高）ごとの動作を決める。第 2 弾（opt-in 共有ネットワーク）の Phase A（DB・採点）・Phase B（Web / Discord UI・DM 異議申立てボタン）・Phase C（直近 14 日のトライアル検証集計）まで統合済み。
- **ロード方法**: 常時ロード。`cog_load()` で `RadarPanelView` / `RadarQueueView` / `RadarAppealDMView` を `bot.add_view()` に登録する（`timeout=None` ＋固定 `custom_id`。異議申立ては処置 DM の `moriq:radar:appeal` ボタンから対象者ご本人のみ送信可）。定期タスクは持たない。
- **依存**: `services/defense_radar`（設定・採点・インシデント・シミュレーション・監査）・`services/defense_radar_network`（第 2 弾 opt-in 共有ネットワーク・異議申立て・トライアル集計）・`services/guild_settings`（隔離ロール・管理者/Mod ロール・dry-run の保護判定）・`services/lockdown`（ロックダウン中の優先順位）・`services/verify`（認証待ちの優先順位・認証の失敗回数）。
- **安全側の原則**: 既定は `enabled = false`（明示 opt-in）・`shadow_mode = true`。シャドウ運用では記録・要確認キューの表示・フィードバック（「問題なし」/「正しかった」）だけを行い、自動処置をしない。第 1 弾は**自動キック / 自動 BAN を提供しない**（必要なら Mod が Discord から手動で行う）。
- **優先順位と二重処罰防止**: `antiraid` ロックダウン ＞ `verify` ＞ 防衛レーダー ＞ 警告エスカレーション。上の 2 つが動いている間は証拠の追記だけ。同一ユーザー・同一時間窓は `UNIQUE (guild_id, user_id, window_key)` で 1 件のインシデントに集約し、隔離 / タイムアウト中は時間を積み増さず証拠だけ追記する。キック / BAN は実行しない（`action_plan()` が動作を決め、Cog は隔離ロール付与とタイムアウトだけを行う）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/radar`（引数なし） | ハイブリッド | `manage_guild` or 管理者 | 設定パネル（状態・プリセット・バンド・キュー件数・優先順位）を表示 | なし |
| `/radar panel` | ハイブリッド | `manage_guild` or 管理者 | 設定パネルを表示（`/radar` と同じ） | なし |
| `/radar status` | ハイブリッド | `manage_guild` or 管理者 | 設定と最近のインシデント 5 件を表示 | なし |
| `/radar queue` | ハイブリッド | `manage_guild` or 管理者 | 要確認キュー（未対応・最大 10 件）と根拠を表示 | なし |
| `/radar preset` | ハイブリッド | `manage_guild` or 管理者 | プリセットを切り替える（`loose` / `standard` / `strict`） | `preset` |
| `/radar shadow` | ハイブリッド | `manage_guild` or 管理者 | シャドウ運用（自動処置なし）を ON / OFF | `state`（`on` / `off`） |
| `/radar band` | ハイブリッド | `manage_guild` or 管理者 | バンド（低 / 中 / 高）のしきい値・動作・時間・自動解除・Mod 承認・有効/無効を変更（`preset` は `custom` になる） | `band`（スラッシュは `low` / `mid` / `high` の選択式。プレフィックスでは 低 / 中 / 高 も可） `threshold` `action` `duration_minutes` `auto_release` `require_mod_approval` `enabled` |
| `/radar network status` | ハイブリッド | 管理者/Mod ロール以上 | 共有ネットワーク（第 2 弾）の受信/送信・自ギルド発信件数・保留異議・直近 14 日トライアル集計を表示 | なし |
| `/radar network optin` | ハイブリッド | 管理者/Mod ロール以上 | 共有ネットワークの受信 / 送信に明示同意（ON） | `mode`（`subscribe` / `publish` / `both`） |
| `/radar network optout` | ハイブリッド | 管理者/Mod ロール以上 | 共有ネットワークの受信 / 送信を解除（OFF。送信解除で自ギルド発信を即時撤回） | `mode`（`subscribe` / `publish` / `both`） |
| `/radar network retract` | ハイブリッド | 管理者/Mod ロール以上 | 自サーバーが発信した共有シグナルを撤回 | `signal_id` `reason` |

### 永続 View / Modal

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `radar:panel:preset` | Select | パネルのメッセージ（その場） | プリセット（標準 / ゆるめ / きびしめ / カスタム）を適用 |
| `radar:panel:enabled` | Button | パネルのメッセージ（その場） | レーダー全体の ON / OFF（明示 opt-in。監査ログに記録） |
| `radar:panel:exempt` | RoleSelect | パネルのメッセージ（その場） | 除外ロール（レーダーの対象外）。選ばなければ変更なし・0 件にすると解除 |
| `radar:panel:log` | ChannelSelect | パネルのメッセージ（その場） | ログ / 要確認キューのチャンネル。選ばなければ解除 |
| `radar:panel:shadow` | Button | パネルのメッセージ（その場） | シャドウ運用を ON / OFF（監査ログに記録） |
| `radar:panel:low` | Button | パネルのメッセージ（その場） | 低バンドの編集 Modal（`radar:band:low`）を開く |
| `radar:panel:mid` | Button | パネルのメッセージ（その場） | 中バンドの編集 Modal（`radar:band:mid`）を開く |
| `radar:panel:high` | Button | パネルのメッセージ（その場） | 高バンドの編集 Modal（`radar:band:high`）を開く |
| `radar:panel:queue` | Button | パネルのメッセージ（その場） | 要確認キュー（最大 5 件）を表示 |
| `radar:panel:refresh` | Button | パネルのメッセージ（その場） | パネルを描き直す |
| `radar:queue:approve` | Button | `message.id` → `radar_incidents.message_id` | 「承認して処置」。押した人の管理者/Mod ロールを毎回検証し、シャドウ運用中はフィードバックのみ（処置しない）。それ以外は隔離（隔離ロール）・タイムアウトを実行する。キック / BAN は行わない |
| `radar:queue:dismiss` | Button | `message.id` → `radar_incidents.message_id` | 「問題なし」（`false_positive`）として記録（同じインシデントは二度キューに出ない） |
| `radar:queue:evidence` | Button | `message.id` → `radar_incidents.message_id` | 詳細根拠（シグナル別の点数・出典・有効期限・採点に使った事実）を**管理者 / Mod ロールを持つ人だけ**に表示（ログチャンネルが見える人全員には出さない） |
| `moriq:radar:appeal` | Button | 処置 DM の Embed footer（`guild:<id> signal:<id>`） | 処置対象者本人が異議申し立て Modal を送信（該当シグナルを即時 `disputed` 0 点凍結し、発信元ギルドの監査ログに記録） |

- バンド編集の Modal（`custom_id` は `radar:band:low` / `radar:band:mid` / `radar:band:high`）は、しきい値・動作・時間（分）・自動解除・Mod 承認を編集する。保存の検証は `services/defense_radar.py`（`low < mid < high`・動作の列挙・時間の上限）と同じものを使う。

### 備考

- `grace_seconds`（猶予時間）は「入室からの観察時間」で、その時間内は自動処置をせず要確認キューに入れる（既定 600 秒。0 で即時に処置）。
- 承認・問題なし・詳細根拠は、押した人の管理者/Mod ロールを毎回検証する（詳細根拠はログチャンネルが見える人全員には出さない）。承認は `radar.claim()` で判断を確保してから処置する（同時押しでも処置は 1 回）。処置の直前に現在の `enabled` / `shadow_mode` を読み直す（古いキューから処置しない）。
- 時間付きの隔離（`auto_release`）は `radar_releases` に解除予定を残し、`on_ready` 後に 60 秒ごとに期限到来分のロールを外す（再起動しても続きから解除）。
- 設定の保存（有効化・プリセット・バンド・シャドウ切替）は、有効なバンドの処置を Bot が実行できるか（「ロールの管理」/「メンバーをタイムアウト」・隔離ロールの階層）を保存の直前に確かめ、実行できない構成は保存しない（fail-closed。Web は Bot のスナップショットで同じ検証を行い、Bot が起動していないときの有効化は拒否する）。Web からは Bot のスナップショットで同じ検証を行い、Bot が起動していないときの有効化は拒否する。
- キューへの投稿先はバンドの `notify_channel_id`（未設定なら `radar_settings.log_channel_id`）。どちらも未設定なら投稿しない。同じインシデントにすでにメッセージがあるときは二重投稿しない。通知先メンター（`notify_role_ids`）は `AllowedMentions(roles=...)` を明示してメンションする。
- インシデントのスコアは、証拠ごとの点数を**時間減衰**（24 時間で 0 点）して合計する。隔離・タイムアウトなどの処置は、`_target_problem()` でサーバー所有者・Bot・管理者・Bot 以上のロール・管理者/Mod ロール・除外ロールを対象外にし、判断できないときは処置しない（fail-closed）。Web からは Bot のスナップショットで同じ検証を行い、Bot が起動していないときの有効化は拒否する。
- 設定変更とキューの判断は `radar_audit_logs` に残す（Web の監査ログ画面にも同じ内容が出る）。
- Web ダッシュボードの `/guilds/{id}/radar` は、パネルの全項目に加えてシグナル別の重み / ON-OFF・猶予時間・バンド別の通知先・**シミュレーションプレビュー**・監査ログを扱う。同じサービス・同じ DB を共有する。

## cogs/perm_audit.py — 権限監査スコア

- **機能概要**: サーバーの危険な権限の付与状況を読み取り専用で採点する（確定中の機能ではない。opt-in 不要の診断）。`@everyone` の危険権限、`administrator` を持つロールの数・人間の実人数・外部連携（managed）ロール、Bot の防御に必要な権限の不足と階層（隔離ロール・危険権限ロールが Bot より上位）、`@everyone` のチャンネル上書き（管理系の権限）、管理ログ・詳細監査ログの公開、サーバーの検証レベル・露骨なコンテンツフィルタ・管理者操作の 2FA 要件を診断し、**0〜100 点の安全度スコア・ランク（A〜D）・重大度（`high` / `medium` / `low`）付きの改善提案**を表示する。Moriq の防御設定（ドライラン・管理ログチャンネル・隔離ロール・管理者/Mod ロールの未設定）は**減点せず設定のヒント**として案内する。**権限や設定を変更する処理は一切持たない**（自動修正もしない）。
- **ロード方法**: 常時ロード（`cogs.perm_audit`）。永続 View は持たない（コマンドの応答だけ）。
- **依存**: `services/perm_audit`・`services/guild_settings`・`services/logging`（設定の読み取りのみ）・`cogs.ui`（`guild_validation_snapshot` / `field` / `hybrid_group` / `group_command`）。
- **実人数の集計**: 管理者権限を持つメンバー（人間・Bot）の数は `count_admin_members(guild)` が `guild.members` を走査して数える（複数の管理者ロールを持つ人と、**ギルドのオーナー**は 1 人として数える）。メンバー一覧の読み込みが終わっていない（`guild.chunked` が False）ときは `(None, None)` を返して人数の判定を見送り、ヒントに残す（Web アクション `perm_audit.member_counts` も `ok: false` と理由を返す）。集計はコマンド実行時と Web から `perm_audit.member_counts` が呼ばれたときだけで、20 秒ごとのスナップショット更新では数えない（Raspberry Pi の負荷を抑えるため）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/audit`（引数なし） | ハイブリッド | `manage_guild`（または管理者） | 権限監査スコアの要約（スコア・ランク・集計・上位 5 件の問題・設定のヒント）。スラッシュ実行は実行者だけに表示（ephemeral） | なし |
| `/audit permissions` | ハイブリッド | `manage_guild`（または管理者） | 権限監査のスコアと改善提案（全項目・設定のヒント・対処の方法）を表示。読み取り専用で設定は変更しない | `detail`（任意・`true` で全項目） |

### 永続 View

なし（表示のみ）。

### 備考

- **読み取り専用**: Discord の権限変更・ロール操作・チャンネル編集・DB 書き込みを一切行わない。管理者が自分の判断で直せるよう、問題の場所と対処のヒント（Discord の サーバー設定 → ロール のどこを直すか等）を日本語で示す。
- **誤検知を抑える**: スナップショットに無い項目（古い Bot の `verification_level` 等）・確認できない値（`is_default` が無い既定ロール、`private` が `None` のチャンネル、権限値が欠けたロール、メンバー一覧が未取得の人数）は推測で加点も減点もせず、ヒントに理由を残す。`@everyone` のチャンネル上書きは管理系の権限（`manage_roles` / `manage_webhooks` / `manage_channels` / `manage_messages` / `manage_threads`）だけを問題にし、送信・閲覧だけの上書きは問題にしない。カテゴリと同期していない子チャンネル（`permissions_synced` が False）にはカテゴリの上書きを合成しない（`cogs/ui.channel_overwrite_entries()`）。
- **穴の無い危険権限リスト**: 危険権限の名前とビットは `services/role_validation.PERMISSION_BITS` と `services/tuning.DANGEROUS_ROLE_PERMISSIONS` を唯一の出どころにする（`tests/test_perm_audit.py` が一致を確認）。
- **スナップショットの追加項目**: `cogs/ui.guild_validation_snapshot()` に `verification_level` / `explicit_content_filter` / `mfa_level`（小文字の識別子。取得できないときは `None`）を追加した。
- **返信と Embed の上限**: スラッシュ実行は `ephemeral=True`、プレフィックス実行は通常のチャンネル返信。すべて `AllowedMentions.none()`、利用者由来の文字列（ロール名・チャンネル名）は `_safe_text()`（エスケープ）を通す。Embed の上限（25 フィールド・全文字数 6000）を守り、詳細表示でも入りきらない項目は「続き」フィールドで省略件数と Web ダッシュボードの画面を案内する（詳細では 4 件を超えるヒントも省略せず並べる）。送信に失敗（HTTP 例外）したときは短い代替メッセージへフォールバックする。
- **Web との関係**: `web/routes/audit.py`（`/guilds/{id}/audit`）が同じ `services/perm_audit.analyze()` を使う。管理者権限の実人数は `main.web_action` の `perm_audit.member_counts` がこの Cog モジュールの `count_admin_members()` を呼ぶ。Web は Bot のスナップショット（20 秒ごと更新・90 秒で古い扱い）を使い、Bot が起動していないときは理由を表示する。

## cogs/temp_roles.py — 期限付きロール（Temp Role）

- **機能概要**: メンバーに期限付きでロールを付与し、期限が来たら自動で剥離する。ギルドごとに明示的に ON にしたときだけ使える（既定 OFF）。
- **ロード方法**: 常時ロード（`cogs.temp_roles`）。`cog_load()`（起動済みなら）と `on_ready` で 20 秒ごとの `tasks.loop`（`expire_loop`）を開始し、`cog_unload()` で停止する。
- **依存**: `services/temp_roles`・`services/duration`・`services/guild_settings`・`services/logging`（`temp_role_admin_action` / `temp_role_granted` / `temp_role_revoked` / `temp_role_expire_failed`）・`cogs.ui`（`role_assign_problem` / `reserved_role_problem` 等）。
- **安全上の注意（付与の直前に毎回再検証）**: `@everyone`・外部連携（`managed`）・Bot の最上位ロール以上・危険な権限（`administrator` / `manage_guild` / `manage_roles` / `ban_members` / `kick_members` / `manage_channels` / `manage_webhooks` / `mention_everyone` 等）・チャンネル権限の上書きが危険なロール・実行者より上のロール・予約ロール（管理者/Mod・除外・隔離）は付与しない。すでに持っていて期限付きロールとして登録が無いロールは（後で勝手に外さないよう）拒否する。Bot には付与しない。期間は 1 分〜ギルドの最大期間（1〜365 日）。1 人 50 件・1 ギルド 2000 件の上限。
- **期限切れの剥離**: DB の `expires_at` から 20 秒ごとに期限が来た記録を取り出して 1 件ずつ `remove_roles` する。再起動後も同じ DB から再開する。メンバー退出済み・ロール削除済み・既に外れている場合は完了として閉じる。`Forbidden` / HTTP エラー / Bot の階層不足は記録して指数バックオフで再試行し、48 回（最大 1 時間間隔で約 45 時間）失敗したら `failed` として残す（`/role temp status`・`/role temp list`・Web に表示し、Web・`/role temp remove`・`/role temp add` から再試行できる）。機能を OFF にしても付与済みの記録の期限切れ剥離は続ける。終わった記録は 1 時間ごとに 30 日より古いものを消す。
- **コマンド**（すべてハイブリッド）:

| コマンド | 権限 | 説明 |
| --- | --- | --- |
| `/role` | 全員 | 使い方の案内 |
| `/role temp` `/role temp status` | `manage_guild` | 設定（ON/OFF・最大期間）・有効件数・剥離に失敗した記録を表示 |
| `/role temp toggle [state]` | `manage_guild` | ON / OFF（既定 OFF）。有効化には Bot の `manage_roles` を確認 |
| `/role temp maxdays <days>` | `manage_guild` | 最大期間（1〜365 日）を設定 |
| `/role temp add <member> <role> <duration> [reason]` | `manage_roles`＋Bot の `manage_roles` | 期限付きで付与（期間例: `30m` `2h` `3d` `1d12h`） |
| `/role temp remove <member> <role>` | `manage_roles`＋Bot の `manage_roles` | 今すぐ取り消して剥離 |
| `/role temp list [member]` | `manage_roles` | 有効な期限付きロールの一覧（期限が近い順） |

## cogs/rolepanel/ — ロールパネル

- **機能概要**: セレクトメニュー（`select`）またはロールごとのボタン（`button`・20 個まで）でロールを付け外しできるパネルを投稿・管理する。単一選択（`single`）では別のロールを選ぶと切り替わり、複数選択（`multi`）では複数持てる。操作方式は `create` の `style`・`edit` のメニュー・Web から切り替えられる。パネルにはギルド内で一意な専用ID（Embed 左下の `パネルID: 3`）が付き、`add` / `remove` / `edit` / `delete` / `repost` はこの番号で操作する。
- **ロード方法**: 常時ロード。拡張名は従来どおり `cogs.rolepanel`（パッケージの `cogs/rolepanel/__init__.py` が `setup(bot)` を提供し、`cog.py` の `RolePanel` Cog を登録する）。`cog_load()` でパネル View を `bot.add_view()` に登録する。
- **依存**: `services/rolepanel`・`services/guild_settings`（管理者/除外/隔離ロールの判定）。

### モジュール構成（機能境界ごとの分割）

| ファイル | 役割 |
| --- | --- |
| `cogs/rolepanel/__init__.py` | 拡張のエントリポイント（`setup(bot)`）と、従来 `cogs.rolepanel` から参照していた名前の再輸出（既存の import・テストとの互換） |
| `cogs/rolepanel/cog.py` | `RolePanel` Cog 本体（Mixin の合成・永続 View の登録と解除） |
| `cogs/rolepanel/base.py` | Mixin 間で呼び合うメソッド・属性の型宣言と、パネルごとのロックの状態（`_RefreshLock`） |
| `cogs/rolepanel/constants.py` | 一時 UI の寿命（`EPHEMERAL_UI_TIMEOUT`） |
| `cogs/rolepanel/helpers.py` | 実行した人だけの応答・セレクト値の取り出し・失敗通知（`_respond_ephemeral` / `_selected_values` / `send_failure_notice`） |
| `cogs/rolepanel/permissions.py` | 操作者の権限・チャンネル閲覧範囲の再検証（`resolve_actor` / `can_manage_roles` / `panel_access_problem` / `ensure_panel_manager`） |
| `cogs/rolepanel/validation.py` | 対象ロールの検証（`can_assign` / `role_setup_problems` / `role_picker_problems`） |
| `cogs/rolepanel/embeds.py` | パネル本体と編集メニューの Embed（`panel_embed` / `edit_embed`） |
| `cogs/rolepanel/views.py` | 永続 View（セレクト式 `RolePanelView`）、パネル操作の共通処理（`toggle_selection` / `show_owned_roles` / `refresh_panel_message`）と、タイトル・説明文の編集 Modal（`PanelTextModal`） |
| `cogs/rolepanel/views_buttons.py` | ボタン式の永続 View（`RolePanelButtonView`、固定スロット `custom_id` 20 個＋表示更新・所持ロール確認） |
| `cogs/rolepanel/autocomplete.py` | `panel_id` のオートコンプリート（`panel_autocomplete`） |
| `cogs/rolepanel/locks.py` | パネル単位の更新ロックと、最新の行を読み直して描画する処理（`panel_view` / `_panel_lock` / `_refresh_locked` / `_refresh_message`） |
| `cogs/rolepanel/commands_group.py` | `/rolepanel` グループのルート（使い方の案内） |
| `cogs/rolepanel/commands_create.py` | `/rolepanel create` と、パネルの投稿・登録（`_publish_panel`） |
| `cogs/rolepanel/commands_roles.py` | `/rolepanel add` / `remove` / `list` |
| `cogs/rolepanel/commands_lifecycle.py` | `/rolepanel repost` / `delete` / `edit` |
| `cogs/rolepanel/views_create.py` | `create` のロール選択メニュー（実行者だけ・永続化しない） |
| `cogs/rolepanel/views_delete.py` | `delete` の確認メニュー（実行者だけ・永続化しない） |
| `cogs/rolepanel/views_edit.py` | `edit` の操作メニュー（実行者だけ・永続化しない。`single`/`multi` と操作方式 `セレクト式`/`ボタン式` の切り替え） |

- 依存は上から下へ一方向（`constants` → `helpers` / `permissions` / `validation` → `embeds` → `views` → `locks` / `autocomplete` → `commands_*` / `views_*` → `cog.py` → `__init__.py`）。各 mixin は `base.py` の `RolePanelBase`（型チェック用の宣言）を継承し、Cog 本体 `RolePanel` がそれらを組み合わせる。`base.py` の宣言は `if TYPE_CHECKING:` の中だけにあり、実行時には定義されない。
- `custom_id`・公開シンボル・コマンド名・引数・権限チェックは分割前と変えていない。既存の `from cogs.rolepanel import ...` は `cogs/rolepanel/__init__.py` の再輸出でそのまま動く。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/rolepanel` | ハイブリッド | 全員 | 使い方の案内 | なし |
| `/rolepanel create` | ハイブリッド | `manage_roles`＋Bot 権限 | パネルを投稿（`roles` 省略時は実行者限定の選択メニュー） | `title` `roles`（任意） `description` `mode` `style`（`select`/`button`） `channel` |
| `/rolepanel add` | ハイブリッド | `manage_roles`＋Bot 権限 | 対象ロールを追加 | `panel_id`（専用ID・オートコンプリート） `roles`（メンション・ID・名前をカンマ区切り） `role`（スラッシュのロール選択・任意） |
| `/rolepanel remove` | ハイブリッド | `manage_roles`＋Bot 権限 | 対象ロールを外す | `panel_id`（専用ID・オートコンプリート） `roles` `role`（同上） |
| `/rolepanel edit` | ハイブリッド | `manage_roles`＋Bot 権限 | タイトル・説明文・モード・対象ロールを編集（メニューはスラッシュ実行のみ） | `panel_id`（専用ID・オートコンプリート） |
| `/rolepanel delete` | ハイブリッド | `manage_roles`＋Bot 権限 | 確認 Button 付きで削除（DB の登録を削除し、元メッセージの削除を試みる。確認メニューはスラッシュ実行のみ） | `panel_id`（専用ID・オートコンプリート） |
| `/rolepanel repost` | ハイブリッド | `manage_roles`＋Bot 権限 | 同じ設定・同じ専用IDのまま投稿し直す | `panel_id`（専用ID・オートコンプリート） `channel`（任意） |
| `/rolepanel list` | ハイブリッド | `manage_roles` | パネル一覧（専用ID・メッセージ ID・チャンネル）。スラッシュ実行は実行者のみに表示し、プレフィックス実行は内容を出さず `/rolepanel list` を案内 | なし |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `rolepanel:select` | Select | `message.id` → `rolepanel_panels` | ロールを付け外し（押した本人のロールのみ変更） |
| `rolepanel:refresh` | Button | `message.id` → `rolepanel_panels` | パネルの表示を最新設定で更新 |
| `rolepanel:check` | Button | `message.id` → `rolepanel_panels` | 押した人がこのパネルで今持っているロールをエフェメラル表示 |
| `rolepanel:button:a` | Button | `message.id` → `rolepanel_panels`（`role_ids` の 0 番目） | ボタン式: スロットのロールを付け外し（押した本人のロールのみ変更）。ボタンの表示ラベルが今のロール名と一致しないときは拒否して更新を促す |
| `rolepanel:button:b` | Button | 同上（1 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:c` | Button | 同上（2 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:d` | Button | 同上（3 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:e` | Button | 同上（4 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:f` | Button | 同上（5 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:g` | Button | 同上（6 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:h` | Button | 同上（7 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:i` | Button | 同上（8 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:j` | Button | 同上（9 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:k` | Button | 同上（10 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:l` | Button | 同上（11 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:m` | Button | 同上（12 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:n` | Button | 同上（13 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:o` | Button | 同上（14 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:p` | Button | 同上（15 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:q` | Button | 同上（16 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:r` | Button | 同上（17 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:s` | Button | 同上（18 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:t` | Button | 同上（19 番目） | ボタン式: スロットのロールを付け外し |
| `rolepanel:button:refresh` | Button | `message.id` → `rolepanel_panels` | ボタン式: パネルの表示を最新設定で更新 |
| `rolepanel:button:check` | Button | `message.id` → `rolepanel_panels` | ボタン式: 押した人が今持っているロールをエフェメラル表示 |

### 一時UI（永続化しない）

| 画面 | 種類 | 使える人 | 説明 |
| --- | --- | --- | --- |
| ロール選択（`create` で `roles` 省略時） | `RoleSelect`＋Button | 実行した人だけ | 選んだロールでパネルを作成。**確定時に全ロールを再検証**（表示後に危険権限・予約ロールへ変わったものを拒否） |
| 編集メニュー（`edit`） | `RoleSelect`＋Button＋Modal | 実行した人だけ | タイトル・説明文（Modal。変えた項目だけ保存）、`single`/`multi`、ロールの入れ替え。保存時に全ロールを再検証し、元メッセージを即時更新 |
| 削除確認（`delete`） | Button | 実行した人だけ | 「パネルを削除」で DB の登録を削除し元メッセージの削除を試みる（失敗しても登録は消える）。「キャンセル」は削除の処理中・完了後には「削除していない」と言わない |

一時 UI は `timeout=900`（Modal も同じ）で `custom_id` を持たず、`add_view` 登録もしない（再起動をまたいで押される画面ではないため）。押下のたびに `interaction.user` の本人確認と**「ロールの管理」権限の再確認**を行い、削除は連打しても 1 回だけ実行する（作成も連打で 2 つ投稿しない）。プレフィックス実行では、パネルの内容を含む編集・削除メニューをチャンネルに流さず、`/rolepanel edit`・`/rolepanel delete` の案内だけを返す。

- パネルごとの専用IDは `services/rolepanel.py` がギルド内で一意に採番し、検索は必ず `(guild_id, short_id)` の複合条件。従来の 17 桁以上のメッセージ ID でも解決できる（SQLite INTEGER の範囲外は日本語エラーで拒否）。認可は ID ではなく **`manage_roles` と押下ごとの再検証**で担保する（専用IDは公開情報）。
- **チャンネルの閲覧範囲を守る**: `edit`・`delete`・`repost`・`add`・`remove` と一覧・オートコンプリートは、パネルの元チャンネルを実行者が見られない場合にタイトル・説明文を見せない（元チャンネルが削除済みなら管理権限だけで許可）。
- 表示の更新はパネルごとに直列化し、ロック内で最新の行を読み直して描画する（管理側の編集・再投稿・公開パネルの `rolepanel:refresh` が同じ経路。古い表示があとから新しい表示を上書きしない）。ロックはパネル（ギルド＋専用ID）単位で、利用者（待ち人を含む）を数えて 0 になったときだけ片付ける（解放直後の「未使用」を誤認して 2 本にしない。再投稿で ID が変わっても同じロックになる）。登録が消えたメッセージは更新しない。削除は DB から消せたときだけメッセージを消し、完了後のクリックには「作成済み／削除済み」を返す。作成の確定時は、**確定の Interaction 側の最新ギルド**から投稿先チャンネルを取り直して検査・投稿する。
- **再投稿の順序**: 最新の設定で本文を投稿 → `message_id`/`channel_id` を付け替え → 最新の行で操作ボタンを付ける。登録前に押されて «パネルが見つかりません» にならず、再投稿は**パネル（ギルド＋専用ID）単位のロック**で直列化し、付け替えとボタン取り付けの間に別の再投稿・設定変更が割り込まないようにする。付け替えに失敗したら新しい投稿を消して元のパネルを残す。操作ボタンを付けられなかったときは、元メッセージが残っていて登録がまだ新しい投稿を指している場合だけ元へ戻してから新しい投稿を消す（元が無い・巻き戻し失敗は実際の登録状態を伝える）。
- オートコンプリートと一覧は、閲覧できないパネルが混ざっても数え落とさない（一覧は 1 クエリを `db.read()` の中で分割して全件を数え、候補 25 件・登録数/非表示件数は閲覧範囲で正しく数える）。プレフィックス実行の `list` は問い合わせずに `/rolepanel list` を案内する。
- `panel_id` 引数はギルド内のパネルを `{専用ID}: {タイトル}` として最大 25 件オートコンプリートする。
- 付与・剥奪の前に「Bot の最上位ロールより下か」「`managed` ロールでないか」「`manage_roles` 権限があるか」を毎回検証する。
- 階層不足のときは「Bot のロール（`@Bot`）が `@対象` より下にあります。サーバー設定 → ロール で Bot を上へ移動してください」と、どこを直すかまで案内する（Carl-bot の FAQ でも最大の失敗原因とされている）。パネル Embed にも設定の問題を一覧で出す。
- `single` は Carl-bot の「unique」と同じく、別のロールを選ぶと他の対象ロールを自動で外す。
- **複数選択（`multi`）はセレクトで選ばれたロールをすべて処理**し、付け外しを `add_roles` / `remove_roles` の一括呼び出しにする。結果は「付けた／外したロール」と「変更できなかったロール（理由付き）」を 1 つのエフェメラル Embed にまとめる。
- ロールの付け外しは本人の操作なので、実行者はパネルの利用者（権限不要）。設定変更コマンドは `manage_roles` を要求する。

## cogs/verify.py — 認証パネル（Verify）

- **機能概要**: 「✅ 認証する」ボタン付きのパネルを 1 枚投稿し、押した人へ認証済みロール（`verified_role_id`）を付ける。任意で未認証ロール（`unverified_role_id`）を外す。認証方式は `button`（ワンクリック）・`math`（Modal で計算問題）・`web`（Web 認証ページ・Discord OAuth ログイン＋確認）の 3 種類で、**`button` は押すだけで通る簡易的なゲート**（荒らし・セルフボット対策としては弱い。`SPEC.md` 9.19・9.38 と Web 画面に明記）。
- **ロード方法**: 常時ロード。`cog_load()` で `VerifyPanelView`（Button・`timeout=None` ＋固定 `custom_id`）だけを `bot.add_view()` に登録する。**Modal（`MathVerifyModal`）は登録しない**（`add_view` の登録は `custom_id` ごとに 1 つで提出成功で外れるため、同時に開いた人の提出が届かなくなる）。提出は `on_interaction` で `custom_id`（`verify:math:answer`）を見て処理する。
- **依存**: `services/verify`（設定・計算問題・Web 認証の待ちリクエスト）・`services/role_conflicts`（予約ロールとの重なり）・`services/guild_settings`（管理者/Mod・除外・隔離ロール）・`services/logging`（認証の成功・拒否・一括処理の記録）。
- **opt-in**: ギルドごとに明示的に ON にしたときだけ動く（`verify_settings.enabled` の既定は OFF）。`/verify setup`・Web の保存で ON になる。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/verify` / `/verify guide` | ハイブリッド（グループ・`invoke_without_command` + `fallback="guide"`） | 全員 | 使い方の案内（`button` は簡易ゲートである旨も表示）。スラッシュは `/verify guide`（fallback）、プレフィックスは `.!verify`（引数なし）でも出る | なし |
| `/verify setup` | ハイブリッド | `manage_roles`＋Bot 権限 | パネルを設置（投稿済みなら同じメッセージを更新）。保存時に検証し、通らなければ投稿しない | `verified_role`（必須） `unverified_role`（任意） `channel` `mode` `title` `description` |
| `/verify status` | ハイブリッド | 全員 | 現在の設定（方式・ロール・投稿先・ON/OFF・Web 認証の待ち人数）と、動かない原因を表示 | なし |
| `/verify publish` | ハイブリッド | `manage_roles`＋Bot 権限 | 保存済みの設定で投稿し直す（同じチャンネルなら同じメッセージを更新） | `channel`（任意） |
| `/verify enable` | ハイブリッド | `manage_roles` | 認証を受け付ける状態に戻す | なし |
| `/verify disable` | ハイブリッド | `manage_roles` | 一時停止（パネルは残る。出題中の計算問題と Web 認証の待ちも消す） | なし |
| `/verify delete` | ハイブリッド | `manage_roles` | パネルのメッセージを消し、登録を解除して停止（ロールの設定は残る） | なし |
| `/verify pending` | ハイブリッド | `manage_roles` | Web 認証の待ち（リンク発行済みで未完了）の人を古い順に一覧表示（名前・発行時刻・リンクの有効/期限切れ） | `limit`（任意・1〜50・既定 20） |
| `/verify bulk_approve` | ハイブリッド | `administrator`＋Bot `manage_roles` | 認証待ちを確認 Button 付きで一括承認（最大 100 人・既定 25）。確認時点の最新発行時刻を `cutoff` として保持し、`cutoff` 以前の人数が変わっていたら実行しない（確認後に新しく押された分は次回に回る）。1 人ずつ各リクエストの `settings_version` を `grant()` に渡して通す | `limit`（任意・1〜100・既定 25） |
| `/verify bulk_reject` | ハイブリッド | `administrator` | 認証待ちを確認 Button 付きで一括却下し、発行済みのリンクを無効にする（メンバーのロール・参加状態は変えない） | なし |

### 永続 View / Modal

| `custom_id` | 種類 | 対象の持ち方 | 説明 |
| --- | --- | --- | --- |
| `verify:panel:start` | Button | `interaction.guild.id` → `verify_settings`（`message_id` を照合） | 認証を開始（`button` は即時付与、`math` は計算問題の Modal、`web` は 10 分・1 回限りの Web 認証リンクを実行者のみに発行して待ち行列へ追加） |
| `verify:math:answer` | Modal | `(guild_id, user_id)` → `verify_challenges` | 計算問題の答えを送信（`add_view` では登録せず、`on_interaction` で Modal 提出の生イベントを `custom_id` で受ける） |
| `verify:math:input` | TextInput | 同上 | 答えの入力欄（答えは DB の出題と照合するため、再起動後も判定できる） |

### 安全対策

- **保存時と付与時の両方で検証**: 認証済みロールは、危険な権限（`administrator` / `manage_guild` / `manage_roles` / `manage_channels` / `kick_members` / `ban_members` / `moderate_members` / ほか `services/tuning.DANGEROUS_ROLE_PERMISSIONS`）・外部連携（`managed`）・`@everyone`・**Bot の最上位ロール以上**・チャンネル権限の上書きの**危険な権限**・予約ロール（管理者/Mod・除外・隔離）との重なりを、`/verify setup`・Web の保存・付与の直前にそれぞれ検証する。1 つでも通らなければ **ロールを付けない**（fail-closed）。Web からは Bot のスナップショットで同じ検証を行い、Bot が起動していないときの有効化は拒否する。
- **未認証の隔離を前提にした例外**: 認証済みロールの「非公開チャンネルを閲覧できる」上書きだけは許可する（`@everyone` 拒否＋認証済みロール許可、という認証パネルの典型的な使い方のため）。ロールパネル・自動付与は従来どおり拒否し、認証パネルだけが `allow_private_channels=True` を渡す。対象チャンネルは設置時・`/verify status`・Web 画面に注意として表示し、上書きの**危険な権限**は許可しない。
- **Modal の提出**: `discord.py` の Modal 登録（`add_view`）は `custom_id` ごとに 1 つだけで、提出に成功すると `stop()` されて外れる。1 つを共有すると、先に提出した人の処理で同時に開いているほかの人のフォームが無応答になるため、**Modal は登録しない**。`on_interaction` で Modal 提出の生イベント（`custom_id` = `verify:math:answer`）を受け、入れ子（ActionRow / Label）をたどって `verify:math:input` の値を取り出し、DB の出題と照合する（再起動後も・同時に開いていても全員分を処理できる）。
- **冪等性**: 付与は `(ギルド, ユーザー)` 単位のロックで直列化し、ロック内で設定とメンバーを読み直して「今も有効か」「すでに持っているか」「隔離されていないか」を確認する（連打で二重付与しない。停止・削除・設定変更後に古いリクエストで配らない）。`add_roles()` は REST のあとロールキャッシュを更新しないため、付与後は `fetch_member()` で取り直して確認し（取得できないときは REST の成功を採用）、実際に付いていなければ失敗として扱う。
- **隔離中の人**: 隔離ロールを持っている人は認証させない（認証ロールのチャンネル上書きで隔離の制限が破られるのを防ぐ）。
- **部分成功**: 認証済みロールは付いたが未認証ロールを外せなかった場合は「部分成功」として案内し、`verify_partial` を記録する（もう一度押すと外す処理だけをやり直す。予約ロールに重なる未認証ロールは外さない）。外す直前に `role_assign_problem()`（非公開閲覧の例外なし）でもう一度確かめ、保存後に危険な権限・階層・チャンネル上書きへ変わっていた場合も剥奪しない。
- **公開・削除の直列化**: パネルの公開・削除はギルド単位のロックで直列化し、ロックの中で設定を読み直す（並行して初回公開してもパネルは 1 枚）。既存パネルの取得に失敗した（権限・一時的なエラー）ときは「消えた」と決めつけず、登録を残して理由を返す。削除も、メッセージを消せた（または Discord が「もう無い」と答えた）ときだけ登録を解除し、権限不足・一時エラーでは登録を残して再試行できるようにする。実行者が見られないチャンネルの操作は拒否する（Web からは非公開チャンネルを管理者だけに許す）。
- **状態表示**: `/verify status` は、認証済みロールが非公開チャンネルを閲覧できる場合に注意として表示する。実行チャンネルが公開のこともあるため、**名前は出さず件数だけ**を知らせる（詳細は Web の認証パネル画面で確認する）。
- **Bot は対象外**: Bot アカウントの押下は受け付けない（ボタン・Modal の両方）。
- **ロール削除済み**: 認証済みロールが見つからない場合は付与せず、管理者へ連絡するよう案内する（監査ログにも `role_missing` を残す）。
- **監査ログ**: 認証成功は `verify_success`、検証失敗・拒否は `verify_denied`（理由: `bot_user` / `disabled` / `role_missing` / `role_not_allowed` / `forbidden` / `http_error` / `role_not_applied` / `member_lookup_failed` / `unexpected_error`）として、`logging` が ON のギルドで詳細監査ログに残る（記録の失敗で認証結果は変えない）。認証待ちの一括承認・却下は `verify_bulk_approve` / `verify_bulk_reject` として件数だけを残す。
- **Web 認証（`web`）**: パネルを押すと、10 分間有効・1 回限りの HMAC-SHA256 署名トークン付きリンク（`<公開 URL>/verify/<token>`）を実行者だけに返す。Web 認証ページは Discord OAuth2 ログイン（`identify guilds`）後に本人の Discord ユーザー ID を照合し、CSRF 付きの「認証する」で予約（同時送信は 1 件だけ）→ `verify.web_complete`（`token_hash` を渡す）→ 既存の `grant()` を通す。成功時はそのトークンの行だけ削除し、失敗時は予約を解放して同じリンクで再試行できる。設定が変わると古いリンクは `stale` で無効。DB にはトークンのハッシュ・ユーザー ID・ギルド ID・設定の世代・有効期限・予約時刻だけを保存し、IP アドレス・端末情報は取得・保存しない。`WEB_ENABLED=false` のときは発行しない。
- **認証待ち（一括承認・却下）**: Web 認証リンクを発行済みで未完了の人は `verify_web_requests` に残る。`/verify pending` で一覧、`/verify bulk_approve` / `/verify bulk_reject` は確認 Button（120 秒・実行者だけ・押下時に管理者権限を再確認）を挟む。確認時点の最新発行時刻を `cutoff` にして、`cutoff` 以前の人数が変わっていれば実行せず、`cutoff` 後に新しく押された分は対象にしない（増えても失敗しない）。一括承認は認証方式が `web` のときだけ実行し、古い設定の世代のリクエストは承認せず失敗として残す。古い順に最大 100 人（既定 25）を 1 人ずつ既存の `grant()` に通し（隔離・危険ロール・階層・冪等・ロックはそのまま）、退会が確定した `NotFound` と Bot はスキップして待ちから消し、レート制限・5xx などの一時的な `HTTPException` は失敗として待ちに残す。成功時はそのトークンの行だけ削除する。一括却下は `cutoff` 以前のリンクを無効にするだけでロール・参加状態は変えない。認証成功・停止・削除で待ちから外れる。
- **古いパネル**: `verify_settings.message_id` と押されたメッセージが違う場合は「設定し直されています」と案内する（古いパネルからロールを配らない）。
- 計算問題は 10 分間で 3 回まで。押し直すと問題は新しくなりますが、**挑戦回数と期限は引き継ぐ**（押し直しで上限がリセットされない）。上限到達後は期限まで新しい問題を出さず、待ち時間を案内する。出題時の設定の世代（`settings_version`）を保存し、出題後に設定が変わっていたら正解でも付与しない（`stale`）。正解・期限切れ・設定変更で出題を消し、不正解・上限・期限切れ・設定変更・出題なしは監査ログ（`verify_denied`）にも残す。

## cogs/tempvoice/ — 自動ボイスチャンネル（Temp Voice）

- **機能概要**: ハブ VC（例: `➕ 部屋を作る`）に入った人へ個人専用の VC を作って移動し、部屋主用の永続コントロールパネルを投稿する。全員が退出したら片付け、部屋主が退出したら残留メンバーへ譲る。
- **ロード方法**: 常時ロード。拡張名は従来どおり `cogs.tempvoice`（パッケージの `cogs/tempvoice/__init__.py` が `setup(bot)` を提供し、`cog.py` の `TempVoice` Cog を登録する）。`cog_load()` で `TempVoicePanelView`（コントロールパネル）と `TempVoiceDeleteConfirmView`（設定の削除の確認）を `bot.add_view()` に登録する。**Modal（`TempVoiceLimitModal` / `TempVoiceRenameModal`）は登録しない**（認証パネルと同じ理由。`custom_id` ごとに 1 つしか登録できず、提出成功で外れるため）。提出は `on_interaction` で `custom_id`（`tempvoice:modal:limit` / `tempvoice:modal:rename`）を見て処理する。
- **依存**: `services/tempvoice`（設定・部屋の記録・上限判定・部屋名）・`services/logging`（`tempvoice_create` / `tempvoice_delete` / `tempvoice_transfer` / `tempvoice_update` / `tempvoice_kick` / `tempvoice_denied`）。
- **opt-in**: ギルドごとに明示的に ON にしたときだけ部屋を作る（`tempvoice_settings.enabled` の既定は OFF）。`/tempvoice setup`・Web の保存で ON になる。停止（`disable`）しても、すでにある部屋は空になった時点で片付ける。

### モジュール構成（機能境界ごとの分割）

| ファイル | 役割 |
| --- | --- |
| `cogs/tempvoice/__init__.py` | 拡張のエントリポイント（`setup(bot)`）と、従来 `cogs.tempvoice` から参照していた名前の再輸出（既存の import・テストとの互換） |
| `cogs/tempvoice/cog.py` | `TempVoice` Cog 本体（機能ごとの mixin の組み合わせ・永続 View の登録と解除） |
| `cogs/tempvoice/constants.py` | 定数（`custom_id`・Modal のタイトル・必要権限・ハブ VC の既定名）と `ChannelLookup` |
| `cogs/tempvoice/embeds.py` | 部屋主用コントロールパネルの Embed と、部屋主・状態の表示ラベル（`panel_embed` / `owner_label` / `room_state_labels`） |
| `cogs/tempvoice/views.py` | 永続 View（`TempVoicePanelView` / `TempVoiceDeleteConfirmView`）と Modal（人数制限・部屋名）・Modal 提出値の取り出し（`extract_modal_value`） |
| `cogs/tempvoice/base.py` | Cog が共有する状態・ロックと共通ヘルパー（権限とハブ VC の確認・状態表示 `status_embed`・入室順の記録・メンバーとチャンネルの取得・削除・interaction への応答・監査記録） |
| `cogs/tempvoice/commands.py` | `/tempvoice` グループのコマンド群（使い方・設定・状態・有効/無効・削除）と設定削除の確認処理（`handle_delete_confirmation`） |
| `cogs/tempvoice/rooms.py` | 入室・退出イベント（`on_voice_state_update`）と、部屋の作成・移動・空室の削除・部屋主の譲渡 |
| `cogs/tempvoice/panel.py` | コントロールパネルの投稿・更新・削除（投稿先の解決と代替の投稿先を含む） |
| `cogs/tempvoice/actions.py` | パネル操作（ボタン・セレクト・Modal 提出 `on_interaction`）の処理と権限検証 |
| `cogs/tempvoice/overwrites.py` | ロック・非表示のチャンネル権限の上書き（控え・適用・解除・再試行・部屋主変更時の付け替え） |
| `cogs/tempvoice/cleanup.py` | 起動時の孤児掃除（`on_ready`・`run_startup_cleanup`・`sync_orphans`） |

- 依存は上から下へ一方向（`constants` → `embeds` / `views` → `base.py` → 機能ごとの mixin（`commands.py` / `rooms.py` / `panel.py` / `actions.py` / `overwrites.py` / `cleanup.py`）→ `cog.py` → `__init__.py`）。各 mixin は `base.py` の `TempVoiceBase`（状態と共通ヘルパー）を継承し、Cog 本体 `TempVoice` がそれらを組み合わせる。`views.py` は Cog を `interaction.client.get_cog("TempVoice")` で引くため、Cog の import は循環を避けて `_run()` の中で行う。`base.py` がほかの mixin のメソッドを呼ぶ型チェック用の宣言（`if TYPE_CHECKING:`）は実行時には定義されない。
- `custom_id`・公開シンボル・コマンド名・Cog 名（`TempVoice`）は分割前と変えていない。既存の `from cogs.tempvoice import ...` は `cogs/tempvoice/__init__.py` の再輸出でそのまま動く。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/tempvoice` / `/tempvoice guide` | ハイブリッド（グループ・`invoke_without_command` + `fallback="guide"`） | 全員 | 使い方の案内。スラッシュは `/tempvoice guide`（fallback）、プレフィックスは `.!tempvoice`（引数なし）でも出る | なし |
| `/tempvoice setup` | ハイブリッド | `manage_channels`＋Bot `manage_channels` / `move_members` | ハブ VC・カテゴリ・パネル投稿先・部屋名・人数制限・同時部屋数を保存して ON にする。ハブ VC を省略すると `➕ 部屋を作る` を作成 | `hub_channel` `category` `panel_channel` `name_template` `user_limit` `max_rooms` |
| `/tempvoice status` | ハイブリッド | 全員 | 設定・いまの部屋・動かない原因（権限不足・ハブ VC の消失）を表示 | なし |
| `/tempvoice enable` | ハイブリッド | `manage_channels` | ハブ VC への入室で部屋を作る状態に戻す（権限とハブ VC を再確認） | なし |
| `/tempvoice disable` | ハイブリッド | `manage_channels` | 停止（新しい部屋を作らない。既存の部屋は空になったら片付ける） | なし |
| `/tempvoice delete` | ハイブリッド | `manage_channels`（確認 Button も同じ） | 確認 Button を挟んで、設定と作成した部屋・パネルを削除する（ハブ VC は残す） | なし |

### 永続 View / Modal

| `custom_id` | 種類 | 対象の持ち方 | 説明 |
| --- | --- | --- | --- |
| `tempvoice:panel:lock` | Button | `interaction.message.id` → `temp_voice_channels.control_message_id` | ロック／解除（`@everyone` の `connect` を拒否。部屋主には個別許可） |
| `tempvoice:panel:hide` | Button | 同上 | 非表示／表示（`@everyone` の `view_channel` を拒否。部屋主だけ許可） |
| `tempvoice:panel:limit` | Button | 同上 | 人数制限の Modal を開く |
| `tempvoice:panel:rename` | Button | 同上 | 部屋名の Modal を開く |
| `tempvoice:panel:claim` | Button | 同上 | 部屋主がいないときに、押した人（その部屋にいる人）へ部屋主を譲る |
| `tempvoice:panel:transfer` | UserSelect | 同上 | 選んだ人（その部屋にいる人）へ部屋主を譲る |
| `tempvoice:panel:kick` | UserSelect | 同上 | 選んだ人を部屋から出す（ボイスチャンネルから切断する） |
| `tempvoice:modal:limit` | Modal | `interaction.message.id` | 人数制限の入力フォーム（`add_view` では登録せず `on_interaction` で受ける） |
| `tempvoice:modal:limit_value` | TextInput | 同上 | 人数制限の入力欄（0〜99） |
| `tempvoice:modal:rename` | Modal | 同上 | 部屋名の入力フォーム（`on_interaction` で受ける） |
| `tempvoice:modal:name_value` | TextInput | 同上 | 部屋名の入力欄（メンション・改行は保存前に落とす） |
| `tempvoice:delete:confirm` | Button | `interaction.guild.id`（`/tempvoice delete` の確認） | 設定と部屋を削除する（押した人の `manage_channels` を毎回検証） |
| `tempvoice:delete:cancel` | Button | 同上 | 削除しない |

### 安全対策・競合の防止

- **同時入室・二重生成**: `(ギルド, ユーザー)` 単位のロックの中で、DB に「すでに持っている部屋」を読み直し、あれば移動するだけ。DB も `(guild_id, owner_id)` の一意索引で 1 人 1 部屋を守る（ロックをすり抜けても 2 つ目の部屋は登録できず、作ったばかりのチャンネルは消す）。
- **上限**: 作成の直前に、1 人 1 部屋・ギルド全体の同時部屋数（既定 20・1〜100）・カテゴリの 50 チャンネル上限・ギルドの 500 チャンネル上限をまとめて判定し、作らずに DM で理由を案内する（監査ログにも `tempvoice_denied`）。
- **空室の自動削除**: チャンネル単位のロックを取り、判断に時間のかかる読み取り（設定）を済ませてから、**削除の直前にチャンネルとメンバー数を取り直して 0 人を確認**する。**Discord の削除が成功した（または NotFound を確認した）あとで記録を消す**（消せなかったときは記録を残し、次の退出・起動時の掃除で再試行できる）。ハブ VC は記録が無いので絶対に消さない。`delete_when_empty` が OFF のギルドでは空でも残す。
- **再起動後の孤児掃除**: `on_ready`（再接続で複数回呼ばれても 1 回）で DB 上の部屋を点検し、存在しないチャンネルの記録を消し、0 人の部屋を削除する（`cleanup_on_startup` で OFF 可）。1 室の失敗（権限不足・API エラー）で残りの掃除を止めない。ギルドの設定や部屋一覧を読めなかったときは「掃除済み」にせず、次の再接続でそのギルドだけを再試行する（初回の掃除を始めたあとに作られた部屋は、再試行でも空室削除の対象にしない。Bot から外れたギルドは再試行しない）。部屋主がいない部屋は、残留メンバーのうち**その部屋にいちばん早く入った人**へ譲る（入室のイベントで記録した時刻。再起動後は分からないためサーバー参加時刻で代用）。すでに別の部屋の部屋主である人は飛ばす。
- **権限と出力**: Bot の `チャンネルを管理` / `メンバーを移動` を確認し、足りなければ作成せず案内する。ロック・非表示はチャンネルの権限の上書きなので、実行時に `ロールの管理` も確認する（無ければ理由を返す）。部屋名は `sanitize_room_name()` で改行・制御文字・`@everyone` のメンションを落として 100 文字に切る。パネルを投稿できなかったときは部屋主に DM で知らせる（操作手段の無い部屋を黙って作らない）。送ったパネルの位置を DB に記録できなかったときは、そのパネルを消し、部屋も作らずに DM で案内する（操作できない部屋へ移動させない）。パネルを送れなかっただけのときは部屋を残して DM で案内し、入り直したときにパネルを置き直す。送信はすべて `AllowedMentions.none()`。パネルの操作は押すたびに「部屋主」か「チャンネルを管理」を持つ人かを検証し、Bot アカウントは拒否する。ロック・非表示は `@everyone` と部屋主の、**Bot が管理する項目（「チャンネルを見る」「接続」「発言」）だけ**を変える（メッセージの送信などほかの権限は保つ）。ロック・非表示にする前の値を `saved_overwrites` に控え、解除したら元の値へ戻す。危険な権限は渡さない。ロールやカテゴリの設定で「接続」を許可されている人は `@everyone` の拒否より優先されるため、ロックの案内にその旨を明記する。部屋主の譲渡は条件付き UPDATE で、同時に押しても 1 人だけが勝つ（相手がすでに別の部屋の部屋主なら `ValueError` で案内する）。同じ部屋への操作は部屋単位のロックで直列化する。
- **設定の削除**: 確認 Button は `view_states`（`tempvoice:delete`）に「実行した本人」と「そのときの設定の世代」を保存し、押した人・設定・1 回だけを検証する（古い確認で別の部屋を消さない。使い終わったらボタンも外す）。削除は**先に停止（enabled=False）してから**、作成と同じギルド単位のロックの中で部屋を片付ける（作成中の部屋を取りこぼさない）。作成側もロックの中で設定を読み直す。設定の削除は、停止時に確定した世代を条件にした条件付き UPDATE で行う（世代を確かめてから削除するあいだに保存された設定も消さない）。開始時に有効な設定が無い再試行（前回の削除で設定だけ消えた場合）では設定を削除せず、部屋だけを片付ける。
- **3 秒ルール**: 権限の上書き・チャンネル編集・部屋の削除を伴う操作は、先に `interaction.response.defer()` で応答を保留してから処理する（Modal を開く操作は保留しない）。
- **イベントの登録**: `on_voice_state_update` / `on_ready` / `on_interaction` は `@commands.Cog.listener()` で登録する（無いとイベントが届かない）。
- **監査ログ**: `logging` が ON のギルドでは、作成 `tempvoice_create`・削除 `tempvoice_delete`・譲渡 `tempvoice_transfer`・パネル操作 `tempvoice_update` / `tempvoice_kick`・拒否 `tempvoice_denied` を記録する（記録の失敗で部屋の操作は変えない）。

## cogs/welcome.py — ウェルカム

- **機能概要**: 入室・退室メッセージと自動付与ロールを設定する。`{user}` `{mention}` `{server}` `{count}` のプレースホルダーに対応し、`on_member_join` / `on_member_remove` で送信する。
- **ロード方法**: 常時ロード。`cog_load()` で設定パネルの View を `bot.add_view()` に登録する。
- **依存**: `services/welcome`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/welcome` | ハイブリッド | 全員 | 現在の設定を表示 | なし |
| `/welcome setup` | ハイブリッド | `manage_guild`（自動ロール指定時は Bot `manage_roles`） | 通知先・メッセージ・Embed・自動ロールを設定 | `channel` `join_message` `leave_message` `auto_roles` `enabled` `embed_title` `embed_color` |
| `/welcome status` | ハイブリッド | 全員 | 現在の設定を表示 | なし |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `welcome:live` | Button | なし（`guild_id` から `welcome_settings` を取得） | 押した人の名前・アバターで Embed をエフェメラル表示（送信しないライブプレビュー） |
| `welcome:preview` | Button | なし（同上） | 入室メッセージをテスト送信 |
| `welcome:toggle` | Button | なし（同上） | ウェルカムの ON / OFF を切り替え |

- ボタンは `manage_guild` 権限を押下のたびに検証する。
- 設定画面には自動付与ロールが Bot の最上位ロール以上にある場合の警告を出す（設定しても黙って失敗する、という口コミの不満を潰す）。
- 入退室メッセージは Embed（タイトル・カラー・サムネイル付き）で送る。プレビューと本番は同じ組み立て関数を使うため、見た目が一致する。
- 自動ロールは付与に失敗してもメッセージ送信は続行し、理由をログに残す（`discord.Forbidden` / `HTTPException` を捕捉）。

## cogs/tickets/ — チケット

- **機能概要**: 問い合わせボタン付きパネルを設置し、押されたら専用テキストチャンネルを作成する。1 人 1 件までの重複制限、サポートロールの閲覧許可、終了時のログ出力、無反応チケットの自動クローズ（事前通知→猶予後）、事前フォーム（作成前の質問・最大 5 問）、Web ダッシュボードからのスタッフ返信（opt-in・既定 OFF）に対応する。
- **ロード方法**: 常時ロード。`cog_load()` で 4 種類の View（パネル・チケット内操作・担当解除・閉じる確認）を `bot.add_view()` に登録し、`on_ready` で自動クローズの `tasks.loop`（60 秒間隔）を開始する。事前フォームの Modal（`TicketFormModal`）は登録しない（`add_view` は `custom_id` ごとに 1 つで提出成功で外れるため）。提出は `on_interaction`（`handle_form_interaction`）で `custom_id`（`tickets:form:submit`）を見て受ける。
- **依存**: `services/tickets`・`services/guild_settings`（ログチャンネル）。
- **構成**: `cogs/tickets/` パッケージ（`__init__.py`＝エントリポイント兼再輸出・`cog.py`・`base.py`・`constants.py`・`embeds.py`・`helpers.py`・`transcript.py`・`views.py`・`forms.py`・`panel.py`・`autoclose.py`・`web_reply.py`・`commands.py`）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/ticket` | ハイブリッド | 全員 | 使い方の案内 | なし |
| `/ticket panel` | ハイブリッド | `manage_channels`＋Bot 権限 | パネルを設置。スラッシュで `support_roles` を省略すると、実行した人だけに見える `RoleSelect` の設定メニュー（設置前にプレビュー） | `channel` `category` `support_roles` `title` `description` |
| `/ticket edit` | ハイブリッド | `manage_channels`＋Bot 権限 | パネルのタイトル・説明文（Modal）とサポートロール（`RoleSelect`）を編集し、元メッセージを即時更新 | `message_id`（任意・候補から選択。省略時はそのチャンネルのパネル） |
| `/ticket list` | ハイブリッド | `manage_channels` | このサーバーのパネル一覧（チャンネル・メッセージ ID・ロール数・編集コマンド） | なし |
| `/ticket add` | ハイブリッド | `manage_channels`＋Bot 権限 | このチケットにメンバーを追加 | `member` |
| `/ticket remove` | ハイブリッド | `manage_channels`＋Bot 権限 | このチケットからメンバーを外す（個別の閲覧権限を削除） | `member` |
| `/ticket unclaim` | ハイブリッド | 担当者本人 or スタッフ | このチケットの担当を外す | なし |
| `/ticket close` | ハイブリッド | 作成者 or スタッフ（`manage_channels` or 設定済み管理者/Mod ロール） | 確認 Button 付きでチケットを閉じる（ボタンと同じ判定） | なし |
| `/ticket status` | ハイブリッド | `manage_channels` | 開いているチケット数を表示 | なし |
| `/ticket autoclose` | ハイブリッド | `manage_channels` | 無反応チケットの自動クローズ設定を確認・変更（既定 OFF） | `action`（`status` / `on` / `off` / `set`）`hours`（1〜720 時間）`grace_hours`（1〜720 時間） |
| `/ticket form` | ハイブリッド | `manage_channels` | 事前フォーム（作成前の質問）の使い方案内 | なし |
| `/ticket form show` | ハイブリッド | `manage_channels` | パネルの事前フォームの質問を表示 | `message_id`（任意・候補から選択。省略時はそのチャンネルのパネル） |
| `/ticket form add` | ハイブリッド | `manage_channels` | 事前フォームに質問を 1 つ追加（最大 5 問・形式 short/paragraph・必須/任意・文字数上限はクランプ） | `question` `style` `required` `max_length` `placeholder` `message_id` |
| `/ticket form remove` | ハイブリッド | `manage_channels` | 事前フォームから指定した番号（1 始まり）の質問を削除 | `number` `message_id` |
| `/ticket form clear` | ハイブリッド | `manage_channels` | 事前フォームの質問をすべて削除（質問なし＝すぐ作成に戻す） | `message_id` |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `tickets:panel:create` | Button | `message.id` → `ticket_panels` | チケットチャンネルを作成 |
| `tickets:claim` | Button | `channel.id` → `tickets` | スタッフが「担当する」（Embed の担当者欄を即更新し、ログにも残す） |
| `tickets:unclaim:confirm` | Button | `channel.id` → `tickets` | 担当者が「担当を外す」（Embed を「🙋 未担当」に戻す） |
| `tickets:close:request` | Button | `channel.id` → `tickets` | 閉じる確認を表示 |
| `tickets:close:confirm` | Button | `channel.id` → `tickets` | 会話ログを保存してチャンネルを削除 |
| `tickets:close:cancel` | Button | なし | 閉じるのをキャンセル |
| `tickets:form:submit` | Modal | `(guild_id, user_id)` → 保留状態（Tickets Cog の `_pending_ticket_forms`・15 分で失効） | 事前フォームの回答を送信（`add_view` では登録せず `on_interaction` で受ける） |
| `tickets:form:answer_a` 〜 `tickets:form:answer_e` | Modal TextInput | 同上 | 質問 1〜5 の回答欄（固定 5 スロット・`custom_id` に数字を埋め込まない） |

- チケット作成は `defer` 後に行い、チャンネル作成に失敗した場合はエラー Embed を返す。
- **事前フォームの Modal の `custom_id`**: `tickets:form:submit`（Modal 本体）・`tickets:form:answer_a`・`tickets:form:answer_b`・`tickets:form:answer_c`・`tickets:form:answer_d`・`tickets:form:answer_e`（質問 1〜5 の TextInput）。いずれも固定の文字列定数で、数字を含めない。Modal は `add_view` に登録せず `on_interaction` で受ける。
- **事前フォーム（作成前の質問・既定は質問なし）**: パネルごとに最大 5 問（`label` 45 文字・`style` short/paragraph・`required`・`max_length` は短文 1〜256 / 長文 1〜4000 にクランプ・`placeholder` 100 文字）を `ticket_panels.form_questions` に保存できる（`/ticket form ...` と Web の「事前フォームを編集する」から設定）。質問が無いパネルは従来どおりボタンですぐ作成する。質問があるパネルの「チケットを作成」を押すと `TicketFormModal` を出し、回答を `tickets.form_answers` に保存して、チケット作成直後の初回 Embed（`allowed_mentions=AllowedMentions.none()`）と会話ログ（Transcript）にだけ表示する。Modal の提出は `on_interaction` で受け、押した時点の質問スナップショット（保留状態）に対してサーバー側でも必須・文字数上限を再検証する（期限切れ・保留なしは fail-closed で作成しない）。
- **Web ダッシュボードからの返信（opt-in・既定 OFF）**: ギルドの `ticket_web_reply_settings.enabled` が ON のときだけ、`main.web_action` の `ticket.web_reply` から `Tickets.web_reply()` を呼んで返信を送る。送信の直前に DB のチケット状態（open・`closing` でない）、チャンネルの存在・種別（`guild.fetch_channel()`）、Bot の `view_channel`/`send_messages` 権限を再検証し（fail-closed）、`AllowedMentions.none()`・本文 1,800 文字クランプ・連続送信のレート制限（3 秒間隔・1 分 5 件）・送信者名の明示（`💬 **名前**（Web ダッシュボード）`）で送る。送信後は最終活動時刻を更新する（自動クローズの通知・クローズを取り消す）。監査ログ（`ticket.web_reply`）には本文を残さず、チケット ID・チャンネル ID・文字数・メッセージ ID だけを残す。
- **パネルの見た目**: タイトル・説明文は `ticket_panels.title` / `description` に保存し、空なら既定の文面を使う。`/ticket panel` はスラッシュで `support_roles` を省略すると設定メニューを開き、`RoleSelect`（複数可）でスタッフロールを選ぶ。`.!` の文字列指定（メンション・ID・名前）は従来どおり即時設置する互換を残す。
- **`/ticket edit`**: 引数の `message_id` は候補（`#チャンネル: タイトル`）から選べる。省略時は実行したチャンネルの最新パネル。DB の `guild_id` が実行したギルドと一致するパネルだけを対象にし、編集のたびに対象パネルの存在とギルドを DB で確認し直す。プレフィックス実行では本文入りのメニューを出さず、スラッシュ実行を案内する（非公開チャンネルの内容を公開返信に出さない）。
- **サポートロールの検証（選択時と確定時の 2 回）**: `@everyone`・`managed`（Bot・連携ロール）・削除済みロール・`administrator` は保存しない。モデレーション用の強い権限（`manage_messages` など）は、付与ではなくチャンネル上書きの参照ロールなので拒否せず警告にし、Bot／実行者より上位のロールも警告だけにする。判定は `services/tickets.evaluate_support_roles()`（Discord 非依存）に置き、Cog はロールを辞書にして渡して文面を組み立てる。`RoleSelect` の表示後にロールの権限が変わっていても、設置・保存の直前にもう一度検証して不適合なら書き込まない（シロ指摘）。
- **同時編集と再描画**: 編集の保存はパネル（メッセージ ID）ごとの `asyncio.Lock` で「DB 更新 → パネルメッセージ更新」を直列化し、古い内容が公開 Embed に残らないようにする。`expect_support_role_ids` はロールを変えるときも渡し、他の人の同時変更を検知したら保存しない。
- **応答と権限の再確認**: `/ticket edit`・`/ticket list` はスラッシュで先に `defer(ephemeral=True)` し、結果は実行者だけに返す。パネルのロックを取った後にも、実行者の権限・パネルの存在・チャンネルの閲覧権限を最新の状態で再確認する（待っている間に外された権限で保存しない）。チャンネルの有無を確認できない（権限不足・一時的なエラー）ときは閲覧・編集を許可しない。設置に成功したメニューは「設置済み」として、残ったボタンからの二重設置を拒否する。
- **公開範囲**: `/ticket list` はスラッシュでは常に実行者だけに返し、`.!` はチャンネル全員が読めるため、カテゴリ・ロール・メンバー個別の閲覧拒否も含めて「誰でも見られる」チャンネルのパネルだけを出す（`_publicly_viewable()`）。オートコンプリートは REST を呼ばず（レート制限対策）、キャッシュに無い・閲覧できないパネルは候補に出さない。入力がメッセージ ID の形なら、一覧の上限より先にその 1 件を直接引く。
- `@everyone` の閲覧を明示的に拒否し、作成者・サポートロール・Bot だけが見られる。
- 連番は `ticket_panels.counter` を `BEGIN IMMEDIATE` で原子的に増やす（同時押しでも重複しない）。
- チケットチャンネルが Discord 側で削除されていた場合は、作成時に `fetch_channel` で確認して `NotFound` のときだけ行を閉じる（作成者が新しいチケットを開けるように）。会話ログ（Transcript）を保存できない間はチャンネルを削除せず、もう一度「チケットを閉じる」で再試行できる。
- サポートロールに `@everyone` は指定できない（チケットが全員に公開されないように）。会話ログを保存できずチャンネルを残している間は、「終了処理中」として新しいチケットの作成を止める。
- 期限ものの `tasks.loop` は 1 件の失敗で止めず、送信に失敗したリマインダーは `next_attempt_at` で 5 分待って再試行する。通知のメンションは登録者本人だけを許可する。再試行は最大 5 回で、上限に達した通知は送信を諦めた終了状態として記録し、一覧や登録上限の枠に残さない（`services/reminders.retry_later` に集約）。
- 1 人 1 件。すでに開いているときは既存チャンネルを案内し、連打しても増えない。
- 閉じられるのは作成者かスタッフ（`manage_channels` / 管理者 / 設定済み管理者ロール）。担当はスタッフだけで、作成者は担当者になれない。
- **担当の解除**: 担当者が再度「担当する」を押すと「担当を外す」Button を出し、`/ticket unclaim` でも解除できる（本人またはスタッフ）。解除するとチケット冒頭の Embed を「🙋 未担当」に戻す。
- **`/ticket remove <member>`**: チャンネルの個別権限上書きを削除してメンバーを外す。作成者・Bot 自身・実行した本人は外せない。ロールで閲覧できるスタッフには効かない旨を結果 Embed に明記する。
- **自動クローズ**: ギルド単位の opt-in（既定 OFF・無反応 48 時間・猶予 24 時間、どちらも 1〜720 時間にクランプ）。無反応の時間が過ぎると作成者だけをメンションして「まもなく自動で閉じます」と事前通知し、猶予時間が過ぎても活動が無ければ会話ログを保存してからチャンネルを削除する。チケットへのメッセージ（Bot・Webhook を除く）で最終活動時刻を更新し、事前通知を解除する。終了処理は `autoclose_state` を `closing` に予約して 1 回だけ実行し（手動の「チケットを閉じる」は `closing` の行を閉じられない）、収集中の活動・設定の無効化では閉じない。確定後に削除へ失敗しても `pending_delete` のまま次の周期で会話ログを再送せず削除だけ再試行し、手動の「チケットを閉じる」からも削除だけ再試行できる。開いているチケットのチャンネル ID は `cog_load` と各周期で DB から復元するので、名前が変わったチャンネルでも活動を拾う。チャンネル削除・権限不足・会話ログの取得失敗などはチケットを閉じずにスキップし、理由を監査ログへ 1 回だけ残して 30 分待たせる（`ticket.autoclose.skipped` / `autoclose_retry_at`）。`/ticket autoclose` の `status`・`off` は時間指定を受け付けない。
- 終了時は直近 500 件の会話を Markdown（`.md`）にまとめ、ログチャンネルへ添付送信する。ログ未設定なら作成者の DM、それも失敗したら「保存先が未設定」と案内する。
- **Transcript は公開チャンネルへ送らない**: 送信の直前に、`guild.fetch_channel()` でログチャンネルを Discord から取り直し（キャッシュは権限変更が Gateway で届くまで古い）、`cogs/ui.py` の `private_log_channel_problem()` で `@everyone` から閲覧できないことを確認する。公開に変わっていた・削除されている・権限を確認できない場合は、そのチャンネルには**絶対に添付せず**、警告ログ＋管理者（オーナー・管理者権限/管理者 Mod ロール）への DM＋作成者への DM に切り替え、閉じた人には警告 Embed を返す（同じ理由の管理者 DM は再試行で繰り返さない）。チケット作成・担当決定の通知も同じ取り直しと判定を通す（2026-12-12・Manus レビュー `[高]` 対応）。

## cogs/polls.py — 投票・アンケート

- **機能概要**: タイトルと 2〜5 個の選択肢からボタン式アンケートを投稿する。投票はリアルタイム集計（票数・割合・バー・投票者）し、作成者かモデレーターが締め切れる。匿名モードでは投票者を表示しない。
- **ロード方法**: 常時ロード。`cog_load()` で投票 View を `bot.add_view()` に登録する。
- **依存**: `services/polls`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/poll` | ハイブリッド | 全員 | アンケートを作成 | `title` `options` `multiple` `anonymous` `duration` |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `poll:vote:a` | Button | `message.id` → `polls` / `poll_votes` | 選択肢 A に投票（再押下で取り消し） |
| `poll:vote:b` | Button | 同上 | 選択肢 B |
| `poll:vote:c` | Button | 同上 | 選択肢 C |
| `poll:vote:d` | Button | 同上 | 選択肢 D |
| `poll:vote:e` | Button | 同上 | 選択肢 E |
| `poll:mine` | Button | `message.id` → `poll_votes` | 自分の投票内容をエフェメラル表示 |
| `poll:reset` | Button | `message.id` → `poll_votes` | 自分の投票をすべて取り消す |
| `poll:end` | Button | `message.id` → `polls` | 締切の確認画面をエフェメラルで出す（作成者 or `manage_messages` を検証。押しただけでは締め切らない） |
| `poll:end:confirm` | Button | 確認画面の View が対象のアンケートのメッセージを持つ（エフェメラル・`view_states` には保存しない） | 確認画面の「アンケートを締め切る」（押下時にアンケートと権限を再検証。再起動後など対象が分からないときは期限切れとして案内だけ） |
| `poll:end:cancel` | Button | 同上 | 確認画面の「キャンセル」（何も変更せず確認画面のボタンを外す） |

- 集計は `█████░░░░░ 50% (3票)` のバー付きで、投票のたびにリアルタイム更新する。
- 単一選択では別の選択肢を押すと投票先が置き換わる。複数選択では各選択肢をトグルできる。
- 選択肢は `|` または改行区切りで 2〜5 個。重複・長すぎる選択肢は拒否する。
- `duration`（例: `30m`・`2h`）を指定すると `tasks.loop`（20 秒間隔）が期限に自動で締め切り、Embed とボタンを更新する。Embed には締切時刻を `<t:...:R>` で表示する。
- **締切は 2 段階**: 赤い「🔒 締め切る」を押すと、押した人にだけ見える確認画面（「このアンケートを締め切りますか？」・対象のタイトル・選択肢の数・再開できない旨）を出し、「アンケートを締め切る」を押して初めて締め切る（誤タップで終了しない）。確認画面の View は対象のアンケートのメッセージをその場で持ち、`cog_load()` では対象なしの `PollEndConfirmView()` を `add_view` に登録して、再起動後に残った確認画面の押し直しは「この確認は期限切れです」とだけ返す（二重に締め切らない）。締切後の結果表示は、これまでどおり押されたアンケートのメッセージを直接更新し、失敗したら `_PENDING_DISPLAY` で 20 秒周期の再試行に回す。
- 締切時の表示更新は、手動締切では押されたメッセージを直接 `edit_original_response()` で更新し（再取得に依存しない）、自動締切ではチャンネルからメッセージを再取得して更新する。失敗（DB 例外を含む）は保留に登録して 20 秒周期で再試行するが、メッセージの取得／編集が `NotFound` または `Forbidden` の場合は保留を外して再試行しない。

## cogs/reminders.py — リマインダー

- **機能概要**: `/remind set 10m 内容` で登録し、期限到来時にメンションで通知する。SQLite に保存するため再起動しても消えない。
- **ロード方法**: 常時ロード。`tasks.loop`（20 秒間隔）は `on_ready` で開始し、`cog_unload()` で停止する。
- **依存**: `services/reminders`・`services/duration`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/remind` | ハイブリッド | 全員 | 使い方の案内 | なし |
| `/remind set` | ハイブリッド | 全員 | リマインダーを登録 | `when` `content` `destination`（このチャンネル / DM） |
| `/remind list` | ハイブリッド | 全員 | 自分のリマインダー一覧 | なし |
| `/remind cancel` | ハイブリッド | 全員 | 自分のリマインダーを取り消し | `number` |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `reminders:snooze_short` | Button | `message.id` → `reminders.message_id` | 10 分後に同じ内容で再通知 |
| `reminders:snooze_long` | Button | 同上 | 1 時間後に再通知 |
| `reminders:complete` | Button | 同上 | 完了にする（一度きり） |

- 通知は本人だけが操作できる。スヌーズ・完了は一度きりで、押したあとはボタンを外して文面を更新する。
- DM 指定で送れない（DM 拒否など）場合は、元のチャンネルへ自動でフォールバックする。
- 1 人 25 件まで。送信先が削除済みの場合は送信済みとして片付ける。

## cogs/tags.py — カスタムタグ

- **機能概要**: サーバーごとの定型文・FAQ を登録し、`/tag get 名前` で呼び出す。利用回数を記録する。
- **ロード方法**: 常時ロード。
- **依存**: `services/tags`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/tag` | ハイブリッド | 全員 | 使い方の案内 | なし |
| `/tag set` | ハイブリッド | 全員 | タグを登録・更新 | `name` `content` |
| `/tag get` | ハイブリッド | 全員 | タグを表示 | `name` |
| `/tag list` | ハイブリッド | 全員 | タグ一覧 | なし |
| `/tag delete` | ハイブリッド | 登録者 or `manage_messages` | タグを削除 | `name` |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `tag:select` | Select | なし（選択値がタグ名） | 一覧から選んだタグをその場で表示し、利用回数を加算 |

- タグ名は英小文字・数字・`-`・`_` の 32 文字以内。内容は 1800 文字以内。メンションは `allowed_mentions=none` で飛ばさない。
- 本文の `{user}` `{mention}` `{server}` `{channel}` は呼び出した人・チャンネルで展開される（未知の `{}` はそのまま）。
- 一覧の Select は最大 25 件。それ以上は `/tag get 名前` を使う。
- `/tag delete` は、モデレーター（`administrator` / `manage_messages`）は無条件、権限のない作者だけ**読んだときの作者を条件にした DELETE**（`expected_author_id`）にし、
  確認してから削除するまでの間に上書き・削除されていたら消さずに理由（上書き／削除済み）を返す（Web の 🏷️ タグと同じ扱い）。

## cogs/autorespond.py — キーワード自動応答

- **機能概要**: メッセージに含まれるキーワード（完全一致 / 部分一致 / 前方一致 / 安全な正規表現）に一致したら定型文を自動で返信する。ギルドごとの opt-in（既定 OFF）。
- **ロード方法**: 常時ロード。`on_message` リスナーで判定する。
- **依存**: `services/autoresponder`・`services/ngword`・`services/guild_settings`・`services/logging`。
- **安全ガード**: Bot・Webhook・他 Bot・DM・システムメッセージは無視。1 メッセージにつき最初に一致した有効な 1 ルールだけ。同じルール×同じチャンネル／同じユーザーにクールダウン（`cooldown_seconds`・既定 10 秒・0 で無効・最大 3600 秒）。除外ロール・除外チャンネル（スレッドは親チャンネルも照合）・許可ロール（設定時はそのいずれかを持つ人だけ）。返信は必ず `AllowedMentions.none()` を付ける。全体ドライラン（`guild_settings.dry_run`）中は送信せず、詳細監査ログが ON なら `autoresponder_dry_run` を記録する。NGワードフィルタが有効なギルドでは、NGワードに一致する投稿には自動応答しない。
- **キャッシュ**: 設定・ルール（有効時のみ NGワードの登録も）を 10 秒キャッシュする（`CACHE_TTL_SECONDS`）。コマンドからの変更は `invalidate_cache()` で即座に捨てる。Web からの変更は最大 10 秒で反映される。OFF のギルドはキャッシュされた OFF 判定で抜ける。
- **監査ログ**: 管理操作は `autoresponder_admin_action`、実際の返信は `autoresponder_reply`（ルール番号・種別・メッセージ ID のみ。投稿本文は残さない）、ドライランは `autoresponder_dry_run`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/autorespond` | ハイブリッド | 管理者/Mod | 状態と使い方の案内（サブコマンドなしと同じ） | なし |
| `/autorespond status` | ハイブリッド | 管理者/Mod | 有効/無効・ルール数・返信回数・クールダウン・除外/許可ロール・ドライラン状態を表示 | なし |
| `/autorespond toggle` | ハイブリッド | `manage_guild` | ON / OFF を切り替え | `state`（任意・on/off） |
| `/autorespond add` | ハイブリッド | `manage_guild` | ルールを追加（1〜100 文字・重複不可・50 件まで） | `trigger_type` `trigger` `reply` |
| `/autorespond remove` | ハイブリッド | `manage_guild` | 番号を指定してルールを削除 | `rule_id` |
| `/autorespond list` | ハイブリッド | 管理者/Mod | 登録ルールの一覧（実行した人だけに表示） | なし |
| `/autorespond cooldown` | ハイブリッド | `manage_guild` | クールダウン秒数を設定（0〜3600・範囲外はクランプ） | `seconds` |
| `/autorespond exclude` | ハイブリッド | `manage_guild` | 除外ロール・除外チャンネルの追加/削除（省略時は状態表示） | `role` `channel` `state`（すべて任意） |
| `/autorespond allow` | ハイブリッド | `manage_guild` | 許可ロールの追加/削除（省略時は現在値を表示） | `role` `state`（任意） |
| `/autorespond test` | ハイブリッド | 管理者/Mod | 入力した文章が一致するかテスト（実行した人だけに表示・保存しない） | `text`（1000 文字まで） |

### 永続 View

なし。

- 返信本文の `{user}` `{mention}` `{server}` `{channel}` は 1 回だけ展開される（展開後は Discord の 1 メッセージ上限 2000 文字に収める）。
- `add` は `種別 トリガー 返信本文` の順で指定する（スラッシュは種別を選択肢から選び、プレフィックスも同じ順で打つ）。
- `on_message` で例外が起きても他のリスナーを止めないよう捕捉してログに残す。返信の HTTP 失敗時はヒット数を増やさない。

## cogs/afk.py — AFK（離席中）

- **機能概要**: `/afk 理由` で離席中を登録し、メンションされたときに理由を自動返信する。本人が通常のメッセージを送ると自動解除し、おかえりなさいを表示する。
- **ロード方法**: 常時ロード。
- **依存**: `services/afk`。
- **表示**: 理由は誰でも入力できるため、Bot のメッセージに出す直前に 1 行へまとめてマークダウンをエスケープする（`display_reason()`。保存する値は変えない）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/afk` | ハイブリッド | 全員 | 離席中を登録 | `reason`（任意） |

### 永続 View

なし。

- 自動返信はメッセージ 1 件につき 1 回だけ。Bot と自分自身へのメンションは対象外。
- 離席中のメンション件数を記録し、本人が戻って AFK を解除したときに「おかえりなさい！離席時間: 12分 ／ 離席中のメンション: 3 件」とまとめて表示する。

## cogs/event.py — イベント募集（RSVP）

- **機能概要**: 参加ボタン付きのイベント募集を投稿し、参加・仮参加・キャンセル待ち（定員超過時の自動繰上げ＋DM）・開始前リマインド・開始時刻での自動締切を行う。ギルドごとの明示 opt-in（**既定 OFF**）で、OFF の間は作成・新規の参加を受け付けない（取り消しと主催者・`manage_guild` の締切／中止はできる）。
- **ロード方法**: 常時ロード。`cog_load()` で参加 View（`EventRsvpView`）と中止の確認 View（`EventCancelConfirmView`）を `bot.add_view()` に登録し、`on_ready` で `tasks.loop`（20 秒間隔）を開始する。`cog_unload()` で停止する。
- **依存**: `services/event`・`services/view_state`（中止の確認）・`services/logging`（`event_admin_action`）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/event`（引数なし） | ハイブリッド | 全員 | 使い方と設定の概要 | なし |
| `/event create` | ハイブリッド | 全員（作成できるのは opt-in が ON のギルド） | 参加ボタン付きの募集を投稿 | `title` `starts_at` `capacity` `description` `channel` `reminder_minutes` |
| `/event list` | ハイブリッド | 全員 | これから始まるイベントの一覧（開始が近い順） | なし |
| `/event edit` | ハイブリッド | 主催者 または `manage_guild` | 受付中のイベントの内容を変更 | `event_id` `title` `starts_at` `capacity` `description` `reminder_minutes` |
| `/event close` | ハイブリッド | 主催者 または `manage_guild` | 参加受付を締め切る | `event_id` |
| `/event cancel` | ハイブリッド | 主催者 または `manage_guild` | イベントを中止（確認 Button） | `event_id` |
| `/event remind` | ハイブリッド | 主催者 または `manage_guild` | 参加者に開始前のリマインドを今すぐ送る | `event_id` |
| `/event status` | ハイブリッド | `manage_guild` | 設定と件数 | なし |
| `/event toggle` | ハイブリッド | `manage_guild` | ON/OFF の切替（`state` 省略で反転） | `state` |
| `/event reminder` | ハイブリッド | `manage_guild` | 既定の開始前リマインドの分数（0 でなし） | `minutes` |
| `/event timezone` | ハイブリッド | `manage_guild` | 開始日時の解釈に使う IANA タイムゾーン | `timezone` |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `event:join` | Button | `message.id` → `events` / `event_rsvps` | 参加を登録（定員に達していればキャンセル待ち・順番を返す・繰上げは DM） |
| `event:maybe` | Button | `message.id` → `events` / `event_rsvps` | 仮参加を登録（参加から仮参加に変えると枠を空けてキャンセル待ちを繰り上げ） |
| `event:leave` | Button | `message.id` → `events` / `event_rsvps` | 参加・仮参加・キャンセル待ちを取り消す（参加の取り消しで枠が空けばキャンセル待ちを繰り上げ） |
| `event:cancel:confirm` | Button | 確認メッセージの `message.id` → `view_states`（kind `event_cancel`・`event_id` / `actor_id`） | イベントを中止（確認を開いた本人だけ・`claim()` で二重実行を防ぐ） |
| `event:cancel:abort` | Button | 同上 | 中止をやめる（状態を削除） |

- 押下結果はすべてエフェメラルで返し、募集メッセージの Embed（人数・参加者・キャンセル待ち）をメッセージ単位のロックで更新する。中止・締切・開始時刻経過・無効化後の新規参加は拒否する。キャンセル待ちの順番は並んだ時刻の古い順。
- 開始前リマインドは `claim_reminder()` で 1 回だけ送信権を取り、参加者（`going`）だけをメンション（`AllowedMentions` で参加者のみ許可・`roles=False`・`everyone=False`）。参加者が多いときは 2000 文字を超えないよう分割して順に送り、進捗（`reminder_sent_count`）を残して途中失敗時は未送信の人だけに再送する。参加者 0 人・失敗・例外の回は送信権を戻して次の周期で再確認する。手動リマインド（コマンド・Web）は同じイベント単位のロックで直列化し、送信前に `reminded_at` を記録（5 分のクールダウン・開始時刻経過と中止は拒否）。表示更新に失敗した募集メッセージは `display_pending` で成功するまで再試行する。
- 中止の確認 Button は押下時に主催者か現在の `manage_guild` を再確認する（確認を開いたあとに権限を失った管理者は中止できない）。`/event remind` には 1 人 1 分 2 回の cooldown がある。
- **管理向け設定コマンドの返信は実行者だけに**: `/event status`・`/event toggle`・`/event reminder`・`/event timezone`（`manage_guild`）は、スラッシュ実行では `ephemeral=True` で保留し、`personal_reply(..., force_ephemeral=True)` で返す。全員・主催者向けのコマンド（`create`・`list`・`edit`・`close`・`cancel`・`remind`・`/event`）は従来どおり `ephemeral_public_commands` に従い、公開の告知はチャンネルに残る。
- Web ダッシュボード用に `web_create` / `web_close` / `web_cancel` / `web_remind` を持つ（`main.web_action` の `event.create` / `event.close` / `event.cancel` / `event.remind` から呼ぶ。対象が同じギルドのイベントか、`expected_revision`、投稿先の権限を確認する）。

## cogs/giveaway.py — 抽選

- **機能概要**: `/giveaway start 1h 景品 3` で参加ボタン付きの抽選を投稿し、期限到来時に自動で抽選・結果発表する。再抽選にも対応。
- **ロード方法**: 常時ロード。`cog_load()` で参加 View を登録し、`tasks.loop`（20 秒間隔）を `on_ready` で開始する。
- **依存**: `services/giveaway`・`services/duration`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/giveaway` | ハイブリッド | 全員 | 使い方の案内 | なし |
| `/giveaway start` | ハイブリッド | `manage_guild` | 抽選を開始 | `when` `prize` `winners` `channel` `required_role` |
| `/giveaway list` | ハイブリッド | 全員 | 抽選一覧 | なし |
| `/giveaway end` | ハイブリッド | `manage_guild` | 即時に締め切って抽選 | `message_id` |
| `/giveaway edit` | ハイブリッド | `manage_guild` | 開催中の景品・当選人数・締切延長を変更 | `message_id` `prize` `winners` `extend` |
| `/giveaway reroll` | ハイブリッド | `manage_guild` | 既当選者を除いて再抽選 | `message_id` |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `giveaway:join` | Button | `message.id` → `giveaways` / `giveaway_entries` | 抽選に参加（重複参加は不可・必須ロールを検証） |
| `giveaway:leave` | Button | エフェメラル `message.id` → `view_states`（kind `giveaway_leave`） | 参加を取り消す（間違えて参加したときの辞退） |

- Embed に参加者数・当選確率（例: 約 25.0%）・相対時刻 `<t:...:R>` を表示する。条件（必須ロール）も明記する。
- 「参加する」を押したときのエフェメラルに「🚪 参加を取り消す」を出し、ワンタップで辞退できる（GiveawayBot の「間違えて参加しても抜けられない」を解消）。参加・辞退のたびに元の抽選 Embed（参加者数・当選確率）を即時更新する。
- 再抽選は既当選者を DB（`giveaways.winner_ids`）から除外する（GiveawayBot の「同じ人がまた当たる」不満を潰す）。
- 当選時はチャンネルでのメンションに加え、当選者へ DM で通知する（送れない人は黙ってスキップ）。
- 必須ロールは参加ボタンを押した時点で検証する。

## cogs/announce.py — 定期アナウンス

- **機能概要**: 毎日・毎週の決まった時刻に、決まった文面を Embed で自動投稿する。作成しただけでは OFF で、`/announce toggle` か Web ダッシュボードで明示的に ON にしたものだけが投稿される。
- **ロード方法**: 常時ロード。`cog_load()` で削除の確認 View を `bot.add_view()` に登録し、`on_ready` で `tasks.loop`（20 秒間隔）を開始する（リロード時はすでに ready なら `cog_load()` から開始する）。`cog_unload()` で停止する。
- **依存**: `services/announce`（設定・予定計算・冪等キー）・`services/view_state`（削除の確認）・`services/logging`（`announce_sent` / `announce_admin_action`）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `.!announce` | ハイブリッド（グループ・`invoke_without_command`。`fallback` がないためスラッシュには出ません） | 全員 | 使い方の案内 | なし |
| `/announce list` | ハイブリッド | `manage_guild` | 登録済みの一覧（番号・状態・投稿先・予定・次回・送信回数・前回のエラー） | なし |
| `/announce add` | ハイブリッド | `manage_guild` | 作成（既定 OFF） | `name` `channel` `when` `content` `title` `timezone` |
| `/announce edit` | ハイブリッド | `manage_guild` | 投稿先・時刻・本文・見出し・タイムゾーンの変更 | `announcement_id` ほか任意 |
| `/announce toggle` | ハイブリッド | `manage_guild` | ON / OFF（応答に「変更前 → 変更後」）。ON の前に投稿先と Bot の権限を再確認 | `announcement_id` `state` |
| `/announce test` | ハイブリッド | `manage_guild` | いますぐ 1 回投稿（予定の回は消費しない） | `announcement_id` |
| `/announce remove` | ハイブリッド | `manage_guild` | 確認 Button 付きで削除 | `announcement_id` |

- 番号（`announcement_id`）は `services/announce.list_all()` の並び（新しい順）の `#1`〜 に合わせた **DB の `id`**（`/announce list` に `#<id>` を表示する）。
- 時刻は `毎日 09:00` / `毎週月曜 09:00` / `09:00`（＝毎日）の形で受け付ける（英語の `daily` / `weekly mon` も可）。タイムゾーンは IANA 名（既定 `Asia/Tokyo`）。

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `announce:remove:confirm` | Button | `message.id` → `view_states`（kind `announce_remove`） | 定期アナウンスを削除する（押した人の `manage_guild` を毎回検証） |
| `announce:remove:cancel` | Button | 同上 | 削除しない |

### 安全対策

- **同じ回を二度投稿しない**: 送信の前に「その回の実際の時刻（UTC）」を冪等キーとして `announcements.last_slot` に条件付き UPDATE で書き、書けた 1 回だけが送信する。確保は **`enabled = 1`・「読んだときの `next_run_at`」・「読んだときの設定の世代 `revision`」** も条件にする（読んだあとに OFF・時刻/文面の変更があったら送らない）。確保のあとも最新の行を読み直し、投稿先・見出し・名前・本文は最新のものを使う（見出し・名前だけの編集も反映する）。`next_run_at` も同じ UPDATE で次の回へ進めるため、送信に失敗しても同じ回を連投しない。**送信できた回だけ**を `mark_sent()`（`last_slot` / `last_sent_slot` と、実際に送った内容の行の `revision` を条件にした UPDATE。同じ回は二度計上しない）で最終送信時刻と送信回数に記録し、失敗した回は `last_error` だけを残す（`mark_error` も `next_run_at` / `last_slot` と実際に送った内容の行の `revision` を条件にし、記録するまでの間にさらに設定が変わっていたら、古い結果で新しい設定を上書きしない）。Bot の停止中に過ぎた回は、起動後に最新の 1 回だけを投稿する（毎週は 8 日前までさかのぼる）。
- **確認と送信の間の変更**: 確保したあとの読み直しと、`channel.send()` を呼ぶ**直前の読み直し**の両方で、OFF・削除・投稿先の変更を見る（投稿先が変わった回は見送り、次の回から新しい投稿先へ送る）。ただし `channel.send()` を呼んだ後に OFF にされた場合は、すでに送信を始めたその 1 件を取り消せない（隙間を最小にする仕様。SPEC 9.21）。
- **メンションを飛ばさない**: 送信は Embed＋`AllowedMentions.none()`（`tests/test_announce.py` が AST で強制）。文面に `@everyone` を書いても通知されない。
- **タイムゾーンと夏時間**: 時刻はアナウンスごとの IANA タイムゾーンで解釈し、`zoneinfo` で毎回計算し直す（アメリカ・ヨーロッパの夏時間の切り替えでも現地の 09:00 に投稿する）。存在しない時刻（春の切り替え）はその地域の解決結果に従う。
- **投稿先の検証**: 作成・変更・ON のたびに、投稿先がこのサーバーのテキストチャンネルで Bot が投稿できるかを確かめる。送信の直前にも権限を確認し、失われていたら送らずに理由を残す。
- **既定 OFF・明示 opt-in**: 作成時は `enabled = 0`。ON にできるのは `manage_guild`（または管理者）だけ。

## cogs/tools.py — 便利ツール

- **機能概要**: サイコロ（`2d6+3`）、候補からのランダム選択、コイントス、Modal で Embed を作成して投稿する。
- **ロード方法**: 常時ロード。`cog_load()` で Embed 作成ボタンの View を登録する。
- **依存**: `services/tools`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/dice` | ハイブリッド | 全員 | サイコロを振る | `notation`（任意・既定 `1d6`） |
| `/choose` | ハイブリッド | 全員 | 候補から 1 つ選ぶ | `options` |
| `/coinflip` | ハイブリッド | 全員 | コイントス | なし |
| `/embed create` | ハイブリッド（`fallback`） | `manage_messages` | Embed 作成フォームを開く（プレフィックスは `.!embed`） | `channel`（任意） |
| `/embed edit` | ハイブリッド | `manage_messages` | Bot が投稿した Embed を Modal で後から編集 | `message_id` `channel`（任意） |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `tools:embed:open` | Button | `message.id` → `view_states`（kind `tools_embed`、投稿先チャンネル） | Embed 作成 Modal を開く |
| `tools:embed:edit` | Button | `message.id` → `view_states`（kind `tools_embed_edit`、対象チャンネルとメッセージ ID） | `.!` プレフィックスから Embed 編集 Modal を開く |

- Modal の送信時にも `manage_messages` を再検証する。タイトル・本文・色・フッターは `services/tools.normalize_embed` で長さと色形式を検証する。
- `/embed edit` は Bot 自身が投稿した Embed だけを対象にし、既存の内容を Modal に初期表示する（投稿後に直せない、という不満を潰す）。プレフィックス（`.!embed edit`）ではボタンを押してからフォームを開く（Modal はボタン操作から開く）。

## cogs/info.py — 情報・統計

- **機能概要**: ユーザー情報（参加日・アカウント作成日・ロール・処罰件数）、サーバー統計（メンバー・Bot 数・チャンネル数・ブースト）、アバター拡大、応答速度（Gateway / DB / 稼働時間 / バージョン）を表示する。
- **ロード方法**: 常時ロード。
- **依存**: `services/info`（`services/moderation` の履歴を集計）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/userinfo` | ハイブリッド | 全員 | ユーザー情報を表示 | `member`（任意） |
| `/serverinfo` | ハイブリッド | 全員 | サーバー統計を表示 | なし |
| `/avatar` | ハイブリッド | 全員 | アバターを拡大表示 | `member`（任意） |
| `/ping` | ハイブリッド | 全員 | 応答速度・稼働時間を表示 | なし |
| `/dashboard` | ハイブリッド | 全員 | Web ダッシュボードの公開 URL と、管理者 / 一般メンバー別の使い方を表示（リンクボタン付き） | なし |

### 永続 View

なし。

---

## 一般コマンドの返信を実行者だけに表示する（`ephemeral_public_commands`）

`guild_settings.ephemeral_public_commands`（既定 `False`）を ON にすると、**スラッシュコマンドで実行した一般向けコマンドの返信が実行した本人にだけ見える**（`ephemeral=True`）。`/setup` の完了ダッシュボードの「👁️ 一般コマンドの表示を切り替え」と、Web ダッシュボードの「管理設定 → 一般コマンドの返信の見え方」から切り替えられる。

- 返信は `cogs/ui.py` の `personal_reply(ctx, ...)` に統一する（内部で `ephemeral_public_enabled(ctx)` を見て `ephemeral` を決める。設定はギルド単位で、`.!` プレフィックス実行時は常に通常表示）。`force_ephemeral=True` を渡すと、ギルドの設定に関係なく**スラッシュ実行だけ**実行者に表示する（対象者のメンションや処置の理由を含む管理者向けの一覧に使う。プレフィックス実行は通常返信）。
- 対象（個人の確認・ツール系）: `help`・`userinfo`・`serverinfo`・`avatar`・`ping`・`dashboard`・`dice`・`choose`・`coinflip`・`rank`・`leaderboard`・`tag` 一式・`afk`・`remind` 一式・`giveaway list`・`rolepanel list`・`welcome status`・`antiraid status`・`antibot status`・`ticket status`。
- 対象外（全員に見せる必要があるもの）: パネル / 抽選 / 投票の**投稿そのもの**、ウェルカムのプレビュー送信、管理・荒らし対策の処置（`/warn` など）、`/setup` のウィザード。ただし**対象者のメンションや処置の理由を含む管理者向けの一覧**（`/warnrule list`）は、ギルドの設定に関係なく `personal_reply(..., force_ephemeral=True)` でスラッシュ実行を実行者だけに表示する（プレフィックス実行は通常返信）。
- **`.!` プレフィックスの制約**: Discord の仕様上、通常のメッセージは ephemeral にできない（`discord.py` の `Context.send` も interaction 以外では `ephemeral` を無視する）。この制約はテストでも固定している。

---

## 命名・衝突防止メモ

- 永続 View の `custom_id` は `機能:操作[:識別子]` の形式（英小文字・アンダースコアのみ、動的な値や数字は埋め込まない）。ステップごとに別 ID を割り当て、`custom_id` の重複を防いでいる。
- Cog から DB やコアロジックを直接触らず、`services/` の関数を呼ぶ（[`../AGENTS.md`](../AGENTS.md) 第 1 章。[`../services/README.md`](../services/README.md)）。
- 同じ `custom_id` を 2 か所で使うと、後から登録した View が優先され、ボタンが意図しない動作になる。`tests/test_structure.py` が重複・命名・カタログ記載を機械的に検査する。
- 永続 Button の状態（対象ユーザー・実行した処置・解除済みかどうかなど）は `message.id` をキーに SQLite から引く（[`../SPEC.md`](../SPEC.md) 第 6 章）。
