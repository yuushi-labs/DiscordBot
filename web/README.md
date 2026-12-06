# web/ — Web ダッシュボード（将来実装）

**Bot と同じ `data/` の DB を読み書きする管理画面を置く予定の場所です。現時点では未実装です。**

> **状態: 未実装（置き場所のみ）。** 実装時期・技術選定・認証方式は [`../SPEC.md`](../SPEC.md) 第 11 章 #15 で詰める。実装を始めるときは、先に SPEC.md の未決定事項を決定し、本文へ移すこと。

## 前提（決定済み）

- このディレクトリに実装を置いても、ロジックと DB 操作は `cogs/` に戻さず [`../services/`](../services/README.md) を使う（SPEC 第 3 章・[`../AGENTS.md`](../AGENTS.md) 第 1 章）。
- Bot プロセスと同じ SQLite（`data/` 配下）を共有する前提のため、DB は WAL モード・`busy_timeout` を設定して同時アクセスに耐える形にする（SPEC 第 2 章）。
- Discord の `View` / `Button` / `Select` / `Modal` や Embed 生成といった Discord 専用の UI は持ち込まない。

## 未決定

- 技術スタック（FastAPI 等）、Bot と同一プロセスか別プロセスか、ホスティング方法
- 認証（Discord OAuth2 ログインか、Raspberry Pi のローカルネットワーク限定か）、公開範囲
- 画面の範囲（`/setup` のダッシュボードと同等の設定編集・ログ閲覧・構成バックアップなど）
