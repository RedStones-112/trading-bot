"""최고 모델(slip e안) 전진 모의검증(2026-11-29). **주문을 내지 않는다. KIS 조회도 하지 않는다(일봉만 사용).**
python -m rl.swing_paper          -- 매 거래일 아침(작업 스케줄러 08:20): 지난 거래일 정산 -> 오늘 종가 매매 계획 저장
python -m rl.swing_paper plan     -- 오늘 계획만 계산해 출력(저장 안 함)
python -m rl.swing_paper report   -- 누적 결과

규칙(rl/slip.py run(..., auction, liq, cost_rank, cheap)과 같음):
  어제 종가까지의 데이터로 300종목 점수(위험조정 h10 GBM, 기존 특성 + 회전율 + 주식수) -> 점수 순위 - 0.2 x 비용 순위.
  오늘 종가(마감 동시호가)에 보유 중 150위 밖 매도, 빈 자리(최대 20)를 상위 150 안 미보유 종목으로 채움(남은 현금 균등).
  매수 제외: 추정 왕복비용 상위 20%, 주가 2,000원 미만, (정산 때) 거래정지·당일 +29% 이상.
  비용: 수수료 0.015% 양방향 + 거래세 0.20% 매도 + 반틱 + 충격 0.1 x sqrt(주문 / 20일 평균 거래대금).
계획은 장 시작 전에 파일로 확정(전진 검증), 체결은 다음 날 아침 일봉(종가)으로 정산. 계좌 1,000만원 가상.
백테스트와 다른 점: 시드 3개 모델의 예측 평균 1개 포트폴리오, 모델은 해가 바뀌면 재학습(백테스트의 연 1회 재학습과 같음).
미리 정한 판정(60거래일 이상): 누적 > 0 그리고 같은 날들 코스피보다 샤프가 높음(= '비슷한 수익을 덜 흔들리며')."""
import glob, json, os, sys, datetime as dt
import joblib
import numpy as np
import pandas as pd
import FinanceDataReader as fdr
from sklearn.ensemble import HistGradientBoostingRegressor
from rl import swing as S
from rl import slip as SL
from rl.feat1 import groups
from rl.loop2_rounds import lab_ra
from rl.night_paper import panel

OUT = "rl/data/swing_paper"
MODEL = "rl/models/swing_paper_model.pkl"
STATE = f"{OUT}/state.json"
ACCOUNT, K, EXIT, GAP, SEEDS = 1e7, 20, 150, 12, (0, 1, 2)
FEE, TAX = SL.FEE, SL.TAX


def build(day):
    """day 전날까지 일봉 + day 자리 빈 행(비용 추정이 'day 매매에 day-1까지 정보' 형태라서)."""
    d = panel(day)
    nxt = pd.DatetimeIndex([pd.Timestamp(day)])
    for k in list(d):
        pad = pd.DataFrame(False if k == "elig" else np.nan, index=nxt, columns=d[k].columns)
        d[k] = pd.concat([d[k], pad]) if k != "elig" else pd.concat([d[k], pad]).astype(bool)
    X, cc_df, _, _ = S.features(d)
    E = {"d": d, "cc_df": cc_df}
    G = groups(E)
    X = np.concatenate([X, G["회전율"], G["주식수"]], -1)
    return d, X, cc_df, E


def model(day, d, X, E):
    if os.path.exists(MODEL):
        m = joblib.load(MODEL)
        if m["year"] == day.year and m["n_feat"] == X.shape[-1]:
            return m
    T = len(d["cap"]) - 1
    y = lab_ra(E).where(d["elig"]).rank(axis=1, pct=True).values - 0.5
    el = d["elig"].values
    tr = np.arange(250, T - GAP, 2)
    ok = el[tr] & ~np.isnan(y[tr])
    ms = []
    for sd in SEEDS:
        p = dict(max_iter=150, learning_rate=0.05, max_depth=4, min_samples_leaf=500, early_stopping=False,
                 random_state=sd, max_features=0.7)
        ms.append(HistGradientBoostingRegressor(**p).fit(X[tr][ok], y[tr][ok]))
    m = {"models": ms, "year": day.year, "n_feat": X.shape[-1], "trained_through": str(d["cap"].index[T - 1].date()),
         "trained_at": dt.datetime.now().isoformat(timespec="seconds")}
    os.makedirs(os.path.dirname(MODEL), exist_ok=True)
    joblib.dump(m, MODEL)
    print(f"모델 학습: ~{m['trained_through']} 데이터, 시드 {len(ms)}", flush=True)
    return m


