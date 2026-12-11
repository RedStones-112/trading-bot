#!/usr/bin/env bash
# 시총 상위 100종목 1분봉 1년치 백필(2026-12-11, 교사학습 실험용). 같은 KIS 모의 키를 쓰는 운영 작업과 안 겹치는 시간에만 돈다:
#   평일 16:30~23:25(수집기 16:25 종료 후 ~ 미국 실행기 23:40 전), 화~금 00:05~08:30, 토 00:05 ~ 월 08:30.
# 사용: minute_backfill.sh "<끝낼 시각, date -d 형식>"   예) "23:25", "08:30", "monday 08:30"
# 이어받기 지원(이미 받은 날은 건너뜀) -- 다 받으면 할 일 없이 바로 끝남. 다 받은 뒤 cron 줄은 지워도 됨.
cd "$(dirname "$0")/../.."
exec 9>rl/live/state/minute_backfill.lock
flock -n 9 || { echo "$(date '+%F %T') 이미 실행 중"; exit 0; }
secs=$(( $(date -d "$1" +%s) - $(date +%s) ))
[ "$secs" -gt 60 ] || { echo "$(date '+%F %T') 끝 시각($1)까지 시간 없음"; exit 0; }
echo "===== $(date '+%F %T') 시작, ${secs}s 뒤($1) 중단"
MINUTE_OUT=rl/data/minute100 timeout "$secs" .venv-live/bin/python -u -m rl.collect_minute collect @rl/data/minute100_codes.txt 2025-11-01 2026-12-31
echo "===== $(date '+%F %T') 종료 (exit $?, 124=시간창 끝)"
