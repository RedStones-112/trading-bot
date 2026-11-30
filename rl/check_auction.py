"""종가 동시호가 체결 가정 검증(2026-11-29 준비). python -m rl.check_auction [계좌원=10000000]
입력: rl/collect_orderbook.py가 모으는 rl/data/orderbook/YYYYMMDD_wide.csv(시총 상위 300, 10:00/14:00/15:04/15:21 호가)
      + 그날 종가(rl/data/marcap, 장 마감 다음 날 갱신됨 -- 아직 없는 날은 건너뜀).
확인하는 것(최고 모델 e안의 비용 가정 = 종가 단일가는 스프레드 없이 반틱 + 충격 0.1*sqrt(주문/20일 평균 거래대금)):
  1 장중 실측 반스프레드(10:00, 14:00) vs 비용 모델 추정치(max(반틱, Abdi-Ranaldo)) -- 장중 거래 비용 추정이 맞는지
  2 15:04 중간가 -> 종가 차이(2026-11-30 하루는 15:10 회차라 제외) -- 종가까지 기다리는 동안 가격이 얼마나 움직이는지(비용 아님, 참고)
  3 15:21(동시호가 중) 예상체결가 -> 종가 차이, 예상체결량 대비 내 주문 비중 -- 내 주문이 경매 가격을 움직일 만한 크기인지
판단 기준(미리 정함): 3에서 1종목 주문(계좌/20)이 예상체결금액의 중앙값 1% 미만이고, 모델이 매기는 비용이
  실측 경매 영향 추정(비중 x 예상가 대비 종가 변동)보다 작지 않으면 가정 유지. 최소 10거래일 모은 뒤 판단."""
import glob, os, sys
import numpy as np
import pandas as pd
from rl import slip as SL
from rl import swing as S

OB = "rl/data/orderbook"


def load_wide():
    fs = sorted(glob.glob(f"{OB}/2*_wide.csv"))
    if not fs:
        return pd.DataFrame()
    w = pd.concat([pd.read_csv(f, dtype={"code": str, "slot": str}).assign(date=pd.Timestamp(os.path.basename(f)[:8])) for f in fs])
    w["code"] = w.code.str.zfill(6)
    w["slot"] = w.slot.str.zfill(4)
    for c in ("askp1", "bidp1", "expected", "expected_qty"):
        w[c] = pd.to_numeric(w.get(c), errors="coerce")
    w = w[(w.askp1 > 0) & (w.bidp1 > 0)]
    w["mid"] = (w.askp1 + w.bidp1) / 2
    w["half"] = (w.askp1 - w.bidp1) / 2 / w.mid
    return w


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    acct = float(sys.argv[1]) if len(sys.argv) > 1 else 1e7
    order = acct / S.K
    w = load_wide()
    if w.empty:
        print("넓은 호가 파일 없음 -- 첫 수집은 평일 10:00 이후")
        return
    d = S.load()
    ci = SL.cost_inputs({"d": d})
    idx, cols = d["cap"].index, d["cap"].columns
    days = sorted(w.date.unique())
    have = [x for x in days if x in idx]
    print(f"호가 수집일 {len(days)}일, 종가 확보 {len(have)}일 ({', '.join(pd.Timestamp(x).strftime('%m-%d') for x in have)})"
          + ("" if len(have) == len(days) else " -- 나머지는 marcap 갱신 후 다시 실행"))
    if not have:
        return
    w = w[w.date.isin(have) & w.code.isin(cols)].copy()
    ti = idx.get_indexer(w.date)
    ni = cols.get_indexer(w.code)
    w["close"] = d["Close"].values[ti, ni]
    w["model_half"] = np.maximum(ci["halftick"][ti, ni], ci["half"][ti, ni])
    w["halftick"] = ci["halftick"][ti, ni]
    w["adv"] = ci["adv"][ti, ni]
    bp = lambda x: f"{x * 1e4:6.1f}bp"

    print("\n1) 장중 반스프레드 실측 vs 모델(10:00, 14:00)")
    a = w[w.slot.isin(["1000", "1400"])].dropna(subset=["model_half"])
    if len(a):
        r = a.half / a.model_half
        print(f"   실측 중앙 {bp(a.half.median())}, 모델 중앙 {bp(a.model_half.median())}, 실측/모델 중앙 {r.median():.2f}, "
              f"실측이 모델보다 큰 비율 {(r > 1).mean():.0%}, 순위상관 {a.half.corr(a.model_half, method='spearman'):.2f} ({len(a)}건)")

    print("\n2) 15:04 중간가 -> 종가")
    b = w[(w.slot == "1504") & (w.close > 0)]
    if len(b):
        dev = b.close / b.mid - 1
        print(f"   |차이| 중앙 {bp(dev.abs().median())}, 평균(부호) {bp(dev.mean())}, 상위10% {bp(dev.abs().quantile(0.9))} ({len(b)}건)")

    print("\n3) 15:21 동시호가 중 예상체결가/량")
    c = w[(w.slot == "1521") & (w.close > 0) & (w.expected > 0)].copy()
    if len(c):
        c["exp_dev"] = (c.close / c.expected - 1).abs()
        c["auction_krw"] = c.expected * c.expected_qty
        c["share"] = order / c.auction_krw.where(c.auction_krw > 0)
        c["model_cost"] = c.halftick + np.minimum(0.1 * np.sqrt(order / c.adv.where(c.adv > 0)), 0.05)
        c["impact_est"] = c.share * c.exp_dev  # 경매 규모 대비 내 비중만큼 마지막 가격 변동을 일으킨다는 거친 추정
        print(f"   예상가->종가 |차이| 중앙 {bp(c.exp_dev.median())}, 상위10% {bp(c.exp_dev.quantile(0.9))}")
        print(f"   예상체결금액 중앙 {c.auction_krw.median() / 1e8:,.1f}억원 | 내 주문 {order / 1e4:,.0f}만원 비중 중앙 "
              f"{c.share.median():.2%}, 1% 초과 {(c.share > 0.01).mean():.0%}, 5% 초과 {(c.share > 0.05).mean():.0%}")
        print(f"   모델 비용(반틱+충격) 중앙 {bp(c.model_cost.median())} vs 거친 경매 영향 추정 중앙 {bp(c.impact_est.median())} ({len(c)}건)")
        n = c.date.nunique()
        if n >= 10:
            ok = c.share.median() < 0.01 and c.model_cost.median() >= c.impact_est.median()
            print(f"   판단({n}거래일): {'가정 유지' if ok else '가정 재검토 필요 -- 비용 모델 상향 후 slip 재측정'}")
        else:
            print(f"   판단 보류: {n}/10거래일")
    else:
        print("   15:21 회차 데이터 없음")


if __name__ == "__main__":
    main()
