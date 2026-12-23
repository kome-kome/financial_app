# Render 用の写しを、毎晩ローカル正本から丸ごと入れ替える

## Status

**accepted（2026-11-29）**。Issue #1329。利用者の選択（2026-11-29・頻度は毎晩／書き込みは同期専用ロール／売買の記録は写さない）。
**[ADR-0090](0090-batches-wait-at-one-gate.md) で一部 superseded（2026-12-20）**: 決定4の起動時刻 21:30 と「他のバッチが走っていれば始めずに翌晩へ回す」。同期は 17:25 に起き、門で夜間の終わりを待ってから始まる。

[ADR-0038](0038-local-postgres-is-the-primary.md) の決定4（「Supabase の Postgres は 2026-08-07 の断面で凍結し、書き戻す経路は作らない」）と、
[ADR-0035](0035-mirror-endpoints-are-parameterized.md) の「ローカルから本番 DB へ書く経路をコードとして持たない」を、**この ADR の範囲で改める**。
正本がローカル PostgreSQL であること（ADR-0038 の決定1）と、ミラー（`scripts/mirror_*.py`）の書き込み先がローカルに限ること（ADR-0035 のガード）は変えない。

## Context

ADR-0038 以後、Render（閲覧用の Web 画面）は 2026-08-07 で凍結した Supabase の断面を読んでいた。2026-11-29 には 112 日前のままで、
株価・スコア・マクロがすべて古く、朝の推奨は常に「発注しないでください」と出た。Render を見ても今の状態が分からず、
ローカル PC を開かないと何も判断できない。ADR-0038 の追補（#505）は再検討のきっかけを「Render を最新に保つ側へ倒れたとき」と書いており、
#1329 で利用者がそちらへ倒した（ただし無料枠の中で）。

### 測ったこと（#1329 の [計測コメント](https://github.com/kome-kome/financial_app/issues/1329#issuecomment-7249297750)）

- **容量**: Usage の値は全 DB の `pg_database_size` の合計とほぼ一致する（`postgres` 365.8 MiB ＋ template 2つ 14.4 MiB ≒ 399.3MB）。
  ローカルの全表（ORM 外の旧日次 OHLCV を除く）を送ると 500MB の 102% で入らない。Render が読む表と、そのうち Render が読む行
  （最新しか読まない表は最新の回だけ）に絞ると約 81%（今の断面は 79.9%）
- **Egress**: ローカル→Supabase の書き込み（COPY FROM STDIN）は、公式の定義（「システムから接続中のクライアントへ出たデータ」）では
  Egress に入らない。週次バックアップが毎週 48.7MB を Storage へ上げても 11 月の Egress はほぼ 0 だった。1 回の同期で Supabase から
  読むのはカタログ・行数・チェックサムだけで 0.1MB 未満。**ただし数えないという明文は無い**ので、初回の同期で Usage を比べて確かめる
- **閲覧側**: 同期後の中身で Render の API を 1 回ずつ量ると、朝の推奨 0.69MB、複数期間のバックテスト 12MB。普段の使い方で月 40MB 前後（0.8%）
- **入れ替えの山**: 同じトランザクションで TRUNCATE→COPY すると、コミットまで旧と新のファイルが並ぶ。最大の `stock_price_weekly` で一時的に 117%
- 使い捨てクラスタでの予行（2026-11-29・RLS 有効・`finapp_sync`）: 書き出し 96 秒（145.7 MiB）・流し込み 59 秒・照合 5 秒。入れ替え後 348.5 MiB、
  2 回目も 348.8 MiB（繰り返しても膨らまない）

## Considered Options

1. **丸ごと入れ替える（採用）**: 表を空にして（TRUNCATE）ローカルの中身を流す（COPY）。差分の判定が要らず、ローカルで消した行や
   過去にさかのぼって直した値（分割の修復・#465 型の全期間の書き換え）もそのまま届く。送る量は多いが上りなので Egress に数えない
2. 変わった行だけ upsert する: 送る量は少ないが、消した行を運べない（`mirror_sync` の高水位と同じ限界）。更新のたびに死領域が出て
   Supabase の物理サイズが膨らむ（#290 と同じ問題を写しの側で抱え直す）
3. 古い履歴を落とす（直近 N 年）: 容量の対策。今は 81% で要らない。85% に近づいたときの次の手として残す
4. 凍結のまま（ADR-0038 のまま）: 費用は無いが、Render が判断に使えない状態が続く

