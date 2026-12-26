# 今後の課題・改善案

> **残タスクの正本は GitHub Issues**（`kome-kome/financial_app`）。
> どのセッションも同じ Issue を参照することで、**コードと残タスクの乖離を防ぐ**。
> 本ファイルは「Issue 運用ガイド＋設計制約（注意事項）」に限定し、**タスク実体は二重記載しない**（過去はこの二重記載が乖離源になった）。
> 完了済み項目は `docs/archive/IMPROVEMENTS.md` に集約（git 履歴で詳細参照可能）。

---

## 残タスクの参照・運用

```bash
gh issue list --state open                 # 残タスク一覧（正本）
gh issue list --label "priority:high"      # 優先度で絞る
gh issue view <N>                          # 詳細
gh issue create --label "priority:low,ops" # 新タスク起票
```

> 守ること（命令）の正本は [CLAUDE.md](../CLAUDE.md) の「GitHub ワークフロー」節。本書はその理由と詳細を持ち、同じ命令を書き写さない。

- **優先度ラベル**: `priority:high` / `priority:medium` / `priority:low`
- **種別**: `ops`（本番運用・インフラ＝コード変更なし）／ `enhancement`・`refactor`・`docs`・`ci`・`bug`（コード）／ `task`（エージェントが処理してよい）・`help wanted`（実測・日付待ち・人の判断が要る。全自動は拾わず、通常の `/next-issue` が人の作業を手順で渡して進める）／ `triage`（未分類。`/next-issue` が中身で判定する。下の「自動解決の流れ」を参照）
- **着手→完了の同期**: PR 本文に `Closes #N` を書く。**main マージで Issue が自動クローズ**され、コード状態と残タスクが構造的に一致する。
- 各 Issue は「該当（`ファイル:行`）／問題／改善案／検証」の粒度で記述する（旧 FUTURE_TASKS.md の凡例を踏襲）。
- **ADR の「スコープ外」「将来エンハンス」は prose だけで終わらせず、同一 PR 内で `gh issue create` により追跡 Issue を起票する**。ADR に書いただけの未起票タスクは検索対象にならず放置されやすい（ADR-0004 が「M-1 にも OOF ヘルパを1行で結線可能（今回スコープ外）」と記録したが Issue 化されず、後続の Issue #240 の記述でも「M-1 は対応済み」という誤前提のまま伝播し、実際には Issue #272 まで未実装で残っていた実例）。ADR/PR レビュー時に「本文中の将来対応の記述に対応する Issue 番号があるか」を確認する。

---

## 自動解決の流れ（`/next-issue`）

**Issue は `/next-issue` が優先度順に1件ずつ処理する。人が判断するのは計画の承認と、計画で人の担当とした作業だけ**で、承認後は worktree での実装 → 検証 → PR → CI 待ち → `gh pr merge --squash --match-head-commit` → 片付けまで止まらずに進み、次の Issue の計画へ連鎖する（2026-10-07 に「Web 版でレビューして手動マージ」から切り替えた）。手順の正本はユーザーレベルのコマンド `~/.claude/commands/next-issue.md` で、ここには書き写さない。本節はこのリポジトリ固有の規則と、その理由だけを持つ。

### 人の作業が要る Issue の扱い

`ops`・`help wanted` や、内容が実測・重いバッチ・日付待ち・人の判断を含む Issue。**2026-10-28 から、通常の `/next-issue` は除外せずに扱う**（同じ優先度なら、自動で完結する Issue より先。人がいる間にしか進まず、自動で完結する方は全自動でも回せるため）。Claude ができる部分は Claude が進め、人に残る作業だけを手順書で渡し、待ちは Issue への引き継ぎコメントに残して次の Issue へ進む。`/next-issue 自動のみ` と全自動は従来どおり外す。それまでは除外していたので、全件が `help wanted`・`ops` になった 10/27〜28 には前置きを手書きして回していた。分類・担当の分け方・引き継ぎコメント・閉じ方の手順はコマンドが正本で、ここにはこのリポジトリ固有の規則だけを置く。

