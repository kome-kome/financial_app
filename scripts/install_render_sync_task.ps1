<#
.SYNOPSIS
    Render 用の写しの同期（run_render_sync.ps1）を Windows タスクスケジューラへ登録する。

.DESCRIPTION
    手順を人の記憶に置かないための登録スクリプト（#1329・ADR-0081）。再現可能にしておかないと、
    PC を入れ替えた時点で同期が黙って止まり、Render の画面がまた古いまま残る（#1329 は
    112 日前のままだった）——しかも失敗が出ないので誰も気づかない。

    既定は毎日 JST 17:25（2026-12-20 までは 21:30）。根拠:
      夜間バッチ 17:20 の直後に起こし、門（scripts/batch_gate.py・ADR-0090）で夜間の終わりを待つ。
      夜間が終わればすぐ写す（21:30 固定だと毎日約3時間20分空いていた）
      日曜の週次バックアップより先に通る（門の優先 2・バックアップは 3）

    **初回は手で同期して Usage を確かめてから登録する**（#1329）。書き込みが Supabase の
    Egress に数えられないことを、同期の前後の Usage で確かめるまでは毎晩にしない。

    形は install_backup_task.ps1 をそのまま写し、トリガだけ毎日（-Daily）へ差し替えた。
    登録後の検証4項目が夜間バッチと同じであることは tests/test_run_render_sync.py が照合する。

    **管理者権限（昇格）が必要。** LogonType S4U で登録するため、非昇格だと
    Register-ScheduledTask が HRESULT 0x80070005（Access is denied）で落ちる（#515）。

.PARAMETER Time
    起動時刻（既定 17:25）。

.PARAMETER TaskName
    タスク名（既定 financial_app-render-sync）。

.PARAMETER Hours
    ExecutionTimeLimit（時間・既定 9）＝窓（scripts/run_render_sync.py の WINDOW_MIN・1時間）＋
    門の前で待ってよい長さ（WAIT_MAX_MIN・8時間）。tests/test_run_render_sync.py が照合する。

.PARAMETER Unregister
    登録を削除する（同期を止める。Supabase には最後に同期した中身が残る）。

.EXAMPLE
    PS> ./scripts/install_render_sync_task.ps1
    PS> ./scripts/install_render_sync_task.ps1 -Unregister
#>
[CmdletBinding()]
param(
    [string]$Time = "17:25",
    [string]$TaskName = "financial_app-render-sync",
    [int]$Hours = 9,
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$script = Join-Path $root "run_render_sync.ps1"

if ($Unregister) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "削除しました: $TaskName" -ForegroundColor Green
    exit 0
}

if (-not (Test-Path $script)) {
    Write-Host "run_render_sync.ps1 が見つかりません: $script" -ForegroundColor Red
    exit 1
}

# S4U での登録には昇格が要る。非昇格だと Register-ScheduledTask が
# HRESULT 0x80070005（Access is denied）で落ちる。ここで止めないと CIM の生エラーが
# 出るだけで「何が足りないのか」が読めない。
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "管理者権限で実行してください（LogonType S4U の登録には昇格が必要）" -ForegroundColor Red
    Write-Host "  例: Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile','-File','$PSCommandPath'" -ForegroundColor Cyan
    exit 1
}

# -NoProfile … プロファイル読込で環境が変わるのを避ける（再現性）
# -ExecutionPolicy Bypass … 署名していないローカルスクリプトを走らせる
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`"" `
    -WorkingDirectory $root

$trigger = New-ScheduledTaskTrigger -Daily -At $Time

# S4U（Service For User）… 既定の InteractiveToken だと対話セッションに紐づくため、
# 対話コンソール側の CTRL_C 相当に巻き込まれて 0xC000013A（STATUS_CONTROL_C_EXIT）で
# 即死しうる（#515）。S4U はセッション0で走り、パスワードも保存しない。
# **副作用として環境が対話セッションと変わる**ので、初回は .logs のログ先頭で
# venv・作業ディレクトリ・DB 接続先を必ず確認すること。
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType S4U -RunLevel Limited

# StartWhenAvailable: 見逃した回を次の起動後に実行する
# DontStopIfGoingOnBatteries / AllowStartIfOnBatteries: ノートでも走らせる
# ExecutionTimeLimit: 窓（run_render_sync.WINDOW_MIN）＋門の前の待ち（WAIT_MAX_MIN）で決める
#   （ADR-0040・ADR-0090・実測から逆算しない）
# MultipleInstances IgnoreNew: 前回ぶんが走っている間に次が重ならないようにする
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours $Hours) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal `
    -Description "financial_app Render 用の写しの同期（#1329・正本=ローカルPG → Supabase Postgres）" `
    -Force | Out-Null

# **登録できたことを確かめてから成功を出す。** ScheduledTasks の cmdlet は失敗しても
# 非終了エラーで返すため、確認せずに Write-Host すると「登録しました」と嘘をつく
# （install_monthly_task.ps1 の実装で実際に嘘をついた）。
$info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction Stop
[xml]$check = Export-ScheduledTask -TaskName $TaskName
$logon = $check.Task.Principals.Principal.LogonType
$swa   = $check.Task.Settings.StartWhenAvailable
# 上限は文字列でなく時間の長さで比べる。Windows は保存時に表記を正規化する（40 時間は P1DT16H、
# 60 分は PT1H）ので、"PT${Hours}H" と文字列で比べると正しい登録を弾く（2026-12-21 に月次の 40 時間で実際に弾いた）。
$limit = $check.Task.Settings.ExecutionTimeLimit
# RunLevel は既定（LeastPrivilege）のとき Windows が XML から要素ごと省略する＝**空が正常**。
$runlevel = $check.Task.Principals.Principal.RunLevel
if ($null -eq $info.NextRunTime)      { Write-Host "登録されたが次回実行時刻が無い（トリガ不正）" -ForegroundColor Red; exit 1 }
if ($logon -ne "S4U")                 { Write-Host "LogonType が $logon（期待 S4U）＝対話コンソールに巻き込まれる形のまま" -ForegroundColor Red; exit 1 }
if ($swa -ne "true")                  { Write-Host "StartWhenAvailable が乗っていない＝見逃した回を追いつけない" -ForegroundColor Red; exit 1 }
if ($runlevel -eq "HighestAvailable") { Write-Host "RunLevel が HighestAvailable＝同期が管理者権限で走る形になっている" -ForegroundColor Red; exit 1 }
if (-not $limit -or [System.Xml.XmlConvert]::ToTimeSpan($limit) -ne (New-TimeSpan -Hours $Hours)) { Write-Host "ExecutionTimeLimit が $limit（期待 ${Hours}時間）＝窓とステップ予算が食い違う" -ForegroundColor Red; exit 1 }

Write-Host "登録しました: $TaskName（毎日 $Time・LogonType=S4U・上限 ${Hours}h）" -ForegroundColor Green
