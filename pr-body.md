## 概要

ゆうしの要望（Jev AI の判定をコンソールで見たい）と、シロの安全条件（2 段階・既定 OFF・ローカル標準出力限定・ログ注入対策）にもとづく **UX 改善⑤「Jev デバッグ出力」** と、**PR #16 の CodeRabbit 未解決指摘 12 件**の精査・修正をまとめた PR です。マージ済みの PR #16 のスレッドに残っていた指摘のうち、現在の `main` で未修正だった 11 件を修正し、1 件（`cogs/antiraid.py` の Heat 加算方針のサービス層移設）は理由つきで見送りました。

`main` に先にマージされた PR #26 / #33（Kilo Code の指摘修正）は取り込み済みで、`tests/test_antispam.py` のテスト追加位置が重なった 1 か所だけ両方を残して解消しています（招待判定は main 側の `extract_invite_codes()` の作りと、こちらのスキーム無し招待のパス条件を併用）。

## 変更内容

### 1. UX 改善⑤: Jev デバッグ出力（2 段階・既定 OFF・ローカル標準出力限定）

`services/ai_moderation.py` の `AiConfig` に 2 つのフラグを追加し、判定のたびに 1 行だけ出します。

| 環境変数 | 既定 | 出力 |
| --- | --- | --- |
| `JEV_DEBUG_LOG` | `false` | `Jev debug: status=judged score=89 category=harassment confidence=0.90 chars=16 model=jev-1.14.0 band=out reason=score_out` |
| `JEV_DEBUG_LOG_CONTENT` | `false` | 上に `text='…マスク済み本文…'` を追加（**`JEV_DEBUG_LOG` と両方 ON のときだけ**） |

- **出し先は `logger`（標準出力）だけ**。Discord のチャンネル・Web 画面・`ai_detections` テーブルには、どちらのフラグでも何も流しません（キャッシュ命中時は `status=cached` で同じ 1 行）。
- **ログ注入対策**: 本文とメタ項目は制御文字（`\r` / `\n` / `\t` / ANSI エスケープの ESC など）を空白に置換して 1 行にまとめ、1 項目 **240 文字**（`DEBUG_LOG_TEXT_MAX_CHARS`）で切ります（`sanitize_log_value()`）。
- 本文は `normalize_text()` のマスク済み（`@user` / `@role` / `:emoji:` / `[url:…]` / `[email]` / `[phone]`）のもの。ギルドの opt-in は本文の保存への同意ではないため、既定は点数だけ（本文は別フラグ）にしています。
- 設定は `.env` / `.env.example`（`.!update` の自動追記の対象）。`SPEC.md` 9.11「3. 入力テキストの圧縮とプライバシー保護」と `services/README.md` に仕様を明記しました。

### 2. PR #16 の CodeRabbit 未解決指摘（12 件）の対応

| # | 指摘 | 対応 |
| --- | --- | --- |
| 1 | `cogs/antiraid.py` 1828: 適用前にも最新のスローモード値を取得して | **修正**。`_guard_channel()` が `channel.edit` の前に `bot.fetch_channel()` で最新状態を取り直し、その値で「すでに同秒数以上なら触らない」判定と `original_delay` の保存を行う（古い 0 秒を保存して、あとで 30 秒の設定を 0 秒へ戻すのを防ぐ）。取得できないときはスローモードを変更せず通知のみ（fail-open）。復元側は従来どおり API の値で判断 |
| 2 | `cogs/antiraid.py` 1904: Heat 書き込みの失敗でクラスタ全体を中断しない | **修正**。参加者ごとに `_add_cross_heat()` の例外を隔離し、成功した人の加算・一時スローモード・通知を続行。失敗した人は `_add_cross_heat()` が自分のクールダウン予約を戻すので次の検知で再試行できる |
| 3 | `cogs/antiraid.py` 2038: Heat 加算方針とクールダウン状態をサービス層へ | **見送り**（理由は下記） |
| 4 | `cogs/antiraid.py` 2055: クールダウンは投稿到着時刻ではなく処理時刻で | **修正**。`_handle_cross_spam()` はクラスタ判定に到着時刻（`now`）を使い、通知・Heat のクールダウンだけ `_monotonic()`（処理時刻）で測る。`_flush_deferred_cross()` と意味を統一 |
| 5 | `services/antispam.py` 48: スキーム無しの招待でもコードに続く別パスを除外 | **修正**。`(?!/[^\s])` にして、`discord.gg/abc/_archive` のような余分なパスを除外（末尾スラッシュ `discord.gg/abc/` は招待のまま） |
| 6 | `services/antispam.py` 127: 囲まれた URL のクエリ末尾を保持 | **修正**。`_url_parts()` で末尾句読点を削り直さない（外側の句読点・角括弧は呼び出し側で処理）。`[https://example.com/?q=abc!]` と `[…?q=abc]` が別リンクになる |
| 7 | `services/antispam.py` 239: マスク付きリンクの表示名を本文類似の根拠にしない | **修正**。`_text_without_links()` が `[表示名](URL)` を表示名ごと除去（別 URL を貼っただけの複数人を同じ文面と見なさない）。リンクの共有は別枠で数える |
| 8 | `services/antispam.py` 488: 上限超過でも同一ユーザーの既定判定は核を比較 | **修正**。`is_similar()` は全文が 600 文字を超えたとき核で比較を続け、核も上限を超える場合だけ完全一致とする |
| 9 | `services/slowmode.py` 128: 確定したガードを再読み取りせず返す | **修正**。`begin()` は書き込んだ値から `ChannelGuard` を組み立てて返す（コミット後の SELECT 失敗で、スローモードの変更・通知に進めなくなるのを防ぐ） |
| 10 | `services/slowmode.py` 158: ステータスにはコミット済みのガードだけ | **修正**。`active_guards()` は `db.read()` で読む（ロールバックされる未コミット行を表示しない） |
| 11 | `tests/test_antispam.py` 301: リンク合算の誤実装で落ちる入力に | **修正**。現在の投稿者が両方、過去の 2 人が片方、別の 1 人がもう片方（全体 4 人・リンク別 3 人と 2 人）に変更し、単一リンクで 4 人そろう正例も追加 |
| 12 | `tests/test_antispam.py` 531: 比較上限の正例はソルトを除いた核も変える | **修正**。核を 1 文字変えた組（両方の核が上限内）に変更し、核も上限超過の負例と組み合わせて「上限内でだけファジー比較」を固定 |

