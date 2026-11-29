"""OpenDART 수집(2026-11-29). python -m rl.collect_dart <codes.txt>
키: rl/data/keys.json의 dart_key(출력/로그 금지). 캐시 rl/data/dart/ (이어받기).
- 매핑: corpCode.xml 종목코드 -> corp_code, 없으면(상폐) 회사명 유일 일치로 보충.
- 재무: fnlttMultiAcnt(100개사 묶음) 2015~2026 x 분기/반기/3분기/사업 -> fin.parquet
- 이벤트: list.json 주요사항보고(B) 2015-01-01~ -> events.parquet
하루 한도(약 2만 건) 보호: 이번 실행 호출 수 상한 15000."""
import json, os, sys, time
import xml.etree.ElementTree as ET
import pandas as pd
import requests

D = "rl/data/dart"
API = "https://opendart.fss.or.kr/api/"
CALLS = [0]
LIMIT = 15000
KEY = json.load(open("rl/data/keys.json", encoding="utf-8"))["dart_key"]


def get(ep, **p):
    if CALLS[0] >= LIMIT:
        raise RuntimeError("이번 실행 호출 상한 도달 -- 다음 실행에서 이어받기")
    for a in range(5):
        time.sleep(0.12)
        CALLS[0] += 1
        try:
            j = requests.get(API + ep, params={"crtfc_key": KEY, **p}, timeout=60).json()
        except Exception:
            time.sleep(3 * (a + 1)); continue
        if j.get("status") in ("000", "013"):  # 013 = 데이터 없음
            return j
        if j.get("status") == "020":
            raise RuntimeError("DART 일일 한도 초과")
        time.sleep(3 * (a + 1))
    raise RuntimeError(f"{ep} 실패 status={j.get('status')} {j.get('message')}")


def mapping(codes, names):
    root = ET.parse(f"{D}/CORPCODE.xml").getroot()
    rows = pd.DataFrame([(x.findtext("corp_code"), x.findtext("stock_code").strip(), x.findtext("corp_name")) for x in root],
                        columns=["corp", "stock", "name"])
    by_code = rows[rows.stock != ""].drop_duplicates("stock").set_index("stock").corp
    nos = rows[rows.stock == ""]
    uniq = nos.drop_duplicates("name", keep=False).set_index("name").corp
    out, how = {}, {}
    for c in codes:
        if c in by_code.index:
            out[c], how[c] = by_code[c], "code"
        elif names.get(c) in uniq.index:
            out[c], how[c] = uniq[names[c]], "name"
    return out, how


def fin(corps):
    path = f"{D}/fin.parquet"
    done_p = f"{D}/fin_done.json"
    done = set(json.load(open(done_p))) if os.path.exists(done_p) else set()
    parts = [pd.read_parquet(path)] if os.path.exists(path) else []
    ids = sorted(set(corps))
    batches = [ids[i:i + 100] for i in range(0, len(ids), 100)]
    for y in range(2015, pd.Timestamp.today().year + 1):
        for rc in ("11013", "11012", "11014", "11011"):
            for bi, b in enumerate(batches):
                tag = f"{y}-{rc}-{bi}-{len(ids)}"
                if tag in done:
                    continue
                j = get("fnlttMultiAcnt.json", corp_code=",".join(b), bsns_year=str(y), reprt_code=rc)
                rows = [x for x in j.get("list", []) if x.get("account_nm") in ("매출액", "영업이익", "수익(매출액)", "영업수익")]
                if rows:
                    parts.append(pd.DataFrame(rows)[["corp_code", "bsns_year", "reprt_code", "fs_div", "account_nm",
                                                     "thstrm_amount", "frmtrm_amount", "rcept_no"]])
                done.add(tag)
            pd.concat(parts).to_parquet(path, index=False) if parts else None
            json.dump(sorted(done), open(done_p, "w"))
            print(f"재무 {y} {rc} 완료, 호출 {CALLS[0]}", flush=True)


def events(corps):
    path = f"{D}/events.parquet"
    done_p = f"{D}/events_done.json"
    done = set(json.load(open(done_p))) if os.path.exists(done_p) else set()
    parts = [pd.read_parquet(path)] if os.path.exists(path) else []
    end = pd.Timestamp.today().strftime("%Y%m%d")
    for i, c in enumerate(sorted(set(corps))):
        if c in done:
            continue
        page, rows = 1, []
        while True:
            j = get("list.json", corp_code=c, bgn_de="20150101", end_de=end, pblntf_ty="B", page_count=100, page_no=page)
            rows += j.get("list", [])
            if page >= int(j.get("total_page") or 1):
                break
            page += 1
        if rows:
            parts.append(pd.DataFrame(rows)[["corp_code", "report_nm", "rcept_no", "rcept_dt"]])
        done.add(c)
        if i % 50 == 0 or i == len(set(corps)) - 1:
            pd.concat(parts).to_parquet(path, index=False) if parts else None
            json.dump(sorted(done), open(done_p, "w"))
            print(f"이벤트 {len(done)}/{len(set(corps))}, 호출 {CALLS[0]}", flush=True)
    pd.concat(parts).to_parquet(path, index=False) if parts else None
    json.dump(sorted(done), open(done_p, "w"))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    codes = pd.read_csv(sys.argv[1], dtype=str)
    m, how = mapping(list(codes.code), dict(zip(codes.code, codes.name)))
    n = len(codes)
    print(f"매핑: {len(m)}/{n} (코드 {sum(v == 'code' for v in how.values())}, 회사명 {sum(v == 'name' for v in how.values())}), "
          f"실패 {n - len(m)} ({(n - len(m)) / n:.1%})", flush=True)
    pd.DataFrame({"code": list(m), "corp": list(m.values()), "how": [how[c] for c in m]}).to_csv(f"{D}/map.csv", index=False)
    fin(list(m.values()))
    events(list(m.values()))
    print(f"완료, 이번 실행 호출 {CALLS[0]}")


if __name__ == "__main__":
    main()
