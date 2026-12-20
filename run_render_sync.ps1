<#
.SYNOPSIS
    Render 用の写し（Supabase）を、ローカル正本から丸ごと入れ替える（毎晩）。

.DESCRIPTION
    #1329（ADR-0081）。Render は Supabase の Postgres を読む閲覧用の窓で、正本はローカル
    PostgreSQL にある（ADR-0038）。ここで毎晩、Render が読む表だけを丸ごと入れ替えて、
    Render をローカルと同じ鮮度の写しにする。向きはローカル → Supabase の一方向だけで、
    Render からは今までどおり書かない（#733）。

    起動は毎日 JST 17:25（scripts/install_render_sync_task.ps1・2026-12-20 までは 21:30）。
    夜間バッチ（17:20 開始）が走っている間は門（scripts/batch_gate.py・ADR-0090）で待ち、
    終わった直後に始まる。

    実体は scripts/run_render_sync.py → scripts/render_sync.py にある（骨格は
    scripts/batch_common.py と共有）。ここが薄い起動口に徹しているのは run_backup.ps1 と
    同じ理由——PowerShell だと BOM 無しで cp932 扱いになって日本語が化ける／python -c へ
    渡す文字列のダブルクォートが native exe の引数で剥がれる、という罠を避けるため。

    ログは .logs ディレクトリに render_sync_YYYYMMDD.log として残る。
    失敗時は gh issue create で起票する（gh が無くてもバッチ自体は落とさない）。

    書き先には .env の RENDER_SYNC_DATABASE_URL（同期専用ロール finapp_sync の接続 URL）が要る。
    本番の DATABASE_URL は、書き先が本番の Supabase かを照合するためだけに読む。

.PARAMETER DryRun
    実行計画だけ表示して何もしない（同期のドライランは
    python -m scripts.render_sync を引数なしで叩く）。

.PARAMETER Steps
    実行するステップをカンマ区切りで限定（現状は sync の1本のみ）。

.PARAMETER NoIssue
    失敗しても Issue を起票しない。

.EXAMPLE
    PS> ./run_render_sync.ps1
    PS> ./run_render_sync.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [string]$Steps,
    [switch]$NoIssue
)

$ErrorActionPreference = "Stop"

$root = $PSScriptRoot
Set-Location $root

$py = Join-Path $root "venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "venv が見つかりません: $py" -ForegroundColor Red
    exit 1
}

# ログの日本語が cp932 で落ちないようにする（タスクスケジューラ経由でも同じ）。
$env:PYTHONIOENCODING = "utf-8"

# 読み元は正本＝ローカルであること（render_sync.source_endpoint も弾く）。書き先は
# 接続先の切り替え（FINAPP_DB_TARGET）を通らず、RENDER_SYNC_DATABASE_URL だけから決まる。
$env:FINAPP_DB_TARGET = "local"

# 台帳は残す（Supabase から読むのは照合の数行だけだが、どこが読んだかを JSONL に残す）。
$env:FINAPP_EGRESS_ENFORCE = "0"

$cmd = @("-m", "scripts.run_render_sync")
if ($DryRun)  { $cmd += "--dry-run" }
if ($NoIssue) { $cmd += "--no-issue" }
if ($Steps)   { $cmd += @("--steps", $Steps) }

& $py @cmd
exit $LASTEXITCODE