頻度は毎晩（21:30）。週次だと Render の中身が最大 7 日古く、朝の推奨は「発注しないでください」のまま変わらない。

## Decision

### 1. 書くのは `scripts/render_sync.py` だけ

- 向きは**ローカル → Supabase の一方向**。Render からは今までどおり書かない（#733 の `api.writes_blocked()` は残す）
- 範囲は `render_sync.REPLICA_PLAN`。**ORM の全表を1行ずつ登録し、送らない表にも理由を書く**（`tests/test_render_sync.py` が照合）。
  表を足したら `mirror_common.SYNC_PLAN` と同じく1行足す
- 入れ替え方は3つ:
  - `family`: `companies` と、それを FK で参照する4表。参照されている表は、参照する表と同じ TRUNCATE 文でしか空にできないので、
    5表を1文で空にしてコミットし、親から順に COPY する。山を作らない代わりに、**数分のあいだ Render からこの5表は空に見える**
  - `swap`: 表ごとに TRUNCATE と COPY を1トランザクションで。Render からは空に見えない（一時的な山は最大 88%）
  - `settings`: `app_settings` はバッチの足跡のキーだけ upsert し、行は消さない（`APP_PASSWORD`・`egress_cycle_*`・`schema_fingerprint` は Render 側の行）
- 送らない表: `trade_ledger`（実際の売買の記録・利用者の決定）、`ttm_financial_records`・`jquants_adj_factor_coverage`・`xbrl_raw_documents`（Render が読まない）
- 最新しか読まない表は条件を付けて送る: `macro_beta_*` は Render が選ぶ run（`database.get_macro_beta` と同じ選び方）、
  `statement_disclosure` は最新から 35 日と、会社ごとの最新の決算短信以降の行（後者は 2026-12-23 に追加・買う前の確認が読む・#1540）、`prediction_snapshots` は源ごとの最新の回、`jpx_listing_snapshots` は最新の時点

### 2. 書き込みのロールは `finapp_sync`

`finapp_web`（Render の常用・SELECT と `app_settings` の書き込みだけ・#1094）は SELECT のまま残し、同期専用の `finapp_sync` を分ける。
LOGIN・BYPASSRLS（全表の RLS がポリシー無しで有効なので、無いと COPY FROM が RLS で止まる）・`public` の表に
SELECT / INSERT / UPDATE / DELETE / TRUNCATE。所有者ではないので **DDL（表の削除・構造の変更）はできない**。
接続 URL は `.env` の `RENDER_SYNC_DATABASE_URL`（session pooler の 5432・一時表と COPY を使うため）。

### 3. 書き込みを禁じていた理由を、新しい仕組みで守る

| ADR-0038 / 0035 が禁じた理由 | この ADR での守り方 |
|---|---|
| 書けば写しだけが前進して正本と分岐する | 一方向で毎晩丸ごと入れ替えるので、ずれは翌晩に消える。Render からは書けない（#733） |
| ローカルから誤って本番を壊す | 書くのは `render_sync` だけで、書き先は「本番の `DATABASE_URL` と同じホスト・ポート・DB」かつ「`finapp_sync`」（URL と接続後の `current_user` の両方）でなければ止める。ロールは DDL ができない。中身を壊してもローカルから流し直せば戻る（写しは何度でも作り直せる派生物になった） |
| Egress の暴走（2026-07・08 の restricted） | 書き込みは上りで、読むのはカタログと照合の1行ずつ。初回に Usage を比べて確かめるまで定期実行を登録しない。`egress-health` の毎日の監視も続ける |
| NANO のメモリ不足（#500） | DB の大きさは今とほぼ同じ 81%。85% で `egress-health` が警告し、そのときは案 3（古い履歴を落とす）へ進む |

加えて、書く前に全部確かめる: 既定はドライラン（`--apply` で初めて書く）／入れ替え後の見込みが 500MB の 90% を超えたら書かない／
ローカルにある列が Supabase に無ければ書かない（Render が新しい版をデプロイして `init_db` が列を作る前に送らない）／
TRUNCATE のロック待ちは 30 秒で打ち切る（既定の `lock_timeout=0` だと Render の読み取りが掴んだ表で無限に待ち、後ろの読み取りまで止める）／
他のローカルバッチが走っている間は始めない。書いた後は表ごとに行数とチェックサムをローカルと比べ、**全表が合ったときだけ**
Supabase の `app_settings` に同期時刻（`replica_synced_at`）を書く。

