@echo off
rem 手動実行用。ダブルクリックで1回チェックする。
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1"
echo.
echo 完了しました。詳細は logs フォルダを確認してください。
pause
