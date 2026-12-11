"""KIS 과거 1분봉 수집(주식일별분봉조회 FHKST03010230). config.json의 appkey/appsecret/mode를 읽음(키는 출력/저장 안 함).
python -m rl.collect_minute probe 005930          -- 날짜별 조회 가능 여부 확인
python -m rl.collect_minute collect 005930,000660 -- rl/data/minute/{코드}.parquet (이어받기 지원)
토큰은 rl/data/.kis_token.json(.gitignore 대상)에 캐시 -- KIS 토큰 발급은 분당 1회 제한."""
import json, os, re, sys, time
import pandas as pd
import requests

OUT = os.environ.get("MINUTE_OUT", "rl/data/minute")  # 100종목 백필은 rl/data/minute100 (2026-12-11)
TOKEN = "rl/data/.kis_token.json"
PATH = "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice"


def _strip_comments(s):
    out, i, ins = [], 0, False
    while i < len(s):
        c = s[i]
        if ins:
            out.append(c)
            if c == "\\": out.append(s[i + 1]); i += 1
            elif c == '"': ins = False
        elif c == '"': ins = True; out.append(c)
        elif s.startswith("//", i):
            while i < len(s) and s[i] != "\n": i += 1
            continue
        else: out.append(c)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


class KIS:
    def __init__(self, cfg="config.json"):
        c = json.loads(_strip_comments(open(cfg, encoding="utf-8").read()))
        self.key, self.secret = c["appkey"], c["appsecret"]
        paper = c.get("mode") == "paper"
        self.base = "https://openapivts.koreainvestment.com:29443" if paper else "https://openapi.koreainvestment.com:9443"
        self.gap = 0.55 if paper else 0.07  # 모의 초당 2건 안팎, 실전 20건
        self.last = 0.0
        self.token = self._token()

    def _token(self):
        if os.path.exists(TOKEN):
            t = json.load(open(TOKEN))
            if t.get("base") == self.base and t["exp"] > time.time() + 600:
                return t["token"]
        r = requests.post(self.base + "/oauth2/tokenP", json={"grant_type": "client_credentials",
                          "appkey": self.key, "appsecret": self.secret}, timeout=30)
        r.raise_for_status()
        j = r.json()
        os.makedirs(os.path.dirname(TOKEN), exist_ok=True)
        json.dump({"base": self.base, "token": j["access_token"], "exp": time.time() + int(j.get("expires_in", 86400))},
                  open(TOKEN, "w"))
        return j["access_token"]

    def get(self, path, tr, params):
        for attempt in range(10):
            w = self.gap - (time.time() - self.last)
            if w > 0: time.sleep(w)
            self.last = time.time()
            r = requests.get(self.base + path, params=params, timeout=30, headers={
                "authorization": f"Bearer {self.token}", "appkey": self.key, "appsecret": self.secret,
                "tr_id": tr, "custtype": "P", "content-type": "application/json; charset=utf-8"})
            if r.status_code == 200:
                j = r.json()
                if j.get("rt_cd") == "0": return j
                if "EGW00201" not in str(j) and "OPSQ0008" not in str(j): raise RuntimeError(f"{j.get('msg_cd')} {j.get('msg1')}")
            elif "OPSQ0008" not in r.text and "EGW00201" not in r.text and "EGW00215" not in r.text:
                raise RuntimeError(f"HTTP {r.status_code} {r.text[:200]}")
            time.sleep(1.5 * (attempt + 1))
        raise RuntimeError("rate limit 재시도 초과")

    def minute_day(self, code, day):
        """day 'YYYYMMDD'의 1분봉 전부(09:00~15:30), 오래된 순. 데이터 없으면 빈 DataFrame."""
        rows, hour = [], "153000"
        for _ in range(6):
            j = self.get(PATH, "FHKST03010230", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code,
                         "FID_INPUT_HOUR_1": hour, "FID_INPUT_DATE_1": day, "FID_PW_DATA_INCU_YN": "N",
                         "FID_FAKE_TICK_INCU_YN": ""})
            o = [x for x in j.get("output2") or [] if x.get("stck_bsop_date") == day and x.get("stck_cntg_hour")]
            if not o: break
            rows += o
            first = min(x["stck_cntg_hour"] for x in o)
            if first <= "090000": break
            t = pd.to_datetime(day + first, format="%Y%m%d%H%M%S") - pd.Timedelta(minutes=1)
            hour = t.strftime("%H%M%S")
        if not rows: return pd.DataFrame()
        d = pd.DataFrame(rows).drop_duplicates("stck_cntg_hour")
        df = pd.DataFrame({
            "time": pd.to_datetime(d.stck_bsop_date + d.stck_cntg_hour, format="%Y%m%d%H%M%S"),
            "open": d.stck_oprc.astype(float), "high": d.stck_hgpr.astype(float),
            "low": d.stck_lwpr.astype(float), "close": d.stck_prpr.astype(float),
            "volume": d.cntg_vol.astype(float)})
        return df.sort_values("time").reset_index(drop=True)


