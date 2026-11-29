"""입력 특성 추가 시험 3단계 -- 실적 감쇠 + 공시 이벤트 감쇠(2026-11-29). python -m rl.feat3
기준 = loop2_best.json(feat1 '업종 제외'). 묶음 1회 + ablation(실적감쇠 / 공시이벤트), 설정 고정(탐색 없음).
수급(네이버 외국인/기관): 구 페이지가 SPA로 바뀌어 수집 불가 -> 미진행.

실적 감쇠(B): 기간별 첫 발표일 = 잠정실적 공정공시와 정기보고서 중 먼저 접수된 날. 모두 접수 '다음 거래일' p부터.
  s_op  = (영업이익 - 전년동기) / 매출액   (부호 보존, [-1,1] 클립)
  s_rev = 매출 / 전년동기 - 1             ([-1,2] 클립)
  s_rx  = p일 수익 - 시장(시총 상위 300 동일비중) p일 수익   (발표 반응)
  값은 '알려진 날'부터: 잠정 본문 파싱 성공이면 잠정 접수 다음 거래일, 아니면 정기보고서 다음 거래일. s_rx는 첫 발표일 기준.
  특성 = s x 0.5^(경과/반감기), 반감기 2일·10일, 경과 60일 초과면 0. 발표 전/없음 = 0.
공시 이벤트(C, 반감기 5일 누적 = sum x_k * 0.5^(경과/5)): 내부자 순매수(임원·주요주주 증감 주식수 / 상장주식수),
  단일판매·공급계약 체결, 최대주주 변경, 5% 대량보유 비율 증가 / 감소. 정정·철회 제외, 접수 다음 거래일부터."""
import json, sys
import numpy as np
import pandas as pd
from rl import loop as L
from rl import loop2 as M
from rl.loop2_rounds import lab_ra, preds
from rl.feat1 import groups
from rl.feat2 import D, num, next_day
from rl.collect_kr_cap import EXCLUDE

HL_E, HL_X, CUT = (2, 10), 5, 60


def decay_feats(T, N, events, hl):
    """events: list of (pos, col, value) -> [T,N] 마지막 사건값 x 감쇠(사건 간 덮어씀), 경과 CUT 초과 0"""
    val = np.full((T, N), np.nan)
    for p, j, v in events:
        val[p, j] = v
    last_v = pd.DataFrame(val).ffill(limit=CUT).values
    pos = pd.DataFrame(np.where(np.isnan(val), np.nan, np.arange(T)[:, None])).ffill(limit=CUT).values
    age = np.arange(T)[:, None] - pos
    return [np.nan_to_num(last_v * 0.5 ** (age / h)).astype("float32") for h in hl]


def decay_sum(T, N, events, hl):
    x = np.zeros((T, N))
    for p, j, v in events:
        x[p, j] += v
    out, k = np.zeros((T, N)), 0.5 ** (1 / hl)
    for t in range(T):
        out[t] = (out[t - 1] * k if t else 0) + x[t]
    return out.astype("float32")


