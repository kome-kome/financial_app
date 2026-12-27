---
name: tidy
description: >
  financial_app プロジェクトの軽量化点検 Skill。
  デッドファイル・壊れリンク・doc⇔code 乖離・重複・肥大セクションを
  financial-app-explorer で調査し、確信度別に報告・整理する。
  ユーザーが /tidy を叩いたときに起動。
---

# /tidy — プロジェクト軽量化点検

## 概要

`financial-app-explorer`（read-only エージェント）に調査を委譲してメインコンテキストのトークンを節約しながら、ドキュメント・ファイル構成の定期的な点検・整理を行う。

---

## ステップ 1: 調査（financial-app-explorer に委譲）

以下の観点で横断スキャンを依頼し、結論のみ受領する:

### 1-1. doc ⇔ code 乖離チェック
`docs/ARCHITECTURE.md` のファイル役割表・API エンドポイント一覧・プラグイン一覧を実体と照合
（**一覧の照合は委譲しない**。`git ls-files` やルート定義と文書の集合差を、主スレッドがスクリプトで取る。
サブエージェントの読み比べは漏れを「整合 ✅」と返す。委譲するのは、文脈を読まないと決まらない項目だけ）:
- `plugins/` 配下のファイル一覧 vs ARCHITECTURE.md の記載
- `scripts/`・リポジトリ直下の `*.py` / `*.ps1`・`templates/*.html` の実在ファイル vs ARCHITECTURE.md の記載
  （`tests/` と `static/js/` は1行でまとめて載せる決まりなので、個別のファイル名は照合しない）
- `.claude/` 配下の agents / skills 定義ファイル vs ARCHITECTURE.md の記載
- `docs/FUTURE_TASKS.md` にタスク実体（個別の課題・完了済み項目）が書かれていないか → 残タスクの正本は GitHub Issues。見つけたら Issue 化 or 削除候補（本ファイルは Issue 運用ガイド＋設計制約に限る）

### 1-2. 壊れた内部リンク
- `*.md` ファイル内の `[...](...)` が指すファイルが実在するか
- 特に `docs/archive/` 移動後のリンク更新漏れ
- `.disabled` ファイルへの言及（一時停止中・再有効化が必要なものは「運用ノートあり」と区別する）。**言及されているファイル名が実在するかを必ず確かめる**（停止方式が `.disabled` リネームから schedule コメントアウトへ変わっても、文書側は追随しない）

### 1-3. デッドファイル検出
- `*.disabled` の workflow ファイル（一時停止以外の理由のもの）
- どこからも `import` / 参照されない `.py` ファイル（`scripts/` 配下を重点確認）
- `_old`, `_backup`, `_v2` など命名で明らかに古いファイル
- 日中枠の一覧（`scripts/daytime_jobs.py`）に残った、測り終えた仕事: `./run_daytime.ps1 -Queue` の `[keep]` の行と、`planned:` に書いた Issue が閉じていないか。基準は `docs/SCRIPTS_REFERENCE.md`「一覧から外す基準」

### 1-4. 重複記述
- 同じ説明が複数 .md ファイルに存在する箇所（「正本」を指す参照リンクに変換できるもの）
- CLAUDE.md の索引と実ファイルの内容定義が乖離している箇所

### 1-5. 肥大セクション
- 単一ファイルで 50 行以上のセクションで、要約・圧縮余地があるもの（MODELS.md 共通事項、ARCHITECTURE.md の長いシーケンス図等）

---

## ステップ 2: 報告

調査結果を以下の形式でカテゴリ別に提示:

```
## [カテゴリ名]
- [高] ファイルパス:行範囲 — 問題の説明 → 推奨アクション
- [中] ファイルパス:行範囲 — 問題の説明 → 推奨アクション（確認後実施）
- [低] ファイルパス:行範囲 — 問題の説明 → スキップ or 後回し
```

「一時停止ファイル（運用ノートあり）」は確信度・低として別掲し、削除候補と混同しないこと。

---

## ステップ 3: 実行

**確信度・高のみ自動実施**（ユーザー確認なし）:
- 壊れた内部リンクの修正
- `docs/FUTURE_TASKS.md` に紛れ込んだ完了済みタスクの削除（未完のタスク実体は削除せず Issue 化を提案する）
- ARCHITECTURE.md のファイル役割表への追記（実在するが未記載のファイル）

**確信度・中/低はユーザー確認後に実施**:
- ファイル削除（`git grep` で能動的参照がゼロであることを先に確認）
- ファイル統合・重複削除（構造変更を伴うもの）
- 肥大セクションの圧縮

---

## ステップ 4: 検証

実施後に以下を確認:
1. `ls CONSTRAINTS.md` → **ファイルが存在しない**こと（DEPLOYMENT.md へ統合済み。
   `git grep CONSTRAINTS` は「旧 `CONSTRAINTS.md` を統合」という履歴記述に当たるので 0 件にはならない）
2. `pytest tests/test_docs_links.py` — **`*.md` の相対リンクの実在検査**（2026-09-12 に CI 化）。
   手で `git grep` して回らない。リネーム追随漏れは候補付きで失敗メッセージに出る
3. `pytest`（`testpaths=tests`）— 全件パス
4. `uvicorn api:app --reload` で起動確認 → `/`, `/collection`, `/analysis`, `/company/{code}` が 200

---

## ガードレール

**絶対に触れない**:
- `.env` / `.env.local` 等の機密ファイル
- `collector.py` / `api.py` / `database.py` / `plugins/` の中核ロジック
- `requirements.txt`（完全 pin 維持）
- `.github/workflows/daily-incremental.yml`（**schedule をコメントアウトして停止中**。#503 で正本がローカル PostgreSQL へ移り、動かすと Supabase だけが前進して分岐するため。運用ノートは DEPLOYMENT.md に記載）
  - 全件収集中に `.yml.disabled` へリネームしていた GHA 時代の運用手順は `docs/archive/DEPLOYMENT_HISTORY.md` へ移した。**現在そのファイル名は存在しない**（停止は schedule のコメントアウトで実現している）

**archive は削除しない**（統合・整理のみ）:
- `docs/archive/` 配下は完了済み作業記録。現行参照には使わないが git 履歴の補助として残す。

**削除の前に必ず**:
- `git grep <ファイル名>` で能動的な参照が 0 件であることを確認

**セッション終了時**:
- CLAUDE.md の規約どおり `.env`・機密を除外してブランチへ commit → PR → CI 通過後に自動マージ（main へ直接 push しない）

---

## 参考：主なドキュメント構成

| ファイル | 役割 | 触れていい |
|---|---|---|
| `CLAUDE.md` | 索引＋必須ルール | ✅（索引更新のみ） |
| `docs/ARCHITECTURE.md` | 設計の真実の源 | ✅（追記・整合更新） |
| `docs/DEPLOYMENT.md` | 運用＋外部サービス制約 | ✅（追記のみ） |
| `docs/MODELS.md` | 分析モデル理論 | ✅（重複削除のみ） |
| `docs/GOTCHAS.md` | 実装ハマりどころ | ✅（整理のみ） |
| `docs/FUTURE_TASKS.md` | Issue 運用ガイド＋設計制約（残タスクの正本は GitHub Issues） | ✅（紛れ込んだタスク実体の除去のみ） |
| `docs/VISION.md` | プロジェクト方針 | ✅（古いステータス更新のみ） |
| `docs/archive/*` | 完了済み記録 | ⚠️ 統合のみ・削除禁止 |
| `plugins/*` / `api.py` 等 | 中核ロジック | ❌ 触れない |
