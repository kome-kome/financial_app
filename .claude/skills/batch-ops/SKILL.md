---
name: batch-ops
description: >-
  financial_app のローカル起動・収集・バッチ実行コマンド集。uvicorn / launch.py の起動、
  夜間バッチ（run_nightly）、月次・macro_beta・M-1 の各バッチ、平日日中キュー（run_daytime）、
  バッチ鮮度 watchdog、バックアップ（run_backup）、Render 用の写しの同期（run_render_sync）、collector の各種オプション、
  株価修復スクリプト（repair_splits_from_jquants / repair_scale_mixture / repair_consolidation_prices / repair_registered_splits /
  resolve_price_suffix）を
  叩くときに参照する。CLAUDE.md から移設した正本。
---

# 起動・実行コマンド

`CLAUDE.md` の同名節から移設した。コマンド文字列・コメント・Issue 番号・実測値は移設時点のまま。

```powershell
# ローカル（Windows）— 正本はローカル PostgreSQL（#503・ADR-0038）
./venv/Scripts/Activate.ps1
uvicorn api:app --reload                 # → http://localhost:8000/
python launch.py                         # GUI ランチャー（既定=ローカル正本）
./run_local.ps1                          # 接続先をローカルに固定して起動
./run_local.ps1 -Console -Port 8010      # 同上・ランチャー無しでコンソール起動

# 夜間バッチ（収集 → スコア更新）。GHA の cron は #503 で全停止した
./run_nightly.ps1                        # 手動で1回
./run_nightly.ps1 -DryRun                # 実行計画だけ
./scripts/install_nightly_task.ps1       # タスクスケジューラへ登録（毎日 JST 17:20）

# バッチ鮮度 watchdog（走らなかったことを検知して起票）。#515・ADR-0042
# 最新の夜間ログの警告も種類ごとに起票する（#767・書きかけのログは判定しない）
python -m scripts.check_batch_freshness             # 判定（停止・夜間ログの警告なら起票 + exit 2）
./run_watchdog.ps1 -DryRun                          # 起票せず本文だけ見る
./run_watchdog.ps1 -DryRun -Now 2026-08-28T00:00:00+00:00   # 欠落を再現（DB を汚さない）
./scripts/install_watchdog_task.ps1                 # タスクスケジューラへ登録（毎日 JST 20:00）

# 全バッチの状態（読むだけ）。画面は /batches、md は .logs/BATCH_STATUS.md（各バッチの開始・終了時に自動で書き直す）
python -m batch_status                              # 状態 md の中身を標準出力へ
python -m batch_status --write                      # .logs/BATCH_STATUS.md を手で作り直す
python -m batch_status --calendar                   # 暦の図（起動時刻や窓を動かしたら DEPLOYMENT.md のマーカーの間へ貼り直す）
# バッチ同士は門で待ち合わせる（ADR-0090）。先に何か走っていれば待ち、終わった直後に始まる。待っている様子は /batches と状態 md に出る
# 各 run_*.py の --dry-run は待たずに「門:」の行（空き／〇〇の終了待ち／夜間に間に合わないので後で）を出す
# **手で叩いたバッチも門を通る**＝夜間の直前に長い仕事を手で始めると、夜間は待つ（夜間の待ち上限は1時間・超えたら見送りで起票）

# 夜間 producer の診断値（選ばれた α・OOF 成績・業種別統計）を夜をまたいで読む（#726・ADR-0061）。読み取り専用
# **DB を手で引かない**。no-context-change の夜は並び依存の「調べる候補」であって断定ではない
python -m scripts.nightly_diag_report                     # 値が動いた夜だけ（原因の候補つき）
python -m scripts.nightly_diag_report --view edges        # α が候補の端に張り付いた夜
python -m scripts.nightly_diag_report --view sectors      # 業種ごとの ridge α の推移
python -m scripts.nightly_diag_report --model macro_enet --since 2026-10-01

# 夜間バッチの収集ログを晩ごとに並べて読む（#556 の並行フェッチ・#620 のスケール選別）。DB に触らない
# 最新の1晩は watchdog（毎日 20:00）が自動で読んで起票する（#767）。手で叩くのは晩ごとの推移を見るとき
python -m scripts.check_nightly_collect             # 直近3晩・警告があれば exit 2
python -m scripts.check_nightly_collect --nights 5

# 月次バッチ（Fama-MacBeth 重み → M-1 マクロβ推論 → M-1/M-3 探索）。#504。M-2 の探索は日中枠の周回（#1118）
./run_monthly.ps1                        # 手動で1回
./run_monthly.ps1 -DryRun                # 実行計画だけ
./run_monthly.ps1 -Steps factor_premia   # 一部だけ
./scripts/install_monthly_task.ps1       # タスクスケジューラへ登録（毎月1日 JST 01:00・上限40h＝窓16h＋門の待ち24h）

# macro_beta は別タスク（毎月2日 JST 01:00）。実測 360〜419分で月次本体の窓に入らない（#579）
./run_monthly_beta.ps1                   # 手動で1回
./run_monthly_beta.ps1 -DryRun           # 実行計画だけ
./run_monthly_beta.ps1 -Force            # 収束ゲートを無視して live で persist（人手で精査した1回だけ）
./run_monthly_beta.ps1 -Trial            # 業種の層を centered にしたモデルを本番の全銘柄で試す（予測の表へ書かない・約7時間・最悪15時間・#1501）。利用者がスタートメニューの PowerShell から起動し、終わるまで PC を触らない
./scripts/install_monthly_beta_task.ps1  # 登録（毎月2日 JST 01:00・上限40h＝窓16h＋門の待ち24h）。**登録後に1回手動実行して足跡を入れる**

# macro_beta の収束ゲートの余裕を run 横断で読む（#612）。読み取り専用・DB へ書かない
# **DB を手で引かない**（判定は本番の gate_verdict と共有される）。div=N / old-gate の印が付いた run は推移へ混ぜない
python -m scripts.macro_beta_gate_history            # 全変数の p99 と閾値までの余裕を古い順に
python -m scripts.macro_beta_gate_history --limit 10 # 読む run 数（既定 20）
python -m scripts.macro_beta_gate_history --threshold 1.01  # strict 基準で見直す

# M-1 探索も別タスク（毎月3日 JST 01:00）。実測 約752分で月次本体の窓に入らない（#584・ADR-0046）
./run_monthly_m1.ps1                     # 手動で1回
./run_monthly_m1.ps1 -DryRun             # 実行計画だけ
./scripts/install_monthly_m1_task.ps1    # 登録（毎月3日 JST 01:00・上限40h＝窓16h＋門の待ち24h）。**登録後に1回手動実行して足跡を入れる**

# 平日日中バッチ（重い計算をキューから**窓に収まるだけ**）。#618・平日 JST 08:00・窓8h
# **1回の実走で何件進むかは -Queue の [today] 行に出る**（#707・ADR-0060）。短い仕事が並ぶ日は複数件まとめて走る
# **人が PC を触らない時間帯で回すこと自体が条件**（並走は所要を延ばす・答えが変わらないと測れたのは小規模の macro_beta だけ・#1388）
# 重なりは各段の END の直後の `PC` 行と `WARN` 行に出る（ほかの処理の CPU が区間で 1 コア超＝終わりの一覧にも印）。印の付いた回の所要は measured_min に使わず、結果の報告に添える
# **暦（#681・ADR-0056）**: disclosures は毎月1日以降・interim は毎月16日以降に自動でキュー先頭へ積まれる＝手で積まない。
# 月次系の起動日（1〜3日）は並走に敏感な仕事を取り出さない（-Now -Force でも同じ）。どちらも -Queue に出る
# **祝日・年末年始（#684）も取り出さない**（トリガは月〜金固定で祝日を知らない）。-Now -Force だけが今日の祝日の見送りを外す。
# 祝日表 `run_daytime.HOLIDAYS` は内閣府の一覧から毎年足す（10月以降に翌年が無いと CI が落ちる）
./run_daytime.ps1 -Queue                 # キューの中身＋暦の予定＋今日の見送り
./run_daytime.ps1 -Enqueue beta          # 積む（beta / tune:macro_gbdt / tune:macro_dlm / gate:interactions / gate:max-features / gate:macro / gate:ttm / gate:demean / gate:risk-axis / gate:risk-axis-m6 / gate:risk-axis-m2 / gate:risk-axis-m2-mu / gate:macro-m6 / gate:fin-nan / gate:de-exclude / gate:fin-fill / gate:size-neutral / gate:valid-split / gate:subsample / gate:inner-cv-purge / gate:inner-cv-score / gate:macro-demean / measure:de-exclusion / measure:index-event-a / measure:index-event-m / measure:index-event-b / measure:index-event-monitor / measure:index-event-monitor-add / oof:split-bias / bench:rhat-scale / bench:wsl-parity / bench:determinism / bench:mix-chains4 / bench:mix-draws1600 / interim / disclosures / refetch:financials）
./run_daytime.ps1 -DryRun                # 実行計画だけ（キューは減らさない）
./run_daytime.ps1 -Now                   # 枠を待たず次の回ぶん（休暇等）。**タスク経由＝セッション0で走る**
#   門（ADR-0090）は「今＋窓8時間 ≦ 次の 17:20」のときだけ始める＝叩けるのは 09:20 まで（窓が夜間に届く）か、夜間の後（17:30〜）。その間に叩くと待たずに見送る（ログに「始められるのは … 以降」）
./run_daytime.ps1 -Now -Force            # 並走に敏感な仕事（beta / tune:* / gate:* / oof:*）も叩く。**叩いたら PC を触らない**。祝日は今日だけ見送りを外す
./scripts/install_daytime_task.ps1       # 登録（平日 JST 08:00・上限9h＝窓8h＋門の待ち1h）。**登録後に1回手動実行して足跡を入れる**

# WSL2 で回す仕事（Job.runner="wsl"・2026-12 から jax を使う仕事の全部＝M-7 の 2 本 / beta / bench:*・#1316・#1323・ADR-0080）
# Windows の jaxlib が Smart App Control に止められても回る。依存の確認は deps_smoke_wsl。作り直しは GOTCHAS.md「ローカルバッチの実行環境」
$env:WSL_UTF8 = '1'; wsl.exe -l -v       # Ubuntu-24.04 が VERSION 2 で載っているか（WSL_UTF8 が無いと表示が化ける）
wsl.exe -d Ubuntu-24.04 --exec env PYTENSOR_FLAGS=cxx= sh -c 'exec "$HOME/finapp-venv/bin/python" "$@"' finapp -m scripts.check_heavy_imports   # リポジトリ直下で叩く（wsl.exe は今のフォルダを /mnt/c/... として引き継ぐ）。WSL の venv で jax が読めるか・PyTensor が compile できるか。`PYTENSOR_FLAGS=cxx=` はバッチ（wsl_env）と同じ条件——外すと C 拡張のリンクで落ちる（#1352）
# 依存の版を上げたら WSL の venv も入れ直す（同じ形で -m pip install -r requirements-inference.txt）。版のずれは同じ形で -m scripts.check_heavy_imports --pins requirements-inference.txt が出す（deps_smoke_wsl も照合する・#1324）
./run_daytime.ps1 -Enqueue check:wsl; ./run_daytime.ps1 -Now   # 日中枠のタスク（セッション0）から WSL が動くか。WSL・venv を作り直した後に

# バックアップ（週次バッチ・毎週日曜 JST 17:30・夜間と同期の後に門で始まる。Storage は 50MB/ファイル・1GB。実測 38.1MB/世代）
./run_backup.ps1                                      # 手動で1回（ダンプ → Storage へ push）
./run_backup.ps1 -DryRun                              # 実行計画だけ
./scripts/install_backup_task.ps1                     # タスクスケジューラへ登録（毎週日曜 JST 17:30・上限10h＝窓2h＋門の待ち8h）。**登録後に1回手動実行して足跡を入れる**
python -m scripts.backup_push --apply                 # ローカルに世代を作る
python -m scripts.backup_push --apply --dest storage  # Storage へ push
python -m scripts.backup_restore --apply --create-schema --dest-url <local-url>
python -m scripts.backup_restore --source storage --apply --create-schema --dest-url <local-url>  # Storage から

# Render 用の写しの同期（毎日 JST 17:25・夜間の後に門で始まる・#1329・ADR-0081・ADR-0090）。本番の Supabase の Postgres へ書くのはこれだけ
# 書き先は .env の RENDER_SYNC_DATABASE_URL（同期専用ロール finapp_sync）。全置換なので何度流しても同じ結果
python -m scripts.render_sync                         # ドライラン（送る行・容量の見込み。Supabase はカタログだけ読む）
./run_render_sync.ps1                                 # 手動で1回（足跡も入る）。初回は Usage のスクショを前後で撮って Egress を比べる
./run_render_sync.ps1 -DryRun                         # 実行計画だけ
./scripts/install_render_sync_task.ps1                # 登録（毎日 JST 17:25・上限9h＝窓1h＋門の待ち8h）。**初回の手動同期で Egress が増えないと確かめてから**

python _pipeline_incremental.py         # 差分収集（XBRL＋マクロ＋株価）＝鮮度の担い手
python collector.py --years 5           # 全件収集（5年分）
python collector.py --years 1 --max 10  # テスト用（10社）
python collector.py --company E02167    # 特定企業更新
python collector.py --market            # 株価のみ更新
python collector.py --incremental       # XBRL 差分のみ（**株価は更新しない**）
python collector.py --macro                              # マクロ全系列
python collector.py --macro --macro-series JP10Y_FRED    # 指定系列のみ（定義是正後の再収集用）
# 夜間ログ／watchdog の「未調整の分割・併合: N社」（#1253）が出たらこの2本。--persist の前に見本の社で
# Yahoo の履歴が分割の比で調整済みかを読み比べる（#1254 の手順）。後処理は出力の案内どおり（point-in-time・キャッシュ退避）
python collector.py --repair-price-breaks                # 週次株価の分割段差を検出（dry-run）
python collector.py --repair-price-breaks --persist      # 同上＋該当銘柄をYahooで取り直し検算＋直せた社を financial_records へ反映（#1411）
python collector.py --repair-price-breaks --only E37456 --persist  # 名指しの社だけ取り直す（登録済みの社を巻き込まない・#1408）

# Yahoo が遡及反映しない分割を公式(J-Quants AdjFactor)の裏付け付きで直す（#466）。既定はドライラン
python -m scripts.repair_splits_from_jquants                   # 検出→判定（書かない）
python -m scripts.repair_splits_from_jquants --only E03137     # 1社だけ（検出を省く）
python -m scripts.repair_splits_from_jquants --apply

# 分割補正の最新年の倍率に使う公式 AdjFactor を契約窓ぶん取り込む（#661）。毎晩の catchup も残すので
# 通常は不要＝初回と、PC 停止で取りこぼした後だけ。**夜間バッチ（JST 17:20〜）と重ねない**（レート制限）
python -m scripts.backfill_adj_factor_events --dry-run          # 対象社だけ出す
python -m scripts.backfill_adj_factor_events                    # 約100社・約35分（係数表へは次の夜間が反映）
python -m scripts.backfill_adj_factor_events --reasons absence  # 第1経路の偽陽性を公式の不在で確かめる社だけ（#668・約93社・約31分）

# 1つの価格列に2つのスケールが混ざった帯を Yahoo で取り直して均す（#620）。既定はドライラン
# （株価は書かないが、突合で非該当と決まった帯は記録し、夜間の往復段差の警告から除く・#644）
python -m scripts.repair_scale_mixture                          # 候補（多いときは突合せず止まる）
python -m scripts.repair_scale_mixture --only E01332,E01717     # 夜間ログが警告した社を突合→判定を記録
python -m scripts.repair_scale_mixture --only E32779 --apply    # 公式突合で確定してから取り直す

# Yahoo が株式併合を split として返した比率倍の株価を戻す（#765・一回性・台帳方式）。既定はドライラン
# （1トランザクションで直して株価表を走査し直し、必ず巻き戻す）。**Yahoo で取り直す上の2本は使わない**
python -m scripts.repair_consolidation_prices                  # 台帳の状態と、直した後の段差の見込み
python -m scripts.repair_consolidation_prices --apply          # 確定→世代印→6社の point-in-time
python -m scripts.check_nightly_collect                        # 夜間ログの「不採用（新規）」「段差」を読む

# J-Quants が行を返さない社（札証・福証だけに上場）の分割で残った、分割前の株価を直す（#1254）。対象は
# corporate_actions.REGISTERED_SPLITS に登録した社だけ。既定はドライラン。**夜間（17:20）より前に回す**＝その晩に F が入る
# 入口は夜間ログ／watchdog の「札証・福証の分割・併合の疑い: N社」（#1441）。会社の発表で比と日付を確かめ、分割なら登録して
# この2本、分割でなければ collector_utils.LOCAL_STEP_ACCEPTED へ理由付きで登録する（どちらもしない間は毎晩出る）
python -m scripts.repair_registered_splits                     # 直して判定→巻き戻す（何も残らない）
python -m scripts.repair_registered_splits --apply             # 変更前の行を .logs/ へ控える→確定→世代印→その社の point-in-time

# 誤った値の入った過去の財務行を、doc_id から書類を取り直して上書きする（#870・#858）。既定は試運転（DB へ書かない）
# 全件の --apply は数日かかる＝日中キューへ `refetch:financials` を終わるまで日数ぶん積む（締切で畳み、翌日は続きから）
python -m scripts.refetch_financials --edinet-code E02144 E00317 --examples 20  # 試運転（列ごとの件数と旧値 -> 新値）
python -m scripts.refetch_financials --period-type H1 --year-from 2025          # 期種・年度で絞った試運転
python -m scripts.refetch_financials --apply --limit 100                        # 全件を続きから100行だけ書く（進捗を保存）
python -m scripts.refetch_financials --apply --restart                          # 保存した進捗を無視して最初から
python -m scripts.refetch_financials --clear-nonconsolidated --edinet-code E02144  # 単体の値で入った列を NULL へ戻す試運転（#896。進捗は別キー）

# 地方取引所の単独上場を拾う（#555）。既定はドライラン＝棄却理由まで出す
python -m scripts.resolve_price_suffix                            # 何も書かない
python -m scripts.resolve_price_suffix --apply --backfill-weekly  # 採用＋5年weekly
python -m scripts.resolve_price_suffix --reprobe                  # 株価を持つ解決済みも測り直す・棄却なら接尾辞を外す（夜間の「解決済みなのに空」・#769）
python -m scripts.resolve_price_suffix --apply --bucket empty     # 取引所判明・バー0本の数社だけ（#560。月次は #841 から絞らず全バケットを回す）
python edinet_ping.py                    # EDINET API接続テスト
```

```bash
pytest                      # テスト全件
pytest tests/test_utils.py  # 単一ファイル
```