- **常に外れるラベル**: `wontfix`・`duplicate`・`invalid`・`question`
- **日中キュー（`run_daytime`）は、計画の承認を得たセッションが `-Enqueue` で積む**。`run_daytime.py` の「**積むのは人**」は「暦（`SCHEDULE`）が自動では積まない」の意味で、積むのを断る理由にしない。積む直前に `-Queue` で中身と取り出し件数を見る（キューは重複を弾かない）。前提（PR のマージ・夜間の作り直し）が整うまで積まない——共有キューなので別の起動が先に消化する（2026-10-17 の ttm で実害）。
- **積む前に、元のフォルダの HEAD が必要なマージを含むかを確かめる**（`git -C <元のフォルダ> merge-base --is-ancestor <SHA> HEAD`）。キューは元のフォルダのコードを走らせ、バッチ実行中は pull を見送るので、古いコードのまま走ることがある。
- **起動は平日 08:00 の枠に任せるのが既定**（人の作業が無くなる）。期限が迫るときだけ `-Now -Force` を人に頼む（`-Force` は自動モードの判定で弾かれる。叩いたら PC を触らない＝並走は所要を延ばす・#1388）。頼んだらそのセッションの連鎖は終える。
- **結果は `.logs/daytime_*.log` の `END <step>: exit=0 (N.N分)` で確かめる**（元のフォルダの絶対パスで読む）。所要の目安は `JOBS[...].measured_min`（`scripts/daytime_jobs.py`）。月次系の起動日・祝日は並走に敏感な仕事を取り出さないので、次に動ける日は `-Queue` の暦から出す。
- **watchdog の自動起票（本文に `<!-- finapp-watchdog -->`）には、復旧待ちの間はコメントもクローズもしない**。目印の無いコメントが1件でも付くと自動クローズが止まる（`scripts/check_batch_freshness.py`）。
- **「ドライラン」でも DB に書く CLI を、読み取りだけの確認に数えない**。退役した `repair_scale_mixture` はドライランでも `app_settings` に判定を書いていた（#644）。ほかも [GOTCHAS.md](GOTCHAS.md) で書き込みの有無を確かめてから使う。
- **`/next-issue` が範囲外として起票する Issue は、起票の時点でコマンドの「分類」に当てて振り分ける**: 自動で完結なら `task`（全自動でも拾われる）、それ以外は `help wanted`（本文に理由を1行）。`triage` は付けない——2026-10-23 まで付けていたが、外す手順がどの流れにも無く、自動で処理できる Issue まで溜まった（#1018・#1020 は `task`、#1022・#1023 は `help wanted` へ付け替えた）。
- **`triage` はラベルでは除外しない**。`/triage` スキルや手作業で付いた Issue も、`/next-issue` が中身で分類して拾い、計画の中で `triage` を外す（人の作業が要るなら `help wanted` へ付け替える）。
- **全自動の連鎖は、その連鎖で起票した Issue を拾わない**（次の起動で拾う）。人が一度も見ないまま、AI が書いた Issue を AI が実装する鎖が伸び続けるのを防ぐ。

### Issue 外の変更も PR 経由にする

会話で直接頼まれた変更も main へ直接 push せず、PR → CI → squash 自動マージで入れる（`/next-issue` の CI 待ち〜片付けと同じ手順を、そのセッションが自分で行う）。

- **main マージは Render の自動デプロイを兼ねる**。直接 push は CI を通らずに本番へ出る。
- CI（`ci.yml`）は job 本体で約3分（PR #704 の実測 168秒）なので、待ちは小さい。
- 直接 push が混ざると、連鎖中の PR が `BEHIND` になり、取り込みと CI のやり直しが起きる。

### 元のフォルダは main から動かさない

