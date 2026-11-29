# Weekday forward paper test of the best swing model (daily bars only, no KIS calls, no orders). Launched by the TradingBot-SwingPaper task.
# Remove with: Unregister-ScheduledTask -TaskName "TradingBot-SwingPaper" -Confirm:$false
Set-Location (Split-Path $PSScriptRoot -Parent)
New-Item -ItemType Directory -Force rl\data\swing_paper | Out-Null
$env:PYTHONIOENCODING = 'utf-8'
cmd /c "C:\Users\wogur\AppData\Local\Programs\Python\Python312\python.exe -u -W ignore -m rl.swing_paper >> rl\data\swing_paper\run.log 2>&1"
exit $LASTEXITCODE
