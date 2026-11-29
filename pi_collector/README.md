# pi_collector — 시총 상위 500 장중 데이터 수집기 (라즈베리파이용)

조회 전용입니다(KIS 시세 API와 FinanceDataReader). 주문은 내지 않습니다. 하루치 데이터를 파이에 임시로 저장하고, 장이 끝나면 PC로 보냅니다.

## 하루 일정 (`collector.py run`, 평일 08:40 cron)

| 시각 | 작업 | 파일 |
|---|---|---|
| 시작 | 대상 종목 결정 (FDR 시총 상위 500, KOSPI/KOSDAQ 보통주, ETF·스팩 제외) | `universe.csv` |
| 08:50 | 500종목 10단계 호가와 **예상 시가**/예상체결량 | `book.csv` (slot 0850) |
| 09:00~09:30 | **봇에 양보**: KIS 호출 안 함 (월초 리밸런스 시간) | |
| 09:30 | 휴장일 확인: 오늘 분봉이 없으면 폴더를 지우고 종료 | |
| 10:00 / 11:00 / 13:00 / 14:00 / 15:10 | 500종목 10단계 호가 | `book.csv` |
| 15:19~15:21 | **봇에 양보** (장마감 보고) | |
| 15:21 | **종가 동시호가 중** 예상 종가와 예상체결량 | `book.csv` (slot 1521) |
| 15:40~ | 그날 1분봉 전부 (15:30 봉 = 종가 동시호가 체결) | `minute.csv` |
| | 종목별 투자자 순매수 (최근 30일) | `investor.csv` |
| | 전 종목 일봉 스냅샷 | `listing.csv` |
| 끝 | CSV를 gzip으로 압축하고 `.complete` 표시 → PC로 전송 → `.pushed` 표시 | |

- 회차마다 마감 시각(`book_slots` 값)이 지나면 남은 종목을 건너뜁니다. 종목은 시총 순서라, 잘려도 큰 종목은 남습니다.
- 하루 호출 수는 약 6,000건입니다.
  - 모의 키의 실제 한도는 초당 약 1건이었습니다(2026-11-29 측정).
    - 간격 1.0초: 거절 0/20
    - 0.75초: 거절 8/20 (더 느림)
    - 0.5초: 거절 20/20
  - 그래서 `gap_sec`은 1.0이 가장 빠릅니다. 이때 호가 한 바퀴에 약 8분, 장 마감 후 작업(분봉 약 2,000건 + 투자자 500건)에 약 45분이 걸립니다.

## 봇과 같은 파이에서 돌릴 때 (연산량)

| 항목 | 측정 (PC 기준, 파이는 몇 배 느림) | 대책 |
|---|---|---|
| CPU | 호출당 7.8ms → 초당 1건이면 한 코어의 약 0.5~1% | 인증서를 한 번만 읽도록 고침. 이전에는 KIS가 연결을 자주 끊어 재연결마다 인증서를 다시 읽어서 호출당 163ms였음 |
| 메모리 | 본 프로세스 약 36MB | pandas/FDR는 종목 목록·일봉 스냅샷을 만드는 하위 프로세스에서만 잠깐 씀(하루 2번, 각 수 초) |
| 우선순위 | 시작할 때 스스로 `nice 15` + `ionice idle` | 봇과 겹치면 봇이 CPU와 디스크를 먼저 씀 |
| 대기 | 회차 사이에는 sleep | CPU 거의 0 |
| 디스크 | 50행씩 모아서 기록, 마감 후 gzip(레벨 6) | 하루 수십 MB 이하 |

- 봇이 KIS를 쓰는 시간대(`yield_windows`)에는 호출을 멈춥니다.
  - rl 모드 봇은 평소 대기만 하고, 매월 첫 거래일 09:00 직후 리밸런스와 매일 15:20 보고 때만 KIS를 씁니다.
  - 봇의 일정이 바뀌면 이 값을 같이 고치세요.
- 월초 리밸런스 때 봇은 파이썬 모델을 돌립니다(torch, CPU를 많이 씀). 그 시간에 수집기는 위 양보 시간이라 쉬고 있습니다.
- 전송에 실패하면 다음 실행 때 다시 보냅니다. PC에 보낸 지 `keep_days`일(기본 14일)이 지난 폴더는 파이에서 지웁니다.

## 설치

```bash
sudo timedatectl set-timezone Asia/Seoul        # 장 시각 기준이므로 필수
sudo apt install -y python3-pip python3-pandas cifs-utils
pip3 install --break-system-packages requests finance-datareader
mkdir -p ~/pi_collector && cd ~/pi_collector    # collector.py, config.example.json 복사
cp config.example.json config.json && chmod 600 config.json   # 키 입력
python3 collector.py once                       # 5종목 호가 1회로 점검
```

## PC로 보내기 (둘 중 하나)

**A. PC 공유 폴더 마운트 (`push_dir`, 기본)**
1. PC에서 받을 폴더를 공유합니다. 예: `C:\...\trading\rl\data\pi`
2. 파이에서 마운트합니다.

```bash
sudo mkdir -p /mnt/pc
# /etc/fstab (자격증명은 /root/.smbcred, chmod 600)
//PC이름/pi  /mnt/pc  cifs  credentials=/root/.smbcred,uid=pi,gid=pi,nofail,x-systemd.automount  0  0
```

3. `config.json`에서 `"push_dir": "/mnt/pc"`로 둡니다. 날짜 폴더가 `.partial` 이름으로 복사된 뒤 이름이 바뀌므로, PC 쪽에서 반쯤 복사된 폴더를 읽을 일이 없습니다.

**B. 명령 (`push_cmd`)**
- 예: `"push_cmd": "rsync -a {src}/ user@pc:/c/data/pi/{name}/"` (PC에 OpenSSH 서버 필요)
- `push_dir`을 비워 두면 이 명령을 씁니다.

## cron

```
40 8 * * 1-5  cd ~/pi_collector && nice -n 15 ionice -c3 python3 collector.py run  >> collect.log 2>&1
0 18 * * *    cd ~/pi_collector && nice -n 15 ionice -c3 python3 collector.py push >> collect.log 2>&1   # 전송 재시도
```

## 주의

- **API 키 호출 한도**: 수집기는 키의 한도(초당 약 1건)를 거의 다 씁니다.
  - 같은 키를 쓰는 다른 프로그램은 수집 중에 거절(EGW00201)을 받습니다. 봇은 자동으로 재시도하고 양보 시간도 있지만, 파이 전용 키가 가장 안전합니다.
  - 같은 키로 PC에서 도는 작업도 겹칩니다.
    - `rl/collect_orderbook.py`: 파이가 돌기 시작하면 중복이니 끄세요(`TradingBot-OrderbookCollect` 작업).
    - `rl/night_paper.py`: 08:59, 15:17~15:20, 15:35~에 KIS를 씁니다. 계속 돌린다면 `yield_windows`에 `["0858","0901"], ["1516","1521"], ["1535","1545"]`를 더하고, `after_close_at`을 `"1545"`로 바꾸세요.
    - `rl/swing_paper.py`: KIS를 쓰지 않으므로 상관없습니다.
- 토큰은 `.kis_token.json`에 저장합니다(권한 600). 키와 토큰은 로그에 쓰지 않습니다.
- 휴장일에도 호가 API는 마지막 값을 돌려줍니다. 그래서 09:05에 분봉으로 개장 여부를 확인합니다.
- SD카드 수명: 하루 약 수십 MB(압축 후 더 작음)이고, 보낸 뒤 14일이 지나면 지우므로 부담이 작습니다.
