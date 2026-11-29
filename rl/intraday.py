"""단타(당일 청산) 강화학습 실험(2026-11-25). 데이터: rl/collect_minute.py의 1분봉 -> 5분봉 집계.
에피소드 = (종목, 하루). 5분봉 마감마다 보유비중 0/50/100% 결정, 다음 봉 수익률 실현, 15:30 종가에 강제 청산(오버나이트 없음).
비용: 매수 fee, 매도 fee+tax, 양쪽 slip(호가 스프레드 근사). 공유 정책 하나를 전 종목 학습(종목당 하루 데이터가 적어서).
학습: python -m rl.intraday train --seed 0 / 평가: python -m rl.intraday eval --seeds 0,1,2"""
import argparse, glob, os, sys
import numpy as np
import pandas as pd
import gymnasium as gym
from gymnasium import spaces

MIN_DIR = "rl/data/minute"
POS = np.array([0.0, 0.5, 1.0])
W = 12            # 관측 창(5분봉 12개 = 1시간)
STEP = 5          # 봉 길이(분)
NB = 77           # 하루 5분봉 수: 09:00~15:15(76) + 15:30 종가 단일가(1)
FB = 8            # 봉별 특성 수
FEE, TAX = 0.00015, 0.0018   # config.json fee_rate/tax_rate와 같음


