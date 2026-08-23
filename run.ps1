# タスクスケジューラから呼ばれる実行スクリプト。
# ログは logs\check_YYYY-MM-DD.log に追記し、30日より古いものは自動削除する。

$ErrorActionPreference = "Continue"
Set-Location -Path $PSScriptRoot

$logDir = Join-Path $PSScriptRoot "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }
$log = Join-Path $logDir ("check_{0}.log" -f (Get-Date -Format "yyyy-MM-dd"))

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = (Get-Command py -ErrorAction SilentlyContinue).Source }
if (-not $python) {
    "[{0}] Python が見つかりません" -f (Get-Date) | Out-File -Append -Encoding utf8 $log
    exit 1
}

$env:PYTHONIOENCODING = "utf-8"
# PowerShell 5.1 は既定で native コマンドの出力を cp932 として解釈するため、
# これを指定しないと Python が出す日本語がログ内で文字化けする。
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

"==== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') 開始 ====" | Out-File -Append -Encoding utf8 $log
& $python (Join-Path $PSScriptRoot "main.py") check 2>&1 | Out-File -Append -Encoding utf8 $log
"==== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') 終了 (exit=$LASTEXITCODE) ====" |
    Out-File -Append -Encoding utf8 $log

Get-ChildItem $logDir -Filter "check_*.log" |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Force -ErrorAction SilentlyContinue
