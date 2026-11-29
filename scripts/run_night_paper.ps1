# Weekday forward paper test of the overnight strategy (read-only KIS queries, no orders). Launched by the TradingBot-NightPaper task.
# Remove with: Unregister-ScheduledTask -TaskName "TradingBot-NightPaper" -Confirm:$false
Set-Location (Split-Path $PSScriptRoot -Parent)
New-Item -ItemType Directory -Force rl\data\night | Out-Null
$env:PYTHONIOENCODING = 'utf-8'
cmd /c "C:\Users\wogur\AppData\Local\Programs\Python\Python312\python.exe -u -W ignore -m rl.night_paper >> rl\data\night\run.log 2>&1"
exit $LASTEXITCODE
