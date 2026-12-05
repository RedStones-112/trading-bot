"""정수주 배분(목표비중 -> 주식 수) -- 국내 봇(kr_bot)과 미국 실행기(runner)가 공유(2026-12-06 kr_bot에서 분리).
그냥 내림(floor)하면 종목당 금액보다 비싼 종목이 0주가 돼 현금이 크게 남음(국내 67%, 미국 300종목 드라이런 42%).
1) 내림 2) 1주 더 담아도 목표금액의 cap배 이하인 종목을 부족액 큰 순으로 1주씩 3) fill: 남은 돈을 이미 담긴 종목에
(목표 대비 가장 덜 담긴 순으로) 1주씩. 규칙 선정 근거는 rl/whole_share.py, C++ 원본은 src/rl_alloc.hpp."""
import math


def whole_shares(w, price, investable, cap, fill):
    """src/rl_alloc.hpp rlWholeShares와 같은 규칙(종목코드 순서까지 같게: std::map 순회 = 코드 정렬)."""
    items, left = [], investable
    for c in sorted(w):
        x = w[c]
        if x <= 0:
            continue
        p = price.get(c, 0)
        if not p > 0:
            left -= x * investable
            continue
        it = {"code": c, "p": p, "goal": x * investable, "q": math.floor(x * investable / p)}
        left -= it["q"] * p
        items.append(it)
    if cap > 1:
        for it in sorted(items, key=lambda i: -(i["goal"] - i["q"] * i["p"])):  # stable sort, 부족액 큰 순
            if (it["q"] + 1) * it["p"] <= cap * it["goal"] and it["p"] <= left:
                it["q"] += 1
                left -= it["p"]
    while fill:
        best = None
        for it in items:
            if it["q"] > 0 and it["p"] <= left and (best is None or (it["q"] + 1) * it["p"] / it["goal"] < (best["q"] + 1) * best["p"] / best["goal"]):
                best = it
        if best is None:
            break
        best["q"] += 1
        left -= best["p"]
    return {it["code"]: it["q"] for it in items}
