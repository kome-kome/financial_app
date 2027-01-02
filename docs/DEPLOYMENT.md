# 運用ガイド（バッチの暦・Render・外部サービスの制約）

**正本はローカル PostgreSQL**（2026-08-20・#503・[ADR-0038](adr/0038-local-postgres-is-the-primary.md)）。収集・重い計算・バックアップはローカルのバッチ（夜間・平日日中・月次・週次）が回し、**Render は、毎晩ローカルから丸ごと入れ替える Supabase の写し（2026-11-29・#1329・[ADR-0081](adr/0081-render-replica-is-replaced-nightly-from-local.md)）を外出先から読むだけの閲覧用の窓**である。

このファイルが扱うのは次の3つ。

- **データ収集とバッチの暦**（何が・いつ・どこで走るか、窓と所要の実測）
- **ローカルと Render の役割分担**と Render の運用
- **外部サービス（Supabase・J-Quants・EDINET ほか）の無料プランの制約**——新しい仕組みを設計する前に必ず読む

最終更新の日付は書かない（git の履歴が正本）。

---

## バッチが失敗した・止まったとき

ホーム・朝の推奨・収集・バッチの各画面の「復旧手順を見る」は、このファイルの先頭に着く。**この節を先頭から動かさない**（`tests/test_batch_status.py` が縛る）。

1. ローカルの画面 `/batches` の「いま」で、止まったステップと見るログの名前を確かめる。
2. ログの終わりを読む。理由はそこに出ている（名前は画面に出たものへ替える）。

   ```powershell
   Get-Content .logs\nightly_20261219.log -Tail 40 -Encoding utf8
   ```
3. 画面の表示ごとに、次のようにする。

   | 画面の表示 | 起きたこと | すること |
   |---|---|---|
   | 失敗 | そのステップが理由を出して終わった。ほかのステップは続けて走っている | 理由を直してから、手で回す |
   | 不採用 | 計算は最後まで終わったが、答えが安定したかの検査（収束ゲート）に通らず、結果を隔離した。途中で落ちたのではない。前に採用した結果を使い続けている | 画面に出た値と合格の線を見る。ログの終わりの一覧に「PC の利用やほかの処理と重なった」と付いていても、それが原因とは限らない。隔離した結果は DB に残っている。採用の条件を外す `--force` は、中身を確かめた後だけ使う |
   | 打ち切り（`exit 124`） | そのステップの時間の上限に届いた | 1 回だけなら次の回を待つ。続くなら「ハイパーパラメータ探索の運用詳細」の失敗時の手順へ |
   | 途中で消えた・残骸 | 電源断などで、プロセスごと消えた | 手で回す。残った「実行中」の印は次の実行が書き直すので、消さなくてよい。日中の仕事は 1 回だけ自動で先頭へ戻る |
   | 見送り（門） | 前のバッチが長引き、待ちきれなかった | 前のバッチが終わってから、手で回す |
   | 足跡が「注意」「古い」 | 走っていない（PC が止まっていたなど） | 起動すれば 1 回だけ追いつく。何が自力で埋まるかは下の「PC が止まっていた場合の回復経路」 |

4. 手で回すコマンド。どれも、先に走っているバッチがあれば終わるまで待つ。夜間バッチが始まる直前に長い仕事を始めない（夜間が待ちきれずに見送る）。

   ```powershell
   ./run_nightly.ps1                 # 夜間
   ./run_daytime.ps1 -Queue          # 日中の残り。失敗した仕事は外れているので、-Enqueue <名前> で積み直す
   ./run_monthly.ps1 -Steps <名前>   # 月次の、止まったステップだけ
   ./run_monthly_beta.ps1            # 月次（マクロ・ベータ）
   ./run_backup.ps1                  # 週次バックアップ
   ./run_render_sync.ps1             # Render 用の写しの同期
   ./run_watchdog.ps1 -DryRun        # watchdog の判定だけを見る（起票しない）
   ```

失敗は各バッチが、走らなかったことは毎晩の watchdog が Issue にする。ほかの指定と株価の修復は [batch-ops](../.claude/skills/batch-ops/SKILL.md) にある。

---

## データ収集の仕組み（自動 vs 手動）

### 自動実行 vs 手動実行の整理

> **⚠ GitHub Actions の定時実行は #503 で全て止まった。** 生きている cron は
> `egress-health` と、DB へ接続しない週次の `dependency-audit`（#723）の2本だけで、月次3本（`tune-hyperparameters` / `macro-beta-inference` /
> `recommend-factor-premia`）は **#504 でファイル自体を削除した**。下表の「実行場所」は
> **現在の駆動元**を示す。**ローカルのタスクの時刻と窓の正本は下の「バッチ暦」**で、この表には種別だけを書く
> （時刻を2か所に書くと、片方だけ直して食い違う）。

| 種別 | 処理内容 | 実行タイミング | 実行場所 |
|---|---|---|---|
| **自動（毎日）** | 差分収集（新規書類 + 株価更新）→ 夜間スコア更新（`sector_ols` → `regression_results`、M-6 → `macro_enet_scores`） | 毎日（夜間） | ローカル `run_nightly.ps1` → `scripts/run_nightly.py` |
| **自動（毎月）** | M-1・M-3 ハイパーパラメータ探索・永続化 ＋ M-7 の保存済み予測の作り直し（WSL2・#1342）＋ Fama-MacBeth ファクタープレミアム（producer）＋ VACUUM。M-2 の探索は日中枠の周回（#1118） | 毎月（月初） | ローカル `run_monthly.ps1` → `scripts/run_monthly.py` |
| **自動（毎月）** | M-1 per-stock 階層マクロβ推論・永続化（producer） | 毎月（月初・本体の翌日） | ローカル `run_monthly_beta.ps1` |
| **自動（平日）** | 重い計算をキューから**窓に収まるだけ**（`beta` / `tune:*` / `interim` / `disclosures` / `gate:*`）。短い仕事が並ぶ日は1回で複数件進む（#707・ADR-0060）。キューの後ろの窓の残りで M-2 の探索の周回を回す（#1114・ADR-0070） | 平日（日中） | ローカル `run_daytime.ps1` |
| **手動（前倒し）** | 上記の次の回ぶんを枠を待たずに消化（休暇などで平日昼に PC を触れる日） | 随時。**タスク経由で起動＝セッション0** | ローカル `run_daytime.ps1 -Now`（並走に敏感な仕事は `-Force` が要る） |
| **自動（毎月）** | `stock_price_daily` / `stock_price_weekly` の VACUUM FULL（index bloat 対策・#290） | 毎月（月初）の月次バッチの**先頭ステップ** | ローカル `run_monthly.ps1` → `_pipeline_vacuum.py` |
| **手動のみ** | 全件収集（全社 × 5年分） | workflow_dispatch で起動 | GitHub Actions `full-pipeline.yml` |
| **手動のみ** | マクロのみ収集（為替・金利等） | workflow_dispatch で起動 | GitHub Actions `collect-macro.yml` |
| **手動のみ** | 会社予想開示収集（J-Quants /fins/summary） | workflow_dispatch で起動 | GitHub Actions `collect-disclosures.yml` |
| **手動のみ** | 半期(H1)財務収集（EDINET 半期/旧四半期Q2） | workflow_dispatch で起動 | GitHub Actions `collect-interim.yml` |
| **手動のみ（アーカイブ）** | bs_inventory 補完 | workflow_dispatch で起動 | GitHub Actions `old/` 配下（一回性・完了済み） |
| **UIから手動** | 財務の差分収集（XBRL のみ・**直近の株価は更新しない**）・J-Quants 株価（直近84日は無料プランの配信外）・マクロ収集・市場データ反映 | ユーザーがボタン押下 | ローカルの Web UI（`/collection`）。Render では収集・書き込み系 API が一律 403（#733・下の「ローカル / Render 役割分担」） |
| **自動（CI）** | `ruff check`（F 系）＋ `pytest` 回帰テスト（Secrets・本番DB非依存） | PR / main への push | GitHub Actions `ci.yml` |
| **自動（イベント）** | 他ワークフローの failure / cancelled を Issue 化 | 対象ワークフロー完了時（`workflow_run`） | GitHub Actions `notify-failure.yml` |
| **自動（毎週）** | pin した依存の脆弱性照合（pip-audit・#723）。検出は failure → `notify-failure` が起票 | 毎週月曜 JST 07:23 ＋ `requirements*.txt` を変える PR / main への push | GitHub Actions `dependency-audit.yml` |

### バッチ暦と GitHub Actions

#### バッチ暦（定期実行の占有表・時刻を動かす前に必ずここを見る）

> **2026-08-20（#503・[ADR-0038](adr/0038-local-postgres-is-the-primary.md)）に駆動主体が変わった。**
> 正本がローカル PostgreSQL へ移り、**GHA はクラウドで走るのでローカル DB へ書けない**ため、
> 収集とスコア更新の cron を停止してローカルのタスクスケジューラへ移した。
> 停止した yml には理由・復旧条件・代替経路を書いてある（`tests/test_workflow_schedule_pauses.py` が CI で強制）。

**ローカル（Windows タスクスケジューラ・JST 表記）**

| JST | タスク | 頻度 | 中身 | 備考 |
|---|---|---|---|---|
| **17:20** | `financial_app-nightly`（`run_nightly.ps1` → `scripts/run_nightly.py`） | 毎日 | `_pipeline_incremental.py`（XBRL 差分＋マクロ＋市場データ）→ `scripts/check_macro_health.py`（マクロ鮮度ゲート・#876）→ `nightly_scores.py` | 大引 15:30・J-Quants 四本値 16:30・EDINET 受付終了 17:15 の後（#476 の確定時刻表）。`StartWhenAvailable` で停止していた日は次回起動時に追いつく。窓6時間（最悪 23:20 終了）。タスクの上限は窓＋門の待ち上限1時間＝7時間（ADR-0090）。**窓はステップ予算へ分割**（pipeline 240分 / macro_health 10分 / scores 60分・#530・ADR-0040）＝超過は `exit=124` で起票され、後続ステップは走る。既定モデルが使うマクロ系列が古ければ `macro_health` が exit 2 で起票される（`scores` は走る） |
| **17:25** | `financial_app-render-sync`（`run_render_sync.ps1` → `scripts/run_render_sync.py`） | 毎日 | `scripts/render_sync.py --apply`（Render が読む表を Supabase の写しへ丸ごと入れ替え・#1329・[ADR-0081](adr/0081-render-replica-is-replaced-nightly-from-local.md)） | 夜間バッチの成果を写すのでその後。**夜間の直後に起き、門で夜間の終わりを待ってから始める**（[ADR-0090](adr/0090-batches-wait-at-one-gate.md)・2026-12-20 までは 21:30 起動で毎日約3時間20分空いていた）。夜間バッチの最後のステップにしないのは、Supabase 側の失敗でローカルの `nightly_last_success` が進まなくなるから。窓1時間・予算30分は窓から導出。門の待ち上限は8時間（夜間が窓いっぱいの 23:20 まで延びても収まる）で、タスクの上限は窓＋待ち＝9時間。`render_sync` 自身の「他のバッチが走っていれば exit 3」は手で叩いたときの守りとして残る。使い捨てクラスタでの予行は書き出し 1.6分・流し込み 1.0分・照合 0.1分（2026-11-29）。**登録は初回の手動同期で Usage の Egress が増えないと確かめてから**（`scripts/install_render_sync_task.ps1`・管理者） |
| **日曜 17:30** | `financial_app-backup`（`run_backup.ps1` → `scripts/run_backup.py`） | 毎週 | `scripts/backup_push.py --apply --dest storage`（17表を `--compress=9` でダンプ → Storage へ） | 夜間バッチと**別タスク**にする（失敗が道連れにならない）。**夜間・同期の後に門で順番を待って始まる**（ADR-0090・2026-12-20 までは 21:00）。待つのは始まりだけで、成否は夜間と独立のまま。実測 38.1MB/世代・所要は数分規模だが、窓2時間・ステップ予算90分は**窓から導出**する（ADR-0040・実測へ寄せると伸びた週に打ち切られて世代が残らない）。門の待ち上限は8時間・タスクの上限は10時間。自動化前は手動 CLI で、実効 RPO が「最後に人が思い出した日」だった（#606） |
| **1日 01:00** | `financial_app-monthly`（`run_monthly.ps1` → `scripts/run_monthly.py`） | 毎月 | `_pipeline_vacuum.py` → `scripts/check_heavy_imports`（Windows → WSL2）→ `scripts/resolve_price_suffix` → `recommend_factor_premia.py` → `scripts/refresh_producer --model macro_transformer`（M-7・WSL2・#1342）→ `hyperparameter_search.py`（M-1 → M-3。M-2 は日中枠の周回・#1118）。**macro_beta は 2日の別タスク**（#579）。M-1 の探索は 2026-12 まで 3日の別タスクだった（#1514 で本体へ戻した） | 日次の最悪ケース（23:20）の後で、翌日の日次 17:20 までの**16時間の窓**。タスクの上限は窓＋門の待ち上限24時間＝40時間（ADR-0090。門は夜間に間に合わない月次を夜間の後へ回すので、待ちが1晩をまたぎうる）。GHA 時代の4本（vacuum / tune / macro-beta / factor-premia）の移設先（#504・#290）。**窓はステップ予算へ分割**（値の正本は `scripts/run_monthly.py` の `BUDGET_MIN`・Σ＋マージン ≤ 窓・#530・ADR-0040）。ステップを足すときは必ず `window_problem()` を通すこと。予算が無いと1ステップが窓を食い尽くし後続が**一度も起動しない**（打ち切りは failure として現れないので気づけない。#579 以前は `macro_beta` がこれを起こした） |
| **2日 01:00** | `financial_app-monthly-beta`（`run_monthly_beta.ps1` → `scripts/run_monthly_beta.py`） | 毎月 | `scripts/check_heavy_imports` → `macro_beta_inference.py`（M-1 の入力 `macro_beta_loadings` を作る） | 窓16時間。所要（実測 360〜419分）が本体の予算に収まらず切り出した（#579）。前倒ししない理由は [ADR-0090](adr/0090-batches-wait-at-one-gate.md) の追記（#1514） |
| **平日 08:00** | `financial_app-daytime`（`run_daytime.ps1` → `scripts/run_daytime.py`） | 月〜金 | 重い計算のキュー（`beta` / `tune:*` / `interim` / `disclosures` / `gate:*`）を窓に収まるだけ消化（#618・#707・ADR-0060）。残りの時間で M-2 の探索の周回（`tune_cycle:macro_gbdt`・毎月始まり平日 2 日ほどで終わる見込み・今月の周回が済んだ日は走らない・#1114） | 窓8時間。**走っている間は何も並走させない**（並走は所要を延ばし、答えが変わらないと測れたのは小規模の macro_beta だけ・[GOTCHAS](GOTCHAS.md#ローカルバッチの実行環境windowsタスクスケジューラ)・#1388）。月次系の起動日（1日・2日は 01:00 から16時間の窓と重なる）と祝日・年末年始は、並走に敏感な仕事を取り出さない（#681・#684・`run_daytime.MONTHLY_BATCHES` / `HOLIDAYS`）。他のバッチ（月次系など）が走っていれば門で待つのは1時間まで（08:00＋1時間＋8時間 ≦ 17:20・ADR-0090）で、待ちきれない日は見送る（キューに触れず、起票もしない）。タスクの上限は9時間 |
| **20:00** | `financial_app-watchdog`（`run_watchdog.ps1` → `scripts/check_batch_freshness.py`） | 毎日 | `app_settings` の `*_last_run` を読み、閾値超過なら Issue へ起票（既存 open があればコメント追記） | **走らなかったことを検知する唯一の役**（#515 手順3・ADR-0042）。バッチが起動前に死ぬと failure が出ないので `batch_common.notify` は発火しない。上限15分。時刻は判定に影響しない（閾値が観測時刻に依存しない導出）ので、選ぶ基準は**その時刻に PC が点いている確率**だけ |

**バッチ同士は1つの門で待ち合わせる**（[ADR-0090](adr/0090-batches-wait-at-one-gate.md)・`scripts/batch_gate.py`・2026-12-20〜）。起動時刻はそのままで、先に走っているバッチがあれば後のバッチは門の前で待ち、終わった直後に始まる。待つ順は優先（夜間 → 同期 → バックアップ → 日中 → 月次 → β）。夜間以外は「今＋自分の窓 ≦ 次の 17:20」のときだけ始めるので、門が夜間を遅らせることはない（17:20 から10分は夜間が並ぶのを待つ。17:20 に電源が落ちていた日は、夜間がまだ来ていなければ、門に着いてから最長15分待って夜間を先に通す・#1516）。待ち上限を超えたら見送り、日中以外は `gate_wait`（exit 75）として起票する。タスクスケジューラの上限（`ExecutionTimeLimit`）は**窓＋待ち上限**で、各 `install_*_task.ps1` の既定値がそれ（`tests/test_run_*.py` が照合）。
- **戻し方**: 門を入れた PR を revert すると、各 `install_*_task.ps1` の既定値が旧値（同期 21:30・1時間／バックアップ 日曜 21:00・2時間／夜間 6時間／日中 8時間／月次・β 16時間）へ戻る。管理者 PowerShell で6本を既定値のまま登録し直す。revert せずに時刻だけ戻すなら `install_render_sync_task.ps1 -Time 21:30`・`install_backup_task.ps1 -Time 21:00`（上限は今の既定のまま）。