def load_bars():
    """-> codes, days[D], bars[S,D,NB,5](o,h,l,c,v), ok[S,D]"""
    files = sorted(glob.glob(f"{MIN_DIR}/*.parquet"))
    codes, frames = [], []
    for f in files:
        d = pd.read_parquet(f)
        if d.empty: continue
        t = d.time
        slot = ((t.dt.hour * 60 + t.dt.minute - 540) // STEP).clip(upper=NB - 2)
        slot = slot.where(t.dt.strftime("%H%M") < "1530", NB - 1)  # 15:30 단일가는 마지막 슬롯
        d = d.assign(day=t.dt.normalize(), slot=slot)
        g = d.sort_values("time").groupby(["day", "slot"]).agg(
            open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
        codes.append(os.path.basename(f)[:6]); frames.append(g)
    days = sorted(set().union(*[set(g.index.get_level_values(0)) for g in frames]))
    S, D = len(codes), len(days)
    bars = np.full((S, D, NB, 5), np.nan, np.float64)
    di = {d: i for i, d in enumerate(days)}
    for s, g in enumerate(frames):
        for (day, slot), row in zip(g.index, g.values):
            bars[s, di[day], int(slot)] = row
    # 거래 없는 봉: 직전 종가로 채움(거래량 0)
    for s in range(S):
        for d in range(D):
            b = bars[s, d]
            if np.isnan(b[:, 3]).all(): continue
            last = b[~np.isnan(b[:, 3]), 0][0]
            for k in range(NB):
                if np.isnan(b[k, 3]): b[k, :4] = last; b[k, 4] = 0.0
                last = b[k, 3]
    ok = ~np.isnan(bars[:, :, 0, 3])
    return codes, np.array(days), bars, ok


def features(bars, ok, ext=False):
    """-> feats[S,D,NB,FB] (봉 k 마감 시점에 알 수 있는 값만), rets[S,D,NB] (봉 k 종가 수익률, k=0은 시가 대비)
    ext: 일봉 맥락 5개 추가(시장대비 봉수익, 전일수익, 5일수익, 시가대비/20일평균일중폭, 갭/20일평균일중폭)"""
    S, D = ok.shape
    o, h, l, c, v = (bars[..., i] for i in range(5))
    prevc = np.concatenate([o[:, :, :1], c[:, :, :-1]], axis=2)
    r = c / prevc - 1
    day_open = o[:, :, :1]
    dayret = c / day_open - 1
    pv = np.cumsum(c * v, axis=2); cv = np.cumsum(v, axis=2)
    vwap = np.where(cv > 0, pv / np.maximum(cv, 1), c)
    prev_close = np.full((S, D), np.nan); prev_close[:, 1:] = c[:, :-1, -1]
    gap = o[:, :, 0] / prev_close - 1
    # 같은 시간대 과거 20일 평균 거래량 대비(당일 정보 미포함)
    vs = pd.DataFrame(v.reshape(S, D, NB).transpose(1, 0, 2).reshape(D, S * NB))
    avg = vs.rolling(20, min_periods=3).mean().shift(1).values.reshape(D, S, NB).transpose(1, 0, 2)
    vr = np.log((v + 1) / (avg + 1))
    rng = (h - l) / c
    mk = np.nanmean(np.where(ok[..., None], r, np.nan), axis=0, keepdims=True).repeat(S, 0)  # 10종목 평균 = 시장 근사
    mkd = np.nanmean(np.where(ok[..., None], dayret, np.nan), axis=0, keepdims=True).repeat(S, 0)
    f = np.stack([r * 200, dayret * 20, (c / vwap - 1) * 50, rng * 200, vr,
                  np.repeat(gap[..., None], NB, 2) * 20, mk * 200, mkd * 20], axis=-1)
    if ext:
        dc = c[:, :, -1]
        DF = lambda x: pd.DataFrame(x.T)
        pr = DF(dc).pct_change().shift(1).values.T
        r5 = DF(dc).pct_change(5).shift(1).values.T
        ar = DF((h.max(2) - l.min(2)) / dc).rolling(20, min_periods=3).mean().shift(1).values.T
        rep = lambda x: np.repeat(x[..., None], NB, 2)
        f = np.concatenate([f, np.stack([(r - mk) * 200, rep(pr) * 20, rep(r5) * 10,
                                         dayret / rep(ar), rep(gap / ar)], axis=-1)], axis=-1)
    return np.clip(np.nan_to_num(f), -5, 5).astype(np.float32), np.nan_to_num(r)


class IntradayEnv(gym.Env):
    """pairs: [(s, d)] 에피소드 후보. 행동 = 봉 k 마감 후 목표 보유비중(k=0..NB-2), 수익은 봉 k+1."""
    def __init__(self, feats, rets, pairs, slip=0.0002, random=True, every=1, max_entries=99, entry_pen=0.0):
        self.f, self.r, self.pairs, self.slip, self.random = feats, rets, pairs, slip, random
        self.every, self.max_entries, self.fb = every, max_entries, feats.shape[-1]
        self.entry_pen = entry_pen  # 매수 비중당 보상 벌점(학습용 문턱, 가치에는 반영 안 함)
        self.action_space = spaces.Discrete(len(POS))
        self.observation_space = spaces.Box(-np.inf, np.inf, (W * self.fb + 3,), np.float32)
        self.i = 0

    def _obs(self):
        x = self.f[self.s, self.d, max(0, self.k - W + 1):self.k + 1]
        if len(x) < W: x = np.concatenate([np.zeros((W - len(x), self.fb), np.float32), x])
        return np.concatenate([x.ravel(), [self.pos, self.k / NB, np.log(self.value) * 50]]).astype(np.float32)

    def reset(self, seed=None, options=None):
        super().reset(seed=seed)
        if self.random:
            self.s, self.d = self.pairs[int(self.np_random.integers(len(self.pairs)))]
        else:
            self.s, self.d = self.pairs[self.i % len(self.pairs)]; self.i += 1
        self.k, self.pos, self.value, self.trades, self.act, self.entries = 0, 0.0, 1.0, 0, 0, 0
        return self._obs(), {}

    def step(self, action):
        # 같은 행동을 유지하면 재조정 없이 보유(가격 drift 그대로), 행동이 바뀔 때만 목표비중까지 매매.
        # every: 한 번 결정 후 봉 every개 동안 보유. max_entries: 하루 매수(비중 확대) 횟수 제한.
        a = int(action)
        p = float(POS[a]) if a != self.act else self.pos
        self.act = a
        if p > self.pos:  # 매수(비중 확대 포함)는 하루 max_entries회까지, 이후엔 유지/축소만
            if self.entries >= self.max_entries: p = self.pos
            else: self.entries += 1
        v0 = self.value
        pen = self.entry_pen * max(0.0, p - self.pos)
        for j in range(self.every):
            if j > 0: p = self.pos
            dp = p - self.pos
            cost = dp * (FEE + self.slip) if dp > 0 else -dp * (FEE + TAX + self.slip)
            self.trades += dp != 0
            r = float(self.r[self.s, self.d, self.k + 1])
            net = p * r - cost
            self.k += 1
            g = 1 + r
            self.pos = p * g / (p * g + 1 - p) if p > 0 else 0.0
            done = self.k >= NB - 1
            if done and self.pos > 0:  # 15:30 종가 강제 청산
                net -= self.pos * (FEE + TAX + self.slip) * (1 + net)
                self.trades += 1
            self.value *= 1 + net
            if done: break
        return self._obs(), float(np.log(self.value / v0)) - pen, done, False, {"value": self.value, "trades": self.trades}


def split_pairs(ok, frac=0.8):
    D = ok.shape[1]
    cut = int(D * frac)
    pairs = lambda lo, hi: [(s, d) for d in range(lo, hi) for s in range(ok.shape[0]) if ok[s, d] and (d == 0 or ok[s, d - 1])]
    return pairs(1, cut), pairs(cut, D), cut


def train(a):
    from stable_baselines3 import PPO
    from stable_baselines3.common.vec_env import DummyVecEnv
    from stable_baselines3.common.monitor import Monitor
    codes, days, bars, ok = load_bars()
    f, r = features(bars, ok, a.ext)
    tr, te, cut = split_pairs(ok)
    print(f"{len(codes)}종목, {len(days)}일, 학습 {str(days[0])[:10]}~{str(days[cut-1])[:10]} ({len(tr)}쌍), "
          f"테스트 {str(days[cut])[:10]}~{str(days[-1])[:10]} ({len(te)}쌍)", flush=True)
    def make(i):
        def g():
            e = IntradayEnv(f, r, tr, a.slip, every=a.every, max_entries=a.max_entries, entry_pen=a.entry_pen)
            e.reset(seed=a.seed * 100 + i); return Monitor(e)
        return g
    venv = DummyVecEnv([make(i) for i in range(8)])
    if a.init:  # 커리큘럼: 다른 조건(예: 비용 0)으로 학습한 모델에서 이어서 학습
        m = PPO.load(a.init.format(seed=a.seed), env=venv, device="cpu", seed=a.seed)
    else:
        m = PPO("MlpPolicy", venv, seed=a.seed, device="cpu", verbose=0, n_steps=512, batch_size=512, n_epochs=5,
                learning_rate=3e-4, ent_coef=a.ent, gamma=0.99, policy_kwargs=dict(net_arch=dict(pi=[64, 64], vf=[64, 64])))
    m.learn(total_timesteps=a.timesteps)
    out = f"rl/models/intraday{a.tag}_s{a.seed}.zip"
    m.save(out); print("saved", out)


def run_days(f, r, pairs, policy, slip, every=1, max_entries=99):
    """-> {(s,d): (일수익률, 거래수, 평균보유비중)}"""
    env = IntradayEnv(f, r, pairs, slip, random=False, every=every, max_entries=max_entries)
    res = {}
    for _ in pairs:
        obs, _ = env.reset(); done = False; ps = []
        while not done:
            act = policy(obs)
            ps.append(POS[int(act)])
            obs, _, done, _, info = env.step(act)
        res[(env.s, env.d)] = (info["value"] - 1, info["trades"], float(np.mean(ps)))
    return res


def evaluate(a):
    from stable_baselines3 import PPO
    codes, days, bars, ok = load_bars()
    f, r = features(bars, ok, a.ext)
    tr, te, cut = split_pairs(ok)
    pairs = te if a.on == "test" else tr
    S = len(codes)
    tdays = sorted({d for _, d in pairs})
    print(f"평가 구간({a.on}) {str(days[tdays[0]])[:10]}~{str(days[tdays[-1]])[:10]}, {len(tdays)}일, {S}종목, "
          f"비용 왕복 {(2*FEE+TAX)*1e4:.0f}bp + 슬리피지 편도 {a.slip*1e4:.0f}bp")

    def summarize(res):
        daily = []  # 종목별 1/S 자본, 매일 독립(당일 청산이라 다음날 같은 비중으로 재시작)
        for d in tdays:
            x = [res[(s, d)][0] for s in range(S) if (s, d) in res]
            daily.append(np.mean(x) if x else 0.0)
        v = np.cumprod(1 + np.array(daily))
        per = {s: np.prod([1 + res[(s, d)][0] for d in tdays if (s, d) in res]) - 1 for s in range(S)}
        tr_ = np.mean([x[1] for x in res.values()]); hold = np.mean([x[2] for x in res.values()])
        win = np.mean(np.array(daily) > 0)
        return v[-1] - 1, float((v / np.maximum.accumulate(v) - 1).min()), tr_, hold, win, per

    fb = f.shape[-1]
    last = (W - 1) * fb  # 관측 안 마지막 봉 특성 시작 위치: +1 시가대비, +5 갭 (x20 스케일)
    def once(cond):  # 하루 1회 진입 후 종가까지 보유하는 규칙
        return lambda o: 2 if o[-3] > 0 else (2 if cond(o) else 0)
    pols = {"현금": lambda o: 0, "09:05매수-종가매도": lambda o: 2,
            "갭하락반등": once(lambda o: o[last + 5] < -0.2 and o[last + 1] > 0 and o[-2] < 0.3),
            "오전강세추종": once(lambda o: 0.13 <= o[-2] < 0.2 and o[last + 1] > 0.2)}
    import torch
    def gated(mm, c):  # 무포지션일 때 매수 확률(1 - P(현금)) < c 면 사지 않음
        def pol(o):
            act = int(mm.predict(o, deterministic=True)[0])
            if c <= 0 or o[-3] > 0 or act == 0: return act
            with torch.no_grad():
                pr = mm.policy.get_distribution(mm.policy.obs_to_tensor(o)[0]).distribution.probs[0].numpy()
            return act if 1 - pr[0] >= c else 0
        return pol
    ppo = set()
    for s in [int(x) for x in a.seeds.split(",")]:
        p = f"rl/models/intraday{a.tag}_s{s}.zip"
        if os.path.exists(p):
            m = PPO.load(p, device="cpu")
            for c in [float(x) for x in a.conf.split(",")]:
                n = f"PPO s{s}" + (f" c{c:g}" if c > 0 else "")
                pols[n] = gated(m, c); ppo.add(n)
    rows = {}
    for slip in ([a.slip] + ([0.0] if a.gross else [])):
        for n, pol in pols.items():
            if n == "현금" and slip != a.slip: continue
            kw = dict(every=a.every, max_entries=a.max_entries) if n in ppo else {}
            rows[(n, slip)] = summarize(run_days(f, r, pairs, pol, slip, **kw))
    print(f"{'정책':<18}{'누적':>9}{'MDD':>9}{'거래/일':>8}{'평균보유':>9}{'승률(일)':>9}")
    for (n, slip), (c, dd, t, h, w, _) in rows.items():
        tag = "" if slip == a.slip else " (슬리피지0)"
        print(f"{(n+tag):<18}{c:>9.2%}{dd:>9.2%}{t:>8.1f}{h:>9.0%}{w:>9.0%}")
    # 오버나이트 포함 단순 보유(참고): 첫 평가일 시가 매수 -> 마지막날 종가
    bh = []
    for s in range(S):
        ds = [d for d in tdays if ok[s, d]]
        if ds: bh.append(bars[s, ds[-1], -1, 3] / bars[s, ds[0], 0, 0] - 1)
    print(f"{'(참고) 기간 보유':<18}{np.mean(bh):>9.2%}")
    print("\n종목별 누적(" + ", ".join(n for n, sl in rows if sl == a.slip and n != "현금") + ")")
    for s, c in enumerate(codes):
        print(f"  {c} " + " ".join(f"{rows[(n, a.slip)][5][s]:>8.2%}" for n, sl in rows if sl == a.slip and n != "현금"))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["train", "eval"])
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--seeds", default="0,1,2")
    ap.add_argument("--timesteps", type=int, default=500000)
    ap.add_argument("--slip", type=float, default=0.0002, help="편도 슬리피지(대형주 호가 1틱 절반 근사)")
    ap.add_argument("--ent", type=float, default=0.01)
    ap.add_argument("--tag", default="")
    ap.add_argument("--on", choices=["test", "train"], default="test")
    ap.add_argument("--gross", action="store_true", help="슬리피지 0 결과도 같이")
    ap.add_argument("--fee", type=float, default=FEE)
    ap.add_argument("--tax", type=float, default=TAX)
    ap.add_argument("--every", type=int, default=1, help="결정 간격(5분봉 개수)")
    ap.add_argument("--max-entries", type=int, default=99, help="하루 매수(비중 확대) 횟수 제한")
    ap.add_argument("--ext", action="store_true", help="일봉 맥락 특성 추가")
    ap.add_argument("--init", default="", help="이어서 학습할 모델 경로({seed} 치환)")
    ap.add_argument("--entry-pen", type=float, default=0.0, help="학습 보상의 매수 벌점(비중당), 안 사는 날을 배우게 하는 문턱")
    ap.add_argument("--conf", default="0", help="평가: 매수 확률 문턱 목록(예 0,0.8,0.9), 0=문턱 없음")
    a = ap.parse_args()
    globals().update(FEE=a.fee, TAX=a.tax)
    train(a) if a.cmd == "train" else evaluate(a)


if __name__ == "__main__":
    main()
