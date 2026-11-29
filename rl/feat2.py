"""입력 특성 추가 시험 2단계 -- DART(2026-11-29). python -m rl.feat2  (먼저 python -m rl.collect_dart rl/data/dart/codes.csv)
기준 = loop2_best.json(feat1 '업종 제외' = 기존 + 회전율 + 주식수). 묶음 1회 + 하위그룹 ablation(실적/이벤트), 탐색 없음.
룩어헤드 방지: 모든 공시는 접수일 '다음 거래일'부터 사용(재무는 API가 주는 최신 접수번호 날짜 = 정정 시 더 늦은 날짜라 보수적).
  실적: 매출·영업이익 전년동기 대비(횡단면 순위), 영업이익 적자전환 플래그, 공시 후 경과 거래일/250. 다음 보고서까지 유지(최대 130일).
  이벤트: 자사주 취득 / 자사주 처분 / 유상증자 / CB·BW 발행 / 무상증자 결정의 최근 5·20·60거래일 내 발생(0/1). 정정·철회 제외.
KRX(수급/공매도) 그룹은 로그인 실패로 미진행."""
import json, sys
import numpy as np
import pandas as pd
from rl import loop as L
from rl import loop2 as M
from rl.loop2_rounds import lab_ra, preds
from rl.feat1 import groups

D = "rl/data/dart"
EVENTS = {"자사주취득": ("자기주식취득",), "자사주처분": ("자기주식처분",), "유상증자": ("유상증자결정",),
          "CB·BW": ("전환사채권발행결정", "신주인수권부사채권발행결정"), "무상증자": ("무상증자결정",)}


def next_day(dates, d):
    """d(접수일) 다음 거래일의 인덱스 위치."""
    return dates.searchsorted(pd.Timestamp(d), side="right")


def num(s):
    s = s.astype(str).str.replace(",", "").str.strip()
    return pd.to_numeric(s.where(~s.isin(["", "-", "nan", "None"])), errors="coerce")


def earnings(E, cmap):
    dates, cols = E["dates"], E["d"]["cap"].columns
    f = pd.read_parquet(f"{D}/fin.parquet")
    f["acct"] = np.where(f.account_nm == "영업이익", "op", "rev")
    f["th"], f["fr"] = num(f.thstrm_amount), num(f.frmtrm_amount)
    f["cfs"] = f.fs_div == "CFS"
    f = f.sort_values("cfs").drop_duplicates(["corp_code", "bsns_year", "reprt_code", "acct"], keep="last")  # 연결 우선
    w = f.pivot_table(index=["corp_code", "bsns_year", "reprt_code"], columns="acct", values=["th", "fr"], aggfunc="first")
    w.columns = [f"{a}_{b}" for a, b in w.columns]
    rno = f.groupby(["corp_code", "bsns_year", "reprt_code"]).rcept_no.max()
    w = w.join(rno).reset_index()
    w["pos"] = [next_day(dates, r[:8]) for r in w.rcept_no]
    w["period"] = w.bsns_year.astype(int) * 10 + w.reprt_code.map({"11013": 1, "11012": 2, "11014": 3, "11011": 4})
    w = w.sort_values(["pos", "period"])
    inv = {v: k for k, v in cmap.items()}
    T, N = len(dates), len(cols)
    ci = {c: i for i, c in enumerate(cols)}
    out = {k: np.full((T, N), np.nan) for k in ("rev_yoy", "op_yoy", "loss_turn", "age")}
    for _, r in w.iterrows():
        c = inv.get(r.corp_code)
        if c not in ci or r.pos >= T:
            continue
        j = ci[c]
        out["rev_yoy"][r.pos, j] = r.th_rev / r.fr_rev - 1 if (r.get("fr_rev") or 0) > 0 else np.nan
        out["op_yoy"][r.pos, j] = (r.th_op - r.fr_op) / abs(r.fr_op) if r.get("fr_op") else np.nan
        out["loss_turn"][r.pos, j] = float(r.th_op < 0 and r.fr_op >= 0) if pd.notna(r.get("th_op")) and pd.notna(r.get("fr_op")) else np.nan
        out["age"][r.pos, j] = 0
    mark = ~np.isnan(out["age"])
    res = {}
    for k in ("rev_yoy", "op_yoy", "loss_turn"):
        df = pd.DataFrame(np.where(mark, out[k], np.nan))
        res[k] = df.where(pd.DataFrame(mark)).ffill(limit=130)  # 값이 NaN인 공시도 이전 값을 지우지 않음(보수적 단순화)
    # 경과일: 마지막 공시 이후 거래일 수
    last = pd.DataFrame(np.where(mark, np.arange(T)[:, None], np.nan)).ffill(limit=130)
    res["age"] = (pd.DataFrame(np.repeat(np.arange(T)[:, None], N, 1)) - last) / 250
    cover = mark.any(0).mean()
    print(f"실적: 공시 {int(mark.sum()):,}건, 1건 이상 있는 종목 {cover:.1%}")
    el = E["d"]["elig"].values
    rk = lambda x: pd.DataFrame(np.where(el, x.values, np.nan)).rank(axis=1, pct=True).values
    return np.stack([rk(res["rev_yoy"]), rk(res["op_yoy"]), res["loss_turn"].values, res["age"].values], -1).astype("float32")