**暦の図**（帯の長さは**窓**＝タスクの打ち切りまでの上限で、実測の所要ではない。`python -m batch_status --calendar` が各 `run_*.py` の起動時刻と窓から作るので、手で直さず貼り直す。食い違いは `tests/test_batch_status.py` が拾う。いまの状態と過去の実行は画面 `/batches` と `.logs/BATCH_STATUS.md`）

<!-- batch-calendar:start -->
```mermaid
gantt
  title 毎日・毎週のバッチ（JST・帯は起動から窓の長さ。重なる帯は門で順に始まる）
  dateFormat YYYY-MM-DD HH:mm
  axisFormat %H:%M
  section 日中バッチ
  平日 08時00分・窓8時間 :active, 2000-01-01 08:00, 2000-01-01 16:00
  section 夜間バッチ
  毎日 17時20分・窓6時間 :active, 2000-01-01 17:20, 2000-01-01 23:20
  section Render 用の写しの同期
  毎日 17時25分・窓1時間 :active, 2000-01-01 17:25, 2000-01-01 18:25
  section 週次バックアップ
  毎週日曜 17時30分・窓2時間 :active, 2000-01-01 17:30, 2000-01-01 19:30
  section watchdog 自身
  毎日 20時00分・窓15分 :active, 2000-01-01 20:00, 2000-01-01 20:15
```

```mermaid
gantt
  title 月初の2日間（JST・帯は起動から窓の長さ。重なる帯は門で順に始まる）
  dateFormat YYYY-MM-DD HH:mm
  axisFormat %d日 %H:%M
  section 月次バッチ
  毎月1日 01時00分・窓16時間 :crit, 2000-01-01 01:00, 2000-01-01 17:00
  section 月次バッチ（マクロ・ベータ）
  毎月2日 01時00分・窓16時間 :crit, 2000-01-02 01:00, 2000-01-02 17:00
  section 日中バッチ
  1日 08時00分（平日なら） :active, 2000-01-01 08:00, 2000-01-01 16:00
  2日 08時00分（平日なら） :active, 2000-01-02 08:00, 2000-01-02 16:00
  section 夜間バッチ
  1日 17時20分 :active, 2000-01-01 17:20, 2000-01-01 23:20
  2日 17時20分 :active, 2000-01-02 17:20, 2000-01-02 23:20
  section Render 用の写しの同期
  1日 17時25分 :active, 2000-01-01 17:25, 2000-01-01 18:25
  2日 17時25分 :active, 2000-01-02 17:25, 2000-01-02 18:25
  section watchdog 自身
  1日 20時00分 :active, 2000-01-01 20:00, 2000-01-01 20:15
  2日 20時00分 :active, 2000-01-02 20:00, 2000-01-02 20:15
```
<!-- batch-calendar:end -->

**年次（手作業・Issue テンプレート `topix-annual-review`・#1014）**

| 時期 | 作業 | 期限の出どころ | 見張り |
|---|---|---|---|
| 毎年 10 月（2027-10 は移行措置の再評価だけ・2028-10 から定期入替） | TOPIX の見直しを指数イベント台帳（`index_events.py`）へ登録し、一覧を取り込む（DL → 登録表 → `python -I scripts/import_index_list.py` → 件数照合 → 反映日の前営業日までにマージ） | 台帳の `EXPECTED_REVIEWS` の公表見込み日（月を定数で持たない） | watchdog（20:00）が公表見込み + 7 日を過ぎて未登録なら起票し、登録で自動クローズ |

- **名目時刻は「これより前には走らせない」下限であって、実起動時刻の予測ではない（#551）。** 実起動を決めるのは **PC の電源オン窓**。2026-10-06 以降の夜間は毎晩 17:20 に起動している（12-21 まで 77 晩・夜間ログの開始行）。17:20 に電源が落ちていた日は `StartWhenAvailable` で電源投入の 4〜10 分後に追いつく（8 月は電源オンが ~17:40 → 翌 ~08:00 で、毎晩この経路だった）。`WakeToRun` を足しても直らず、名目を遅い時刻へ寄せるのも遅くなるだけなので、**この環境では 17:20 のままが最速**。根拠（タスクごとの実起動・`WakeToRun` が効かない理由）は [ADR-0042 の #551 追補](adr/0042-batch-footprints-need-a-reader.md) と [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#バッチ暦-電源オン窓の実測551)。

- **PC が止まっていた場合の回復経路**（#551 で整理。新しい仕組みは無く、既にあるものの一覧）:

  | 層 | 挙動 | 窓 |
  |---|---|---|
  | タスクスケジューラ | `StartWhenAvailable` が次回起動後に**1回だけ**追いつく（`MultipleInstances IgnoreNew` で重複しない） | 何日ぶん見逃しても1回に畳まれる |
  | XBRL 差分 | `run_full_collection(years_back=1, skip_existing=True)` が過去1年を再スキャンし未取得だけ拾う | 1年 |
  | 株価 Yahoo gap-fill | `last_closed_session` 基準で欠測日を埋める。起点は `today - DAILY_WINDOW_DAYS` | **183日** |
  | 株価 J-Quants catchup | 12週エンバーゴを抜けた `today-90 〜 today-80` を公式値へ置換 | 暦日11日（両端を含む）・毎晩前進 |
  | 週次株価 | `_recompute_weeks_from_daily` が daily から再集約（`WEEKLY_OVERLAP_DAYS`） | 189日 |
  | 検知 | watchdog が `*_last_run` を見て夜間なら 31h 超で起票。**watchdog 自身が止まっても同じく追いつく** | 閾値 = `cadence + 窓 + 待ち`（ADR-0090） |
  | Supabase / Render | **止まっていた晩の同期は飛ばされ、Render の写しは最後に同期した時点のまま**（毎晩、夜間バッチの直後の `financial_app-render-sync`・ADR-0081・ADR-0090）。`StartWhenAvailable` で起動後に1回だけ追いつき、その時点の正本を丸ごと写す（全置換なので取りこぼしは無い）。画面右下のバッジと注記が最終同期の時刻を出す | watchdog（25時間走らなければ起票） |
  | バックアップ | `financial_app-backup` が毎週日曜 17:30 に起き、夜間・同期の後に取る（#606・ADR-0090）。`StartWhenAvailable` で、その日曜に PC が止まっていても次回起動後に**1回だけ**追いつく | 7日 |

  要点は「**183日以内に1度でも PC を起動すれば株価は自力で埋まる。自力で埋まらないのは Supabase 断面だけ**」。バックアップは #606 で週次の自動実行になり、走らなければ watchdog が起票する。

