"""시총 상위 N(기본 500) 종목 장중 데이터 수집기 -- 라즈베리파이용 단독 실행 프로그램(2026-11-29).
조회 전용(KIS 시세 API + FinanceDataReader), 주문 없음. 하루치를 data/YYYYMMDD/에 모은 뒤 장 마감 후 PC로 보냄.

  python3 collector.py run        -- 하루 일정 전체(cron 평일 08:40 실행용). 휴장일이면 09:05 확인 후 정리하고 종료
  python3 collector.py once       -- 시간 무관 호가 1회만(5종목, 점검용)
  python3 collector.py after      -- 장 마감 후 작업만 다시(분봉/투자자/일봉 목록 + 전송)
  python3 collector.py push       -- 아직 안 보낸 날짜 폴더 전송만

하루에 모으는 것(종목 = 아침 기준 시총 상위 N, KOSPI/KOSDAQ 보통주, ETF/스팩 등 제외):
  book.csv     정해진 시각(config book_slots)마다 10단계 호가 + 예상체결가/량 (08:50 회차 = 시가 동시호가, 15:21 = 종가 동시호가)
  minute.csv   장 마감 후 그날 1분봉 전부(09:00~15:30)
  investor.csv 장 마감 후 종목별 투자자(개인/외국인/기관) 순매수 최근 30일(같은 날 중복은 PC에서 제거)
  listing.csv  장 마감 후 전 종목 일봉 스냅샷(FDR: 시고저종, 거래량/대금, 시총, 주식수)
  universe.csv 그날 대상 종목
키/토큰은 화면·로그에 쓰지 않는다.

같은 파이에서 트레이딩 봇과 같이 도는 전제(가볍게, 봇 우선):
  - 하루 종일 떠 있는 본 프로세스는 requests만 씀(약 20~30MB). pandas/FDR가 필요한 종목 목록·일봉 스냅샷은
    잠깐 뜨는 하위 프로세스(`universe`, `listing`)에서 처리하고 끝나면 메모리 반환.
  - 시작하면 nice 15 + ionice idle(리눅스)로 스스로 우선순위를 낮춤 -- 봇과 겹치면 봇이 CPU/디스크를 먼저 씀.
  - HTTPS 연결 재사용(세션) -- 호출마다 TLS 핸드셰이크를 하지 않아 CPU 대부분을 아낌.
  - yield_windows(기본 09:00~09:30 봇 월초 리밸런스, 15:19~15:21 봇 장마감 보고)에는 KIS 호출을 멈춤 -- 호출 한도 양보.
  - 대부분의 시간은 sleep(대기 중 CPU 거의 0)."""
import csv, datetime as dt, gzip, json, os, re, shutil, subprocess, sys, time
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.environ.get("PI_COLLECTOR_CONFIG", os.path.join(HERE, "config.json")), encoding="utf-8-sig"))
DATA = os.path.expanduser(CFG.get("data_dir") or os.path.join(HERE, "data"))
TOKEN = os.path.expanduser(CFG.get("token_file") or os.path.join(HERE, ".kis_token.json"))
QUOTE = "/uapi/domestic-stock/v1/quotations/"
BOOK = [f"{k}{i}" for k in ("askp", "bidp", "askp_rsqn", "bidp_rsqn") for i in range(1, 11)]
BOOK_HEAD = ["time", "slot", "code", "price", "acml_vol"] + BOOK + ["expected", "expected_qty", "total_ask", "total_bid"]
MIN_HEAD = ["code", "time", "open", "high", "low", "close", "volume"]
INV = ["stck_bsop_date", "prsn_ntby_qty", "frgn_ntby_qty", "orgn_ntby_qty", "prsn_ntby_tr_pbmn", "frgn_ntby_tr_pbmn", "orgn_ntby_tr_pbmn"]
EXCLUDE = re.compile(r"스팩|레버리지|인버스|ETN|ETF|KODEX|TIGER|KBSTAR|ARIRANG|선물|2X|3X")


def log(*a):
    print(f"{dt.datetime.now():%H:%M:%S}", *a, flush=True)


def hm():
    return dt.datetime.now().strftime("%H%M")


YIELD = [tuple(w) for w in CFG.get("yield_windows", [["0900", "0930"], ["1519", "1521"]])]


def yield_to_bot():
    """봇이 KIS를 쓰는 시간대면 끝날 때까지 대기."""
    while any(a <= hm() < b for a, b in YIELD):
        time.sleep(10)


