"""카카오톡 알림 보낼함(2026-12-05) -- 파이는 메시지를 파일로 쌓아 두고, PC가 켜져 있을 때 가져가서 PC의 kakao_bridge로 보냄.

파이 쪽(봇/실행기):
    from rl.live.kakao_outbox import enqueue; enqueue("메시지")        # ~/kakao_outbox/<시각>_<번호>.txt
    python -m rl.live.kakao_outbox enqueue --file msg.txt
PC 쪽(작업 TradingBot-KakaoRelay가 몇 분마다):
    python -m rl.live.kakao_outbox relay [--host 172.30.1.11]
    -> ssh로 파이 보낼함 목록 -> 오래된 것부터 kakao_bridge /send -> 성공한 것만 파이에서 삭제. 실패하면 거기서 멈춤(순서 유지).

브리지를 LAN에 열지 않는 이유: kakao_bridge는 인증이 없어 LAN에 열면 누구나 내 카톡으로 보낼 수 있음.
PC가 꺼져 있던 동안의 메시지는 파이에 남아 있다가 PC가 켜지면 순서대로 나감(10분 넘게 늦으면 작성 시각 표시)."""
import argparse, datetime as dt, os, subprocess, sys

OUTBOX = os.path.expanduser(os.environ.get("KAKAO_OUTBOX", "~/kakao_outbox"))
HOST, USER = "172.30.1.11", "trader"
REMOTE = "kakao_outbox"  # 파이 홈 기준
KEY = os.path.expanduser("~/.ssh/id_ed25519_pi")


def enqueue(msg):
    msg = (msg or "").strip()
    if not msg:
        return None
    os.makedirs(OUTBOX, exist_ok=True)
    now = dt.datetime.now()
    seq = len(os.listdir(OUTBOX))
    name = f"{now:%Y%m%d_%H%M%S}_{os.getpid()}_{seq:03d}.txt"
    tmp = os.path.join(OUTBOX, "." + name)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(msg)
    os.replace(tmp, os.path.join(OUTBOX, name))  # 다 쓴 뒤에만 보이게(중계가 반쯤 쓴 파일을 읽지 않음)
    return name


def _ssh(host, cmd, data=None):
    args = ["ssh", "-i", KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new", f"{USER}@{host}", cmd]
    try:
        return subprocess.run(args, input=data, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:  # 연결이 멈춤(2026-12-05 한 번 발생) -- 실패로 보고 다음 주기에 재시도
        return subprocess.CompletedProcess(args, 255, b"", b"timeout")


def relay(host):
    from rl.live.kr_rl import bridge_send
    r = _ssh(host, f"ls -1 {REMOTE} 2>/dev/null | grep -v '^\\.' ; true")
    if r.returncode != 0:
        print(f"{dt.datetime.now():%F %T} 파이 연결 실패({r.returncode}) -- 다음에 재시도", flush=True)
        return 1
    names = sorted(n for n in r.stdout.decode().split() if n.endswith(".txt"))
    for n in names:
        c = _ssh(host, f"cat {REMOTE}/{n}")
        if c.returncode != 0:
            print(f"{dt.datetime.now():%F %T} {n} 읽기 실패 -- 중단", flush=True)
            return 1
        msg = c.stdout.decode("utf-8").strip()
        try:
            made = dt.datetime.strptime(n[:15], "%Y%m%d_%H%M%S")
            if dt.datetime.now() - made > dt.timedelta(minutes=10):
                msg += f"\n(지연 전송 -- 작성 {made:%m-%d %H:%M})"
        except ValueError:
            pass
        if not bridge_send(msg):
            print(f"{dt.datetime.now():%F %T} {n} 전송 실패 -- 남겨두고 중단", flush=True)
            return 1
        _ssh(host, f"rm -f {REMOTE}/{n}")
        print(f"{dt.datetime.now():%F %T} {n} 전송", flush=True)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["enqueue", "relay"])
    ap.add_argument("--file")
    ap.add_argument("--host", default=HOST)
    a = ap.parse_args()
    if a.cmd == "enqueue":
        print(enqueue(open(a.file, encoding="utf-8").read()))
    else:
        sys.exit(relay(a.host))