def plan(day, d, X, m, state):
    """slip.run의 한 걸음 중 '오늘 종가 전'에 정할 수 있는 부분."""
    T = len(d["cap"]) - 1
    cols = d["cap"].columns
    el = d["elig"].values
    ci = SL.cost_inputs({"d": d})
    p = np.full(len(cols), -np.inf)
    mk = el[T - 1]
    p[mk] = np.mean([g.predict(X[T - 1][mk]) for g in m["models"]], 0)
    nav = state["cash"] + sum(state["pos"].values())
    krw_est = nav / K
    spread = ci["halftick"][T]
    adv = ci["adv"][T]
    imp = np.where(adv > 0, np.minimum(0.1 * np.sqrt(krw_est / np.where(adv > 0, adv, 1)), 0.05), 0.05)
    rt = np.where(mk, 2 * (spread + imp), np.nan)
    fin = np.isfinite(p)
    pr = pd.Series(np.where(fin, p, np.nan)).rank(pct=True).values
    cr = pd.Series(np.where(fin, rt, np.nan)).rank(pct=True).values
    p = np.where(fin, pr - 0.2 * np.nan_to_num(cr, nan=1.0), -np.inf)
    order = np.argsort(-p, kind="stable")
    rank = np.empty(len(cols), int)
    rank[order] = np.arange(len(cols))
    pos = cols.get_indexer(list(state["pos"]))
    sell = [str(cols[i]) for i in pos if rank[i] >= EXIT or not np.isfinite(p[i])]
    thr = np.nanpercentile(rt[np.isfinite(rt)], 80)
    ok = np.isfinite(p) & (np.nan_to_num(rt, nan=np.inf) <= thr) & (ci["px"][T] >= 2000)
    buy = [str(cols[i]) for i in order[:EXIT] if ok[i] and str(cols[i]) not in state["pos"]]
    return {"date": str(day), "made_at": dt.datetime.now().isoformat(timespec="seconds"),
            "asof": str(d["cap"].index[T - 1].date()), "model_trained_through": m["trained_through"],
            "hold_rank": {str(cols[i]): int(rank[i]) for i in pos}, "sell": sell, "buy": buy}


def settle(d, state):
    """state['last'] 다음 날부터 데이터 마지막 날까지: 보유 수익 반영 + 그날 계획 체결(종가)."""
    idx, cols = d["cap"].index[:-1], d["cap"].columns
    cc = d["ChangesRatio"].values / 100
    vol = d["Volume"].values
    ci = SL.cost_inputs({"d": d})
    for t, day in enumerate(idx):
        if day <= pd.Timestamp(state["last"]):
            continue
        before = state["cash"] + sum(state["pos"].values())
        for c in state["pos"]:
            r = cc[t, cols.get_loc(c)]
            state["pos"][c] *= 1 + (0.0 if np.isnan(r) else r)
        f = f"{OUT}/{day:%Y%m%d}_plan.json"
        log = {"date": str(day.date()), "sold": [], "bought": [], "cost_krw": 0.0, "plan": os.path.exists(f)}
        if log["plan"]:
            pl = json.load(open(f, encoding="utf-8"))
            tradable = lambda c: vol[t, cols.get_loc(c)] > 0
            for c in pl["sell"]:
                if c in state["pos"] and tradable(c):
                    v = state["pos"].pop(c)
                    sc = SL.slip_cost(ci, t, cols.get_loc(c), v, True, 1.0)
                    state["cash"] += v * (1 - sc - FEE - TAX)
                    log["cost_krw"] += v * (sc + FEE + TAX)
                    log["sold"].append(c)
            slots = K - len(state["pos"])
            if slots > 0 and state["cash"] > 1:
                cand = [c for c in pl["buy"] if c not in state["pos"] and tradable(c)
                        and np.nan_to_num(cc[t, cols.get_loc(c)]) < 0.29][:slots]
                each = state["cash"] / slots
                for c in cand:
                    sc = SL.slip_cost(ci, t, cols.get_loc(c), each, True, 1.0)
                    state["pos"][c] = each * (1 - sc - FEE)
                    log["cost_krw"] += each * (sc + FEE)
                    log["bought"].append(c)
                state["cash"] -= each * len(cand)
        after = state["cash"] + sum(state["pos"].values())
        log.update(nav=after, ret=after / before - 1, n_pos=len(state["pos"]))
        state["hist"].append(log)
        state["last"] = str(day.date())
        print(f"정산 {log['date']}: 수익 {log['ret']:+.2%}, 평가 {after:,.0f}원, 매도 {len(log['sold'])} 매수 {len(log['bought'])}"
              f"{'' if log['plan'] else ' (계획 없음 -> 보유만)'}", flush=True)