def low_priority():
    if hasattr(os, "nice"):
        try:
            os.nice(int(CFG.get("nice", 15)))
            subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], check=False, capture_output=True)
        except Exception:
            pass


class KIS:
    def __init__(self):
        c = CFG
        if CFG.get("kis_config"):  # 키를 다른 JSON(// 주석 허용)에서 읽기 -- 예: PC의 봇 config.json
            txt = open(CFG["kis_config"], encoding="utf-8-sig").read()
            txt = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*', lambda m: m.group(1) or "", txt)
            c = json.loads(re.sub(r",(\s*[}\]])", r"\1", txt))
        self.key, self.secret = c["appkey"], c["appsecret"]
        self.base = ("https://openapivts.koreainvestment.com:29443" if c.get("mode", "paper") == "paper"
                     else "https://openapi.koreainvestment.com:9443")
        self.gap = float(CFG.get("gap_sec", 1.0))
        self.last = 0.0
        self.s = requests.Session()  # 연결 재사용
        # KIS 서버가 연결을 자주 끊어 재연결이 잦음 -- 재연결마다 인증서 묶음을 다시 읽으면 호출당 CPU ~200ms(PC 기준)라
        # 인증서를 한 번 읽은 SSL 컨텍스트를 계속 씀(재연결 비용 ~10ms).
        import ssl
        from requests.adapters import HTTPAdapter
        ctx = ssl.create_default_context(cafile=requests.certs.where())

        class _Adapter(HTTPAdapter):
            def init_poolmanager(self, *a, **kw):
                kw["ssl_context"] = ctx
                return super().init_poolmanager(*a, **kw)

            def cert_verify(self, conn, url, verify, cert):
                super().cert_verify(conn, url, verify, cert)
                conn.ca_certs = conn.ca_cert_dir = None  # 검증은 ctx(인증서 로드됨, CERT_REQUIRED)가 함

        self.s.mount("https://", _Adapter())
        self.token = self._token()
        self.s.headers.update({"authorization": f"Bearer {self.token}", "appkey": self.key, "appsecret": self.secret,
                               "custtype": "P", "content-type": "application/json; charset=utf-8"})

    def _token(self):
        if os.path.exists(TOKEN):
            t = json.load(open(TOKEN))
            if t.get("base") == self.base and t["exp"] > time.time() + 600:
                return t["token"]
        r = requests.post(self.base + "/oauth2/tokenP", json={"grant_type": "client_credentials",
                          "appkey": self.key, "appsecret": self.secret}, timeout=30)
        r.raise_for_status()
        j = r.json()
        json.dump({"base": self.base, "token": j["access_token"], "exp": time.time() + int(j.get("expires_in", 86400))},
                  open(TOKEN, "w"))
        os.chmod(TOKEN, 0o600)
        return j["access_token"]

    def get(self, path, tr, params):
        for attempt in range(8):
            yield_to_bot()
            w = self.gap - (time.time() - self.last)
            if w > 0:
                time.sleep(w)
            self.last = time.time()
            try:
                r = self.s.get(self.base + QUOTE + path, params=params, timeout=20, headers={"tr_id": tr})
            except requests.RequestException:
                time.sleep(3 * (attempt + 1))
                continue
            busy = any(x in r.text for x in ("EGW00201", "OPSQ0008", "EGW00215"))
            if r.status_code == 200 and not busy:
                j = r.json()
                if j.get("rt_cd") == "0":
                    return j
                raise RuntimeError(f"{j.get('msg_cd')} {j.get('msg1')}")
            if not busy and r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code} {r.text[:150]}")
            time.sleep(1.5 * (attempt + 1))
        raise RuntimeError("호출 한도 재시도 초과")


# ---------- 파일 ----------
def day_dir(day):
    p = os.path.join(DATA, day.strftime("%Y%m%d"))
    os.makedirs(p, exist_ok=True)
    return p


def append(path, head, rows):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(head)
        w.writerows(rows)


# ---------- 대상 종목 ----------
def child(cmd):
    """pandas/FDR 작업은 잠깐 뜨는 하위 프로세스에서(끝나면 메모리 반환)."""
    r = subprocess.run([sys.executable, os.path.abspath(__file__), cmd], timeout=900)
    return r.returncode == 0


def universe(day):
    path = os.path.join(day_dir(day), "universe.csv")
    if not os.path.exists(path):
        child("universe")
    return [r["code"] for r in csv.DictReader(open(path, encoding="utf-8"))]


