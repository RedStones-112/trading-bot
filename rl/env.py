"""포트폴리오 배분 환경. 행동=[N+1] 실수(마지막은 현금) -> softmax -> 목표비중.
관측: 최근 window일 feats 평탄화 + 현재 비중. 보상: log(1+ 순수익률), 순수익률 = w·ret - cost*turnover.
t일 종가에서 비중을 정하고 t+1일 수익률이 실현됨(미래누수 없음)."""
import gymnasium as gym
import numpy as np
from gymnasium import spaces
from rl import ddctl


def topk_mask(logits, k):
    """logits[:-1](종목) 중 상위 k개만 남기고 나머지는 -1e9. 마지막(현금)은 그대로. 운영(kr_rl)과 공유."""
    a = np.array(logits, np.float64, copy=True)
    s = a[:-1]
    if 0 < k < s.size:
        s[np.argpartition(-s, k)[k:]] = -1e9
    return a


def contra_tilt(logits, recent_rets, contra):
    """recent_rets [d,N] 일수익률로 d일 누적수익 r을 구해 종목 로짓에 -contra*r(현금 제외). 운영(kr_rl)과 공유."""
    a = np.array(logits, np.float64, copy=True)
    r = np.prod(1 + np.asarray(recent_rets, np.float64), axis=0) - 1
    a[:-1] -= contra * np.clip(r, -0.5, 0.5)
    return a