def load_state(d):
    if os.path.exists(STATE):
        return json.load(open(STATE, encoding="utf-8"))
    return {"cash": ACCOUNT, "pos": {}, "last": str(d["cap"].index[-2].date()), "hist": [],
            "started": str(dt.date.today())}


def save_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:  # 포지션 값이 numpy float32로 섞여 들어옴
        json.dump(state, f, ensure_ascii=False, indent=1, default=float)
    os.replace(tmp, STATE)


def names(codes):
    try:
        n = fdr.StockListing("KRX").set_index("Code").Name
        return {c: str(n.get(c, c)) for c in codes}
    except Exception:
        return {c: c for c in codes}


def run(save=True):
    day = dt.date.today()
    if day.weekday() >= 5:
        if save:
            print("주말")
            return
        day += dt.timedelta(days=7 - day.weekday())  # plan 점검: 다음 월요일 기준
    os.makedirs(OUT, exist_ok=True)
    d, X, cc_df, E = build(day)
    state = load_state(d)
    if save:
        settle(d, state)
    m = model(day, d, X, E)
    pl = plan(day, d, X, m, state)
    nm = names(list(state["pos"]) + pl["buy"][:K])
    slots = K - len(state["pos"]) + len([c for c in pl["sell"]])
    print(f"{day} 계획(기준 {pl['asof']}): 보유 {len(state['pos'])}, 매도 {len(pl['sell'])}"
          f" [{', '.join(nm.get(c, c) for c in pl['sell'])}], 빈 자리 최대 {slots} -> 매수 후보 앞쪽: "
          + ", ".join(nm.get(c, c) for c in pl["buy"][:min(slots, K)]), flush=True)
    if save:
        pl["names"] = nm
        json.dump(pl, open(f"{OUT}/{day:%Y%m%d}_plan.json", "w", encoding="utf-8"), ensure_ascii=False)
        save_state(state)
        report()


def report():
    if not os.path.exists(STATE):
        print("기록 없음")
        return
    st = json.load(open(STATE, encoding="utf-8"))
    h = [x for x in st["hist"] if x["plan"] or x["n_pos"]]
    if not h:
        print(f"정산된 거래일 없음(시작 {st['started']})")
        return
    s = pd.Series([x["ret"] for x in h], index=pd.to_datetime([x["date"] for x in h]))
    k = fdr.DataReader("KS11", (s.index[0] - pd.Timedelta(days=10)).date().isoformat()).Close
    kr = k.pct_change().reindex(s.index).fillna(0)
    v, kv = (1 + s).cumprod(), (1 + kr).cumprod()
    sh = lambda x: x.mean() / x.std() * np.sqrt(252) if x.std() > 0 else 0.0
    mdd = lambda x: (x / x.cummax().clip(lower=1) - 1).min()
    nav = st["cash"] + sum(st["pos"].values())
    print(f"전진 모의 {len(s)}거래일 ({s.index[0].date()}~{s.index[-1].date()}), 평가 {nav:,.0f}원, 보유 {len(st['pos'])}종목")
    print(f"  모델  누적 {v.iloc[-1] - 1:+.2%}  MDD {mdd(v):.1%}  샤프 {sh(s):.2f}  비용 합계 {sum(x['cost_krw'] for x in h):,.0f}원")
    print(f"  코스피 누적 {kv.iloc[-1] - 1:+.2%}  MDD {mdd(kv):.1%}  샤프 {sh(kr):.2f}")
    if len(s) >= 60:
        ok = v.iloc[-1] > 1 and sh(s) > sh(kr)
        print("  판정:", "통과" if ok else "불통과")
    else:
        print(f"  판정은 60거래일부터 ({len(s)}/60)")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "plan":
        run(save=False)
    elif cmd == "report":
        report()
    else:
        print(f"--- {dt.datetime.now():%Y-%m-%d %H:%M} 시작", flush=True)
        run()


if __name__ == "__main__":
    main()