def make_universe(day):
    path = os.path.join(day_dir(day), "universe.csv")
    n = int(CFG.get("top_n", 500))
    try:
        import FinanceDataReader as fdr
        s = fdr.StockListing("KRX")
        s = s[s.Market.isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"]) & s.Code.str.fullmatch(r"\d{5}0")
              & ~s.Name.str.contains(EXCLUDE)].nlargest(n, "Marcap")
        rows = list(zip(s.Code, s.Name, s.Market, s.Marcap))
    except Exception as e:  # 실패하면 가장 최근 날의 목록 재사용
        log("FDR 목록 실패, 이전 목록 사용:", str(e)[:100])
        prev = sorted(x for x in os.listdir(DATA) if os.path.exists(os.path.join(DATA, x, "universe.csv")) and x < day.strftime("%Y%m%d"))
        if not prev:
            raise
        rows = [tuple(r.values()) for r in csv.DictReader(open(os.path.join(DATA, prev[-1], "universe.csv"), encoding="utf-8"))]
    append(path, ["code", "name", "market", "marcap"], rows)


def make_listing(day):
    import FinanceDataReader as fdr
    fdr.StockListing("KRX").to_csv(os.path.join(day_dir(day), "listing.csv"), index=False, encoding="utf-8")


# ---------- 수집 ----------
def book_sweep(k, day, slot, codes, stop):
    path, ok = os.path.join(day_dir(day), "book.csv"), 0
    rows = []
    for code in codes:
        if hm() >= stop:
            log(f"book {slot}: {stop} 도달, {ok}/{len(codes)}에서 중단")
            break
        try:
            j = k.get("inquire-asking-price-exp-ccn", "FHKST01010200", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
            b, e = j["output1"], j["output2"]
            rows.append([dt.datetime.now().isoformat(timespec="seconds"), slot, code, e.get("stck_prpr", ""), b.get("acml_vol", "")]
                        + [b.get(c, "") for c in BOOK] + [e.get("antc_cnpr", ""), e.get("antc_vol", ""),
                                                          b.get("total_askp_rsqn", ""), b.get("total_bidp_rsqn", "")])
            ok += 1
        except Exception as ex:
            log(code, "book ERR", str(ex)[:100])
        if len(rows) >= 50:
            append(path, BOOK_HEAD, rows); rows = []
    append(path, BOOK_HEAD, rows)
    log(f"book {slot}: {ok}/{len(codes)}")


def minute_day(k, code, ds):
    out, hour = [], "153000"
    for _ in range(6):
        j = k.get("inquire-time-dailychartprice", "FHKST03010230", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code,
                  "FID_INPUT_HOUR_1": hour, "FID_INPUT_DATE_1": ds, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""})
        o = [x for x in j.get("output2") or [] if x.get("stck_bsop_date") == ds and x.get("stck_cntg_hour")]
        if not o:
            break
        out += o
        first = min(x["stck_cntg_hour"] for x in o)
        if first <= "090000":
            break
        t = dt.datetime.strptime(ds + first, "%Y%m%d%H%M%S") - dt.timedelta(minutes=1)
        hour = t.strftime("%H%M%S")
    seen, rows = set(), []
    for x in sorted(out, key=lambda x: x["stck_cntg_hour"]):
        if x["stck_cntg_hour"] not in seen:
            seen.add(x["stck_cntg_hour"])
            rows.append([code, x["stck_cntg_hour"], x["stck_oprc"], x["stck_hgpr"], x["stck_lwpr"], x["stck_prpr"], x["cntg_vol"]])
    return rows


def is_open(k, day):
    """오늘 1분봉이 있으면 개장일."""
    return len(minute_day(k, "005930", day.strftime("%Y%m%d"))) > 0


def after_close(k, day, codes):
    d, ds = day_dir(day), day.strftime("%Y%m%d")
    done_min = set()
    mp = os.path.join(d, "minute.csv")
    if os.path.exists(mp):
        done_min = {r["code"] for r in csv.DictReader(open(mp, encoding="utf-8"))}
    t0 = time.time()
    for i, code in enumerate(c for c in codes if c not in done_min):
        try:
            append(mp, MIN_HEAD, minute_day(k, code, ds))
        except Exception as e:
            log(code, "minute ERR", str(e)[:100])
        if (i + 1) % 100 == 0:
            log(f"minute {i + 1}종목 {time.time() - t0:.0f}s")
    ip = os.path.join(d, "investor.csv")
    if not os.path.exists(ip):
        rows = []
        for code in codes:
            try:
                o = k.get("inquire-investor", "FHKST01010900", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})["output"]
                rows += [[code] + [x.get(c, "") for c in INV] for x in o if x.get("frgn_ntby_qty")]
            except Exception as e:
                log(code, "investor ERR", str(e)[:100])
        append(ip, ["code"] + INV, rows)
        log(f"investor {len(rows)}행")
    if not os.path.exists(os.path.join(d, "listing.csv")):
        log("listing", "저장" if child("listing") else "실패")