- **Egress はローカル駆動では発生しない**（ローカル読取は Supabase を1バイトも使わない）。
- ステップ間で止めない設計なので、収集が落ちてもスコア更新は走る。両方の結果が `.logs/<batch>_YYYYMMDD.log` に残る。
- **ログの先頭に実行環境が出る**（`batch_common.env_lines()`・#550）＝python パス（venv か否か）・cwd・**DB 接続先の表示名**・セッション ID・`FINAPP_*`。S4U はセッション0で走るので、`session: 0（S4U/サービス側）` と出るのが自動実行、`1（対話）` が手動実行。**接続先が想定と違っても書き込みは成功して静かに正常終了する**ので、切り分けの最初にここを見る。`./run_nightly.ps1 -DryRun` なら実走せずに同じ行が出る。
- **実行中のログはエクスプローラ上のサイズが 0 のまま**（Windows がオープン中ファイルのサイズをメタデータへ反映しない）。`Get-ChildItem` の `Length` を見て「空＝即死」と読まないこと。中身は `[System.IO.File]::Open($f,'Open','Read','ReadWrite')` で読める。
- 「走らなかった」ことは **毎日 20:00 の `financial_app-watchdog`（`scripts/check_batch_freshness.py`）が `app_settings` の `*_last_run` を見て起票する**（#515 手順3）。`/api/morning` の as-of ブロック（#416/#417）は人が開いたときの最後の環として残る。**閾値は `cadence + 窓` の導出**（夜間 30h／月次 760h）で、窓を広げれば閾値も自動で広がる。導出の表・「実行中は鳴らない」が構造的に成立する理由・`*_last_success` ではなく `*_last_run` を見る理由は [ADR-0042](adr/0042-batch-footprints-need-a-reader.md) の決定1・2 と [SCRIPTS_REFERENCE.md](SCRIPTS_REFERENCE.md#scriptscheck_batch_freshnesspy)。
- **月次の並びは「軽い順」**＝打ち切られても前方が揃うよう軽い順（factor_premia 実測 2.6分 → tune）。`macro_beta_loadings` の推論（2日）との前後は問わない——M-1 の探索はこの表を読まない（#1179・#1514）。
- **`vacuum` だけは別枠で先頭**（#290）。`VACUUM FULL` は ACCESS EXCLUSIVE ロックを取るので、後ろに置くと tune が長引いたぶん実行機会が減り、上限で打ち切られると一度も走らない。**週次ではなく月次で足りる**のは、`_pipeline_vacuum.py` が前段で per-table の `autovacuum_vacuum_scale_factor` を 0.02 へ較正するため dead tuple は 2% で回収され続け、月次で要るのは物理サイズの頭打ちだけだから。Supabase 時代に週次だったのは**枠を超えた瞬間 read-only になる崖**があったからで、ローカルにその崖は無い。
- **上限で打ち切られても「失敗」としては現れない**（タスクスケジューラがプロセスを止めるだけで Issue も起票されない）。ただし**打ち切られると `record_footprint` に到達しない＝足跡が1つも進まない**ので、`*_last_run` の鮮度としては現れる——ADR-0040 が「検知できない」と書き残した穴は watchdog（#515・ADR-0042）が塞いだ。
- **月次タスクの登録は XML 直渡し**（`scripts/install_monthly_task.ps1`）。PowerShell の標準の口では毎月のトリガを登録できず、しかも失敗が非終了エラーで「登録しました」と嘘が出るので、登録後に読み直して検証している（理由と手順は [SCRIPTS_REFERENCE.md](SCRIPTS_REFERENCE.md#scriptsinstall_monthly_taskps1)）。

**GitHub Actions（残っているもの・すべて UTC）**

| UTC | ワークフロー | 頻度 | 占有（上限まで） | JST | 1回あたり Egress |
|---|---|---|---|---|---|
| **21:00** | **`egress-health`** | **毎日** | → 21:10（10分） | **翌06:00** | ほぼ0（`app_settings` 2行＋`pg_database_size` 1行） |
| 日 22:23 | `dependency-audit` | 毎週（＋ `requirements*.txt` を変える push/PR） | → 22:38（15分） | 月 07:23 | 0（DB へ接続しない） |
| （push/PR） | `ci.yml` | 随時 | 〜15分 | — | 0（DB へ接続しない） |
| （失敗時） | `notify-failure` | 随時 | 〜10分 | — | 0 |

**GitHub Actions（#503 で停止・削除したもの）**: 収集・スコア更新・月次の cron は #503（2026-08-20）で止め、ローカルのバッチ暦へ移した。停止した yml には理由・復旧条件・代替経路が書いてあり（`tests/test_workflow_schedule_pauses.py` が強制）、停止と代替の対応表は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#ワークフロー-503-で停止したものと代替) へ移した。

- `nightly_scores.HEAVY_AUTOMATION` は全エントリがローカルバッチ（`local:<スクリプト>`）を指す。**yml を指すエントリは schedule が生きていることまで CI が確かめる**（`tests/test_nightly_scores.py`）が、`local:` には**タスクスケジューラ登録**という CI から見えない一段が残る（[ADR-0031](adr/0031-heavy-plugins-require-registered-automation.md) の 2026-08-21 改訂）。

### Storage バックアップの初期設定（#503 Phase 3・初回だけ）

`scripts/backup_push.py --dest storage` を使う前に、Supabase 側で2つ用意する。

1. **private バケットを作る**（ダッシュボード > Storage > New bucket）
   - 名前: `db-backups`
   - Public: **オフ**（バックアップを公開しない）
2. **`.env` へ2つ追記する**（ダッシュボード > Project Settings > API）
   ```
   SUPABASE_URL=https://ndebkuazchtzkxiutiqn.supabase.co
   SUPABASE_SERVICE_ROLE_KEY=<service_role の値>
   ```
   **anon key では private バケットへ書けない**（403 になる）。`backup_push.py` はこの2つを
   取り違えたときに、そのことを名指しで言う。

未設定のままでも `--dest local`（既定）なら動く——ダンプ生成・マニフェスト・保持ポリシーの
判定まではローカルだけで検証できる（ミラー3本を Supabase 抜きで実証したのと同じ考え方・ADR-0035）。

| 制約 | 値 | 実測との関係 |
|---|---|---|
| ファイルサイズ | **50MB**（Free） | 最大表 `stock_price_weekly` が 17.4MB。表ごとに分けているので余裕がある |
| Storage 容量 | **1GB**（Free） | 1世代 38.1MB。保持ポリシー（直近4＋月次6＝10世代）で約 381MB |
| Egress | 5GB/月（DB と共用） | **upload は Egress に載らない**。download は復元時だけ |


### バックアップからの復元（#503 Phase 3）

Supabase Storage に置いた世代から戻す。**復元先はローカル限定**（`guard_dest_local`）。

```powershell
python -m scripts.backup_push --list --dest storage        # 世代を確認
python -m scripts.backup_restore                           # ローカル世代の内容（ドライラン）
python -m scripts.backup_restore --source storage          # Storage 側の内容（マニフェストだけ落とす）
python -m scripts.backup_restore --apply --create-schema    # ローカル世代を既定のローカル DB へ
python -m scripts.backup_restore --source storage --apply --create-schema `
    --dest-url postgresql://postgres@localhost:5433/restore_drill   # Storage から使い捨てクラスタへ
```

- 復元は **FK 依存順に1表ずつ**（`pg_restore --disable-triggers` は非 superuser では使えない）。
- 復元後にマニフェストの行数と突合し、食い違えば exit 1。
- `--source storage` は世代を `.backups/_from_storage/<stamp>/` へ落とす。**ローカル世代と同じ
  場所へ置かない**——`backup_push` の保持ポリシーは `.backups/` 直下を数えるので、複製が枠を
  食うと本物の世代が消える。落とした直後にマニフェストの `bytes` と突合し、欠けていれば
  復元へ進まない（マニフェストにチェックサムは無いのでサイズまで。中身の担保は行数一致側）。
- **四半期に1度、空の DB へ実際に流す**。`edinet` は `createdb` 権限を持たないので、予行には
  `initdb` の使い捨てクラスタ（port 5433）を使う——正本のインスタンス（5432）に触れないことが要点。
- **戻した直後は VIEW と TTM 行が無い**。`--create-schema` が作るのは表だけで、VIEW は API の起動（lifespan の
  `init_db()`）が実在確認で作り直す（ADR-0048）。`ttm_financial_records` はバックアップの範囲外（派生表・
  `MIRROR_EXCLUDED`）なので、`financial_metrics_with_ttm` は次の夜間バッチが作り直すまで通期の行だけになる。
- Storage から使い捨てクラスタへ戻して API が再開できることは 2026-09-04 に確かめた（記録は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#バックアップ-storage-経路の初回の復元2026-09-04)）。
  最後の四半期予行は **2026-11-24**（25 表すべて行数一致・所要 1.9 分。記録は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#バックアップ-四半期の復元予行2026-11-24)）。

### GitHub Actions の workflow（手動の口）

workflow の一覧と役割の正本は [ARCHITECTURE.md §10](ARCHITECTURE.md#10-ファイル役割一覧) の `.github/workflows/` の行。ここには動かすときに要る注意だけを書く。

- 定時（cron）で生きているのは `egress-health`（毎日）と `dependency-audit`（毎週・#723）の2本で、`ci` / `notify-failure` はイベント駆動。それ以外は `workflow_dispatch` の口だけが残る。
- **GHA からはローカル正本の DB へ書けない。** `full-pipeline` / `backfill-*` / `collect-interim` / `collect-disclosures` / `collect-macro` / `daily-incremental` / `nightly-scores` を手で起動すると **Supabase 断面へ書く＝正本と分岐する**。
- 手で起動するときの目安: `full-pipeline` は 200〜240分。`collect-macro` は years 既定5で、新系列のバックフィルは years=6（将来 zscore 版を足しても再バックフィルが要らない余裕幅・#358）、入力 `series` で系列を絞れる（#444・GDELT の累積クエリ制限を消費しないため）。`collect-interim` は years_back 既定6で、240分に収まらなければ years_back を分割する。
- `vacuum-maintenance` は Render 用の写しを手で保守するときの口（正本側の担い手はローカル月次の `vacuum` ステップ）。**起動するときは step env へ `FINAPP_DB_TARGET: prod` を一時的に足す**（常設すると誤起動を localhost で落とす安全弁が外れ `tests/test_db_target.py` が落ちる）。**per-table の autovacuum 設定を `init_db()` / `_ensure_tables()` へ入れない**（lifespan が無条件実行するので、ローカル API の起動だけで本番へ不可逆に反映される）。
- `egress-health`（[ADR-0037](adr/0037-egress-cycle-budget-is-a-second-axis.md)）は Egress のサイクル累計（`app_settings.egress_cycle_bytes`）と Database Size を閾値と突き合わせ、超過なら exit 2 → `notify-failure` が起票する。閾値は Egress 80%（`db_egress.CYCLE_WARN_RATIO`）／DB 85%（`check_egress_health.DB_WARN_RATIO`）で、**DB 側を厳しくしてある**（Egress は翌サイクルで戻るが、Database Size 超過は read-only で収集そのものが止まるため）。**DB は Usage 画面と同じ割合で判定する**（#1109）: `pg_database_size` に Usage との差（`DB_USAGE_GAP_BYTES`・15 MiB）を足し、10 進の上限 500 MB で割る。**差は固定ではない**ので、割合が Usage 画面と数ポイント以上ずれたら測り直す。`workflow_run` チェーンにせず cron で回すのは、Egress がワークフローの成否と無関係にローカル CLI からも積まれるため。手動は `workflow_dispatch`（`warn_only` で常に exit 0）。
- `.github/workflows/old/` 配下（一回性・完了済みの `refill-pl-bs.yml` だけ）は Actions が認識しない。再実行するときだけ `.github/workflows/` へ戻して `workflow_dispatch` で起動する。

### ワークフロー失敗の通知（`notify-failure.yml`・Issue #414）

**GitHub 標準のメール通知は当てにしない。** `daily-incremental` が 2026-07-14〜08-01 の **19日連続 failure** で止まっていたのに誰も気づかず、その間ずっと19日古い株価でランキングを見ていた実例がある。この再発防止として、失敗を「必ず目に触れる Issue」へ変換する。

| 項目 | 仕様 |
|---|---|
| トリガー | `workflow_run: types: [completed]`。**`workflows:` は列挙せず全ワークフローを対象**にし、`ci.yml` だけ job の `if` で名前一致除外する |
| 発火条件 | `conclusion == 'failure'` **または `'cancelled'`**。timeout 打ち切りは failure ではなく **cancelled** で終わるため両方必須（実例: `tune-hyperparameters` 300分・`collect-interim` 4h）。ただし cancelled には**人が Cancel を押した run** も混ざるため、job の annotation で振り分ける（下記） |
| 起票内容 | タイトル `[ops] ワークフロー失敗: <workflow name>`／ラベル `ops` `priority:high` `ci`／本文に run URL・発火イベント・ブランチ・**失敗ジョブ名**・**失敗ステップのログ末尾30行** |
| fork の除外 | `workflow_run.head_repository.full_name == github.repository` のときだけ起票する。リポジトリは PUBLIC で、fork の PR は任意の名前の workflow を足して失敗させられる＝数えると bot 名義の `priority:high` Issue を第三者が作れ、本文（workflow 名・ブランチ名・ログ末尾）に任意の文字列を入れられる（2026-11-01 の点検）。同じ条件を `nightly-scores.yml` にも置く（同名の workflow で secrets 付きの job を起こさせない） |
| 重複防止 | 同一タイトル**かつ作成者が bot（`app/github-actions`）**の open Issue があれば新規起票せず**コメント追記**。タイトルは公開されているので、作成者を見ないと他人が先に立てた同名の Issue へ追記が吸われる |
| 権限 | `issues: write` は本ワークフローのみ。収集系の `contents: read` 最小権限は崩さない。ログ取得のため `actions: read`、cancelled の annotation 取得のため `checks: read` |

**`cancelled` の振り分け（#453）**: timeout 打ち切りと手動キャンセルは **conclusion も、ログ末尾（`The operation was canceled.`）も同一**で、run/job の JSON にも区別が無い。唯一の判別材料が **job の annotation**（`GET /repos/{repo}/check-runs/{job_id}/annotations`）で、2026-08-04 に両側を実測した。

| annotation | 実測した run | 判定 |
|---|---|---|
| `The job has exceeded the maximum execution time of 1m0s` | [30748982170](https://github.com/kome-kome/financial_app/actions/runs/30748982170)（selftest `mode=cancel`） | timeout → **起票する** |
| `The run was canceled by @kome-kome.` | [30917108939](https://github.com/kome-kome/financial_app/actions/runs/30917108939)（開始4秒後に人が押した） | 手動 → **起票しない** |
| どちらも無い／annotation 取得に失敗 | — | 不明 → **起票する**（安全側） |

**denylist（手動と確認できたものだけスキップ）から allowlist（timeout と確認できたものだけ起票）へ反転させないこと。** allowlist にすると、GitHub が annotation の文言を変えた瞬間や取得に失敗した瞬間に **timeout 通知が静かに消える**＝#414 と同型の欠落になる。判別できない cancelled は必ず起票側へ倒す。向きは `tests/test_workflow_failure_notification.py::test_manual_cancel_is_the_only_skip_path` が固定する。

**運用ルール（重要）**:

- **復旧を確認したら Issue をクローズする。** open のまま放置すると次回以降の失敗が同じ Issue へのコメントになり、埋もれて #414 の再現になる。
- `ci.yml` は対象外（PR の pytest 失敗は PR 画面で即見えるうえ、feature ブランチの試行錯誤で Issue が乱立するため）。
- `.github/workflows/old/` 配下はサブディレクトリのため GitHub Actions が認識せず、対象外。

**この仕組みで検知できないもの（限界）**:

- **`notify-failure.yml` 自身の失敗**。`workflow_run` で起動されたワークフローは、さらに別の `workflow_run` を発火しない（GITHUB_TOKEN 由来イベントの無限ループ防止）。この経路が生きているかは下記セルフテストで確認する。
- **ワークフローがそもそも起動しなくなったケース**（cron の無効化・ファイル名 `.disabled` 化など）。失敗ではなく無実行なので発火しない。鮮度そのものの監視は別系統（買い推奨画面の as-of 表示・#416）が担う。

**ワークフローを追加したとき**: 何もしなくてよい（`workflows:` を列挙しない設計＝新規ワークフローも自動で対象）。列挙方式に戻すと、**列挙漏れによる静かな通知欠落**（#414 と同型）が復活するうえ、そもそも起動しない（下記）。`ci.yml` を改名したときだけ job の `if` の除外文字列を追随させる。`tests/test_workflow_failure_notification.py` が「列挙方式に戻っていないか」「`ci.yml` の `name:` と `if` の文字列が一致するか」「`cancelled` が条件から落ちていないか」を pytest で強制する。

> **⚠️ `workflows:` にワークフロー名を列挙してはいけない（2026-08-02 実測）**: GitHub は `workflow_run.workflows` の各要素を**フィルタパターン**として解釈するため、本リポジトリのように名前が `[定常] …` と角括弧で始まると `Encountered an issue parsing workflow trigger(s)` でワークフローごと **`startup_failure`** になる（run [30747596548](https://github.com/kome-kome/financial_app/actions/runs/30747596548)）。しかもこの状態では `types:` フィルタも効かず、`requested` を含む全イベントに反応して毎回 `startup_failure` を量産する。**「起動して失敗」ではなく「起動すらしない」ため、通知が来ないこと自体に気づけない。**

**修正時の注意**: `workflow_run` は **default branch（main）上のファイルだけ**が実行される。feature ブランチでこのファイルを直しても実火では動かないため、検証は main 反映後に行う。

**検証手段**: `notify-failure-selftest.yml`（`[検証] notify-failure セルフテスト`）を `workflow_dispatch` で起動する。本番データには一切触れず、意図的に失敗するだけのワークフロー。

```bash
gh workflow run notify-failure-selftest.yml -f mode=fail     # exit 1 → conclusion: failure
gh workflow run notify-failure-selftest.yml -f mode=cancel   # timeout 打ち切り → conclusion: cancelled（約1分）

# 手動キャンセルの再現（#453 の振り分けを検証する）: cancel モード（sleep 300）を起動し、
# timeout-minutes: 1 に達する前に自分で止める＝専用モードは不要
gh workflow run notify-failure-selftest.yml -f mode=cancel
gh run cancel <run-id>   # → annotation は "The run was canceled by @…" → 起票されないこと
```

`notify-failure.yml` を変更したら main 反映後にこれを1回流し、Issue が起票される（2回目以降はコメント追記になる）ことを確認する。確認後は起票された Issue をクローズすること。**cancelled の振り分けを触ったときは両側を流す**（手動キャンセル＝起票されない／timeout 打ち切り＝起票される）。片側だけでは「除外しすぎて timeout まで落としていないか」が実証できない。

### 依存パッケージの脆弱性検査（`dependency-audit.yml`・Issue #723）

`requirements*.txt` は完全 pin（`==`）なので、導入した後で同じ版に脆弱性が公表されても版は自動では上がらない。CLAUDE.md のパッケージ評価は**導入する前**だけで、導入後に検知する経路が無かった（忘れても失敗として現れない型）。このワークフローがその穴を塞ぐ。

| 項目 | 内容 |
|---|---|
| 照合 | `pip-audit -r <requirements*.txt の全本>`。`-r` モードは隔離した一時環境で依存を解決してから照合する＝推移依存も Render のビルドと同じ解決結果で見る。`--strict` で「照合できなかった」を失敗にする。pip-audit の版は `requirements-dev.txt` の pin |
| 対象 | `requirements*.txt` を **glob で拾う**（列挙しない＝ファイルを増やしても登録漏れが起きない）。Render に載らない `-optional` / `-inference` も、DB に繋ぐローカルのバッチが使うので対象 |
| 起票 | このジョブは failure で終わるだけで、起票は `notify-failure.yml`（タイトル `[ops] ワークフロー失敗: [定常] 依存パッケージの脆弱性検査`）。未修正のまま毎週失敗すると同じ Issue へ毎週コメントが追記される＝催促になる |
| 結果の読み方 | 失敗ステップのログ末尾（＝Issue 本文）と run の Step Summary に markdown の表（パッケージ・版・ID・修正版・別名）が出る |
| 不変条件 | `tests/test_dependency_audit.py`（定時実行・paths・glob・pin・`--strict`・終了コードの伝播・`cancel-in-progress` 無し・`contents: read` のみ・除外の書式） |

**検出したとき**: 修正版へ上げる。アップグレードは CLAUDE.md のとおり「単独 PR ＋ `pytest` ＋ 主要画面確認」。修正版が無い、または本アプリの使い方では到達しない経路だと判断して外すときは、run の `ignores` 配列へ `--ignore-vuln <ID>` を1行1件で足し、**同じ行に理由と Issue 番号を書く**（行継続の `\` の後ろにはコメントを置けないので配列にしてある）。黙って外すと、外したことを誰も覚えていない穴を自分で作る（`macro_health.EXCLUDED_SERIES` と同型）。

**`cancel-in-progress` を付けない理由**: 定時実行と push が同じ ref で重なって取り消されると `cancelled` で終わり、`notify-failure` は理由を判別できない cancelled を安全側で起票する＝誤報になる。所要は数分なので重複しても害は無い。

**Dependabot alerts との関係**: GitHub の Dependabot alerts は通知がメールと Security タブに出るだけで、#414 で「GitHub 標準のメール通知では誰も気づかなかった」実績がある。有効にしていても、Issue として表に出るこの経路は別に要る（有効かどうかは Settings → Code security で確かめる）。

**ローカルの `venv` は自動では上がらない**ので、修正版へ上げたらバッチの走っていない時間に `.\venv\Scripts\python.exe -m pip install <パッケージ>==<版>` で揃える。これまでの検出の記録は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#依存の脆弱性検査-検出の記録)。

**ローカルで回すとき**（プロジェクトの `venv` には入れず、リポジトリの外の使い捨て venv で。夜間バッチは `venv` をそのまま使うので、共有の依存の版を動かさない）:

```bash
python -m venv "$TEMP/audit-venv" && "$TEMP/audit-venv/Scripts/pip" install -r requirements-dev.txt
PYTHONUTF8=1 "$TEMP/audit-venv/Scripts/pip-audit" --strict -r requirements.txt -r requirements-dev.txt -r requirements-inference.txt -r requirements-optional.txt
```

`PYTHONUTF8=1` が要るのは、requirements に日本語コメントがあり、pip-audit の requirements パーサがロケールの既定エンコーディングで読むため（Windows の cp932 では照合前に `UnicodeDecodeError` で落ちる・実測）。

### daily-incremental の動作詳細

`_pipeline_incremental.py`（**ローカルの夜間バッチ `scripts/run_nightly.py` が毎晩呼ぶ**。時刻は「バッチ暦」）は:

> **⏰ 起動時刻の根拠（#476・2026-08-09 に JST 03:00 から移動）**
>
> | JST | 確定するもの |
> |---|---|
> | 15:30 | 東証 大引け（2024-11-05 のクロージング・オークション導入で 15:00 から延伸） |
> | 16:30頃 | J-Quants 株価四本値（無料は12週遅延＝当日ぶんは来ない） |
> | **17:15** | EDINET 提出受付終了 → その日の書類一覧が確定 |
> | **17:20** | ← 夜間バッチの名目時刻（停止前の GHA の cron は 17:17） |
> | 18:00頃 / 24:30頃 | J-Quants 財務情報（速報 / 確報） |
> | 22:30（夏）/ 23:30（冬） | 米国市場オープン |
> | 05:00（夏）/ 06:00（冬） | 米国市場クローズ |
>
> **市場データの中身は JST 03:00 起動と同じで、変わるのは結果を見られる時刻と EDINET の当日提出ぶんだけ。** この時刻は東証も NYSE も閉じている唯一の窓（JST 16:00〜22:30）だが、スケジュールは第一防御でしかなく、保証はコード側（`last_closed_session` / in-progress バー除外）が持つ。理由と実測（GHA の cron 遅延・#474 の進行中バー）は [GOTCHAS.md](GOTCHAS.md#日付時刻の境界jstと株価の鮮度)「収集の日付境界は必ず JST で判定する」が正本。分を `:00` からずらしてあるのは毎時ピークの遅延を避けるため。

1. EDINET API の書類一覧を **前年1月1日〜「確定済みの最新 JST 日付」**の全日スキャンで取得し（`years_back=1`・`collector_financials.py` Phase 3）、未収集 `doc_id` のみ XBRL 収集・DB保存。「60日以内」は旧実装の記述で実態と乖離していた（#422）。<br>**終端は `latest_settled_edinet_date`（JST 基準・#476）**: EDINET 提出受付は平日 9:00〜17:15 で、受付終了後はその日の一覧が確定するため、`EDINET_CUTOFF_JST` を過ぎていれば当日を含める。ランナーの UTC 日付から引いていた旧実装が確定済みの JST 前日ぶんを落としていた経緯（反映まで約33時間 → 約10時間）は [GOTCHAS.md](GOTCHAS.md#日付時刻の境界jstと株価の鮮度)「収集の日付境界は必ず JST で判定する」
2. 株価更新（Phase 4）: **①Yahoo Finance が銘柄ごとに `その社の最終日+1 〜 today` をギャップ補完**（`fill_recent_stock_price_gap_yahoo`）→ **②J-Quants catchup（`today-90`〜`today-80`）で Yahoo 暫定値を公式値へ置換** → ③`update_market_data_from_history`（各社の最新の通期の行へ今の株価を入れ、続けて、保存値が材料と合わなくなった通期の行だけを計算し直す・#1429）。<br>**J-Quants 無料は直近84日（12週）を配信しない**ため、旧実装の `days_back=14` はエンバーゴ内で構造的に常に0件かつ全日403となり、中断ガードを誤発火させて Yahoo 補完まで巻き添えで止めていた（#419 / #425）。撤去済み。鮮度を担う Yahoo を先に置き、J-Quants catchup の失敗は握って継続する（片方の収集元の障害がもう片方を止めない）。鮮度はこの Yahoo 補完が担う（J-Quants 制約表の「配信遅延」行を参照）。<br>起点は**銘柄別**（Issue #415）。全社横断の最大日を1つ選んで全社へ適用すると、一部銘柄だけ先行して復旧した場合に遅延銘柄の欠測が永久に埋まらない（2026-07 に発生。2銘柄が 07-31 / 3,677銘柄が 07-13 の状態で 14営業日分が穴のまま残った）。起点は daily 保持窓（`DAILY_WINDOW_DAYS`）でクリップし、それ以前は `backfill-weekly.yml` の管轄とする。<br>**対象社の判定基準は「閉場済みの最新 JST 営業日」**（`last_closed_session`・#474）で、基準セッションより後の `trade_date`（Yahoo が場中に返す**進行中バー**）は取り込まない。UTC 日付と比べていた旧実装が全社の金曜バーを取り直していた経緯（本番実測で **4,437社 → 735社**）は [GOTCHAS.md](GOTCHAS.md#日付時刻の境界jstと株価の鮮度)「毎晩の gap-fill は『閉場済みの最新 JST 営業日』を基準にする」。<br>**その 735社のうち 454社は「株価を1件も持たない社」で、2026-08-21 の実測では全て `is_active=False`**（#475）＝上場廃止済みで Yahoo も返さない。毎晩 454リクエスト ≒ 13分を捨てていたので、`DELISTED_RETRY_INTERVAL_DAYS=7` 日に1回だけ試す形にした（**恒久除外にはしない**——`is_active` は `/equities/master` 由来で、エンバーゴにより新規上場が誤って delisted に見える前例がある＝#463。除外すると復活も新規も永久に拾えず、しかも失敗が出ない）。曜日は `edinet_code` から決定的に散らすので1日あたり 57〜74社に均される。<br>**株価履歴を持つ廃止社も同じ間隔で試す**（#556）。#475 は価格ゼロ社だけを絞ったため、`is_active=False`・サフィックス未解決・最終株価が `DELISTED_STALE_DAYS=30` 日より前の社（2026-09-11 実測 263社・全社が 60日超前で停止）は毎晩対象に残り、Yahoo が 404 を返し続けていた（毎晩の 4xx 約320件の大半）。**最終株価の古さを条件に入れる**ので、#463 の誤 delisted（新規上場）は当たり日に一度履歴を得れば翌晩から lag 1日に戻り、毎晩の取得へ合流する。サフィックス解決済みの社（地方取引所で現に取引がある社）は通り抜ける。見送り数は価格ゼロ社の見送りと混ぜず、別の断片としてログに出す（「止まった社」と「一度も取れていない社」は増減の意味が違う）
3. 成長率・Zスコアを再計算
4. 所要時間: ローカルの夜間ログ（`.logs/nightly_YYYYMMDD.log`）の `END` 行が正本。#474 以降、週末・祝日明けは gap-fill をほぼ丸ごと飛ばすので短い。GHA で回していた頃の実測は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#daily-incremental-gha-で定時に動いていた頃の運用と履歴503-まで)

> **鮮度の確認は max ではなく分位で行うこと。** 理由・2026-08-02 の実測・確認用の SQL は [GOTCHAS.md](GOTCHAS.md#日付時刻の境界jstと株価の鮮度)「データ鮮度は『全社の max』で測らない」が正本。

**重要**: GitHub Actions の Runner は Azure IP のため **stooq は完全ブロック**（403）。**ローカル（家庭回線）からも stooq は JavaScript のボット検証ページを HTTP 200 で返し、CSV は取れない**（2026-09-25 実測・[GOTCHAS.md](GOTCHAS.md)）。株価は夜間バッチ（`_pipeline_incremental.py`）が Yahoo で直近の欠損を補完し、J-Quants catchup で公式値へ置き換える。Claude Code リモート環境からも Yahoo Finance はブロックされる。外部サービスの制約値は本ファイル「外部サービス制約（無料プラン）」節を参照。

### CF・PL/BS の NULL 補完（完了済み）

CF の NULL 補完（`refill_cf_from_xbrl`・2026-05-31 完了）と `bs_inventory` などの PL/BS の NULL 補完（`refill_pl_bs_from_xbrl`・`.github/workflows/old/refill-pl-bs.yml`・2026-06-24 完了）は、どちらも一回性の作業として終わっている。モードの使い分けと残る NULL の見方は [GOTCHAS.md](GOTCHAS.md)「CF NULL補完の運用」「bs_inventory バックフィルの運用」が正本。完了時の実測（CF 区分別の充足率・年度別のカバレッジ）と、`refill-cf.yml` に cron を持たせなかった理由（Issue #117）は [archive/DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#cf-補完と-bs_inventory-バックフィルの完了状態2026-0506) へ移した（`refill-cf.yml` は今は `.github/workflows/` に無い）。

### ハイパーパラメータ探索の運用詳細（ローカル月次）

M-1（`macro_risk_return`）・M-2（`macro_gbdt`）・M-3（`macro_dlm`）のハイパーパラメータ
自動探索（ADR-0007／ADR-0010）は、#503 の正本反転までは GitHub Actions
（`tune-hyperparameters.yml`）が回していた。現在はローカルのタスクスケジューラが回し、
**yml は #504 で削除した**。GUI からの手動トリガーは Issue #293 で廃止済み。

- **実行**: M-1 と M-3 は月次本体（`run_monthly.ps1`・時刻は「バッチ暦」）の `tune:macro_risk_return`・
  `tune:macro_dlm` ステップ。M-2 は日中枠の残りで固定の候補集合を回し切る探索の周回（`tune_cycle:macro_gbdt`・毎月・#1114）で、
  #1118 で月次から外した（月次は締切で 150 件中 73 件ほどしか測れずに本番の設定を書いていた・ADR-0070 決定 5）。M-1 は約752分かかっていた頃は専用タスクだったが、候補が 1 つになって約1分で終わるので
  #1514 で本体へ戻した（[ADR-0046](adr/0046-steps-that-cannot-finish-get-their-own-task.md) の追記）。
  ステップ予算は `scripts/run_monthly.py::BUDGET_MIN` が持ち、**Σ予算＋マージン ≤ 窓** を CI が照合する。
- **品質ゲート（[ADR-0047](adr/0047-tuning-gate-compares-on-one-panel.md)）**: champion を候補と
  **同じパネルで**測り直して候補プールへ入れるので `best >= champion` が構造的に成り立ち、
  persist は常に行い exit は 0。水準の移動は WARNING と `plugin_tuned_params` の
  `prev_objective_value` / `champion_objective_value` / `n_periods` / `n_oof_samples` に残す。
  保存値と比べていた旧実装（#291）が固着した経緯は ADR-0047。
- **失敗時の対応手順**:
  1. `.logs/monthly_YYYYMMDD.log`（M-1 の 2026-12 までは `monthly_m1_*`）の `END tune:<model>: exit=...` を見る。
     **`exit=124` はステップ予算での打ち切り**。#638・ADR-0054 以後は、その手前で子が自分から
     探索を畳んで永続化まで終える（`WARNING 予算の手前で探索を畳みます` が出る）ので、
     `exit=124` はむしろ**畳む判断が間に合わなかった**（1候補が取り置き15分より長い等）ことを
     意味する。何件まで見た結果かは `plugin_tuned_params` の
     `n_combos` / `n_combos_planned` で読む（`n_combos < n_combos_planned` なら畳んだ回）。
  2. 失敗は `scripts/batch_common.py` が `gh issue create` で起票する（#587 が実例）。**同じタイトル
     （＝同じバッチの同じステップの組み合わせ）の open Issue があれば、新しく立てずにコメントで追記する**
     （#885・GHA の notify-failure と watchdog と同じ寄せ方）。一覧を読めなければ新規起票へ倒す。
     **ただしその Issue を閉じても穴は残る**ので、成果物の固着は `batch_freshness.PRODUCERS` を
     watchdog が見て別に起票する（#504）。夜間バッチの JPX 業種マスタ・EDINET コードリストも同じ表で見る
     （ここ以外に止まったことが現れる場所が無いため）。経緯は
     [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#探索の運用-品質ゲートと成果物の固着の経緯)。
  3. 予算切れが続くなら `BUDGET_MIN` を実測から見直すか、そのステップを日中枠
     （`run_daytime.ps1 -Enqueue tune:macro_gbdt`・#618）へ逃がす。

---

## ローカル / Render 役割分担

**両環境は別の DB を見ている**（#503・[ADR-0038](adr/0038-local-postgres-is-the-primary.md)）。ローカルは**正本**のローカル PostgreSQL（下節）を読み書きし、Render は Supabase の写し（毎晩、夜間バッチの後に `scripts/render_sync.py` がローカルから丸ごと入れ替える・[ADR-0081](adr/0081-render-replica-is-replaced-nightly-from-local.md)）を読む**閲覧専用の窓**である。下表の Render 列は「API レベルで何が通るか」。Render から写しへ書くと写しだけが前進して正本と分岐し（翌晩の同期で黙って消える）、しかも**どちらの DB でも書き込みは成功するのでエラーにならない**ため、収集・書き込み系はコードで止めている（#733）。写しへ書くのは `render_sync` だけで、書き先は本番の Supabase かつ同期専用ロール `finapp_sync` に限る（下の「外部サービス制約」の Supabase の表）。

| 操作 | ローカル PC | Render（Web） |
|---|---|---|
| 全件収集（初回・全社XBRL） | ✅ 推奨 | ❌ ブロック |
| 株価履歴再構築 | ✅ 推奨 | ❌ ブロック |
| J-Quants 大量収集 | ✅ 推奨 | ❌ ブロック |
| 差分収集（`skip_existing=True`） | ✅ 可（定常は夜間バッチが回す） | ❌ ブロック（書き込み系は一律 403・#733） |
| 市場データ更新 | ✅ 可 | ❌ ブロック（同上） |
| スクリーニング・分析・UI 閲覧 | ✅ 可 | ✅ 可（断面の時点のデータ。heavy プラグインは 403） |

**収集ルーター（`/api/collect/*`・`/api/scheduler/*`）の GET 以外は、`RENDER_LIGHT_MODE` が立っているか接続先が prod（`FINAPP_DB_TARGET=prod`、未設定でも `RENDER` 検知で prod）のとき一律 403** になる（`api.writes_blocked()`・ルーター単位の依存なので足したエンドポイントにも掛かる）。条件を2つ持つのは、render.yaml の env が Blueprint 管理外のサービスでは反映されないことがあり、旗だけでは無防備になりうるから。heavy プラグイン（`sector_ols` は `regression_results` へ書く）の 403 も同じ条件で判定する。画面（`/collection`・`/analysis`）も `/api/system/info` の `writes_blocked` を見て該当ボタンを無効化する。
**`RENDER_LIGHT_MODE=true`**（`render.yaml` に設定済み）はこの2条件の片方。
ローカル `.env` にはこの変数を設定しない（制限なし）。

### ローカル PostgreSQL（**正本**・Issue #481 → #503）

Supabase が restricted になると**アプリも分析も一切動かせない**（2026-07・2026-08 に2回発生し、2回目は8日間まるごと停止）。#481 は障害時の継続と検証反復の Egress ゼロ化のためにローカルへ**読取レプリカ**を置いた。

**2026-08-20（#503・[ADR-0038](adr/0038-local-postgres-is-the-primary.md)）にこれが正本へ昇格した。**2回目の停止の真因は Egress ではなく **NANO の実効メモリ 408MB に DB 409.8MB が乗らないこと**（#500）で、VACUUM FULL 後も余裕は 13〜28MB しかない——**週次株価は毎週増える**のでこの余裕は自然には戻らず、正本を置く限り同じ停止が周期的に再発する。収集も夜間バッチもローカル（Windows タスクスケジューラ）で回し、Supabase は **Render 用の写し＋ Storage のバックアップ置き場**として残す。写しは 2026-08-07 の断面で凍結していたが、2026-11-29（#1329・ADR-0081）から毎晩 `scripts/render_sync.py` がローカルから丸ごと入れ替える。**Supabase の Postgres へ書くのはこの1本だけ**（ミラーの dest ローカル限定ガードはそのまま生きる）。

#### このマシンの実測（2026-08-15）

| 項目 | 値 |
|---|---|
| サーバ | **PostgreSQL 18.7**（Windows サービス `postgresql-x64-18`・port 5432）。2026-11-21 に 18.6 から上げた（11/12 のセキュリティ更新・脆弱性 52 件）。マイナー更新は EDB のインストーラを同じフォルダへ上書きするだけでデータの移行は要らず、終わりに開くスタックビルダは何も選ばずに閉じてよい |
| クライアント | `C:\Program Files\PostgreSQL\18\bin`。**PATH に無い**ので `pg_dump` 等はフルパスで呼ぶ |
| 認証 | `pg_hba.conf` は local/host とも `scram-sha-256` |
| 待ち受け | `postgresql.conf` の `listen_addresses = 'localhost'`（`127.0.0.1` と `::1` だけ・2026-11-01・#1097。それまでは `'*'`）。`pg_hba.conf` の host も `127.0.0.1/32`・`::1/128` だけ。接続文字列（ロール・パスワード）は公開済みなので、**外へ開く変更は待ち受け・`pg_hba.conf`・ファイアウォールの3段がそろって初めて効く**ように保つ。CLAUDE.md の「`postgresql.conf` は変えない」はセッション設定（ADR-0043）の規則で、待ち受けとは別。サービスの再起動は**UAC で権限を上げた PowerShell** が要る（サービスの権限は SYSTEM と Administrators だけ。`C:\Program Files\PostgreSQL\18\data` は権限を上げずに書けるので、書き換えだけ通って再起動で `サービスを開けません` になる） |
| 接続文字列 | `postgresql://edinet:edinet@localhost:5432/financial_db` ＝ [database.py](../database.py) の**既定フォールバックと同一**（`FINAPP_DB_TARGET` が `local`（既定）で `DATABASE_URL_LOCAL` 未設定ならここへ繋がる） |
| encoding | **UTF8**（collate は `Japanese_Japan.932`＝並び順のみ OS 依存。Supabase と並び順が違う点は text の `ORDER BY` にのみ影響） |
| `edinet` の権限 | **superuser でも createdb でもない**。所有する `financial_db` 内の CREATE は可 |

**WSL2 からの接続（2026-11-27・#1316・[ADR-0080](adr/0080-jax-jobs-run-in-wsl2-while-smart-app-control-stays-on.md)）**: Windows に部品を止められた日は、夜間・写し・バックアップ・月次の落ちた段（#1602）と、watchdog の DB の読み書き（#1605）もここから繋ぐ。日中枠だけはその日を見送る。jax を使う日中枠の仕事（M-7）は WSL2（`Ubuntu-24.04`）の venv で走り、この DB を `127.0.0.1:5432` で読み書きする。`%USERPROFILE%\.wslconfig` の `networkingMode=mirrored` で Linux 側の `127.0.0.1` が Windows の loopback に届くので、上の `listen_addresses` と `pg_hba.conf` は**変えていない**（サーバから見た接続元も `127.0.0.1`）。接続文字列は Linux 側でも同じ `.env` から読む。作り直しの手順は [GOTCHAS.md「ローカルバッチの実行環境」](GOTCHAS.md#ローカルバッチの実行環境windowsタスクスケジューラ)。

**pg_dump のバージョン整合**: クライアントはサーバ以上である必要がある。PG18 クライアントで Supabase（15/17）を dump するのは正方向なので問題ない（逆は不可）。

#### セットアップ（`scripts/setup_local_db.py`）

```powershell
python -m scripts.setup_local_db            # ドライラン（何も変更しない）
python -m scripts.setup_local_db --apply    # 実行
```

- **接続先は `FINAPP_DB_TARGET`（既定 `local`）で決まる**。local では `DATABASE_URL_LOCAL`（未設定なら上表の既定）を読み、`DATABASE_URL` は読まない。既定と違う URL を使うときだけ `$env:DATABASE_URL_LOCAL` を立てる（ローカル以外を指すと import 時に `RuntimeError`）。

- **接続先ガードが最初に走る**。`database._is_local` がローカルを指していなければ即 `SystemExit`。`init_db()` はスキーマ指紋が一致しないとき DDL（`DROP COLUMN` 移行を含む）を打つため、本番へ誤射すると不可逆（#597 / ADR-0048 以降、**指紋と実体が揃っていれば DDL は1本も出ない**が、接続先が違えば指紋も違うので誤射時はまさに全部打たれる＝このガードは引き続き必要）。
- **既定はドライラン**（`--persist` と同じ作法）。
- **旧スキーマの掃除は1回だけ**走る（マーカー＝「素の `stock_price_history` が在る かつ `stock_price_weekly` が無い」）。2回目以降は `init_db()` だけが走るので、**ミラー投入後に誤って実行しても中身を消さない**。

2026-08-15 の初回実行の結果（生成した表と VIEW・空のスキーマでの Web アプリ起動の確認）は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md) へ移した（#844）。

#### `legacy_stock_price_history_2026_02`（温存した旧日次 OHLCV）

このマシンには Supabase 移行前（2026-02〜05 で凍結）の開発 DB が残っていた。うち旧 `stock_price_history` は **2024-05-17〜2026-02-20・3,960社・1,636,505行の日次 OHLCV** で、**現行 Supabase にはもう存在しない**——`stock_price_daily` は `DAILY_WINDOW_DAYS=183` でローリング削除され、`stock_price_weekly` は `close_last` と集約しか持たず O/H/L を残さない。Yahoo から取り直すと 3,960社ぶんで数十時間かかるため、**DROP せず改名して温存**した（478MB）。

`stock_price_daily` の窓は今日時点で 2026-02-13 以降なので **7日重なって連続する**が、**この旧データに分割の遡及調整は入っていない**（#490・2026-08-21 に検証。詳細は [GOTCHAS.md](GOTCHAS.md) の `legacy_stock_price_history_2026_02` の項）。調整済みの現行値と混ぜる前に接合検証が要る。ミラー範囲には含めない。

同時に DROP した旧4テーブル（`companies` / `financial_records` / `macro_data` / `collection_logs`）は `migration_dumps/legacy_pre_mirror_20260815.dump` へ退避していたが、**2026-08-29 にユーザー判断で削除した**（7.8MB）。**この4テーブルの 2026-08-15 断面はもう復元できない**——`.backups` と Supabase Storage が持つのは現行スキーマのバックアップで、DROP 済みのテーブルは入っていない。`migration_dumps/` 自体は `mirror_pull.py` が`mkdir(exist_ok=True)` で作り直すので、ミラーの動作には影響しない。

#### 接続先の切り替え（`FINAPP_DB_TARGET`・Issue #481 B-1）

**既定は `local`（#503・ADR-0038 で反転）。環境変数を触らなければ正本であるローカル PostgreSQL を見る。**
反転前の既定は `prod` だったが、正本が移った以上「環境変数を触らなければ Supabase」は危険側の既定になる。

| 変数 | 値 | 解決される接続先 |
|---|---|---|
| `FINAPP_DB_TARGET` | 未設定 / `local` | `DATABASE_URL_LOCAL`（無ければ `postgresql://edinet:edinet@localhost:5432/financial_db`） |
| `FINAPP_DB_TARGET` | `prod` | `DATABASE_URL`（無ければローカル既定へフォールバック＋警告） |

**`.env` に `DATABASE_URL` があるだけでは Supabase へ行かない。** 向きを決めるのはこの変数だけで、`prod` を明示するのは実質 `render.yaml` の1箇所である（保険として `RENDER` 環境変数があれば prod へ倒す）。保険の根拠は、Render が `RENDER=true` を必ず設定すること——Blueprint 管理外で `render.yaml` の env が反映されない構成でも、localhost を見にいって「接続失敗」ではなく**空の DB に繋がって0件**に化けるのを防ぐ。明示指定は常に最優先。`prod` で `DATABASE_URL` 未設定が警告どまりで raise しないのは、反転前に `ci.yml` がこの経路を踏んでいた名残（緩さ自体は Render 側で生きている）。

**この反転は「明示しない側が壊れる」向きに効く。** #503 で `render.yaml` には prod を書いたが GHA に残した2本へ書き忘れ、`egress-health` が反転後の初回定時実行で `connection to server at "localhost" ... Connection refused` に落ちた（#508）。**`DATABASE_URL` を渡す定時ワークフローは `FINAPP_DB_TARGET: prod` も渡すこと**——`tests/test_db_target.py::TestWorkflowsPinTheTarget` が CI で縛っている。逆に schedule を止めた手動専用の 14本には**書かない**（既定 local が誤起動の安全弁になる）。

```powershell
$env:FINAPP_DB_TARGET = "local"; python -m uvicorn api:app   # CLI（既定と同じなので明示は冗長）
.\run_local.ps1                                              # GUI（接続先をローカルに固定して起動）
.\run_local.ps1 -Console -Port 8010                          # ランチャー無し・コンソール起動
```

GUI（`launch.py`）は窓に**接続先ラジオ**を持ち、切り替えるとサーバーを入れ替える（ブラウザは開き直さない）。**選択は永続化しない**——毎回**正本**から始めるほうが、更新の止まった断面で起動していることに気づかず使い続ける事故を防げる。環境変数で明示した場合のみそれが初期値になる。既に別プロセスが起動済みのときはそのプロセスを掌握していないためラジオは無効化される。**この「毎回◯◯始まり」の向きは正本がどちらかで反転する**——反転前は同じ理由で `prod` 始まりが正しかった。ランチャーは engine 生成の副作用を避けるため `database` を import せず既定値を文字列で写しているので、`tests/test_db_target.py::test_launcher_default_matches_database_default` が `database._DEFAULT_TARGET` との乖離を CI で落とす。

**`run_local.ps1`**: ランチャー既定が local になった今でも、接続先を明示して起動する導線として残してある。`FINAPP_DB_TARGET=local` を先に立て、起動前に `companies` の件数と週次株価の最新週を出して**どの世代のデータを見ているか**を明示し、ローカルへ繋がらなければランチャーを起こす前に落とす。

併せて `FINAPP_EGRESS_ENFORCE=0` / `FINAPP_EGRESS_LEDGER=0` を立てる——ローカル読取は Egress を1バイトも使わないので、400MB のプロセス予算で GUI が `EgressBudgetExceeded` に落ちる意味が無く、`.egress/ledger.jsonl` に混ぜると `scripts.egress_report` の集計が Supabase の実測でなくなる（請求サイクル累計のほうは `_is_local` で自動的に無効）。**`.env` は書き換えない**ので戻し忘れは起きない（#503 以前は「復旧後は素の `python launch.py` に戻すだけで prod へ復帰する」ための作りだった。反転後は素の `launch.py` も local から始まる）。

**ガードは強さを2種に分けてある**（[database.py](../database.py) の `resolve_database_url()`）:

- **`local` 指定なのに解決先がリモート → `RuntimeError` で import 時に落とす。** ミラーのつもりで本番へ書く事故を確実に止める。`local` を明示した人しか踏まないので CI に影響しない
- **`prod` 指定で `DATABASE_URL` 未設定（＝ローカルへフォールバック）→ 警告どまり。** 反転前は `ci.yml`（`DATABASE_URL` を渡さずに走る）がこの経路を踏んでいたため緩くしてある。反転後の CI は既定の local 経路を通るので踏まなくなったが、**緩さ自体は Render 側で生きている**ので raise へ強めていない
- `FINAPP_DB_TARGET` の**未知の値は `ValueError`**。`localhost` のような打ち間違いを黙って `prod` に落とすと、本人はローカルのつもりで本番を叩き続ける

**接続先は常時見えるようにしてある。** ミラーは pull/sync した時点で止まるため、どちらの DB を見ているか分からないと**古いスコアを最新と誤読する**（#438 の「静かな配信停止」と同型で、`/api/stats` の `freshness` は「データの古さ」は見るが「どちらの DB か」は見ない）。

- `/api/system/info` が `db_target` / `db_is_local` / `db_label` を返す（**接続文字列そのものは返さない**・表示用ラベルのみ）
- [static/js/common.js](../static/js/common.js) が全画面でこれを読み、**ローカル接続時だけ**右下にバッジを出す。本番接続時は何も描画しないので普段の見た目は不変
- ランチャー窓は稼働中ラベルを「● 稼働中（ローカルDB）」に変え、色も橙にする

**ローカル接続中の書き込みは許している**（収集・分析結果の永続化）。Supabase 障害中でも作業を止めないため。ただしミラーは Supabase と乖離しうるので、乖離検知は `mirror_sync`（B-3）側で担保する。

#### ミラー3本（`scripts/mirror_*.py`・Issue #481 B-2〜B-4・[ADR-0035](adr/0035-mirror-endpoints-are-parameterized.md)）

3本とも **source / dest を引数で受ける**。両方をローカルへ向ければ予行演習になり、Supabase へ触れるのは接続文字列1つだけになる。**書き込み先はローカル限定**で、リモートを指すと `SystemExit` で止まる（ミラーが本番へ書く経路をコードとして持たない）。

| スクリプト | 役割 | Egress |
|---|---|---|
| `mirror_verify` | 突合。`--level schema`（列差分）/ `counts`（既定・件数と最新キー）/ `checksum`（値レベル） | `schema`・`counts` はほぼ0。`checksum` は両端フルスキャン |
| `mirror_pull` | 初回一括（`pg_dump --compress=0` → 表ごとに `pg_restore`） | 実測（初回コア約300MB） |
| `mirror_sync` | 増分。高水位＋オーバーラップで取り直す | 週次で約4MB/回の見込み |
| `mirror_rehearse` | 予行演習。専用の2 DB を作って一連を回し `--drop` で捨てる | **0** |

```powershell
# 定常運転では pull / sync を使わない（#503 で正本がローカルへ移った）
python -m scripts.mirror_verify --level schema      # 列差分
python -m scripts.mirror_verify                     # 0=一致 / 1=乖離 / 2=接続不可（バックアップ復元先の突合にも使う）
```

正本の反転前の定常手順（pull → sync）と、使い捨てクラスタでの予行演習（案A/案B・2026-08-16 実走）は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md) へ移した（#844）。

**restore の注意**: `edinet` は superuser でないため `pg_restore --disable-triggers` が使えず、FK は順序だけで満たす。**ダンプの TOC は `--table` の指定順ではなくアルファベット順**（2026-08-16 実測）なので、1回の restore にまとめず **FK 依存順に1表ずつ流す**（並列 `--jobs` も順序が崩れるので使わない）。TRUNCATE は `CASCADE` を使わず、`stock_price_daily`（ミラー範囲外だが `companies` を参照する）まで明示列挙する。

**増分のオーバーラップ**: `stock_price_weekly` は `_recompute_weeks_from_daily` が最大 `DAILY_WINDOW_DAYS=183` 日遡って過去週を上書きするため、**27週（189日）を無条件に取り直す**。Issue #481 / #480 の当初案「末尾8週」では 56 日しか覆えず取り落とす。`macro_data` / `statement_disclosure` は `created_at` が upsert で進まないので日付列＋90日。

**restricted の解除は軽い疎通で判定しない**（#493）——バナー／Usage を `All projects` で見る／大きい表のスキャン時間の3基準で見る。MCP `get_project` の `ACTIVE_HEALTHY` は組織のクォータ制限を反映しないので判定に使えない。8/18 の Egress リセット後に残っていた作業（実際の pull・`EGRESS_COST_TABLE` の較正・restricted の解除）は 2026-08-19 に完了し、記録は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md) へ移した（#844）。

---

## 現在の構成

| 項目 | 値 |
|---|---|
| **ホスティング** | Render（[公式](https://render.com/)） |
| **サービス種別** | Web Service（Python） |
| **プラン** | Free（変更時は本ファイルを更新） |
| **Python バージョン** | 3.13.7（`render.yaml` で固定） |
| **起動コマンド** | `uvicorn api:app --host 0.0.0.0 --port $PORT` |
| **ビルドコマンド** | `pip install -r requirements.txt` |
| **DB** | Supabase PostgreSQL（外部、`DATABASE_URL` で接続）。毎晩ローカルから入れ替える写しで、正本はローカル PostgreSQL（「ローカル / Render 役割分担」節・ADR-0081） |
| **HTTPS** | Render が自動提供（証明書管理不要） |
| **CI/CD** | GitHub `main` ブランチへの push で自動デプロイ |

設定ファイル: `render.yaml` がインフラ定義のソース。環境変数の sync 設定は
Render ダッシュボードで管理。

---

## Render Free プランの制約

設計判断に直結する制約。新機能はこれを前提に作る:

### 1. インスタンス制限
- **メモリ**: 512 MB（OOM に注意。`numpy`/`scipy` 等の重い処理は控えめに）
- **CPU**: 0.1 共有 vCPU 相当（同時実行数は控えめに）
- **稼働時間**: 750 時間/月の無料枠
- **ディスク**: エフェメラル（再デプロイで消える）。永続化は外部 DB のみ

### 2. アイドル時のスピンダウン
- 15 分間アクセスがないとインスタンスが停止する
- 次回アクセス時に **コールドスタート**（数秒〜数十秒）が発生
- 自動収集は Render の外で回るため Render の常時稼働は不要:
  - 差分収集: **ローカルの `scripts/run_nightly.py`（タスクスケジューラ・時刻は「バッチ暦」）**。`.github/workflows/daily-incremental.yml` の `schedule:` は #503 で恒久停止（正本がローカル PostgreSQL へ移り、動かすと Supabase だけが前進して分岐する）
  - 全件収集: `.github/workflows/full-pipeline.yml` を `workflow_dispatch` で手動起動（**起動すると Supabase へ書く**＝正本と分岐する点は同じ）
  - Render 側の `_daily_scheduler` / `_startup_catchup` および keepalive ワークフローは廃止済み
  - ユーザーが Web UI を開いたときのコールドスタートは許容する設計

### 3. シェルアクセスなし
- SSH 接続は不可。デバッグは **Render ダッシュボードのログ閲覧** のみ
- ローカルで再現してから push するワークフロー前提
- Render が読む断面へのアドホッククエリは Supabase のダッシュボード or psql 経由（正本はローカル PostgreSQL なので、分析の確認はローカルの psql で行う）

### 4. デプロイの仕組み
- `main` ブランチに push すると Render が自動的にビルド＆デプロイ
- ビルド失敗は Render ダッシュボードでログ確認
- ロールバックは Render ダッシュボードの "Manual Deploy" → 過去コミット選択

---

## 外部サービス制約（無料プラン）

> 新機能・改修・データ収集ロジックを設計する際は **必ずこの節を参照**し、各サービスの無料プラン制約に違反しない方式を選ぶこと（旧 `CONSTRAINTS.md` を統合）。Render 自体の制約は上記「Render Free プランの制約」節を参照。

### GitHub Actions（無料アカウント）

| 項目 | 制約値 | 設計への影響 |
|---|---|---|
| 月間利用上限 | **無制限**（本リポジトリは **PUBLIC**・2026-08-03 に `gh repo view --json isPrivate` → `false` で実測） | **分数は制約ではない**（#422）。Private 無料枠 2,000 分だったら `daily-incremental` の実測 2h05m〜2h38m/日 ≈ **4,500分/月** で足りず、そもそも現行運用が回らない。「分数が足りないから夜間バッチを増やせない」という誤った制約認識で方式選定しないこと。真の制約は下記「1ジョブの最大実行時間」と Supabase の Egress 5GB/月 |
| 1ジョブの最大実行時間 | **6時間（360分）** | 長時間処理は各ジョブを6時間枠内に収める |
| 同時実行数 | **20並列**（`max-parallel: 1` で逐次化） | full-pipeline は逐次実行。並列化すると Supabase 接続数上限に当たる |
| Runner の IP | **Azure クラウド IP** | stooq: 完全ブロック。Yahoo Finance: GitHub Actions からは動作。J-Quants / EDINET: 動作 |
| Artifact 保存期間 | `retention-days: 7` に統一 | — |

**可視性**: 現在 **PUBLIC**（Actions 分数は無制限）。Private へ戻すと無料枠 2,000 分/月に収まらず定常運用が破綻する（上表参照）ため、戻す判断をする場合はワークフローの本数・頻度の再設計とセットで行う。secrets は可視性と独立して保護される。

**ジョブ所要時間（設計参考値）**:
- `full-pipeline.yml` finalize（Phase 3〜5）: **run 31229841870（2026-08-08・`jquants_days=180`）で 255.8分 実測**（`timeout-minutes: 355`）。内訳 = 成長率/Zスコアは VIEW 算出でスキップ ／ **マクロ 6.0分** ／ **Yahoo ギャップ補完 83.3分**（3,708件・4,437社 × `YAHOO_STOCK_RATE_SLEEP=0.5秒`＝差分が1日でも全社ループの固定費がかかる） ／ **J-Quants 23.4分**（130営業日中70日を取得＝235,359件 upsert・60日は契約窓外でリクエストせずスキップ） ／ **`update_market_data_from_history` 143.1分**（42,289レコード）。
  - **J-Quants は窓長にほぼ比例**（1営業日 = `JQUANTS_RATE_SLEEP` 20秒）。`jquants_days=730` なら窓内約462営業日＝約154分。`full-pipeline.yml` の `jquants_days` 入力で切り替える。
  - **`update_market_data_from_history` の143.1分は #464 で解消済み**（1件1 UPDATE → `UPDATE ... FROM` の一括更新でローカル約56秒）。GHA では往復回数が 42,394 → 22 に減るため、この項は数分以下になる見込み。**次回の実走で再計測すること。** 解消後は 730日でも合計約250分で 355分に収まり、公式値置換のために専用ワークフローを分ける必要はない。
- 完了して削除したバックフィル2本（`backfill-stock-history.yml`・`backfill-weekly-history.yml`）の所要は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#ワークフロー-完了して削除したバックフィル2本の所要) へ移した。

### Supabase（無料プラン）

| 項目 | 制約値 | 設計への影響 |
|---|---|---|
| DB ストレージ | **500 MB**（Usage 画面の上限は **10 進の 0.5 GB**＝476.8 MiB） | `SKIP_XBRL_RAW=true` を維持＋株価は close-only 2本立て（下記「容量設計」）。2026-11-01 の Usage は **0.398 / 0.5 GB（80%）**。`scripts/check_egress_health.py` は #1109 で Usage と同じ割合（10 進の上限・`pg_database_size` ＋差）で判定するようにした（修正前は 73.1% と甘く出ていた）。**差の正体は template DB 2 つ（計 14.4 MiB）**で、Usage は全 DB の `pg_database_size` の合計とほぼ一致する（2026-11-29 実測・#1329）。**500MB は課金の上限で、超えても即 read-only にはならない**（請求期間の日次平均で判定され、超えると 402。read-only はディスク 2GB の 95%） |
| **猶予期間（Fair Use）** | **2026-07-03 に終了済み**（2026-07 の Egress 超過で使い切った） | ダッシュボード上端の「Grace period is over」はこの状態の表示で、いま止まっている意味ではない。**次に上限を超えるとその場で restricted（402）になりうる**＝Render の閲覧画面が全部落ちる。2026-11-01 の使用量（#1102）: DB 80%・Storage 0.258 / 1 GB（26%）・Egress ほぼ 0・Log Ingestion 0.005 / 1 GB（Log の2項目は 2027 年初めから課金）・ほかは 0 |
| 接続数 | **最大60接続**（pgbouncer 経由） | 並列パイプライン実行を禁止。`max-parallel: 1` を維持。枯渇時は接続確立自体が `FATAL: (ECHECKOUTTIMEOUT) unable to check out connection from the pool after 15000ms in Session mode` で失敗する（`pool_pre_ping` では救えない＝**再試行で拾う**・#470） |
| クエリのタイムアウト | **`statement_timeout=2min`** / `lock_timeout=0`（無制限待ち）/ `idle_in_transaction_session_timeout=0`（`postgres` ロールの既定・2026-08-09 実測） | GHA↔Supabase から走る重い1文（一括 UPDATE・大量 upsert・`VACUUM FULL`）はこの 2min に当たる（#470/#471 は**同じ日に2本のワークフローを落とした**）。引き上げは `db_timeouts`（database.py）で**その文の実行中だけ**行い、ロールやプロセス全体の既定は変えない。詳細は [GOTCHAS.md](GOTCHAS.md) |
| 一時的 read-only 移行 | トランザクションが長すぎると自動移行 | `run_full_collection` は `MASTER_BATCH=200` 件ごとに commit |
| プロジェクト停止 | **1週間アクセスなしで自動停止** | 長期不使用時は要注意 |
| **Egress（転送量）** | **5 GB / 月** | 超過で全サービス restricted（402）＝2026-07 に検証系のフルロード反復で 61.2GB（1224%）まで出した実績あり。**日次で回るジョブは1回あたりの転送量が月次上限に直結する**（下記「Egress 設計」） |
| 匿名経路（Data API・RLS） | **Data API（PostgREST）は無効**。`public` の全表で RLS 有効・ポリシー無し、anon / authenticated の表・シーケンスの権限と既定の権限は外してある（2026-11-01・#1094） | アプリは Data API を使わず BYPASSRLS のロールで直結するので影響を受けない。Render の `init_db` が新しく作る表は RLS off のままだが、Data API が無効なので外からは届かない。Advisor が RLS の警告を出したら [#1094 のコメント](https://github.com/kome-kome/financial_app/issues/1094#issuecomment-6553557142)の SQL ②③ を流し直す。**BYPASSRLS もポリシーも無いロールでつなぐと、RLS の表はエラー無しで0行を返す**。**無効化しても PostgREST は止まらない**: 公開スキーマの代わりに存在しない `pg_pgrst_no_exposed_schemas` を読みに行き、32 秒ごとに失敗と再接続を繰り返してログを出し続ける（Supabase の既知の挙動・[公式の記事](https://supabase.com/docs/guides/troubleshooting/schema-pg_pgrst_no_exposed_schemas-does-not-exist)）。2026-11-01〜11-30 は Log Ingestion が 1 日約 17〜18MB（1 期で約 0.54GB・無料枠 1GB）になっていた（#1344）。2026-11-30 に記事の回避策をユーザーが SQL エディタで 1 回だけ流した: `create schema pgrst_no_exposed_schemas; alter role authenticator set pgrst.db_schemas = 'pgrst_no_exposed_schemas'; notify pgrst;`（中身の空のスキーマを向けるだけ。権限は付けていない）。**Data API を再び有効にする前に** `alter role authenticator reset pgrst.db_schemas; notify pgrst;` で戻す |
| Render の接続ロール | **常用は `finapp_web`**（2026-11-02・#1094）: ログイン可・BYPASSRLS・`public` の全表と VIEW に SELECT・書けるのは `app_settings` の INSERT / UPDATE だけ（本番で書くのは `APP_PASSWORD` と `egress_cycle_*` の 3 キー）。`postgres` は `DATABASE_MIGRATION_URL` で起動時の書き込みにだけ使う | `alter default privileges for role postgres ... grant select on tables to finapp_web` を入れてあるので、`init_db` が VIEW を作り直しても・表を足しても SELECT は自動で付く（**`postgres` 以外のロールで表を作ると付かない**）。作り方・確認・戻し方は [#1094 のコメント](https://github.com/kome-kome/financial_app/issues/1094#issuecomment-6575980435) |
| 同期の書き込みロール | **`finapp_sync`**（#1329・ADR-0081）: ログイン可・BYPASSRLS（RLS の有効な表へ COPY FROM するのに要る）・`public` の表に SELECT / INSERT / UPDATE / DELETE / TRUNCATE。**所有者ではないので DDL はできない**。使うのは `scripts/render_sync.py` だけで、接続 URL はローカルの `.env` の `RENDER_SYNC_DATABASE_URL`（session pooler の 5432・`finapp_sync.<ref>`） | 作る SQL は `finapp_web` と同じ形（`create role finapp_sync with login password '...' bypassrls; grant usage on schema public ...; grant select, insert, update, delete, truncate on all tables in schema public ...; alter default privileges for role postgres in schema public grant ... on tables to finapp_sync;`）。戻すなら `drop owned by finapp_sync; drop role finapp_sync;` |

#### Egress（転送量）の計測と歯止め

設計の正本は [ADR-0034](adr/0034-client-side-egress-ledger-and-circuit-breaker.md)（台帳とプロセス予算）・[ADR-0037](adr/0037-egress-cycle-budget-is-a-second-axis.md)（請求サイクル累計）・[MODULE_REFERENCE.md](MODULE_REFERENCE.md#db_egresspy) の `db_egress.py` の節。Supabase が正本だった頃の詳しい解説は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md#egress-の計測と歯止めの解説1292-まで) へ移した。今は Render の閲覧と `egress-health` と毎晩の `render_sync`（カタログと照合の1行ずつ・1回 0.1MB 未満）だけが Supabase を読む（ローカル正本の読取は Egress を使わない）。`render_sync` の書き込み（COPY FROM STDIN・1回 約 146 MiB）は上りで Egress にほぼ入らない（初回の同期の日 2026-11-29 の Egress は Usage の日ごとの値で 1.86MB・Shared Pooler Egress がほぼ全部・#1329）。同期後の閲覧は 1 回あたり朝の推奨 0.69MB・複数期間のバックテスト 12MB で、普段の使い方なら月 40MB 前後。

| 軸 | 何を守るか | 置き場所 | 閾値 |
|---|---|---|---|
| プロセス予算 | 1回の暴走をその場で止める | プロセスメモリ | `FINAPP_EGRESS_ROW_LIMIT` 3,000,000 行 / `FINAPP_EGRESS_MB_LIMIT` 400MB |
| サイクル累計 | 月枠に対する残量をプロセス跨ぎで守る | `app_settings.egress_cycle_bytes` | warn 80% / block 95% |

- **実測の正本はサーバ側の `sum(octet_length(<列>::text))`**。台帳（行数 × 較正済み B/行）は帰属とブレーカのための推定で、実測の置き換えではない。
- **較正値の部分列エントリを全列エントリで上書きしない**（#446 は消費側が投げる部分列、#493 は全列。列ごとに B/値 が違うので過小評価になる。例: `stock_price_weekly` は 3列で 10.7、全列平均では 7.8 B/列/行）。明細の正本は `db_egress.EGRESS_COST_TABLE` のエントリと note。
- **つまみ**: 正当に重い一回性の処理は `db_egress.egress_budget(mb=..., rows=...)` で**その区間だけ**引き上げる。全体解除は `FINAPP_EGRESS_ENFORCE=0`（計測は続く）。サイクル累計だけ止めるのは `FINAPP_EGRESS_CYCLE=0`。台帳 JSONL（既定 `.egress/ledger.jsonl`）の無効化は `FINAPP_EGRESS_LEDGER=0`。
- **サイクル累計を積まない場面**: ミラー接続（`FINAPP_DB_TARGET=local`・積むとミラーへ逃がす動機を壊す）と pytest 実行中（有効なままだと本番向け engine の atexit が本番へ書く）。
- **ロールアップ**: `python -m scripts.egress_report`（JSONL 台帳）／`--log <run ログの保存先>`。DB に繋がないので Egress は増えない。GHA の全ワークフローは `.egress/*.jsonl` を artifact に含める（回収漏れは `tests/test_db_egress.py::TestWorkflowLedgerCollection` が CI で落とす。漏れは failure を出さないので通知では拾えない）。
- **リクエスト経路が今の主な消費者**（#482）: Render の `/api/plugins/sell_ranking/run` と `/api/morning` は**ユーザーが押すたび**に払う。回数が cron ではなく操作頻度で決まるので、1回の重さがそのまま効く（削減前後の実測は DEPLOYMENT_HISTORY.md）。
- **閾値超過の通知**は `egress-health.yml`（毎日 UTC 21:00）が exit 2 → `notify-failure` が起票（判定は上の「GitHub Actions の workflow（手動の口）」）。

#### 読む列を絞る（Egress を増やさない書き方）

- **`financial_metrics` VIEW は列指定で引く（#459）**: `plugins/macro_snapshots.py::FIN_LOAD_FIELDS` だけを引く。外の列を `fin_features` に渡したら `build_snapshots` が `ValueError`、出来高の未ロードは番兵 `_VOLUME_NOT_LOADED`（読めば `ValueError`）——どちらも「黙って欠測に化けて学習0件」を防ぐため。消費側との対応は `tests/test_macro_snapshots_loaders.py` が照合する。
- **新規の全列ロードは CI で落とす**: `tests/test_column_scoping.py` が `db.query(Model)` を AST で検出し、許可リスト `FULL_ROW_LOADS` と双方向で突き合わせる（理由は GOTCHAS.md「Egress（転送量）の計測と削減」）。
- **週次株価の差分ロード**（[ADR-0036](adr/0036-weekly-prices-incremental-load.md)・規則は CLAUDE.md の設計制約）: 緊急停止は `FINAPP_WEEKLY_CACHE=0`（指紋クエリすら発行しない）。`[wpcache] HIT ... fresh=<行数>` と `[egress] summary` の `top=stock_price_weekly:<MB>` が乖離したら、キャッシュを通らない別経路が残っている。
- **検証 CLI のキャッシュ（`scripts/_cache.py`）**: 終了時の `[cache] summary hits=N misses=M` の **MISS と REFRESH は本番 DB を引いた**という意味。2回目以降も misses が減らないならキーが毎回ミスしている。
- **全表の較正**（#493・明細は `EGRESS_COST_TABLE`）: 下のコマンドで表ごとに1行＝Egress ほぼゼロで測れる。通常の表は 7.9〜17.3 B/列/行 に収まり、JSON 列を持つ `macro_beta_meta`・`plugin_tuned_params` は桁が違うので平均から外して読む。

```powershell
$env:FINAPP_JOB = "egress-calibration"
python -m scripts.mirror_verify --level counts --bytes --warn-only
```

#### 容量設計（株価 = 最大の消費者）

旧 `stock_price_history`（日次OHLCV全履歴）が約 359MB / 全体80% を占め、500MB 上限の主犯だったので **close-only の2本立て**へ移した（500MB に対する見通しと移行の記録、当時の将来構想は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md)）：

- **`stock_price_daily`**：直近 `DAILY_WINDOW_DAYS`（≒6か月）の日次終値のみ。収集のたびにローリング削除（trim）でサイズが頭打ち……のはずだが、DELETE ベースの trim は btree インデックス（`pk_stock_price_daily`/`ix_spd_trade_date`）を bloat させ続け、autovacuum は死領域をテーブル内で再利用するのみでファイルサイズは縮まない（**Issue #290**・実測: 2026-07-09 VACUUM FULL 直後 48MB→3日後 72MB）。**月次バッチの `vacuum` ステップ**（`_pipeline_vacuum.py`・月次本体の先頭・#504）で物理サイズを頭打ちにする（GHA の `vacuum-maintenance.yml` は 2026-08-25 に停止＝正本がローカルへ移り、断面は凍結して bloat が増えないため・#290 / #505）。チャートの日次ズーム・短期バックテスト用。**VACUUM 本体の所要は伸びている**（43〜92MB で 7.6〜10.4秒／2026-07-18〜08-01 → **79MB で 37.4秒**／2026-08-09 手動実行・79MB→49MB・DB 426MB→395MB）。`statement_timeout` に固定の上限は置かない（#471）。**時間の歯止めは起動元で違う（#868）**: 月次バッチからは親の締切（`vacuum` の予算15分）から「残り − 60秒」を `statement_timeout` に入れる＝サーバー側の VACUUM FULL も締切で打ち切られロックが外れる（予算超過の `kill_tree` が止めるのはクライアントだけ）。締切の無い手動の `vacuum-maintenance.yml` は無制限で、`timeout-minutes: 30` が止めるのはクライアントだけ。
- **`stock_price_weekly`**：全履歴の週次集約（追記専用・trim しない）。`close_last`＋生集約 `volume_sum`/`turnover_sum`/`n_days` のみ保持し、**VWAP・相対流動性は派生**（保存しない）。チャート全期間・長期バックテスト・将来の予測モデル用。
- 書き込みは単一チョークポイント `record_prices_batch`（daily upsert→触れた週を weekly 再集約→trim）。

#### バックアップ運用ポリシー

**正本（ローカル PostgreSQL）のバックアップは `scripts/run_backup.py` が回し、Supabase Storage へ置く**（上の「Storage バックアップの初期設定」「バックアップからの復元」）。**バックアップを Supabase の Postgres へ戻すことはしない**（写しは毎晩の `render_sync` が正本から作り直す・ADR-0081）——Supabase が正本だった時代の手順（標準の自動バックアップ・`pg_dump` での手動バックアップ・`pg_restore --clean` での復元）は [DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md) へ移した（#844）。

##### プロジェクト停止（1週間無アクセス）からの復旧

Supabase 無料プランは **1週間アクセスなしで自動停止**する。

1. Supabase ダッシュボード → 該当プロジェクト → "Restore project" ボタン
2. 起動完了まで数分待つ
3. Render は `DATABASE_URL` で再接続を自動リトライするため、Render 側の操作は不要
4. **GitHub Actions の差分収集は再開しない**（`daily-incremental.yml` の `schedule:` は #503 で恒久停止）。Supabase の写しが前進するのは毎晩、夜間バッチの直後の `render_sync` のときだけで、正本の前進はローカル `scripts/run_nightly.py` が担う。復旧後に急ぐなら `./run_render_sync.ps1` を手で1回叩く（全置換なので何度でも同じ結果）

**長期離席時の対策**: UptimeRobot 等で `/health` を定期 ping する（O-2 参照）と自動停止を防げる。

### J-Quants API（無料プラン）

| 項目 | 制約値 | 設計への影響 |
|---|---|---|
| レート制限 | **約5リクエスト/60秒** | `JQUANTS_RATE_SLEEP = 20.0` 秒間隔を維持 |
| 取得可能期間（過去側） | **過去2年分** | `days_back ≤ 730`。UI の選択肢は、これと下の行の配信遅延（84 日＋1 週間ぶんの余裕＝90 日以上）の間に置く（#1628・`tests/test_collection_monitor.py` が照合） |
| **配信遅延（直近側）** | **直近約12週間は配信されない** | 無料プランは株価を**約12週遅れ**で配信。`today − 12週` より新しい日付は 400 になり（下の「カバレッジ境界は 400」）、J-Quants だけでは鮮度がここで頭打ちになる（例: 2026-06-10 時点の最新は ≈2026-03-17）。**直近12週の鮮度は Yahoo Finance ギャップ補完（`fill_recent_stock_price_gap_yahoo`）で埋める**。差分パイプライン（`_pipeline_incremental.py` Phase 4）に加え、**`full-pipeline` の finalize（`_pipeline_gh.py` Phase 5）も #426 で同じ順序（Yahoo → J-Quants → `update_market_data_from_history`）を持つ**。以前は finalize が J-Quants のみで、全件収集を回しても直近12週の株価が1日も前進しなかった |
| **会社予想開示（`/fins/summary`）の鮮度上限** | **`today − 84日`**（12週固定＝`JQUANTS_DISCLOSURE_DELAY_DAYS`） | `statement_disclosure.disc_date` は **どれだけ収集しても `today − 84日` より新しくならない**＝**収集の失敗ではなく無料プランの構造的上限**（#424 子4）。開示由来の特徴量は**当日の売買判断には原理的に使えない**（買う前の確認・#1540 のように画面へ出すときは、いつまでの開示で見たかを必ず添える）。齢を見て「壊れている」と誤診しないこと（2026-08-02 の観測と、cron を足しても天井が動かない理由は [GOTCHAS.md](GOTCHAS.md#j-quants-api-の応答とエンバーゴ)「開示データの『齢』は障害ではない」） |
| 429 リトライ | 指数バックオフ禁止 | 429 発生時は **90秒待機→1回のみ再試行**。それでも 429 なら `JQuantsRateLimited` を送出する（空を返すと「非営業日」「開示なし」と区別できない）。夜間の株価はその日を数えて続け、**会社予想はその日で止める**（再開位置が「最後に入った開示の日」なので、飛ばすと二度と取りに行かない） |
| 営業日データのみ | 土日祝は空レスポンス（**covers 文言の無い 400**） | 空レスポンスを skip として扱う。covers 文言があれば窓外なので別扱い（下段） |
| **カバレッジ境界は 400**（#462・2026-08-08 実測） | 契約窓の外側は過去側・エンバーゴ側とも **400**＋ボディ `Your subscription covers the following dates: A ~ B`。窓は `[today − 84 − 730, today − 84]` のローリング（実測 `2024-05-16 ~ 2026-05-16`） | `JQuantsOutOfCoverage` として送出し、**窓を1日学習したら残りの窓外日は HTTP を投げずに飛ばす**（叩いてから 400 を受けると 1日 20秒＝730日窓で約20分を捨てる）。**エンバーゴ日数をコードに決め打ちしない**——固定値で切るとプランやエンバーゴが変わったとき取れるはずのデータを黙って捨てる（#438/#461 と同型の静かな劣化）。学習コストは境界を踏む1リクエストのみ。**非営業日の 400 と同一視しない**——同一視すると60営業日ぶんの空振りが「祝日」と同じログで消える |
| **403 は3種すべて「日付非依存」**（#412 → #425 → #461 → #462） | ①`No active subscription found`＝契約失効 ②`This API is not available on your subscription`＝プラン対象外（例 `/fins/details`） ③`The requested endpoint does not exist`＝v2 に存在しない URL。**カバレッジ境界は含まれない** | `JQuantsAccessError.reason` で分類し、失効だけ専用の `log.error` を出す（他と潰すと平常運転と読み違える）。どれも日付を変えても直らないため**連続 `JQUANTS_MAX_CONSECUTIVE_FORBIDDEN`(=10) 日 403 で残りを打ち切る**（打ち切らないと 523営業日 × 20秒 = 174分を空振りに使い finalize が timeout・run 31126473273 の実例）。**全日程403でも例外は投げない**（#425）: `all_forbidden: True` を返し呼び出し側が継続可否を決める——J-Quants の失敗が、同じキーに依存しない Yahoo ギャップ補完まで巻き添えで止めるのを防ぐ |
| **`/markets/listed/info` は v2 に存在しない**（#425 → #461 → #462 で決着） | ~~無料プランに権限が無い~~ → **URL 不在**。後継は **`/equities/master`**（実測 200・4,446銘柄）。ただし master は**発行済株式数を持たない**（`Code/CoName/Mkt/Mrgn/ProdCat/S17/S33/ScaleCat/Date` のみ） | `sync_active_status`（#315）は `/equities/master` へ移行。`issued_shares` は **`/fins/summary` の `ShOutFY`**（自己株 `TrShFY`・期中平均 `AvgSh` も同梱）へ移行し `statement_disclosure` へ保存する。#425 の v2 移行以降、この2機能は契約とは無関係にずっと停止していた |
| **`/equities/master` もエンバーゴされる**（#463・2026-08-08 実測） | レコードの `Date` は**全件 `2026-05-15` の単一断面**＝「今日−84日」。**as-of より後に新規上場した銘柄は載らない** | 「マスタに無い＝廃止」と読むと **IPO 直後の銘柄を誤って `is_active=False` にする**（589A/607A が実際に該当し、recommend / gap_analysis / net_cash_analysis の母集団から落ちた）。`sync_active_status` へ `master_as_of` を必ず渡し、**価格履歴の開始が as-of より後**の銘柄を delisted 判定から除外する。<br>**「as-of より後にも取引がある」で判定してはいけない**（実測で棄却）——as-of の数日後に廃止した銘柄（3593/4917/6901＝最終売買 2026-05-19）まで保護してしまう。前提として `DAILY_WINDOW_DAYS`（約6か月）がエンバーゴ 84日より長いこと |

**設計制約（実装時の必須ルール）**:
- **認証情報**: `.env` に `JQUANTS_API_KEY` を設定。未設定時は `ValueError` で明示エラー。
- **データ優先度**: J-Quants = JPX公式。`ON CONFLICT DO UPDATE` で上書き。
- **コード変換**: J-Quants は5桁コード（例 `"13010"`）。先頭4桁が証券コード（`code[:4]`）。
- **取得単位**: 日付単位で全銘柄を一括取得。1営業日 = 1〜数リクエスト（ページネーション対応済み）。
- **`close` は nullable=False**: `Close` が `None` の行はスキップ（停止銘柄等）。
- **CardinalityViolation 対策**: 5桁コードが同じ4桁 sec_code にマップされる場合がある。INSERT前に edinet_code で重複排除し、**普通株（5桁コードの末尾 `0`）を優先する**（#465・`collector_utils.is_common_stock_code`）。先着勝ちにするとレスポンス順しだいで優先株の終値が普通株の枠に入る（実測で 9434 / 5076 / 2593 が該当）。
- **ステータスコードだけ見て理由を推測しない**（#462）: J-Quants は 400 と 403 のどちらにも複数の意味を載せ、**区別できるのはボディの文言だけ**。#425 は `listed/info` の 403 を「無料プランの権限不足」と推測して docs に断定で書き、v2 での URL 変更を1年近く見落とした。#412 は境界の 403 という存在しない事象を前提にし、実際の契約失効（#461）を「平常運転」と読める警告で毎晩流し続けた。**新しいステータスに出会ったらボディを実測してから分類を足す**。

### FRED API（無料・要アカウント登録）

ADR-0002 §4 が求めるクレジット・インフレ・JP金利・期間構造の直交チャネルを取得する（#221）。

| 項目 | 制約値 | 設計への影響 |
|---|---|---|
| APIキー | **要無料アカウント登録** | [fred.stlouisfed.org](https://fred.stlouisfed.org/docs/api/api_key.html) でキー発行 → `FRED_API_KEY` 環境変数に設定 |
| レート制限 | **120 req/分** | `FRED_RATE_SLEEP = 0.6` 秒。11系列なら総所要 < 10秒 |
| 頻度混在 | 日次（HY/IG/BAA/BEI/T10Y2Y/EPU 2種）+ 月次（JP10Y_FRED）+ 四半期（JP_REAL_GDP/JP_TRADE_BAL） | 月次・四半期系列は期首日1レコードのみ保存。**低頻度系列は定義に `freq` を必ず明示する**——省くと `_GROUP_DEFAULT_FREQ["FRED_SERIES"]="daily"`（許容14日）で鮮度判定され、平常運転の公表ラグで毎晩 CRITICAL になる（#444 の実害）。`lag_days` を付けた系列は `trade_date` が後ろへシフトする＝保存日付は「期首+lag_days」 |
| 欠損値 | `"."` で返却 | `fetch_fred_series()` でスキップ |
| 認証未設定時 | `FRED_API_KEY=""` | `collect_macro_data()` が「FRED_API_KEY 未設定のためスキップ」でパスする（安全弁）。**ただし正本（ローカル）では欠落として扱う**: 夜間の `macro_health`（`--require-keys`）が既定モデルの FRED 系列を不良に数えて exit 2 で起票し、ローカルの朝の画面のマクロ欄も不良になる（#1331。キーが無いまま 2026-07 末から 4 か月止まり、点検から黙って外れていた）。直し方は `.env` にキーを足すだけ（次の収集が 5 年分を取り直す） |

**収集系列（`FRED_SERIES`）**:

| `series_code` | FRED series_id | チャネル | 頻度 |
|---|---|---|---|
| `HY_OAS` | `BAMLH0A0HYM2` | クレジット（HY・ICE BofA） | 日次 |
| `IG_OAS` | `BAMLC0A0CM` | クレジット（IG・ICE BofA） | 日次 |
| `BAA_SPREAD` | `BAA10Y` | クレジット（Baa−10Y・Moody's・非truncated） | 日次 |
| `BREAKEVEN10Y` | `T10YIE` | インフレ期待 | 日次 |
| `JP10Y_FRED` | `IRLTLT01JPM156N` | JP10年金利 | 月次（`lag_days=64` / `stale_days=62`・#444/#447） |
| `T10Y2Y` | `T10Y2Y` | 期間構造 | 日次 |
| `US_EPU` | `USEPUINDXD` | 政策不確実性（Baker-Bloom-Davis EPU・1985〜） | 日次 |
| `US_EQUITY_EPU` | `WLEMUINDXD` | 政策不確実性（株式市場関連・1985〜） | 日次 |

> **⚠️ ICE BofA 系列の履歴制限（#381）**: FRED は 2026-04 以降 ICE BofA 指数系列（`HY_OAS`=`BAMLH0A0HYM2` / `IG_OAS`=`BAMLC0A0CM`）を**ローリング3年窓に制限**し、2023年以前を配信しない（完全系列 1996〜 は ICE/Bloomberg/Refinitiv の商用ライセンスのみ）。`FRED_MIN_YEARS_BACK=10` があっても再収集で遡れないため、M-1/M-4 の**既定の信用ファクターは非ICE代替 `BAA_SPREAD`（`BAA10Y`＝Moody's Baa−10Y・truncate されず 2016 以前まで遡れる）へ移行済み**。`HY_OAS`/`IG_OAS` は選択肢としては残す（直近3年窓）が `DEFAULT_MACRO_FEATURES` からは除外（`plugins/macro_snapshots.py::_STRICT_TRUNCATED_FEATURES`）。詳細は [ADR-0016](adr/0016-ice-bofa-truncation-baa-credit-proxy.md)・GOTCHAS.md。

**✅ M-1 特徴量への公開完了（2026-06-24）**:
1. ~~`collect-macro.yml` を `workflow_dispatch` で実行~~ ✅ 実行済み
2. ~~Supabase でレコード数確認~~ ✅ 蓄積確認済み
3. ~~`plugins/macro_risk_return.py` の `_MACRO_MAP` と `MACRO_FEATURE_OPTIONS` のコメントアウト解除~~ ✅ `macro_snapshots.py` に統合済み（ADR-0003）

### 日銀 時系列統計 API（認証不要）

ADR-0006 §Decision-2 が定める M2・短観 DI チャネル。

| 項目 | 値 |
|---|---|
| エンドポイント | `https://www.stat-search.boj.or.jp/api/v1/getDataCode` |
| 認証 | 不要（常時収集） |
| 収集系列 | `JP_M2`（DB=MD02・月次）+ 短観 DI 4バリアント（DB=CO・四半期） |
| レート制限 | 非公開。`BOJ_RATE_SLEEP = 0.5` 秒。5系列で総所要 < 5秒 |

注: ADR-0006 は `api.boj.or.jp` と記したが実エンドポイントは `stat-search.boj.or.jp/api/v1`（GOTCHAS.md 参照）。

### EDINET コードリスト（認証不要・#784）

JPX の上場会社一覧（東証のみ）に載らない社の業種の空欄を埋める源（上場区分によらない・#797・ADR-0065）。書類 API（`EDINET_BASE`・要 `EDINET_API_KEY`）とは別ホストの配布物。

| 項目 | 値 |
|---|---|
| エンドポイント | `https://disclosure2dl.edinet-fsa.go.jp/searchdocument/codelist/Edinetcode.zip`（`collector_utils.EDINET_CODELIST_URL`） |
| 認証 | 不要 |
| 更新頻度・サイズ | 日次（2026-10-02 実測 `Last-Modified` は前日 23:59 JST 頃）・ZIP 約570KB（cp932 の CSV 1本・約11,400行） |
| 呼び出し | 夜間の Phase 5 で1回（JPX の直後）と手動の `POST /api/collect/industry` |

### OECD SDMX API（認証不要）

ADR-0009 が定める先行指標（leading indicator）チャネル。Issue #283。

| 項目 | 値 |
|---|---|
| エンドポイント | `https://sdmx.oecd.org/public/rest/data` |
| 認証 | 不要（匿名クエリのみサポート・APIキー無し。OECD公式ドキュメントで確認済み・2026-07-09） |
| 収集系列 | `JP_CLI`（日本 Composite Leading Indicator・振幅調整済・`OECD.SDD.STES,DSD_STES@DF_CLI,4.1` / `JPN.M.LI.IX._Z.AA.IX._Z.H`） |
| レート制限 | 非公開（「responsive experience維持のため導入」とのみ公式記載）。`OECD_RATE_SLEEP = 1.0` 秒で保守的に運用 |
| 応答形式 | `format=csvfilewithlabels`（CSV・`TIME_PERIOD`/`OBS_VALUE`列）。存在しない `series_key` は HTTP 404 + `NoRecordsFound` |
| 公表ラグ | CLI は対象月から2か月遅れで公表。先読みバイアス防止のため `lag_days=60`（e-Stat 鉱工業指数と同水準） |
| GitHub Actions 疎通 | Azure IP からのブロック事例は未確認（stooq のような事例は無い想定だが本番初回実行で要確認） |

### IMF WEO SDMX API（認証不要）

ADR-0011 が定める forward-looking（見通し）チャネル。Issue #284。

| 項目 | 値 |
|---|---|
| エンドポイント（継続収集） | `https://api.imf.org/external/sdmx/3.0/data/dataflow/IMF.RES/WEO/+/JPN.{indicator}.A` |
| エンドポイント（バックフィル） | `https://www.imf.org/external/pubs/ft/weo/data/WEOhistorical.xlsx`（IMF公式 point-in-time パネル・Spring1990〜Fall2022収録） |
| 認証 | 不要（匿名アクセス可。2026-07-11実API検証済み） |
| 収集系列 | `JP_WEO_GDP_FCAST`（実質GDP成長率見通し・翌年・indicator=`NGDP_RPCH`）・`JP_WEO_CPI_FCAST`（インフレ率見通し・翌年・indicator=`PCPIPCH`） |
| vintage先読みバイアス対策 | 現行dataflowは公式vintage境界と無関係に随時改定される（実証済み）ため、継続収集は必ず `trade_date=収集日` で固定。過去日付への割当はしない（詳細は GOTCHAS.md・ADR-0011） |
| bot保護回避 | `WEOhistorical.xlsx` はプレーンGETだと403だが `Range: bytes=0-` ヘッダー付きなら200/206で応答する（実証済み） |
| GitHub Actions 疎通 | Azure IP からのブロック事例は未確認（本番初回実行で要確認。特に `Range` ヘッダー workaround が有効か） |
| 既知の空白 | 2023年4月〜2025年4月の4vintage分はバックフィル・vintage archive双方に不在（復元不可・構造的空白として許容） |

### e-Stat API（総務省統計局・要アカウント登録）

ADR-0006 §Decision-1 が定める CPI チャネル。

| 項目 | 値 |
|---|---|
| エンドポイント | `https://api.e-stat.go.jp/rest/3.0/app/json/getStatsData` |
| APIキー | [e-stat.go.jp/api/](https://www.e-stat.go.jp/api/) で無料登録 → `ESTAT_API_KEY` 環境変数に設定 |
| 収集系列 | `JP_CPI_TOTAL`・`JP_CPI_CORE`（全国コア・非季調）・`JP_CPI_TOKYO`（statsDataId=0003427113） |
| 認証未設定時 | `collect_macro_data()` が「ESTAT_API_KEY 未設定のためスキップ」でパスする（安全弁）。正本では FRED と同じく夜間の `macro_health`（`--require-keys`）が既定モデルの系列を不良に数えて exit 2（#1331） |

**鉱工業指数チャネル（`ESTAT_INDEX_SERIES`・#253/#281）**: `JP_IP`（FRED系列 `JPNPROINDMISMEI`）が
2024-04-30で凍結した代替として、経済産業省「鉱工業指数」を e-Stat から直接取得する。

| 項目 | 値 |
|---|---|
| 統計表 | 鉱工業生産・出荷・在庫指数 2020年基準時系列データ（2018年1月～・業種別季節調整済指数【月次】） |
| 収集系列 | `JP_IIP`（`statsDataId=0004052177`・生産）・`JP_IIP_INVENTORY`（`statsDataId=0004052179`・在庫） |
| 絞込パラメータ | `cdCat01=0001000`（業種別分類「鉱工業総合」）。CPI と異なり `cdTab`/`cdArea`/`lvTime` は無い（表章項目・地域軸を持たないテーブル） |
| time 軸の特殊性 | `@time` が `"0500100"` 等の連番コードで年月を直接表現しない（CPI は自己記述コードで直接パース可）。`metaGetFlg="Y"` で同一レスポンスに `CLASS_INF`（code→"YYYYMM"）を同梱させ、`fetch_estat_index_series` が変換する |
| 基準改定リスク | 鉱工業指数は基準改定（2010→2015→2020年基準）のたびに `statsDataId` が別テーブルへ切替り、旧テーブルは更新停止する（JP_IP 凍結と同根）。次回改定時は本節の `statsDataId` を再調査すること |

> **⚠ 2026-08-04: e-Stat 側が停止していることが判明（#451・ADR-0028）**
>
> 統計表 0004052177 / 0004052179 は `UPDATED_DATE=2026-06-03` を最後に更新されず、収録は
> **2026年3月分**（`trade_date=2026-04-30`）まで。経産省サイトでは6月分が 2026-07-31 に公表済み。
> 実 API で統計名 `00550300` 配下の全162表を確認したところ、更新日は **2026-06-03 / 2024-07-05 /
> 2021-09-08 の3つしか無く**（各54表＝基準世代ごと）、**月次更新の痕跡が世代を通じて存在しない**
> （世代間隔 約23か月）。上表の「基準改定リスク」より深刻で、**e-Stat 経由では月次追随できない**
> のが実態だった。収集側は無実（API が返す 99 行を全て取得できている）。
>
> 対応: 昇格ゲート実測（3,981社・67ヶ月・91,482サンプル・17 fold）で**4検定すべて非有意**
> （M-2 rank-IC −0.0027 / M-2 spread −0.0008 / M-6 rank-IC +0.0001 / M-6 spread −0.0017）
> だったため棄却（`_GATE_REJECTED_FEATURES`。M-1 に加え、本番の M-2・M-6 の既定からも 2026-12-25 に
> 外した・#1573）、鮮度判定は `macro_health.EXCLUDED_SERIES` へ退避。**収集は継続**（e-Stat がいずれ更新すれば貯まる）。
> 代替の経産省直接CSVは、効いていない特徴量に ESRI 級の工数を投じる根拠が無いため実装しない。
> OECD SDMX も代替にならない（`DSD_STES@DF_INDSERV` に在庫指数が無く、生産も最新 2026-04 で
> lag ≒96日＝`lag_days=60` のまま差し替えると新たな先読みを作る）。

### GDELT DOC 2.0 API（認証不要・#406/ADR-0024）

ニューストーン（記事の極性）・報道量チャネル。**マクロ集約系列のみ**（銘柄別日次は 4,000社 ×
250営業日 ≈ 370MB/年で Supabase 無料枠に入らない＝構造的に不可。再提案しないこと）。

| 項目 | 値 |
|---|---|
| エンドポイント | `https://api.gdeltproject.org/api/v2/doc/doc`（`mode=timelinetone` / `timelinevol`・`format=json`） |
| 認証 | 不要 |
| 収集系列 | `JP_NEWS_TONE`・`JP_NEWS_ECON_TONE`・`JP_NEWS_ECON_VOL`（いずれも `sourcecountry:japan`、後2者は `theme:ECON_STOCKMARKET` で絞り込み） |
| 履歴 | **2017-01-01 開始**（`GDELT_START`）。それ以前を `startdatetime` に渡すと `Invalid query start date` |
| ページング | 不要。全期間（3,473日）を1リクエストで日次のまま返す（間引きなし・2026-07-31 実測） |
| レート制限 | **1リクエスト/5秒**。`GDELT_RATE_SLEEP = 6.0` 秒＋`GDELT_RETRIES = 3` で運用 |
| 超過時の応答 | **HTTP 200 のままプレーンテキストの警告本文**（JSON ではない）。ステータスコードでは検知できないため本文が `{` で始まるかで判定する |
| GitHub Actions 疎通 | 未確認（本番初回実行で要確認。レート制限は共有 IP 単位の可能性がある） |

### Wikimedia Pageviews API（認証不要・#406/ADR-0024）

一般大衆の関心度チャネル（ja.wikipedia の記事別日次閲覧数）。

| 項目 | 値 |
|---|---|
| エンドポイント | `https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/ja.wikipedia/all-access/all-agents/{article}/daily/{from}/{to}` |
| 認証 | 不要。ただし **User-Agent に連絡先（URL かメール）が必須**——欠くと 403 `Please respect our robot policy`（`WIKIMEDIA_UA` にリポジトリ URL を設定済み） |
| 収集系列 | `JP_WIKI_MARKET_ATTN`（日経平均株価・東京証券取引所）・`JP_WIKI_MACRO_ATTN`（景気後退・インフレーション・日本銀行・金融政策）＝**記事バスケットの合算** |
| 履歴 | 2015-07-01 開始（`WIKIMEDIA_START`）。全期間が1リクエストで返る |
| レート制限 | 明示上限なし（robot policy 準拠）。`WIKIMEDIA_RATE_SLEEP = 1.0` 秒で保守的に運用 |
| 欠測・404 | 欠測日は 0 埋めせず合算から除外。存在しない記事（404）はその記事だけ落として残りで合算（graceful skip） |

**容量**: GDELT 3系列＋Wikimedia 2系列 ≈ 1.9万行 × 370 bytes ≈ **約7MB**（2026-07-30 時点の
ヘッドルーム 174MB の約4%）。

---

## 環境変数（Render ダッシュボードで設定）

`render.yaml` で `sync: false` のキーは Render ダッシュボードで手動設定する。
`generateValue: true` は Render が自動生成。

| キー | 用途 | デフォルト |
|---|---|---|
| `DATABASE_URL` | Supabase PostgreSQL（毎晩ローカルから入れ替える写し・ADR-0081）の接続 URL。**Render は最小権限ロール `finapp_web`**（2026-11-02・#1094・上の「Render の接続ロール」） | 手動設定（`postgresql://finapp_web.<ref>:...@<pooler>:5432/postgres?sslmode=require`） |
| `DATABASE_MIGRATION_URL` | 起動時の書き込み（`init_db()` の DDL・パスワード移行・スタックジョブの回収）だけに使う**所有者ロール**の URL（#1100・[ADR-0038](adr/0038-local-postgres-is-the-primary.md) 追補）。**Render は `postgres`**（#1094） | 未設定＝`DATABASE_URL` で全部行う（従来どおり）。`FINAPP_DB_TARGET=prod` のときだけ使い、ホスト・ポート・DB 名が `DATABASE_URL` と違えば起動時に止まる。**起動ログの `password authentication failed for user "postgres"` はまずこの値を疑う**（起動時に最初に繋ぐのはこちら・プーラーは `postgres.<ref>` を `postgres` と表示する。2026-11-02 の切り替えの 1 回目はこれで起動失敗し、Render は前の版を動かし続けた） |
| `EDINET_API_KEY` | 金融庁 EDINET API キー | 手動設定 |
| `JQUANTS_API_KEY` | J-Quants API キー（任意） | 手動設定 |
| `FRED_API_KEY` | FRED（米セントルイス連銀）API キー（任意） | 手動設定。未設定時はマクロ収集の FRED チャネルをスキップ。**収集するのはローカル正本なので、ローカルの `.env` にも要る**（正本へ移したときに入れ忘れ、4 か月止まった・#1331。いまは無いと夜間の `macro_health` が exit 2） |
| `ESTAT_API_KEY` | 政府統計 e-Stat API キー（任意・CPI 収集用） | [e-stat.go.jp/api/](https://www.e-stat.go.jp/api/) で無料登録。未設定時は e-Stat チャネルをスキップ。`FRED_API_KEY` と同じくローカルの `.env` にも要る（#1331） |
| `APP_PASSWORD` | ログインパスワード（初期値） | 手動設定（必須）。リセット後は `app_settings` テーブルの値が優先（Render 再起動後も永続） |
| `APP_SECRET_KEY` | トークン署名キー（HMAC） | Render 自動生成 |
| `APP_RECOVERY_KEY` | パスワードリセット用 | 手動設定 |
| `ALLOWED_ORIGIN` | CORS 許可オリジン | 手動設定（例: `https://<your-service>.onrender.com`） |
| `RENDER_LIGHT_MODE` | heavy プラグインと収集・書き込み系 API をブロック（`"true"` 固定・#733） | `render.yaml` に設定済み |
| `APP_RATELIMIT_XFF_HOPS` | レート制限で送り手を見分ける位置＝`X-Forwarded-For` の末尾から何番目を信じるか（#1096） | **Render は `3`**（2026-11-01 に手動設定。[送り手, Cloudflare, Render 内部] の3つを Render が足す）。未設定＝`0`＝接続元で数える＝Render では uvicorn が先頭（偽れる値）を接続元にするので、偽の値で上限をすり抜けられる。決め方は [GOTCHAS.md](GOTCHAS.md)「認証・セキュリティ実装メモ」 |

新規環境変数を追加するときは:
1. `render.yaml` の `envVars` に追記
2. Render ダッシュボードで値を設定
3. 自動再デプロイ

---

## 新機能を実装するときの設計原則

### ✅ Render と相性が良いパターン

- **DB マイグレーション**: `init_db()` で冪等に実行（既存パターン）。起動時に必要なら自動実行
- **環境変数からの設定**: `os.getenv("FOO", "default")` で全て吸収
- **長時間処理は BackgroundTasks**: ユーザーリクエストは即返し、`/api/*/stream` で SSE 進捗配信
- **Pure Python or `numpy`/`scipy` 等の wheel 配信ライブラリ**: ビルド時の問題が起きにくい
- **ヘルスチェック**: `GET /health`（実装済み）を Render が監視に使える

### ❌ Render Free で避けるべき設計

- **永続ローカルファイル**: ディスクは再デプロイで消える。必ず DB か外部ストレージへ
- **重い同期処理を 1 リクエストに詰め込む**: 30 秒超のリクエストはタイムアウト。SSE で進捗を返す
- **常時稼働前提のクロン**: 15 分アイドルで停止するため、上記の (A)〜(C) で対応
- **SSH 経由のメンテナンス**: できない。すべてコード or 環境変数で制御
- **C 拡張のソースビルドが必要なパッケージ**: ビルド時間オーバーになりやすい。wheel 配信があるものを優先

### 🔄 残課題タスクの Render 適合性

かつて `docs/FUTURE_TASKS.md` に載っていた残課題（Tier 別の課題リスト。現在の FUTURE_TASKS.md は Issue 運用ガイドで、残タスクの正本は GitHub Issues）を Render 前提で再評価した記録:

| 項目 | Render での実装方針 |
|---|---|
| **G**: J-Quants IssuedShares 取得 | ✅ **実装済み（Tier2-G・PR #181・2026-06-16）**。`Company.issued_shares` 追加 + `_ensure_tables()` の冪等 ALTER + J-Quants `/v2/markets/listed/info` から取得。→ **このエンドポイントは v2 に存在しない**（#462・上の J-Quants 節の 403 分類を参照）。現在の issued_shares は `/fins/summary` の `ShOutFY` から取る（`collector_disclosures`） |
| **H**: `period_end` を DATE 型に | ✅ **実装済み（Tier2-H・PR #182・2026-06-16）**。`init_db()` 内の冪等 DDL（`USING ...::DATE`・`SKIP_PERIOD_END_MIGRATION=1` フェールセーフ）で起動時 1 度だけ移行 |
| **F**: HttpOnly Cookie 認証 | ✅ **実装済み（Tier3-3）**。`auth_token`（HttpOnly）＋`csrf_token` の2 Cookie + CSRF Double-Submit。本番は `COOKIE_SECURE=true`（未設定でも本番相当なら Secure を付ける・`api._cookie_secure`） |
| **E**: 本番デプロイ対応 | **大部分が完了済み**。バックアップは #503 で正本がローカルへ移ったあと、`scripts/run_backup.py`（週次・正本を Supabase Storage へ置く・#606）で解決した。残るのは Render の監視（Render ダッシュボード + UptimeRobot 等） |

---

## 既知の運用 Tips

### スピンダウン対策

**現状: 対策なし（許容）**

収集はローカルの夜間バッチ（`scripts/run_nightly.py`）が担い、Render は Supabase の断面を読む
閲覧専用の窓なので（#503）、Render を常時起動させる必要がない。ユーザーが Web UI を開いた
ときだけスピンアップする運用で、コールドスタート（数秒〜数十秒）は許容する。

**過去の対策（廃止済み、参考）:**
- `.github/workflows/keepalive.yml` で `/health` を定期 ping し Render を起こす方式
- `api.py:_startup_catchup` でスピンアップ時に最終収集から 22h 経過していたら差分収集を走らせる方式
- `api.py:_daily_scheduler` で JST 3 時に Render 上で差分収集を走らせる方式

いずれも Render Free のメモリ/タイムアウト制約と相性が悪く、本格運用に耐えなかった。

**将来、Web UI のコールドスタートを避けたい場合の選択肢:**
1. 有料プラン ($7/月) で常時稼働
2. 外部 cron-as-a-service (cron-job.org / UptimeRobot 等) で `/health` を定期 ping

#### UptimeRobot による外形監視（設定手順）

`/health` は DB 死活込みで実装済み（200 = `{"status":"ok","db":"ok"}` / 503 = `{"status":"degraded","db":"error"}`）。
[UptimeRobot 無料プラン](https://uptimerobot.com/) で以下の通り設定する（登録・モニタ作成はユーザー操作）:

| 項目 | 値 |
|---|---|
| Monitor type | HTTP(s) |
| **監視 URL** | `https://financial-app-l2r7.onrender.com/health` |
| **チェック間隔** | 5 分（スピンアップ兼用・無料プラン最小粒度）／純粋な死活監視のみなら 15 分でも可 |
| **期待ステータス** | `200` = 正常 ／ `200` 以外（特に `503`）= 異常アラート |
| **アラート先** | 登録メールアドレス |

### ログ閲覧
Render ダッシュボード → 該当サービス → "Logs" タブで stdout/stderr をストリーミング閲覧。
`log.error("...", exc_info=True)` がそのまま見える。

### ロールバック
"Manual Deploy" → "Deploy from previous commit" で過去コミットへ即座に戻せる。
DB マイグレーションを含む変更はロールバック時の整合性に注意。

### 設定変更後の反映
- `render.yaml` を変更 → push で自動再デプロイ
- Render ダッシュボードの環境変数のみ変更 → 「Save, Rebuild and Deploy」ボタンで反映

---

## このファイルの位置づけ

CLAUDE.md からも参照される。新セッションで Claude が運用の実態を把握できるよう、
**バッチの暦・ローカルと Render の役割分担・外部サービスの制約はここに集約する**。
`docs/ARCHITECTURE.md` セクション 9（デプロイ構成図）は本ファイルへリンクする形で簡素化済み。
画面の「復旧手順を見る」はこのファイルを URL で指している（`routers/morning.py` の `RUNBOOK_URL`）ので、**ファイル名も、先頭の節も変えない**。
完了した経緯は [archive/DEPLOYMENT_HISTORY.md](archive/DEPLOYMENT_HISTORY.md) へ移してある。

---

## DB 構成の履歴

1. **開発初期**: 開発者 PC のローカル PostgreSQL を使っていた
2. **Supabase への一本化（2026年完了）**: ローカル開発・Render 本番がともに `DATABASE_URL`（Supabase）を共有する構成へ移った。移行・切り戻し手順の詳細は [`docs/archive/REFACTORING.md`](archive/REFACTORING.md) と git 履歴を参照
3. **ローカル PostgreSQL を正本へ反転（2026-08-20・#503・[ADR-0038](adr/0038-local-postgres-is-the-primary.md)）**: Supabase NANO の実効メモリに DB が乗らず停止が周期的に再発するため（#500）、正本をローカルへ移した。**現在の構成はこれ**——ローカルは `FINAPP_DB_TARGET=local`（既定）で `DATABASE_URL_LOCAL` を読み、Render だけが `FINAPP_DB_TARGET=prod` で Supabase の写しを読む。Supabase は Render 用の写し（2026-11-29 から毎晩ローカルから入れ替え・ADR-0081）と Storage のバックアップ置き場として残る。詳細は上の「ローカル / Render 役割分担」と「ローカル PostgreSQL」節
