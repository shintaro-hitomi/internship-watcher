# Windows タスクスケジューラに毎日の巡回を登録する。
#
#   .\register_task.ps1                       # 毎日 09:00 に実行
#   .\register_task.ps1 -Times "09:00","19:00" # 1日2回
#   .\register_task.ps1 -Unregister            # 登録を解除
#
# 管理者権限は不要（ログオンユーザーのタスクとして登録される）。

param(
    [string[]]$Times = @("09:00"),
    [string]$TaskName = "ShukatsuWatcher",
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

if ($Unregister) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "タスク '$TaskName' の登録を解除しました。"
    exit 0
}

$runner = Join-Path $PSScriptRoot "run.ps1"
if (-not (Test-Path $runner)) { throw "run.ps1 が見つかりません: $runner" }

$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runner`"" `
    -WorkingDirectory $PSScriptRoot

$triggers = foreach ($t in $Times) { New-ScheduledTaskTrigger -Daily -At $t }

# StartWhenAvailable: PC が落ちていて実行できなかった分を起動後に拾う
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -RunOnlyIfNetworkAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $triggers `
    -Settings $settings `
    -Description "新卒採用イベント（インターン等）の更新を巡回して Discord に通知する" `
    -Force | Out-Null

Write-Host "タスク '$TaskName' を登録しました。実行時刻: $($Times -join ', ')"
Write-Host "確認:   Get-ScheduledTask -TaskName $TaskName"
Write-Host "即実行: Start-ScheduledTask -TaskName $TaskName"
Write-Host "解除:   .\register_task.ps1 -Unregister"