**#3 を見送った理由**: 指摘は `_add_cross_heat()`（ユーザー別クールダウン＋Heat 更新＋検知記録）を Cog からサービスへ移す保守性の提案です。クールダウンは `_pending_local` / `_deferred_cross` と対で動く後回し機構（`_flush_deferred_cross()`）と共有しており、状態の所有者を移すには 3 つの辞書の持ち主とライフサイクルをまとめて設計し直す必要があります。挙動に触れる変更をこのバグ修正 PR に混ぜると、分散スパムの二重加算防止（多くのテストで固定）を壊すリスクが高いため、別 PR のリファクタとして切り出すことにしました（機能・安全性の欠陥ではありません）。

## ドキュメント

- `SPEC.md` 9.11: 環境変数に `JEV_DEBUG_LOG` / `JEV_DEBUG_LOG_CONTENT` を追加し、「デバッグ出力（既定 OFF・ローカル標準出力限定・ログ注入対策）」の項を追加。決定履歴に本 PR の行を追加。
- `services/README.md`: `services/ai_moderation.py` の説明と「デバッグ出力」節を追加。`services/antispam.py`（招待パス・囲まれた URL の句読点・表示名の除外・長文上限）と `services/slowmode.py`（`begin()` の戻り値・`active_guards()` の `db.read()`）を更新。
- `.env.example`: 2 つのフラグとコメントを追加（既定 `false`。`.!update` の自動追記対象）。

## 動作確認（テスト）

`ruff check .` / `ruff format --check .` クリーン、`pytest` **1216 件すべてパス**（`main` 取り込み後。うち本 PR で +15 件）。

- `tests/test_ai_moderation.py`（+6）: フラグの既定 OFF と env 読み取り、`sanitize_log_value()` の制御文字除去・クリップ、フラグ OFF で何も出ない、第 1 段階だけ ON で本文が出ない、両方 ON で制御文字除去＋クリップ済み本文が出る（1 行・上限内）、本文フラグだけ ON でも何も出ない。
- `tests/test_cross_spam_cog.py`（+3）: 適用前に API の最新値（30 秒）を見て触らない、Heat のクールダウンが処理時刻で記録される、1 人の書き込み失敗でも他は加算・スローモード・通知が続く（既存テストは「適用前の取得」に合わせて `fetch_channel` を返す fixture を追加）。
- `tests/test_antispam.py`（+4、既存 2 件を強化）: スキーム無し招待の余分パス、囲まれた URL の `!` の保持、表示名だけ同じ 3 人の不検知（本文が同じなら検知）、同一ユーザーの核比較（全文上限超過）。
- `tests/test_slowmode.py`（+2）: 再 SELECT 失敗でも `begin()` がガードを返す、未コミット（ロールバックされる）行を `active_guards()` に出さない。

## 確認欄

- [x] `ruff check .` / `ruff format --check .`
- [x] `pytest` 1216 件（CI: Python 3.11 / 3.12）
- [x] デバッグ出力がローカル標準出力以外（Discord・Web・DB）に出ないこと
- [x] `.env.example` / `SPEC.md` / `services/README.md` の同期
- [x] Kilo Code のレビュー確認（指摘は修正・返信して未解決スレッド 0）
- [x] 未解決レビュースレッド 0（Qodo は本ワークスペースの 1 日 100 回上限、CodeRabbit は無料 OSS 枠の上限で今回レビューできず。指摘が出た場合は同じく 0 にする）
- [x] PR #16 の既存スレッドへ本 PR の案内を返信して整理（12 件すべて返信・解決済み）