class PortfolioEnv(gym.Env):
    def __init__(self, data, window=10, cost_bps=5.0, episode_len=None, random_start=False,
                 turnover_penalty=0.0, smooth=0.0, anchor_scale=0.0, mask_feats=False,
                 dd_limit=0.0, dd_mult=4.0, rebalance_every=1, top_k=0, dd_penalty=0.0, opp_ann=0.0,
                 contra=0.0, contra_days=5):
        self.top_k = int(top_k)  # 0이면 전 종목 softmax(기존), K>0이면 상위 K종목만 보유
        # 역추세 조정(2026-11-25): 최근 contra_days일 수익률 r만큼 로짓에 -contra*r -> 떨어진 종목 비중 확대,
        # 오른 종목 축소(예 contra 5: 10% 하락 x1.65, 10% 상승 x0.61). smooth와 함께 쓰면 하락 시 분할매수/상승 시 분할매도.
        self.contra, self.contra_days = contra, max(1, int(contra_days))
        # 보상 셰이핑(2026-11-25): 잃은 돈(거래비용, 고점 대비 낙폭 증가분)은 그 돈이 에피소드 남은 기간 동안
        # 벌었을 기대수익 g = (1+opp_ann)^(남은일수/252)-1 까지 잃은 것으로 보고 추가 벌점.
        # dd_penalty: 낙폭 증가분 x (1+g)에 곱하는 계수, opp_ann: 연 기대수익(0이면 기회비용 항 끔).
        self.dd_penalty, self.opp_ann = dd_penalty, opp_ann
        self.k = max(1, int(rebalance_every))  # 한 step = k거래일(첫날만 리밸런스, 나머지는 보유하며 drift)
        self.mask_feats = mask_feats
        self.dd_limit, self.dd_mult = dd_limit, dd_mult  # 낙폭 제어 오버레이(rl/ddctl.py), 0이면 끔
        self.tp, self.smooth, self.anchor = turnover_penalty, smooth, anchor_scale
        self.d, self.window, self.cost = data, window, cost_bps / 1e4
        self.T, self.N, self.F = data.feats.shape
        self.episode_len = episode_len
        self.random_start = random_start
        self.action_space = spaces.Box(-5, 5, (self.N + 1,), np.float32)
        self.observation_space = spaces.Box(-np.inf, np.inf,
            (window * self.N * self.F + self.N + 1 + (self.N if data.pit else 0) + (2 if dd_limit > 0 else 0),),
            np.float32)

    def _obs(self):
        sl = slice(self.t - self.window + 1, self.t + 1)
        x = self.d.feats[sl]
        if self.mask_feats and self.d.pit:  # 거래 불가(순위권 밖) 종목 특성은 숨김
            x = x * self.d.elig[sl][:, :, None]
        x = x.ravel()
        parts = [x, self.w] + ([self.d.elig[self.t].astype(np.float32)] if self.d.pit else [])
        if self.dd_limit > 0:  # 현재 낙폭과 허용 노출 상한
            parts.append(np.array([self.value / self.peak - 1,
                ddctl.exposure_cap(self.value, self.peak, self.dd_limit, self.dd_mult)], np.float32))
        return np.concatenate(parts).astype(np.float32)

    def reset(self, seed=None, options=None):
        super().reset(seed=seed)
        lo = self.window
        hi = self.T - 2
        if self.episode_len:
            hi = max(lo, self.T - 1 - self.episode_len)
        self.t0 = int(self.np_random.integers(lo, hi + 1)) if self.random_start else lo
        self.t = self.t0
        self.end = min(self.T - 2, self.t0 + self.episode_len) if self.episode_len else self.T - 2
        self.w = np.zeros(self.N + 1, np.float32); self.w[-1] = 1.0
        self.value = 1.0
        self.peak = 1.0
        return self._obs(), {"value": self.value}

    def step(self, action):
        a = np.asarray(action, np.float64)
        if self.anchor > 0:  # 동일비중 앵커: 로짓 = 기준(주식 0, 현금 -2) + scale*action (편차만 학습)
            base = np.zeros(self.N + 1); base[-1] = -2.0
            a = base + self.anchor * a
        if self.d.pit:  # 해당 시점 상위100이 아닌 종목은 거래 불가(비중 0)
            a = a.copy(); a[:-1][~self.d.elig[self.t]] = -1e9
        if self.top_k:  # 집중 투자: 점수 상위 K종목만 남기고(현금은 항상 후보) 그 안에서 softmax
            a = topk_mask(a, self.top_k)
        if self.contra > 0:
            a = contra_tilt(a, self.d.rets[max(0, self.t - self.contra_days + 1):self.t + 1], self.contra)
        e = np.exp(a - a.max()); nw = (e / e.sum()).astype(np.float32)
        if self.smooth > 0:
            nw = (self.smooth * self.w + (1 - self.smooth) * nw).astype(np.float32)
        nw = ddctl.apply(nw, self.value, self.peak, self.dd_limit, self.dd_mult).astype(np.float32)
        turnover = np.abs(nw - self.w).sum()
        v0, peak0, path, w = self.value, self.peak, [], nw
        for j in range(self.k):
            r = self.d.rets[self.t + 1]
            gross = float(w[:-1] @ r)
            net = max(gross - (self.cost * turnover if j == 0 else 0.0), -0.99)
            self.value *= 1 + net
            self.peak = max(self.peak, self.value)
            path.append(self.value)
            # 가격 변동에 따른 비중 drift
            drift = np.append(w[:-1] * (1 + r), w[-1]); w = (drift / drift.sum()).astype(np.float32)
            self.t += 1
            if self.t >= self.end:
                break
        self.w = w
        done = self.t >= self.end
        reward = float(np.log(self.value / v0)) - self.tp * float(turnover)
        g = (1 + self.opp_ann) ** (max(self.end - self.t, 0) / 252) - 1 if self.opp_ann > 0 else 0.0
        reward -= self.cost * float(turnover) * g  # 거래비용으로 나간 돈의 기대수익
        if self.dd_penalty > 0:  # 고점 대비 낙폭이 이번 step에 늘어난 만큼(회복 중엔 0) + 그 돈의 기대수익
            dd_inc = max(0.0, (1 - self.value / self.peak) - (1 - v0 / peak0))
            reward -= self.dd_penalty * dd_inc * (1 + g)
        return self._obs(), reward, done, False, \
            {"value": self.value, "turnover": float(turnover), "path": path}
