"""DART 추가 수집(2026-11-29). python -m rl.collect_dart2 lists|docs
lists: 종목별 거래소공시(I) 목록 -> events_I.parquet, 임원·주요주주 소유(elestock) -> insider.parquet,
       대량보유(majorstock) -> major5.parquet
docs:  잠정실적 공정공시 본문(document.xml) -> 매출/영업이익 당기·전년동기 파싱 -> prelim.parquet (이어받기)
키는 rl/data/keys.json(출력 금지). 이번 실행 호출 상한은 collect_dart.LIMIT."""
import io, json, os, re, sys, zipfile
import numpy as np
import pandas as pd
from rl import collect_dart as C

D = C.D


def per_corp(name, fn, corps):
    path, done_p = f"{D}/{name}.parquet", f"{D}/{name}_done.json"
    done = set(json.load(open(done_p))) if os.path.exists(done_p) else set()
    parts = [pd.read_parquet(path)] if os.path.exists(path) else []
    todo = [c for c in sorted(set(corps)) if c not in done]
    for i, c in enumerate(todo):
        rows = fn(c)
        if rows:
            parts.append(pd.DataFrame(rows).astype(str))
        done.add(c)
        if i % 50 == 0 or i == len(todo) - 1:
            if parts:
                pd.concat(parts).to_parquet(path, index=False)
            json.dump(sorted(done), open(done_p, "w"))
            print(f"{name} {len(done)}/{len(set(corps))}, 호출 {C.CALLS[0]}", flush=True)


def list_I(c):
    page, rows = 1, []
    while True:
        j = C.get("list.json", corp_code=c, bgn_de="20150101", end_de=pd.Timestamp.today().strftime("%Y%m%d"),
                  pblntf_ty="I", page_count=100, page_no=page)
        rows += [{k: x[k] for k in ("corp_code", "report_nm", "rcept_no", "rcept_dt")} for x in j.get("list", [])]
        if page >= int(j.get("total_page") or 1):
            return rows
        page += 1


def simple(ep, keys):
    def f(c):
        return [{k: x.get(k) for k in keys} for x in C.get(ep, corp_code=c).get("list", [])]
    return f


PRELIM = re.compile(r"영업\(잠정\)실적")


def decode(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp949", "ignore")  # 오래된 공시는 EUC-KR


def table_text(xml):
    """본문 -> '|' 구분 셀 문자열(실적 표 부분만, 재파싱용 저장)."""
    t = re.sub(r"&nbsp;|&#160;", " ", re.sub(r"<[^>]+>", "|", xml))
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"(\|\s*)+", "|", t)
    a = t.find("매출")
    return t[max(0, a - 600):a + 1500] if a >= 0 else ""


def _row(t, label):
    m = re.search(r"\|\s*(?:" + label + r")\s*\|", t)
    if not m:
        return None
    out = []
    for c in t[m.end():].split("|"):
        c = c.strip()
        if c in ("당해실적",) and not out:
            continue
        s = c.replace(",", "").replace("%", "").replace(" ", "")
        s = s[1:-1] if s.startswith("(") and s.endswith(")") else s
        two = re.fullmatch(r"([-+]?\d+(?:\.\d+)?)\(([-+]?\d+(?:\.\d+)?)\)", s)  # '증감액(증감율)' 한 칸
        if two:
            out += [float(two.group(1)), float(two.group(2))]
        elif re.fullmatch(r"[-+]?\d+(\.\d+)?", s):
            out.append(float(s))
        elif s in ("-", "", "흑자전환", "적자전환", "적자지속", "흑자지속", "흑전", "적전", "적지", "흑지"):
            out.append(np.nan)
        else:
            break  # 누계실적/다음 항목
    return out


def _py_index(v):
    """v=[당기, ...]: 증감률/증감액이 '당기 vs v[j]'와 맞는 j 중 마지막(전기 다음이 전년동기)."""
    cur, hit = v[0], []
    for j in range(1, len(v)):
        x = v[j]
        if not (x and np.isfinite(x)) or not np.isfinite(cur):
            continue
        g = (cur / x - 1) * 100 if x else np.nan
        for y in v[j + 1:j + 3]:
            if np.isfinite(y) and (abs(y - g) <= max(0.6, abs(g) * 0.01) or abs(y - (cur - x)) <= max(1, abs(cur - x) * 0.002)):
                hit.append(j)
                break
    if len(hit) >= 2:
        return hit[-1]  # 전기 + 전년동기 둘 다 확인
    if len(hit) == 1 and hit[0] >= 2 and not np.isfinite(v[1]):
        return hit[0]  # 전기 칸이 비어 있고 그 뒤에서 하나만 확인 = 전년동기
    return None


