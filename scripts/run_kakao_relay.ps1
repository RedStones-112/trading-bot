# Relays KakaoTalk messages queued on the Raspberry Pi (~/kakao_outbox) to the PC kakao_bridge. Launched every 5 min by the TradingBot-KakaoRelay task.
# Messages stay on the Pi while the PC is off and go out in order once it is on. See rl/live/kakao_outbox.py.
# Remove with: Unregister-ScheduledTask -TaskName "TradingBot-KakaoRelay" -Confirm:$false
Set-Location (Split-Path $PSScriptRoot -Parent)
New-Item -ItemType Directory -Force rl\data\pi | Out-Null
$env:PYTHONIOENCODING = 'utf-8'
cmd /c "C:\Users\wogur\AppData\Local\Programs\Python\Python312\python.exe -u -m rl.live.kakao_outbox relay >> rl\data\pi\kakao_relay.log 2>&1"
exit $LASTEXITCODE
