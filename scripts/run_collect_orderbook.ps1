# Weekday market-hours order book collection (read-only KIS queries). Launched by the TradingBot-OrderbookCollect task.
# Remove with: Unregister-ScheduledTask -TaskName "TradingBot-OrderbookCollect" -Confirm:$false
Set-Location (Split-Path $PSScriptRoot -Parent)
New-Item -ItemType Directory -Force rl\data\orderbook | Out-Null
$env:PYTHONIOENCODING = 'utf-8'
cmd /c "C:\Users\wogur\AppData\Local\Programs\Python\Python312\python.exe -u -m rl.collect_orderbook >> rl\data\orderbook\collect.log 2>&1"
exit $LASTEXITCODE
