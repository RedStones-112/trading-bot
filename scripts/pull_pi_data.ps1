# 라즈베리파이 pi_collector가 모은 날짜 폴더(.complete 표시된 것)를 PC rl\data\pi\로 가져오고, 파일 크기가 같은지 확인한 뒤 파이 쪽을 지운다.
# 파이 저장공간 확보용(2026-12-05). TradingBot-PiPull 작업이 매일 실행. PC가 꺼져 있던 날 데이터는 다음 실행에서 가져옴.
# 제거: Unregister-ScheduledTask -TaskName "TradingBot-PiPull" -Confirm:$false
param([string]$PiHost = "172.30.1.11", [string]$PiUser = "trader", [string]$RemoteDir = "pi_data")
Set-Location (Split-Path $PSScriptRoot -Parent)
$dest = "rl\data\pi"
New-Item -ItemType Directory -Force $dest | Out-Null
$logf = Join-Path $dest "pull.log"
function Log($m) { "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $m" | Out-File -Append -Encoding utf8 $logf }
$key = Join-Path $env:USERPROFILE ".ssh\id_ed25519_pi"
$opt = @("-i", $key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new")
if (-not (Test-Connection $PiHost -Count 1 -Quiet)) {
    # DHCP로 IP가 바뀐 경우: 같은 /24 대역을 ping으로 훑고 라즈베리파이 MAC 앞자리(OUI)로 찾음
    $me = Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.PrefixOrigin -eq 'Dhcp' } | Select-Object -First 1
    $pre = ($me.IPAddress -split '\.')[0..2] -join '.'
    $pings = 1..254 | ForEach-Object { (New-Object Net.NetworkInformation.Ping).SendPingAsync("$pre.$_", 400) }
    try { [Threading.Tasks.Task]::WaitAll($pings) } catch {}
    $found = Get-NetNeighbor -AddressFamily IPv4 | Where-Object { $_.LinkLayerAddress -match '^(DC-A6-32|E4-5F-01|D8-3A-DD|28-CD-C1|2C-CF-67|B8-27-EB)' } | Select-Object -First 1
    if ($found) { Log "$PiHost 응답 없음 -> MAC으로 찾은 $($found.IPAddress) 사용 (공유기에서 IP 고정 권장)"; $PiHost = $found.IPAddress }
}
$target = "$PiUser@$PiHost"

# 완료된 폴더와 그 안 파일 크기 목록: "폴더/파일 크기"
$list = & ssh @opt $target "cd $RemoteDir 2>/dev/null && for d in */; do d=`${d%/}; [ -f `$d/.complete ] && (cd `$d && for f in *; do echo `"`$d/`$f `$(stat -c %s `"`$f`")`"; done); done; true"
if ($LASTEXITCODE -ne 0) { Log "파이 연결/조회 실패($LASTEXITCODE) -- 다음 실행에서 재시도"; exit 1 }
$byDay = @{}
foreach ($l in $list) { if ($l -match '^(\d{8})/(\S+) (\d+)$') { if (-not $byDay[$matches[1]]) { $byDay[$matches[1]] = @{} }; $byDay[$matches[1]][$matches[2]] = [long]$matches[3] } }
if ($byDay.Count -eq 0) { Log "가져올 폴더 없음"; exit 0 }

foreach ($day in ($byDay.Keys | Sort-Object)) {
    $tmp = Join-Path $dest "$day.partial"
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force $tmp | Out-Null
    & scp @opt -q "${target}:$RemoteDir/$day/*" $tmp
    if ($LASTEXITCODE -ne 0) { Log "$day 복사 실패($LASTEXITCODE)"; continue }
    $bad = @($byDay[$day].GetEnumerator() | Where-Object { -not (Test-Path (Join-Path $tmp $_.Key)) -or (Get-Item (Join-Path $tmp $_.Key)).Length -ne $_.Value })
    # scp는 .complete 같은 숨김 파일을 * 로 안 가져옴 -- 크기 0 표시 파일이라 직접 만든다
    New-Item -ItemType File -Force (Join-Path $tmp ".complete") | Out-Null
    $dataFiles = @($byDay[$day].Keys | Where-Object { $_ -notlike '.*' })
    if ($bad.Count -gt 0 -or $dataFiles.Count -eq 0) { Log "$day 크기 불일치/빈 폴더 -- 파이 쪽 유지: $($bad.Key -join ',')"; continue }
    $final = Join-Path $dest $day
    Remove-Item -Recurse -Force $final -ErrorAction SilentlyContinue
    Rename-Item $tmp $day
    & ssh @opt $target "rm -rf $RemoteDir/$day"
    $mb = [math]::Round((($byDay[$day].Values | Measure-Object -Sum).Sum) / 1MB, 1)
    Log "$day 가져옴 ($($dataFiles.Count)개 파일, $mb MB), 파이 쪽 삭제 $(if ($LASTEXITCODE -eq 0) {'ok'} else {"실패($LASTEXITCODE)"})"
}
exit 0
