"""리밸런스 주기(1일/5일/21일)별 PPO vs 기준선 비교표.
사용: python -m rl.compare_k --prefix kc300k20 --ks 1 5 21 [--top-k 20]
모델 이름: k=21은 {prefix}_{f|r}_s{seed}.zip, 그 외는 {prefix}d{k}_{f|r}_s{seed}.zip
f = 2021~ 학습 -> 2015-12~2021 테스트, r = 2015~2020 학습 -> 2021~ 테스트. evaluate.py를 subprocess로 호출."""
import argparse, os, re, subprocess, sys
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS = {"f": ("2015-12-01", "2021-01-01", "2015-12~2021"), "r": ("2021-01-01", None, "2021~")}


def parse(out):
    rows = {}
    for line in out.splitlines():
        m = re.match(r"^(.+?)\s+(-?[\d.]+)%\s+(-?[\d.]+)%\s+(-?[\d.]+)%\s+(-?[\d.]+)\s+(-?[\d.]+)%", line)
        if m:
            rows[m.group(1).strip()] = dict(cum=float(m.group(2)), ann=float(m.group(3)), sharpe=float(m.group(5)),
                                            mdd=float(m.group(6)))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="kc300k20")
    ap.add_argument("--ks", type=int, nargs="+", default=[1, 5, 21])
    ap.add_argument("--top-k", type=int, default=20)
    ap.add_argument("--seeds", type=int, nargs="+", default=[0, 1, 2])
    ap.add_argument("--data", default="rl/data/kr_cap300.parquet")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for side, (start, end, label) in TESTS.items():
        print(f"\n===== 테스트 {label} ({'2021~' if side == 'f' else '2015~2020'} 학습), 누적수익 / 샤프 / MDD =====")
        print(f"{'주기':<8}{'PPO 3시드 평균':>22}{'PPO 시드별 누적':>26}{'시총가중':>22}{'시총상위' + str(a.top_k):>22}{'동일비중':>22}{'코스피':>22}")
        for k in a.ks:
            p = a.prefix if k == 21 else f"{a.prefix}d{k}"
            ppo, base = [], None
            for s in a.seeds:
                model = f"rl/models/{p}_{side}_s{s}.zip"
                if not os.path.exists(os.path.join(ROOT, model)):
                    continue
                cmd = [sys.executable, "rl/evaluate.py", "--data", a.data, "--market", "rl/data/kr_market.parquet",
                       "--cost-bps", "11", "--rebalance-every", str(k), "--ext", "--top-k", str(a.top_k),
                       "--start", start, "--model", model] + (["--end", end] if end else [])
                r = parse(subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8").stdout)
                if "PPO" in r:
                    ppo.append(r["PPO"])
                base = base or r
            if not ppo:
                print(f"{k}일{'':<5}(모델 없음)")
                continue
            f = lambda d: f"{d['cum']:+.1f}% / {d['sharpe']:.2f} / {d['mdd']:.0f}%"
            mean = {x: float(np.mean([d[x] for d in ppo])) for x in ("cum", "sharpe", "mdd")}
            by = " ".join(f"{d['cum']:+.1f}%" for d in ppo)
            pick = lambda pat: next((v for n, v in base.items() if re.search(pat, n)), None)
            cols = [pick(r"^시총가중"), pick(r"^시총상위"), pick(rf"^동일비중 {k}일리밸|^동일비중 일일리밸" if k == 1 else rf"^동일비중 {k}일리밸"),
                    pick(r"SPY|코스피")]
            print(f"{str(k) + '일':<8}{f(mean):>22}{by:>26}" + "".join(f"{f(c) if c else '-':>22}" for c in cols))


if __name__ == "__main__":
    main()
