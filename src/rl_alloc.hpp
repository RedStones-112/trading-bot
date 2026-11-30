#pragma once
// rl 모드: 목표비중 -> 정수 주식 수. 소액 계좌에서 내림(floor)만 하면 비싼 종목이 0주가 되어 현금이 60%대로
// 남던 문제 대책(2026-11-30). 규칙/비교 결과는 rl/whole_share.py(같은 로직), rl/models/whole_share.txt.
#include <algorithm>
#include <cmath>
#include <map>
#include <string>
#include <vector>

// w: 목표비중, price: 현재가(없거나 0이면 제외), investable: 투자할 금액.
// 1) 내림 2) 1주 더 담아도 목표금액의 cap배 이하면 부족액 큰 순으로 1주씩(cap<=1이면 생략)
// 3) fill: 남은 돈을 이미 담긴 종목 중 목표 대비 가장 덜 담긴 쪽부터 1주씩.
// 시세를 못 받은 종목 몫은 다른 종목에 나누지 않고 현금으로 남김(조회 실패로 쏠리지 않게).
inline std::map<std::string, int> rlWholeShares(const std::map<std::string, double>& w,
                                                const std::map<std::string, double>& price,
                                                double investable, double cap, bool fill) {
    struct Item { std::string code; double p, goal; int q; };
    std::vector<Item> items;
    double left = investable;
    for (auto& [c, x] : w) {
        if (x <= 0) continue;
        auto it = price.find(c);
        if (it == price.end() || !(it->second > 0)) { left -= x * investable; continue; }
        Item i{c, it->second, x * investable, 0};
        i.q = (int)std::floor(i.goal / i.p);
        left -= i.q * i.p;
        items.push_back(i);
    }
    if (cap > 1) {
        std::vector<Item*> order;
        for (auto& i : items) order.push_back(&i);
        std::stable_sort(order.begin(), order.end(), [](const Item* a, const Item* b) {
            return a->goal - a->q * a->p > b->goal - b->q * b->p;
        });
        for (auto* i : order)
            if ((i->q + 1) * i->p <= cap * i->goal && i->p <= left) { i->q++; left -= i->p; }
    }
    while (fill) {
        Item* best = nullptr;
        for (auto& i : items)
            if (i.q > 0 && i.p <= left &&
                (!best || (i.q + 1) * i.p / i.goal < (best->q + 1) * best->p / best->goal)) best = &i;
        if (!best) break;
        best->q++; left -= best->p;
    }
    std::map<std::string, int> out;
    for (auto& i : items) out[i.code] = i.q;
    return out;
}