def earnings(E, cmap):
    dates, cols = E["dates"], E["d"]["cap"].columns
    T, N = len(dates), len(cols)
    ci = {c: i for i, c in enumerate(cols)}
    inv = {v: k for k, v in cmap.items()}
    f = pd.read_parquet(f"{D}/fin.parquet")
    f["acct"] = np.where(f.account_nm == "영업이익", "op", "rev")
    f["th"], f["fr"] = num(f.thstrm_amount), num(f.frmtrm_amount)
    f = f.assign(cfs=f.fs_div == "CFS").sort_values("cfs").drop_duplicates(["corp_code", "bsns_year", "reprt_code", "acct"], keep="last")
    w = f.pivot_table(index=["corp_code", "bsns_year", "reprt_code"], columns="acct", values=["th", "fr"], aggfunc="first")
    w.columns = [f"{a}_{b}" for a, b in w.columns]
    w = w.join(f.groupby(["corp_code", "bsns_year", "reprt_code"]).rcept_no.max()).reset_index()
    w["fdate"] = pd.to_datetime(w.rcept_no.str[:8])
    # 발표일은 잠정실적 공시 목록 전체(본문 파싱 여부와 무관), 값은 본문 파싱 성공분만
    evI = pd.read_parquet(f"{D}/events_I.parquet")
    pre = evI[evI.report_nm.str.contains(r"영업\(잠정\)실적") & ~evI.report_nm.str.contains("정정|철회")][["corp_code", "rcept_no", "rcept_dt"]]
    parsed = pd.read_parquet(f"{D}/prelim2.parquet")
    pre = pre.merge(parsed.drop(columns=["corp_code", "rcept_dt"]), on="rcept_no", how="left")
    pre["ok"] = pre.ok.fillna(False).astype(bool)
    pre["pdate"] = pd.to_datetime(pre.rcept_dt)
    pre = pre.sort_values("pdate")
    print(f"잠정실적 공시 {len(pre):,}건 중 본문 수집 {pre.rcept_no.isin(parsed.rcept_no).sum():,}, 파싱 성공 {int(pre.ok.sum()):,}")
    cc = E["cc_df"].values
    mkt = E["cc_df"].where(E["d"]["elig"]).mean(axis=1).values
    ev = {"op": [], "rev": [], "rx": []}
    n_pre = n_pre_ok = 0
    for corp, g in w.sort_values("fdate").groupby("corp_code"):
        c = inv.get(corp)
        if c not in ci:
            continue
        j = ci[c]
        pc = pre[pre.corp_code == corp]
        prev = pd.Timestamp("1900-01-01")
        for r in g.itertuples():
            cand = pc[(pc.pdate > prev) & (pc.pdate <= r.fdate)]
            prev = r.fdate
            first = cand.iloc[0] if len(cand) else None
            ann = first.pdate if first is not None else r.fdate
            p_ann = next_day(dates, ann)
            if p_ann >= T:
                continue
            if first is not None:
                n_pre += 1
            if first is not None and bool(first.ok) and first.rev and first.rev_py:
                n_pre_ok += 1
                rev, rev_py, op, op_py, p_val = first.rev, first.rev_py, first.op, first.op_py, p_ann
            else:
                rev, rev_py, op, op_py = getattr(r, "th_rev", np.nan), getattr(r, "fr_rev", np.nan), getattr(r, "th_op", np.nan), getattr(r, "fr_op", np.nan)
                p_val = next_day(dates, r.fdate)
            if p_val < T and pd.notna(rev) and rev > 0 and pd.notna(op) and pd.notna(op_py):
                ev["op"].append((p_val, j, float(np.clip((op - op_py) / rev, -1, 1))))
            if p_val < T and pd.notna(rev) and pd.notna(rev_py) and rev_py > 0:
                ev["rev"].append((p_val, j, float(np.clip(rev / rev_py - 1, -1, 2))))
            if not np.isnan(cc[p_ann, j]):
                ev["rx"].append((p_ann, j, float(cc[p_ann, j] - mkt[p_ann])))
    print(f"실적 기간 {len(w):,}, 잠정실적 선행 {n_pre:,}건 중 본문 값 사용 {n_pre_ok:,}건, "
          f"사건 수 op {len(ev['op']):,} rev {len(ev['rev']):,} 반응 {len(ev['rx']):,}")
    return np.stack(sum((decay_feats(T, N, ev[k], HL_E) for k in ("op", "rev", "rx")), []), -1)