スケジュールタスク（`financial_app-*`）は元のフォルダ（リポジトリ直下）のコードをそのまま import する。そこでブランチを切り替えると、未マージのコードが正本 DB に対して走る。ブランチ作業は `.claude/worktrees/<名前>` の worktree で行い、元のフォルダは main・未コミット変更なしに保つ。

### バッチ実行中はローカル検証と pull を見送る

日中枠・夜間・月次のバッチが走っている間は、次の2つを行わない。

| 見送るもの | 代わりに | 理由 |
|---|---|---|
| ローカルの pytest | CI の結果で検証する（マージ条件は元から CI 通過） | 並走は計算の所要を延ばし、窓・予算と所要の計測を汚す（答えまで変わるかは、WSL・250 銘柄の macro_beta では変わらなかった・#1388。以前の「発散 0→344」は Windows・本番規模で、原因は未確定）。全件 pytest の60秒ガード（`tests/conftest.py`）も負荷で偽陽性になる（62.3秒→単独 7.4秒の実測） |
| 元のフォルダへの `git pull --ff-only` | 次の Issue の片付けか、次のセッション開始時に回す | バッチは各ステップを子プロセスで起動するので、実行中に pull すると後続のステップだけが新しいコードで走る |

連鎖そのものは止めない（実装・PR・CI 待ち・マージはローカルの計算資源をほぼ使わない）。ただし CI で skip されるテスト（`FINAPP_TEST_PG_URL` 必須の実測など）に関わる変更は、バッチが終わってからローカルで回し、通ってからマージする。

判定（PowerShell。**2本のどちらかに行が出たら実行中**）:

```powershell
# 1. スケジュールタスク経由（定時起動と run_daytime.ps1 -Now）
Get-ScheduledTask -TaskName 'financial_app-*' | Where-Object { $_.State -eq 'Running' -and $_.TaskName -notmatch 'backup|watchdog' }
# 2. 対話セッションからの手動起動（run_*.ps1 や python -m scripts.run_* を端末で直に叩いたもの）
Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'scripts[\\./]run_(daytime|nightly|monthly)' }
```

**両方が要る。** タスク（`financial_app-*`）は `LogonType S4U` で登録されセッション0で走る（セッション0で変わること全般は [GOTCHAS.md](GOTCHAS.md#ローカルバッチの実行環境windowsタスクスケジューラ)）ので、対話セッションの非昇格プロセスからは python の `CommandLine` が空で返り、2 はタスク経由の実行を拾えない（2026-10-07 17:40 JST、`financial_app-nightly` が `Running` の最中に 2 は0件だった・#829）。逆に 1 は、タスクを通さずに端末から起動したバッチを見ない。バックアップ（`run_backup`）と watchdog は軽いので対象にしない。1 を除外の形で書くのは、タスクが増えたときに「実行中」の側へ倒すため。各バッチの起動時刻と窓は [DEPLOYMENT.md](DEPLOYMENT.md) の冒頭の表が正本。

判定を書き換えたら、0件だけでなく**陽性も確かめる**（#823 の検証はバッチが止まっている時間帯だけで、陽性を一度も見ていなかった）。

- 1 の名前の絞り込み: `State` の条件だけ外して実行し、`daytime` / `monthly` / `monthly-beta` / `nightly` の4本が出て、`backup` / `watchdog` が出ないこと
- 2: 引数に `scripts.run_daytime` という文字列を含むだけで何もしない python を下のように立て、行が出ること、60秒後に自然に終わったら消えることを見る。**本物の `scripts.run_daytime` は起動しない**（日中キューを実際に消費する）

```powershell
Start-Process python -ArgumentList '-c "import time; time.sleep(60)" scripts.run_daytime' -WindowStyle Hidden
```

---

## 注意事項（設計制約）

変更・実装時の設計制約の**正本は [CLAUDE.md](../CLAUDE.md) の「設計制約」セクション**（ドキュメントの同時更新は同書の「ドキュメント更新ルール」）を参照する。二重記載が乖離源になるため、本書では再掲しない（残タスクの正本＝GitHub Issues と同じ方針）。