### 4. 毎晩のバッチにする

`scripts/run_render_sync.py`（`batch_common` の骨格・窓 60 分・予算 30 分）を毎日 21:30 のタスク `financial_app-render-sync` で回す。
夜間バッチの最後のステップにしないのは、Supabase 側の失敗が夜間バッチの失敗として記録され、ローカルの `nightly_last_success` が
進まなくなるから（週次バックアップを独立タスクにしたのと同じ理由）。`batch_freshness.WATCHED` に載せ、25 時間走らなければ watchdog が起票する。

### 5. 画面は「最終同期」を出す

#1328 の「更新を止めています」と直書きの日付バッジ（`2026-08-07`）をやめ、写しの側に記録した `replica_synced_at` を出す
（`routers/morning.READ_ONLY_NOTE`・`/api/system/info` の `replica_synced_at`・`static/js/common.js` のバッジ）。
同期が止まれば時刻が古いまま残るので、「写しが古い」と「ローカルが古い」を切り分けられる。

### 6. サイクル累計には積まない

同期のプロセスは `FINAPP_DB_TARGET=local` で走り、`db_egress` のサイクル累計（ADR-0037）は local では積まない作りのまま変えない。
Supabase から読むのは1回 0.1MB 未満で、読みは JSONL 台帳（`.egress/ledger.jsonl`・job=`render-sync-local`）に残る。
正本の数字は Usage（`egress-health` と人のスクショ）で見る。

## Consequences

### 得たもの

- Render がローカルと同じ鮮度（前夜の夜間バッチの後）になり、外出先からでも朝の推奨と今の状態を判断に使える
- 写しが「何度でも作り直せる派生物」になった。壊れてもローカルから流し直せば戻る

### 失ったもの・引き受けたリスク

| 失うもの | 引き受け方 |
|---|---|
| 2026-08-07 の断面（初回の同期で上書きされ戻せない） | 中身はローカル正本がすべて含む（ADR-0038 の最終取り込み）。週次バックアップも Storage にある |
| 毎晩 21:30 ごろの数分、FK の5表が Render から空に見える | 閲覧用の写しで、その時間帯に見る用途は無い。途中で落ちたら Issue が立ち、流し直せば戻る（全置換なので何度でも同じ結果） |
| 書き込みが Egress に数えられないこと・DB サイズの判定が日次平均であることは、公式に明記されていない | 前者は初回の同期の前後の Usage で確かめ、数えられていたら週次へ落とす。後者は大きい表で一時的な山を作らない入れ方で避ける |
| 容量が年 40 MiB 前後増える（85% は 2027 年春ごろの見込み） | `egress-health` の 85% 警告を合図に、案 3（週次株価の古い年を落とす・直近 5 年で text 70.5→49.9 MiB）へ進む |
| Render が読む表と行は、コードを洗い出して決めた | 見落としはその画面の行が減る形で現れる（壊れはしない）。初回の同期の後に主な画面を見て確かめる |

## References

- Issue #1329（本決定）／ #1328（凍結を前提にした表示・本決定で置き換え）／ #1094（`finapp_web`）／ #733（Render からの書き込みを止める）
- [ADR-0038](0038-local-postgres-is-the-primary.md)（正本はローカル・決定4を本 ADR で改めた）
- [ADR-0035](0035-mirror-endpoints-are-parameterized.md)（ミラーの書き込み先はローカル限定・ミラーについては変えない）
- [ADR-0034](0034-client-side-egress-ledger-and-circuit-breaker.md)・[ADR-0037](0037-egress-cycle-budget-is-a-second-axis.md)（Egress 台帳とサイクル累計）
- [ADR-0040](0040-batch-window-is-split-into-step-budgets.md)（窓とステップ予算）・[ADR-0042](0042-batch-footprints-need-a-reader.md)（足跡と watchdog）
- Supabase の公式: [egress](https://supabase.com/docs/guides/platform/manage-your-usage/egress)・[database-size](https://supabase.com/docs/guides/platform/database-size)・[billing FAQ](https://supabase.com/docs/guides/platform/billing-faq)・[free-project-pausing](https://supabase.com/docs/guides/platform/free-project-pausing)