def disclosures(E, cmap):
    dates, cols = E["dates"], E["d"]["cap"].columns
    T, N = len(dates), len(cols)
    ci = {c: i for i, c in enumerate(cols)}
    inv = {v: k for k, v in cmap.items()}
    pos = lambda r: (next_day(dates, r.rcept_dt), ci.get(inv.get(r.corp_code)))
    m = pd.concat([pd.read_parquet(f"rl/data/marcap/marcap-{y}.parquet", columns=["Date", "Code", "Name", "Market", "Stocks"])
                   for y in range(2015, pd.Timestamp.today().year + 1)])
    m = m[m.Code.isin(cols)]
    stocks = m.pivot_table(index="Date", columns="Code", values="Stocks", aggfunc="last").reindex(index=dates, columns=cols).ffill().values
    out, counts = [], {}

    def add(name, rows, val):
        evs = []
        for r in rows.itertuples():
            p, j = pos(r)
            if j is not None and p < T:
                v = val(r, p, j)
                if v is not None and np.isfinite(v):
                    evs.append((p, j, v))
        counts[name] = len(evs)
        out.append(decay_sum(T, N, evs, HL_X))

    ins = pd.read_parquet(f"{D}/insider.parquet")
    ins["d"] = num(ins.sp_stock_lmp_irds_cnt)
    add("내부자 순매수", ins[ins.d != 0], lambda r, p, j: np.clip(r.d / stocks[p, j], -0.05, 0.05) * 100 if stocks[p, j] > 0 else None)
    evI = pd.read_parquet(f"{D}/events_I.parquet")
    evI = evI[~evI.report_nm.str.contains("정정|철회")]
    add("공급계약", evI[evI.report_nm.str.contains("단일판매ㆍ공급계약체결|단일판매·공급계약체결")], lambda *a: 1.0)
    evB = pd.read_parquet(f"{D}/events.parquet")
    mx = pd.concat([evI, evB[~evB.report_nm.str.contains("정정|철회")]])
    add("최대주주 변경", mx[mx.report_nm.str.contains("최대주주변경") & ~mx.report_nm.str.contains("수반")], lambda *a: 1.0)
    mj = pd.read_parquet(f"{D}/major5.parquet")
    mj["dr"] = num(mj.stkrt_irds)
    add("5% 증가", mj[mj.dr > 0], lambda *a: 1.0)
    add("5% 감소", mj[mj.dr < 0], lambda *a: 1.0)
    print("공시 이벤트 건수(대상 종목): " + ", ".join(f"{k} {v:,}" for k, v in counts.items()))
    return np.stack(out, -1)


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
    G = {"실적감쇠": earnings(E, cmap), "공시이벤트": disclosures(E, cmap)}
    lab = lab_ra(E)
    variants = {"전체 추가": list(G), "실적감쇠 제외": ["공시이벤트"], "공시이벤트 제외": ["실적감쇠"]}
    res = {}
    for nm, gs in variants.items():
        X = np.concatenate([base] + [G[g] for g in gs], -1)
        m = M.evaluate(E, nm, preds(E, lab, X=X), 12)
        ok = m["cum"] > b["cum"] and m["cum10"] >= b["cum10"] and m["mdd"] >= b["mdd"] - 0.05
        print(f"   vs 최고 누적 {m['cum'] - b['cum']:+.1%}p, 10bp {m['cum10'] - b['cum10']:+.1%}p, MDD {m['mdd'] - b['mdd']:+.1%}p "
              f"-> {'개선' if ok else '기각'}", flush=True)
        res[nm] = (m, ok)
    full = res["전체 추가"][0]["cum"]
    print(f"\nablation: 실적감쇠 기여 {full - res['실적감쇠 제외'][0]['cum']:+.1%}p, "
          f"공시이벤트 기여 {full - res['공시이벤트 제외'][0]['cum']:+.1%}p")
    win = [(m["cum"], nm, m) for nm, (m, ok) in res.items() if ok]
    if win:
        _, nm, m = max(win)
        json.dump({"name": f"{best['name']} + feat3({nm})", "m": m, "spec": best["spec"] + f" + feat3 {variants[nm]}"},
                  open(M.BEST, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"새 최고: {nm}")
    else:
        print("새 최고 없음 -- 기준 유지")
    print(f"이번 실행 시행 수(시드 포함): {M.TRIALS[0]}")


if __name__ == "__main__":
    main()
