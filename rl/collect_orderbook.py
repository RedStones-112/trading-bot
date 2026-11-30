"""호가 잔량·체결강도 실시간 수집(과거치 조회 불가라 앞으로 모음). 조회 전용, 주문 없음.
python -m rl.collect_orderbook          -- 장중(09:00~15:30) 1분마다 수집, 끝나면 투자자별 순매수 저장 후 종료
python -m rl.collect_orderbook --once   -- 한 바퀴만(시간 무관, 점검용)
넓은 수집(2026-11-29 추가): 10:00, 14:00, 15:04, 15:21에 시총 상위 300 전 종목 호가 1회(YYYYMMDD_wide.csv) --
일봉 기반 스프레드 추정(rl/slip.py) 검증 + 15:04 중간가 대비 종가(마감 동시호가) 차이 + 동시호가 중 예상체결가/량 측정용.
15:04 회차는 15:16에 끊어 15:17 night_paper 조회와 겹치지 않게 함(11-30은 15:10 시작이라 133/300에서 끊겨 12-01부터 15:04로 당김). 분석: python -m rl.check_auction.
저장: rl/data/orderbook/YYYYMMDD.csv, YYYYMMDD_wide.csv, investor.csv"""
import argparse, csv, datetime as dt, os, sys, time
from rl.collect_minute import KIS

OUT = "rl/data/orderbook"
CODES = ["069500", "114800", "229200", "251340", "005930", "000660", "0193L0", "0197X0"]
QUOTE = "/uapi/domestic-stock/v1/quotations/"
BOOK = [f"{k}{i}" for k in ("askp", "bidp", "askp_rsqn", "bidp_rsqn") for i in range(1, 11)]
HEAD = ["time", "code", "price", "strength"] + BOOK
INV = ["stck_bsop_date", "prsn_ntby_qty", "frgn_ntby_qty", "orgn_ntby_qty"]


def snapshot(k, code):
    p = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}
    book = k.get(QUOTE + "inquire-asking-price-exp-ccn", "FHKST01010200", p)["output1"]
    last = k.get(QUOTE + "inquire-ccnl", "FHKST01010300", p)["output"][0]  # 최근 체결, tday_rltv=체결강도
    return [dt.datetime.now().isoformat(timespec="seconds"), code, last["stck_prpr"], last["tday_rltv"]] + [book[c] for c in BOOK]


def append(path, head, rows):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new: w.writerow(head)
        w.writerows(rows)


def sweep(k, path):
    ok = 0
    for code in CODES:
        try:
            append(path, HEAD, [snapshot(k, code)]); ok += 1
        except Exception as e:  # 한 건 실패로 수집이 멈추지 않게
            print(code, "ERR", str(e)[:120], flush=True)
    return ok


WIDE_AT = ("1000", "1400", "1504", "1521")  # 1521 = 마감 동시호가 중(예상체결가/량 = 내 주문이 끼어들 경매의 크기)
WIDE_HEAD = ["time", "slot", "code"] + BOOK + ["expected", "expected_qty"]
WIDE_STOP = {"1504": "1516", "1521": "1529"}  # 1504: night_paper 15:17 조회에 한도 양보, 1521: 장 마감 전 종료


def universe(n=300):
    import glob
    import pandas as pd
    from rl.collect_kr_cap import EXCLUDE
    m = pd.read_parquet(sorted(glob.glob("rl/data/marcap/marcap-*.parquet"))[-1], columns=["Date", "Code", "Name", "Market", "Marcap"])
    m = m[m.Date == m.Date.max()]
    m = m[m.Market.isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"]) & m.Code.str.fullmatch(r"\d{5}0") & ~m.Name.str.contains(EXCLUDE)]
    return list(m.nlargest(n, "Marcap").Code)


def wide(k, path, slot, codes):
    ok = 0
    for code in codes:
        try:
            j = k.get(QUOTE + "inquire-asking-price-exp-ccn", "FHKST01010200", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
            b = j["output1"]
            append(path, WIDE_HEAD, [[dt.datetime.now().isoformat(timespec="seconds"), slot, code] + [b[c] for c in BOOK]
                                     + [j["output2"].get("antc_cnpr", ""), j["output2"].get("antc_vol", "")]]); ok += 1
        except Exception as e:
            print(code, "wide ERR", str(e)[:120], flush=True)
        if slot in WIDE_STOP and dt.datetime.now().strftime("%H%M") >= WIDE_STOP[slot]:
            break
    print(f"{dt.datetime.now():%H:%M} wide {slot} {ok}/{len(codes)}", flush=True)


def investors(k):
    path = f"{OUT}/investor.csv"
    have = set()
    if os.path.exists(path):
        have = {(r["code"], r["stck_bsop_date"]) for r in csv.DictReader(open(path, encoding="utf-8"))}
    for code in ("005930", "000660"):
        try:
            o = k.get(QUOTE + "inquire-investor", "FHKST01010900",
                      {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})["output"]
            append(path, ["code"] + INV, [[code] + [x[c] for c in INV] for x in o
                                          if (code, x["stck_bsop_date"]) not in have and x["frgn_ntby_qty"]])
        except Exception as e:
            print(code, "investor ERR", str(e)[:120])


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    now = dt.datetime.now()
    if not a.once and (now.weekday() >= 5 or now.strftime("%H%M") >= "1530"):
        print("장 시간이 아님"); return
    k = KIS()
    k.gap = max(k.gap, 1.0)  # 모의 봇과 같은 키의 호출 한도를 나눠 쓰므로 느리게
    path = f"{OUT}/{now:%Y%m%d}{'_once' if a.once else ''}.csv"
    if a.once:
        print("저장", sweep(k, path), "/", len(CODES)); investors(k); return
    codes, done = universe(), set()
    print(f"넓은 수집 대상 {len(codes)}종목", flush=True)
    while dt.datetime.now().strftime("%H%M") < "1530":
        if dt.datetime.now().strftime("%H%M") < "0900": time.sleep(20); continue
        # 휴장일에도 마지막 호가가 반환되므로 학습 때 값이 안 변하는 날은 제외할 것
        hm = dt.datetime.now().strftime("%H%M")
        slot = next((x for x in WIDE_AT if x <= hm < f"{int(x[:2]):02d}{int(x[2:]) + 5:02d}" and x not in done), None)
        if slot:
            done.add(slot); wide(k, f"{OUT}/{now:%Y%m%d}_wide.csv", slot, codes); continue
        t0 = time.time()
        sweep(k, path)
        time.sleep(max(0, 60 - (time.time() - t0)))  # 1분에 한 바퀴
    investors(k)


if __name__ == "__main__":
    main()