def finish(day):
    """CSV -> gzip, 완료 표시."""
    d = day_dir(day)
    for f in os.listdir(d):
        if f.endswith(".csv"):
            with open(os.path.join(d, f), "rb") as a, gzip.open(os.path.join(d, f + ".gz"), "wb", compresslevel=6) as b:
                shutil.copyfileobj(a, b)
            os.remove(os.path.join(d, f))
    open(os.path.join(d, ".complete"), "w").close()


def push():
    """완료됐고 아직 안 보낸 날짜 폴더를 PC로. 성공하면 .pushed, keep_days 지난 보낸 폴더는 삭제."""
    if not os.path.isdir(DATA):
        return
    dest, cmd = CFG.get("push_dir"), CFG.get("push_cmd")
    for name in sorted(os.listdir(DATA)):
        src = os.path.join(DATA, name)
        if not os.path.exists(os.path.join(src, ".complete")) or os.path.exists(os.path.join(src, ".pushed")):
            continue
        try:
            if dest:
                tmp = os.path.join(dest, name + ".partial")
                shutil.rmtree(tmp, ignore_errors=True)
                shutil.copytree(src, tmp)
                shutil.rmtree(os.path.join(dest, name), ignore_errors=True)
                os.rename(tmp, os.path.join(dest, name))
            elif cmd:
                subprocess.run(cmd.format(src=src, name=name), shell=True, check=True, timeout=3600)
            else:
                log("push_dir/push_cmd 설정 없음 -- 전송 생략")
                return
            open(os.path.join(src, ".pushed"), "w").close()
            log("전송 완료", name)
        except Exception as e:
            log("전송 실패(다음 실행에서 재시도)", name, str(e)[:150])
            return
    keep = int(CFG.get("keep_days", 14))
    cut = (dt.date.today() - dt.timedelta(days=keep)).strftime("%Y%m%d")
    for name in os.listdir(DATA):
        src = os.path.join(DATA, name)
        if name < cut and os.path.exists(os.path.join(src, ".pushed")):
            shutil.rmtree(src, ignore_errors=True)


def wait_until(h):
    while hm() < h:
        time.sleep(15)


def run():
    day = dt.date.today()
    if day.weekday() >= 5:
        log("주말"); push(); return
    k = KIS()
    codes = universe(day)
    log(f"대상 {len(codes)}종목")
    slots = CFG.get("book_slots", {"0850": "0859", "1000": "1045", "1100": "1145", "1300": "1345",
                                   "1400": "1445", "1510": "1519", "1521": "1529"})
    checked = False
    for slot, stop in sorted(slots.items()):
        if hm() >= stop:
            continue
        if not checked and slot >= "0905":
            wait_until("0905")
            if not is_open(k, day):
                log("휴장일 -- 오늘 폴더 삭제"); shutil.rmtree(day_dir(day), ignore_errors=True); push(); return
            checked = True
        wait_until(slot)
        book_sweep(k, day, slot, codes, stop)
    if not checked:
        if not is_open(k, day):
            log("휴장일 -- 오늘 폴더 삭제"); shutil.rmtree(day_dir(day), ignore_errors=True); push(); return
    wait_until(CFG.get("after_close_at", "1540"))
    after_close(k, day, codes)
    finish(day)
    push()
    log("끝")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    os.makedirs(DATA, exist_ok=True)
    day = dt.date.today()
    if cmd == "universe":
        make_universe(day); return
    if cmd == "listing":
        make_listing(day); return
    low_priority()
    if cmd == "once":
        k = KIS()
        book_sweep(k, day, "once", universe(day)[:5], "2400")
        log("저장:", os.path.join(day_dir(day), "book.csv"))
    elif cmd == "after":
        k = KIS()
        after_close(k, day, universe(day)); finish(day); push()
    elif cmd == "push":
        push()
    else:
        log("--- 시작")
        run()


if __name__ == "__main__":
    main()