def trading_days(start, end):
    """marcap 일별 파일의 날짜(실제 거래일)."""
    ds = []
    for y in range(int(start[:4]), int(end[:4]) + 1):
        p = f"rl/data/marcap/marcap-{y}.parquet"
        if os.path.exists(p):
            ds += list(pd.read_parquet(p, columns=["Date"]).Date.drop_duplicates())
    ds = sorted(d for d in ds if pd.Timestamp(start) <= d <= pd.Timestamp(end))
    return [d.strftime("%Y%m%d") for d in ds]


def _save(parts, p):
    """다 쓴 뒤에만 교체 -- 시간창 끝(timeout)에 중간에 끊겨도 parquet가 깨지지 않게."""
    tmp = p + ".tmp"
    pd.concat(parts).drop_duplicates("time").sort_values("time").to_parquet(tmp, index=False)
    os.replace(tmp, p)


def collect(codes, start, end):
    k = KIS()
    os.makedirs(OUT, exist_ok=True)
    days = trading_days(start, end)
    for code in codes:
        p = f"{OUT}/{code}.parquet"
        have = pd.read_parquet(p) if os.path.exists(p) else pd.DataFrame()
        done = set(have.time.dt.strftime("%Y%m%d")) if len(have) else set()
        empty = 0
        parts = [have] if len(have) else []
        todo = [d for d in reversed(days) if d not in done]  # 최근부터 -- 보존기간 끝에서 연속 공백이면 중단
        t0 = time.time()
        for i, d in enumerate(todo):
            df = k.minute_day(code, d)
            if len(df):
                parts.append(df); empty = 0
            else:
                empty += 1
                if empty >= 5: print(f"  {code} {d} 이전 데이터 없음 -- 중단", flush=True); break
            if (i + 1) % 20 == 0:
                _save(parts, p)
                print(f"  {code} {i+1}/{len(todo)} ({d}) {time.time()-t0:.0f}s", flush=True)
        if parts:
            _save(parts, p)
        n = len(pd.read_parquet(p)) if os.path.exists(p) else 0
        print(f"{code}: {n}봉 저장", flush=True)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    cmd, arg = sys.argv[1], sys.argv[2]
    if cmd == "probe":
        k = KIS()
        for d in sys.argv[3:] or ["20261124", "20260601", "20251201", "20251125", "20251103", "20250602"]:
            df = k.minute_day(arg, d)
            print(d, len(df), "" if df.empty else f"{df.time.iloc[0]} ~ {df.time.iloc[-1]} close {df.close.iloc[-1]}")
    else:
        start = sys.argv[3] if len(sys.argv) > 3 else "2025-11-25"
        end = sys.argv[4] if len(sys.argv) > 4 else "2026-11-25"
        codes = open(arg[1:]).read().split() if arg.startswith("@") else arg.split(",")  # @파일 = 공백/줄바꿈 구분 코드 목록
        collect(codes, start, end)


if __name__ == "__main__":
    main()