def events(E, cmap):
    dates, cols = E["dates"], E["d"]["cap"].columns
    ev = pd.read_parquet(f"{D}/events.parquet")
    ev = ev[~ev.report_nm.str.contains("정정|철회")]
    inv = {v: k for k, v in cmap.items()}
    ci = {c: i for i, c in enumerate(cols)}
    T, N = len(dates), len(cols)
    feats, counts = [], {}
    for name, keys in EVENTS.items():
        hit = np.zeros((T, N))
        sub = ev[ev.report_nm.str.contains("|".join(keys))]
        counts[name] = 0
        for _, r in sub.iterrows():
            c = inv.get(r.corp_code)
            p = next_day(dates, r.rcept_dt)
            if c in ci and p < T:
                hit[p, ci[c]] = 1
                counts[name] += 1
        cs = np.cumsum(hit, 0)
        for wnd in (5, 20, 60):
            prev = np.vstack([np.zeros((wnd, N)), cs[:-wnd]])
            feats.append(((cs - prev) > 0).astype("float32"))
    print("이벤트 건수(대상 종목, 다음 거래일 기준): " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return np.stack(feats, -1)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    E = L.setup()
    L.header(E)
    best = json.load(open(M.BEST, encoding="utf-8"))
    b = best["m"]
    print(f"기준(최고) {best['name']}: 누적 {b['cum']:+.1%} 10bp {b['cum10']:+.1%} MDD {b['mdd']:.1%}")
    mp = pd.read_csv(f"{D}/map.csv", dtype=str)
    cmap = dict(zip(mp.code, mp.corp))
    G1 = groups(E)
    base = np.concatenate([E["X"], G1["회전율"], G1["주식수"]], -1)
    G = {"실적": earnings(E, cmap), "이벤트": events(E, cmap)}
    lab = lab_ra(E)
    variants = {"DART 전체 추가": list(G), "실적 제외(이벤트만)": ["이벤트"], "이벤트 제외(실적만)": ["실적"]}
    res = {}
    for nm, gs in variants.items():
        X = np.concatenate([base] + [G[g] for g in gs], -1)
        m = M.evaluate(E, nm, preds(E, lab, X=X), 12)
        ok = m["cum"] > b["cum"] and m["cum10"] >= b["cum10"] and m["mdd"] >= b["mdd"] - 0.05
        print(f"   vs 최고 누적 {m['cum'] - b['cum']:+.1%}p, 10bp {m['cum10'] - b['cum10']:+.1%}p, MDD {m['mdd'] - b['mdd']:+.1%}p "
              f"-> {'개선' if ok else '기각'}", flush=True)
        res[nm] = (m, ok)
    full = res["DART 전체 추가"][0]["cum"]
    print(f"\nablation: 실적 기여 {full - res['실적 제외(이벤트만)'][0]['cum']:+.1%}p, "
          f"이벤트 기여 {full - res['이벤트 제외(실적만)'][0]['cum']:+.1%}p")
    win = [(m["cum"], nm, m) for nm, (m, ok) in res.items() if ok]
    if win:
        _, nm, m = max(win)
        json.dump({"name": f"{best['name']} + DART({nm})", "m": m, "spec": best["spec"] + f" + dart {variants[nm]}"},
                  open(M.BEST, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"새 최고: {nm}")
    else:
        print("새 최고 없음 -- 기준 유지")
    print(f"이번 실행 시행 수(시드 포함): {M.TRIALS[0]}")


if __name__ == "__main__":
    main()