def parse_prelim(t):
    """t: table_text. -> (매출 당기, 매출 전년동기, 영업이익 당기, 영업이익 전년동기) 또는 None. 단위는 문서 내 동일(비율만 사용)."""
    rev, op = _row(t, "매출액|수익\\(매출액\\)|영업수익|매출"), _row(t, "영업이익(?:\\(손실\\))?")
    if not rev or not op or len(rev) < 3:
        return None
    j = _py_index(rev)
    if j is None or len(op) <= j:
        return None
    return rev[0], rev[j], op[0], op[j]


def docs():
    ev = pd.read_parquet(f"{D}/events_I.parquet")
    pre = ev[ev.report_nm.str.contains(PRELIM) & ~ev.report_nm.str.contains("정정|철회")]
    path, done_p = f"{D}/prelim2.parquet", f"{D}/prelim2_done.json"  # v2: 인코딩 수정 + 표 원문 저장
    done = set(json.load(open(done_p))) if os.path.exists(done_p) else set()
    rows = pd.read_parquet(path).to_dict("records") if os.path.exists(path) else []
    # 한도 때문에 하루에 다 못 받음 -> 선택 구간(2025-06 이전)을 먼저, 그 안에서는 무작위 순서(부분 수집 시 시기 편향 방지)
    pre = pre.assign(wf=pre.rcept_dt < "20250701").sample(frac=1, random_state=0).sort_values("wf", ascending=False, kind="stable")
    todo = [r for r in pre.itertuples() if r.rcept_no not in done]
    print(f"잠정실적 공시 {len(pre)}건(선택 구간 {int(pre.wf.sum())}), 남은 {len(todo)}건", flush=True)
    import requests, time
    C.LIMIT = int(os.environ.get("DART_DOC_LIMIT", "13000"))
    for i, r in enumerate(todo):
        if C.CALLS[0] >= C.LIMIT:
            print("호출 상한 -- 다음 실행에서 이어받기"); break
        time.sleep(0.12); C.CALLS[0] += 1
        try:
            b = requests.get(C.API + "document.xml", params={"crtfc_key": C.KEY, "rcept_no": r.rcept_no}, timeout=60).content
        except Exception:
            continue  # 네트워크 오류: done 처리 안 함(다음 실행 재시도)
        if not b.startswith(b"PK"):
            if b"020" in b[:300]:
                print("DART 일일 한도 초과 -- 중단"); break
            continue  # 기타 API 오류: 재시도 대상
        try:
            z = zipfile.ZipFile(io.BytesIO(b))
            txt = table_text(decode(z.read(z.namelist()[0])))
        except Exception:
            txt = ""
        try:
            p = parse_prelim(txt)
        except Exception:
            p = None
        rows.append({"corp_code": r.corp_code, "rcept_no": r.rcept_no, "rcept_dt": r.rcept_dt, "txt": txt,
                     **(dict(zip(("rev", "rev_py", "op", "op_py"), p)) if p else {}), "ok": p is not None})
        done.add(r.rcept_no)
        if i % 200 == 0 or i == len(todo) - 1:
            pd.DataFrame(rows).to_parquet(path, index=False)
            json.dump(sorted(done), open(done_p, "w"))
            ok = sum(x["ok"] for x in rows)
            print(f"본문 {len(done)}/{len(pre)}, 파싱 성공 {ok}/{len(rows)}, 호출 {C.CALLS[0]}", flush=True)
    pd.DataFrame(rows).to_parquet(path, index=False)
    json.dump(sorted(done), open(done_p, "w"))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    corps = list(pd.read_csv(f"{D}/map.csv", dtype=str).corp)
    if sys.argv[1] == "lists":
        per_corp("events_I", list_I, corps)
        per_corp("insider", simple("elestock.json", ("corp_code", "rcept_no", "rcept_dt", "repror", "isu_exctv_ofcps",
                                                     "isu_main_shrholdr", "sp_stock_lmp_irds_cnt", "sp_stock_lmp_irds_rate")), corps)
        per_corp("major5", simple("majorstock.json", ("corp_code", "rcept_no", "rcept_dt", "report_tp", "repror", "stkrt",
                                                     "stkrt_irds", "report_resn")), corps)
    else:
        docs()
    print(f"완료, 이번 실행 호출 {C.CALLS[0]}")


if __name__ == "__main__":
    main()
