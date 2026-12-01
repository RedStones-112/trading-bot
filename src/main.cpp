#include "broker.hpp"
#include "event_calendar.hpp"
#include "kis_client.hpp"
#include "ml_model.hpp"
#include "mock_broker.hpp"
#include "news_crawler.hpp"
#include "rl_alloc.hpp"
#include "sim_broker.hpp"
#include "stock_tags.hpp"
#include "strategy.hpp"
#include "trade_log.hpp"
#include "../third_party/json.hpp"
#include <algorithm>
#include <fstream>
#include <iostream>
#include <chrono>
#include <thread>
#include <mutex>
#include <atomic>
#include <cstdlib>
#include <set>
#include <ctime>
#include <iomanip>
#include <map>
#include <memory>
#include <sstream>
#include <cmath>
#include <windows.h>

using json = nlohmann::json;

static std::string timestamp() {
    std::time_t t = std::time(nullptr);
    std::tm tmBuf;
    localtime_s(&tmBuf, &t);
    std::ostringstream oss;
    oss << std::put_time(&tmBuf, "%Y-%m-%d %H:%M:%S");
    return oss.str();
}

// KRX regular session: weekdays 09:00-15:30, local system clock. Doesn't know about
// market holidays -- orders on a holiday will still get rejected by KIS itself, just
// after wasting a scan's worth of API calls first.
static bool isMarketOpen() {
    std::time_t t = std::time(nullptr);
    std::tm tmBuf;
    localtime_s(&tmBuf, &t);
    if (tmBuf.tm_wday == 0 || tmBuf.tm_wday == 6) return false; // 일/토
    int minutes = tmBuf.tm_hour * 60 + tmBuf.tm_min;
    return minutes >= 9 * 60 && minutes <= 15 * 60 + 30;
}

static void log(const std::string& msg) {
    std::string line = "[" + timestamp() + "] " + msg;
    std::cout << line << std::endl;
    std::ofstream f("trading.log", std::ios::app);
    f << line << "\n";
}

// One line per completed trade -- a clean audit trail separate from the noisy scan log.
// `reason` (익절/손절/데드크로스/교체매도 for SELL, 매수/추가매수 for BUY) is appended as
// the last field so older trades.log rows (written before this field existed) still parse.
static void logTrade(const std::string& side, const std::string& code, const std::string& name,
                      int qty, double price, double feeRate, double taxRate, double netProfit,
                      const std::string& reason) {
    std::string ts = timestamp();
    std::ofstream f(tradesLogPath(ts), std::ios::app);
    f << ts << "," << side << "," << code << "," << name << "," << qty << ","
      << price << "," << feeRate << "," << taxRate << "," << netProfit << "," << reason << "\n";
}

// Reconstructs today's cumulative realized P&L from trades.log so the daily loss limit
// survives a restart within the same calendar day (no separate persistence needed --
// trades.log already has everything, one row per completed trade). "today" is always in
// the current month, so only that month's file needs reading.
static double loadTodaysRealizedPnl(const std::string& today) {
    std::ifstream in(tradesLogPath(today));
    std::string line;
    double sum = 0.0;
    while (std::getline(in, line)) {
        if (line.size() < 10 || line.substr(0, 10) != today) continue;
        std::stringstream ss(line);
        std::vector<std::string> fields;
        std::string field;
        while (std::getline(ss, field, ',')) fields.push_back(field);
        if (fields.size() < 9 || fields[1] != "SELL") continue;
        try { sum += std::stod(fields[8]); } catch (const std::exception&) {}
    }
    return sum;
}

// Local record of order ids that have been placed (paper/live) but not yet confirmed
// resolved (filled, or its unfilled remainder cancelled). KIS's own "list pending orders"
// endpoint doesn't work on paper accounts (confirmed live), so this is the only way to
// recover and clean up an order that outlives the run that placed it -- e.g. the process
// gets killed mid-fill-confirmation-poll. Plain one-id-per-line text; nothing fancier needed.
static const char* kPendingLedgerFile = "pending_orders.txt";

static void ledgerAppend(const std::string& odno) {
    std::ofstream f(kPendingLedgerFile, std::ios::app);
    f << odno << "\n";
}

static void ledgerRemove(const std::string& odno) {
    std::ifstream in(kPendingLedgerFile);
    if (!in) return;
    std::vector<std::string> remaining;
    std::string line;
    while (std::getline(in, line)) {
        if (!line.empty() && line != odno) remaining.push_back(line);
    }
    in.close();
    std::ofstream out(kPendingLedgerFile, std::ios::trunc);
    for (auto& l : remaining) out << l << "\n";
}

static std::vector<std::string> ledgerLoad() {
    std::vector<std::string> result;
    std::ifstream in(kPendingLedgerFile);
    std::string line;
    while (std::getline(in, line)) {
        if (!line.empty()) result.push_back(line);
    }
    return result;
}

static std::string krw(double v) {
    return std::to_string((long long)std::llround(v)) + "원";
}

// 카톡 메시지용 천 단위 쉼표(1,234,567원). 로그/trades.log는 기존 krw() 형식 유지.
static std::string krwc(double v) {
    long long n = std::llround(v);
    std::string s = std::to_string(n < 0 ? -n : n);
    for (int i = (int)s.size() - 3; i > 0; i -= 3) s.insert(i, ",");
    return (n < 0 ? "-" : "") + s + "원";
}

static std::string signalStr(Signal s) {
    return s == Signal::Buy ? "BUY" : s == Signal::Sell ? "SELL" : "HOLD";
}

// v1 heuristic for lazily auto-tagging an unfamiliar stock (see stock_tags.hpp): count
// which of a small fixed list of common sector/theme words show up in headlines that
// also mention `stockName`, return the top few by hit count. Crude keyword co-occurrence,
// not real topic modeling -- same "heuristic, not NLP" spirit as scoreSentiment. Meant to
// be refined later (manually, or with the KRX 업종 field from getFundamentals when that's
// usable) -- flagged in PROGRESS.md as an approximation to revisit.
static std::vector<std::string> extractCooccurringKeywords(const std::vector<NewsItem>& headlines,
                                                             const std::string& stockName) {
    static const std::vector<std::string> knownThemes = {
        "반도체", "AI", "전기전자", "전기·전자", "바이오", "제약", "2차전지", "자동차", "조선",
        "화학", "금융", "건설", "에너지", "게임", "인터넷", "방산", "철강", "로봇", "우주항공"
    };
    std::map<std::string, int> counts;
    for (auto& item : headlines) {
        std::string text = item.title + " " + item.description;
        if (text.find(stockName) == std::string::npos) continue;
        for (auto& theme : knownThemes)
            if (text.find(theme) != std::string::npos) counts[theme]++;
    }
    std::vector<std::pair<std::string, int>> sorted(counts.begin(), counts.end());
    std::sort(sorted.begin(), sorted.end(), [](auto& a, auto& b) { return a.second > b.second; });
    std::vector<std::string> result;
    for (size_t i = 0; i < sorted.size() && i < 3; i++) result.push_back(sorted[i].first);
    return result;
}

struct Position {
    std::string code, name;
    int qty = 0;
    double avgBuyPrice = 0.0;
    double lastKnownPrice = 0.0;
    std::vector<double> baseCloses; // historical closes for `code`, not including today
    std::vector<DailyBar> baseBars; // historical OHLCV for `code`, not including today -- volume-profile input
    int topUps = 0; // number of buys into this position after the one that opened it
    // Set when a dead-cross fires on this poll; only actually sells once it's still set on
    // the *next* poll too. smaCrossSignal recomputes every poll from stored daily bars +
    // the live tick, so a single noisy tick crossing the boundary would otherwise trigger an
    // immediate sell -- and since the next poll's live tick can just as easily cross back,
    // that sell is often followed by an instant re-buy (observed in trades.log: 현대무벡스
    // round-tripped 179 times in one session, some BUY->SELL pairs 9 seconds apart). 익절/
    // 손절 skip this debounce entirely -- those protect capital and must act immediately.
    bool deadCrossPending = false;
};

struct SharedState {
    std::mutex mtx;
    std::map<std::string, Position> positions; // keyed by code -- multiple concurrent holdings
    double cash = 0.0; // last known buyable cash (매수가능금액), refreshed once per main-loop cycle
    // When a position is fully closed, the symbol is blocked from a fresh BUY for
    // rebuy_cooldown_seconds -- without this, the same signal-noise flicker that debounces
    // dead-cross sells above can still reopen the position next scan the moment the golden
    // cross flips back (observed pattern: sell, then re-buy within 10-40s, over and over).
    std::map<std::string, std::chrono::steady_clock::time_point> recentlySold;
};

// One closed (SELL) trade's price-only gross P&L and transaction cost, reconstructed from
// a trades.log row for the 손익 attribution report below.
struct RealizedTrade {
    std::string timestamp, code, name, reason;
    double netProfit = 0.0;
    double grossPnl = 0.0, feeCost = 0.0, taxCost = 0.0;
};

// trades.log only stores the sell price (buy price isn't logged per-trade -- multiple
// top-ups blend into one avgBuyPrice that isn't preserved either), so the buy-leg fee is
// approximated using the sell price instead of the true buy price -- same feeRate both
// legs and short holding periods keep the two prices close, so the error is second-order
// (feeRate x price gap x qty, negligible next to feeRate itself being ~0.015%). This lets
// the attribution report work on trades.log as it already exists, no format change needed.
// `since`(YYYY-MM-DD) 이전 거래는 제외, 빈 문자열이면 전부.
static std::vector<RealizedTrade> loadRealizedTrades(const std::string& since) {
    std::vector<RealizedTrade> result;
    for (auto& path : allTradesLogPaths()) {
        std::ifstream in(path);
        std::string line;
        while (std::getline(in, line)) {
            std::stringstream ss(line);
            std::vector<std::string> fields;
            std::string field;
            while (std::getline(ss, field, ',')) fields.push_back(field);
            if (fields.size() < 9 || fields[1] != "SELL") continue;
            if (fields[0].substr(0, 10) < since) continue;
            try {
                int qty = std::stoi(fields[4]);
                double price = std::stod(fields[5]);
                double feeRate = std::stod(fields[6]);
                double taxRate = std::stod(fields[7]);
                double netProfit = std::stod(fields[8]);
                RealizedTrade t;
                t.timestamp = fields[0];
                t.code = fields[2];
                t.name = fields[3];
                t.reason = fields.size() >= 10 ? fields[9] : "(사유 미기록)"; // rows logged before this field existed
                t.netProfit = netProfit;
                t.feeCost = price * feeRate * qty * 2; // both legs, buy leg approximated via sell price
                t.taxCost = price * taxRate * qty;
                t.grossPnl = netProfit + t.feeCost + t.taxCost;
                result.push_back(t);
            } catch (const std::exception&) {
                // malformed/partial line -- skip it rather than let one bad row abort the report
            }
        }
    }
    return result;
}

// Attributes the account's total P&L (vs initialCash) to its sources -- so "왜 -35%인지"
// is answerable without doing the arithmetic by hand: realized per-symbol price moves (fees
// and tax pulled out into their own lines, so they're not silently buried inside each
// symbol's number), plus unrealized per-symbol price moves on positions still open (their
// buy-side fee is already-paid cash, shown separately -- sell-side fee/tax hasn't happened
// yet). `positionsSnapshot` must be a copy, not a live reference, so this can run without
// holding shared->mtx while it does trades.log file I/O.
// `actualTotalEquity` (holdings.txt's cash+positions figure, real KIS balance for paper/live)
// lets this report call out when `initial_cash` in config doesn't match the account's real
// starting deposit (paper/live only -- KIS has no API for the original deposit, so config is
// the only source and can drift, e.g. 2026-08-14's holdings.txt/performance_report.txt
// mismatch, PROGRESS.md). totalPnl below is computed purely from trades.log + current
// positions, with no dependence on initialCash, so actualTotalEquity - totalPnl is what
// initial_cash should have been -- printed here so the correct value is a copy-paste away
// instead of the user digging up the account's real opening balance by hand.
static void writePerformanceReport(const std::map<std::string, Position>& positionsSnapshot,
                                    double initialCash, double feeRate, double actualTotalEquity,
                                    const std::string& since) {
    auto realized = loadRealizedTrades(since);
    std::map<std::string, double> grossBySymbol;
    std::map<std::string, std::string> nameByCode;
    double totalFee = 0.0, totalTax = 0.0;
    for (auto& t : realized) {
        grossBySymbol[t.code] += t.grossPnl;
        nameByCode[t.code] = t.name;
        totalFee += t.feeCost;
        totalTax += t.taxCost;
    }
    double realizedGrossTotal = 0.0;
    for (auto& [code, g] : grossBySymbol) realizedGrossTotal += g;
    double realizedNet = realizedGrossTotal - totalFee - totalTax;

    double unrealizedGrossTotal = 0.0, unrealizedBuyFeeTotal = 0.0;
    for (auto& [code, pos] : positionsSnapshot) {
        unrealizedGrossTotal += (pos.lastKnownPrice - pos.avgBuyPrice) * pos.qty;
        unrealizedBuyFeeTotal += pos.avgBuyPrice * pos.qty * feeRate;
    }

    auto pct = [&](double v) { return initialCash > 0 ? v / initialCash * 100.0 : 0.0; };
    double explainedPnl = realizedNet + unrealizedGrossTotal - unrealizedBuyFeeTotal;
    // rl 모드(since 있음)는 총손익 = 실제 계좌 총자산 - 시작 자산, 로그로 설명 안 되는 차이는 아래 별도 줄로.
    double totalPnl = since.empty() ? explainedPnl : actualTotalEquity - initialCash;

    std::ofstream f("performance_report.txt", std::ios::trunc);
    f << "갱신 시각: " << timestamp() << "\n";
    f << std::fixed << std::setprecision(2);
    f << "총 손익: " << krw(totalPnl) << " (초기예치금 " << krw(initialCash) << " 대비 "
      << pct(totalPnl) << "%)\n";
    if (!since.empty())
        f << "집계 시작: " << since << ", 실제 총자산 " << krw(actualTotalEquity) << "\n"
          << "기타(체결가 차이, 로그 근사 오차 등): " << krw(totalPnl - explainedPnl) << " ("
          << pct(totalPnl - explainedPnl) << "%)\n";

    double impliedInitialCash = actualTotalEquity - totalPnl;
    if (initialCash > 0 && std::abs(impliedInitialCash - initialCash) / initialCash > 0.005) {
        f << "주의: 실제 계좌 총자산(" << krw(actualTotalEquity) << ")과 위 총손익을 거꾸로 맞춰보면 "
             "initial_cash는 " << krw(impliedInitialCash) << "이어야 함 (지금 config.json 값 "
          << krw(initialCash) << "와 불일치) -- config.json의 initial_cash를 이 값으로 맞추면 "
             "이 리포트와 holdings.txt의 누적수익률(%)이 정확해짐.\n";
    }

    f << "\n[실현손익 -- 매도 완료 거래, trades-*.log 기준]\n";
    if (grossBySymbol.empty()) {
        f << "  없음\n";
    } else {
        for (auto& [code, gross] : grossBySymbol) {
            f << "  " << nameByCode[code] << "(" << code << ") 가격변동: " << krw(gross)
              << " (" << pct(gross) << "%)\n";
            for (auto& t : realized) {
                if (t.code != code) continue;
                f << "    - " << t.timestamp << " 사유:" << t.reason << " 순손익 " << krw(t.netProfit)
                  << " (" << pct(t.netProfit) << "%)\n";
            }
        }
    }
    f << "  매매수수료(매수+매도 합계, 매도가 기준 근사): " << krw(-totalFee) << " (" << pct(-totalFee) << "%)\n";
    f << "  증권거래세(매도): " << krw(-totalTax) << " (" << pct(-totalTax) << "%)\n";

    f << "\n[미실현손익 -- 보유 중인 포지션 평가손익]\n";
    if (positionsSnapshot.empty()) {
        f << "  없음\n";
    } else {
        for (auto& [code, pos] : positionsSnapshot) {
            double gross = (pos.lastKnownPrice - pos.avgBuyPrice) * pos.qty;
            f << "  " << pos.name << "(" << pos.code << ") 가격변동: " << krw(gross)
              << " (" << pct(gross) << "%)\n";
        }
        f << "  매수수수료(보유 포지션분, 매도 시 매도수수료+거래세 추가 발생 예정): "
          << krw(-unrealizedBuyFeeTotal) << " (" << pct(-unrealizedBuyFeeTotal) << "%)\n";
    }
}

// Rewrites holdings.txt every 5 seconds regardless of poll_seconds, so "what does the
// bot hold right now" is always answerable by just looking at a file. Also includes a
// cash/total-equity/수익률 summary vs initialCash, so the whole account picture (not
// just positions) is in one file -- initialCash is the config value for mock/sim, and
// for paper/live it's whatever the user set as their reference starting balance (see
// initial_cash in README) since KIS has no API to look up the account's original deposit.
// performance_report.txt (see writePerformanceReport above) is written on the same
// cadence, breaking that overall 수익률 down into where it actually came from.
static void statusWriterLoop(SharedState* shared, std::atomic<bool>* stop, double initialCash,
                              double feeRate, bool rlMode) {
    std::string since; // rl 모드: rl_state.json의 base_date/base_equity부터 집계(그 전 로그는 만료된 이전 계좌)
    while (!stop->load()) {
        if (rlMode) {
            try {
                std::ifstream sf("rl_state.json");
                json st = json::parse(sf);
                double base = st.at("base_equity").get<double>();
                since = st.at("base_date").get<std::string>();
                initialCash = base;
            } catch (const std::exception&) {
                // 파일이 없거나 저장 중 -- 직전 값 유지
            }
        }
        std::map<std::string, Position> positionsSnapshot;
        double totalEquity = 0.0;
        {
            std::lock_guard<std::mutex> lock(shared->mtx);
            std::ofstream f("holdings.txt", std::ios::trunc);
            f << "갱신 시각: " << timestamp() << "\n";
            double stockValue = 0.0;
            if (shared->positions.empty()) {
                f << "보유 종목 없음 (스캔 중)\n";
            } else {
                for (auto& [code, pos] : shared->positions) {
                    double pnl = (pos.lastKnownPrice - pos.avgBuyPrice) * pos.qty;
                    double value = pos.qty * pos.lastKnownPrice;
                    stockValue += value;
                    f << "---\n";
                    f << "보유 종목: " << pos.name << "(" << pos.code << ")\n";
                    f << "수량: " << pos.qty << "주\n";
                    f << "평단가: " << krw(pos.avgBuyPrice) << "\n";
                    f << "현재가: " << krw(pos.lastKnownPrice) << "\n";
                    f << "평가금액: " << krw(value) << "\n";
                    f << "평가손익(세전): " << krw(pnl) << "\n";
                }
            }
            totalEquity = shared->cash + stockValue;
            double profitPct = initialCash > 0 ? (totalEquity - initialCash) / initialCash * 100.0 : 0.0;
            f << "===\n";
            f << "남은 예치금: " << krw(shared->cash) << "\n";
            f << "보유주식 평가금액: " << krw(stockValue) << "\n";
            f << "총자산: " << krw(totalEquity) << "\n";
            f << "초기예치금: " << krw(initialCash) << "\n";
            f << "누적 수익률: " << std::fixed << std::setprecision(2) << profitPct << "%\n";
            positionsSnapshot = shared->positions;
        }
        writePerformanceReport(positionsSnapshot, initialCash, feeRate, totalEquity, since);
        std::this_thread::sleep_for(std::chrono::seconds(5));
    }
}

int main() {
    SetConsoleOutputCP(CP_UTF8); // source strings are UTF-8; console defaults to the system codepage otherwise

    std::ifstream cfgFile("config.json");
    if (!cfgFile) {
        std::cerr << "config.json not found. Copy config.example.json and fill in your credentials.\n";
        return 1;
    }
    json cfg;
    try {
        cfg = json::parse(cfgFile, /*cb=*/nullptr, /*allow_exceptions=*/true, /*ignore_comments=*/true);
    } catch (const std::exception& e) {
        std::cerr << "config.json is empty or not valid JSON: " << e.what() << "\n";
        return 1;
    }

    // mode: "mock" (offline synthetic data, no API/account at all)
    //     | "sim"  (real KIS market data, but orders fill locally -- no 모의투자 signup needed)
    //     | "paper" (KIS 모의투자, real order-simulation server)
    //     | "live" (KIS real trading, real money)
    std::string mode = cfg.value("mode", "mock");
    // mock/sim have no real KIS account to query a balance from, so they track a local
    // virtual cash ledger seeded from this. paper/live ignore it -- they query the real
    // account balance via getBuyableCash() instead.
    double initialCash = cfg.value("initial_cash", 10000000.0);
    std::unique_ptr<IBroker> client;
    if (mode == "mock") {
        client = std::make_unique<MockBroker>(cfg.value("mock_start_price", 70000.0), initialCash);
    } else if (mode == "sim") {
        client = std::make_unique<SimBroker>(cfg.at("appkey"), cfg.at("appsecret"), initialCash);
    } else {
        client = std::make_unique<KisClient>(cfg.at("appkey"), cfg.at("appsecret"),
                                              cfg.at("cano"), cfg.at("acnt_prdt_cd"),
                                              mode == "paper");
    }

    int watchlistSize = cfg.value("watchlist_size", 5);
    // Only the top `deep_scan_limit` candidates by 전일대비율(dayChangePct, free from the
    // ranking call) get the expensive per-candidate daily-close fetch; a golden cross is
    // far more likely on a stock already trending up today. Defaults to watchlistSize
    // (no behavior change) -- lower it to speed up scans over large watchlists.
    int deepScanLimit = cfg.value("deep_scan_limit", watchlistSize);
    // Max concurrent distinct holdings. Raising this diversifies the portfolio but also
    // lengthens every poll cycle -- each held position gets its own price+news fetch
    // (apiPause-spaced) in addition to the scan itself.
    int maxPositions = cfg.value("max_positions", 3);
    // Each new buy (new position or top-up) spends at most this fraction of whatever cash
    // is available *at that moment* -- keeps a single trade from spending the whole
    // account and leaves room for later top-ups/diversification.
    double positionCashFraction = cfg.value("position_cash_fraction", 0.3);
    // Two caps against one candidate winning "best EV" forever and slowly absorbing the
    // whole account through repeated top-ups (its BUY signal can legitimately stay lit for
    // many consecutive polls -- that's not a bug, it just means the crossover condition is
    // still true, so something else has to stop it from monopolizing the portfolio):
    // stop topping up a symbol after this many top-ups (the opening buy doesn't count)...
    int maxTopupsPerSymbol = cfg.value("max_topups_per_symbol", 3);
    // ...and never let one symbol's cost basis exceed this fraction of total account value
    // (buyable cash + all positions marked at last known price).
    double maxPositionValueFraction = cfg.value("max_position_value_fraction", 0.5);
    // A symbol just fully sold can't be freshly bought again for this long -- stops the
    // sell-then-instant-rebuy loop that max_topups_per_symbol/max_position_value_fraction
    // don't cover (those only cap top-ups into an already-open position; once a position is
    // fully closed its counters reset, so nothing else stopped an immediate re-entry).
    int rebuyCooldownSeconds = cfg.value("rebuy_cooldown_seconds", 300);
    // KIS accepting an order (a valid ODNO) only means it was submitted, not that it
    // matched -- an illiquid stock's market order can sit unfilled indefinitely. After
    // paper/live orders we poll the account's real holdings for up to this long, 2s apart,
    // to confirm an actual fill before touching position state or logging a trade.
    int fillConfirmTimeoutSeconds = cfg.value("fill_confirm_timeout_seconds", 10);
    int shortPeriod = cfg.value("sma_short", 5);
    int longPeriod = cfg.value("sma_long", 20);
    int pollSeconds = cfg.value("poll_seconds", 60);
    double feeRate = cfg.value("fee_rate", 0.00015);       // 매매수수료, 매수/매도 양쪽 -- 실제 요율은 증권사/상품에 따라 다름, 확인 필요
    double taxRate = cfg.value("tax_rate", 0.0018);        // 증권거래세, 매도 시에만 -- 시장/시기에 따라 바뀌므로 확인 필요
    double takeProfitPct = cfg.value("take_profit_pct", 0.02); // 수수료/세금 차감 후 이 이상 순이익이면 매도
    double stopLossPct = cfg.value("stop_loss_pct", 0.03); // 수수료/세금 차감 후 이 이상 손실이면 즉시 매도
    // 고정비율 리스크 모델(fixed-fractional risk model) -- 매수 수량을 "이 트레이드가
    // stop_loss_pct에서 손절되면 총자산의 이 비율만큼만 잃는다"는 조건으로 역산함.
    // position_cash_fraction/max_position_value_fraction은 그 위에 안전판으로 계속 적용됨
    // (risk_per_trade_pct로 계산한 수량이 더 크면 그쪽으로 잘림).
    double riskPerTradePct = cfg.value("risk_per_trade_pct", 0.01);
    // 오늘 누적 실현손익(매도 체결분 합)이 총자산의 이 비율 이하로 내려가면 그날은 신규
    // 매수/추가매수/교체매도를 전부 멈춤 -- 보유 종목 모니터링/매도는 계속함(손절/익절은
    // 계속 작동, 새 리스크만 안 늚). trades.log에서 오늘 날짜분을 합산해 복원되므로
    // 재시작해도 같은 날이면 한도 계산이 끊기지 않음.
    double dailyLossLimitPct = cfg.value("daily_loss_limit_pct", 0.05);
    // 이 서킷브레이커 자체를 끄고 싶을 때(예: 백테스트/짧은 검증 실행)를 위한 on/off 스위치.
    bool dailyLossLimitEnabled = cfg.value("daily_loss_limit_enabled", true);
    // 확률 추정 방식 -- "basic"(기본값, probabilityFromTechnicals: 매물대/추세/거래량급증률
    // 휴리스틱) | "ml"(종목별 신경망 genann, third_party/genann.h -- 학습은 스캔마다가
    // 아니라 종목별로 ml_retrain_days가 지났을 때만 하고 ml_models/에 저장해 재사용함) |
    // "wave"(파동분석: strategy.hpp의 probabilityFromWaveAnalysis, 지그재그 스윙+피보나치
    // 되돌림 근사치). 알아볼 수 없는 값은 "basic"으로 취급.
    std::string probabilityMode = cfg.value("probability_mode", "basic");
    int mlRetrainDays = cfg.value("ml_retrain_days", 1);

    // ====== strategy_mode: "scan"(기본, 위 watchlist/EV 기반 자동 종목선정) | "focus"
    // (사용자가 고른 종목만 관찰) ====== 알아볼 수 없는 값은 "scan"으로 처리(다른
    // mode류 필드들과 같은 관례). focus 모드는 거래량순위 스캔/뉴스/EV 계산을 전부
    // 건너뛰고 focus_symbols만 보므로, 아래 focus_* 필드들은 strategy_mode가 "focus"일
    // 때만 쓰이고 scan 모드에서는 무시됨 -- 반대로 watchlist_size/sma_short/sma_long/
    // take_profit_pct/stop_loss_pct/probability_mode/news_feeds 등 위쪽 필드들은
    // "scan" 전용으로 focus 모드에서는 안 읽힘 (단, max_position_value_fraction/
    // daily_loss_limit_*/fee_rate/tax_rate/fill_confirm_timeout_seconds/poll_seconds는
    // 두 모드 공통으로 계속 씀).
    std::string strategyMode = cfg.value("strategy_mode", "scan");
    // focus 모드가 관찰할 종목 코드 목록 (6자리 KRX 코드). scan 모드에서는 무시됨.
    std::vector<std::string> focusSymbols = cfg.value("focus_symbols", std::vector<std::string>{});
    // 기울기를 볼 이동평균선(주) 기간(주 단위) -- 작을수록 단기 등락에 더 민감하게 반응
    int focusWeeklyMaWeeks = cfg.value("focus_weekly_ma_weeks", 10);
    // 신호가 뜰 때마다 종목당 최대 투입액(max_position_value_fraction × 총자산) 중 한
    // 스텝에 늘리거나 줄이는 비율 -- "점차"를 실제로 여러 스텝에 걸치게 하는 값. 작을수록
    // 상한까지 도달하는 데 필요한 스텝(트리거) 수가 늘어나서, 완만해지는 추세가 길게
    // 지속될수록 비중이 계속 따라 늘어남(추세가 짧게 끝나면 상한 전에 그만큼만 매수됨).
    // 기본 0.05 = 상한까지 스텝 20회(사용자 확인, 2026-08-24 -- 기존 기본값 0.2는 5스텝
    // 만에 상한을 다 채워버려서 "추세가 오래갈수록 비중도 더 커진다"는 취지와 안 맞았음).
    double focusScaleStepFraction = cfg.value("focus_scale_step_fraction", 0.05);
    // 같은 종목에 연속으로 비중 확대/축소하는 사이 최소 간격(초) -- 없으면 poll_seconds
    // (기본 5초)마다 계속 매매해서 한 사이클 만에 목표 비중까지 가버려 "점차"가 아니게 됨
    int focusRescaleIntervalSeconds = cfg.value("focus_rescale_interval_seconds", 3600);
    // 이동평균선(주) 기울기 계산에 필요한 최소 주 수(weeksPeriod+2, 기울기 2개 비교)보다
    // 넉넉하게 일봉을 받아옴 -- 기본값 기준 70일이라 100봉/콜 한도(kis_client.cpp) 아래라
    // 페이지네이션 없이 단일 호출로 끝남.
    int focusHistoryDays = (focusWeeklyMaWeeks + 4) * 5;

    // ====== strategy_mode: "rl" -- 강화학습 모델(rl/live/kr_rl.py, 코스피/코스닥 시가총액 상위 100)로
    // 매월 첫 거래일 장 열린 첫 사이클에 목표비중까지 리밸런스, 매일 rl_report_minute(기본 15:20)에 장마감 보고.
    // 매매 내역/수익률은 카카오톡(kakao_bridge)으로 전송. scan/focus 전용 필드는 안 읽힘.
    std::string rlPython = cfg.value("rl_python", std::string("python"));
    double rlCashReserve = cfg.value("rl_cash_reserve", 0.02);      // 시장가 매수 증거금/수수료 여유
    double rlMinTradeKrw = cfg.value("rl_min_trade_krw", 200000.0); // 이보다 작은 조정은 생략(회전율 비용)
    double rlMinTradeFrac = cfg.value("rl_min_trade_frac", 0.25);   // 보유/목표의 이 비율 미만 조정도 생략
    double rlAllocCap = cfg.value("rl_alloc_cap", 2.0);            // 1주가 목표금액의 이 배수 이하면 비싼 종목도 1주 담음(1 = 내림만)
    bool rlAllocFill = cfg.value("rl_alloc_fill", true);           // 남는 현금을 담긴 종목에 고르게 1주씩 재배분
    int rlReportMinute = cfg.value("rl_report_minute", 15 * 60 + 20);
    // rl 모드 오류 카톡 알림(하루 1회, rl_alert_date.txt로 중복 방지) -- 모의투자 기간/앱키 만료처럼
    // 사람이 조치해야 하는 계좌/API 오류를 바로 알기 위함(2026-11-13 계좌 만료로 봇이 며칠 실패한 사례).
    auto rlAlert = [&](const std::string& what) {
        if (strategyMode != "rl") return;
        std::string today = timestamp().substr(0, 10);
        { std::ifstream f("rl_alert_date.txt"); std::string d; if (f >> d && d == today) return; }
        std::ofstream("rl_alert_date.txt") << today;
        std::string msg = "[국내 RL 모의투자] 오류 -- 확인 필요\n" + what +
            "\n(모의투자 기간 만료/앱키 만료/KIS 장애 가능 -- eFriend 모의투자, KIS Developers에서 계좌 상태 확인)";
        { std::ofstream f("rl_message.txt", std::ios::binary); f << msg; }
        std::string cmd = "\"\"" + rlPython + "\" -m rl.live.kr_rl send --file rl_message.txt >> rl_python.log 2>&1\"";
        std::system(cmd.c_str());
        log("[RL] 오류 카톡 알림: " + what);
    };
    // 재학습 시에만 쓰는 긴 일봉 히스토리(스캔용 짧은 히스토리와 별도 조회) 및 라벨링에
    // 쓰는 관측 구간(익절/손절 중 먼저 닿는 쪽으로 라벨) -- 둘 다 사용자별로 바뀔 값이
    // 아니라 config로 안 빼고 여기 상수로 둠(다른 kEventLookaheadDays류와 같은 관례).
    // ~3년치 거래일(코스피/코스닥 연 거래일수 약 245~250일 기준 근사치, 튜닝된 값 아님) --
    // 종목당 하루 한 번(ml_retrain_days) 재학습할 때만 이만큼 fetch(getDailyBars가
    // 100봉/콜 한도를 내부에서 페이지네이션으로 넘김, kis_client.cpp 참고). 사용자 요청으로
    // 100봉 -> 3년치로 확장(2026-08-15) -- 표본이 늘어야 종목별 신경망이 노이즈가 아니라
    // 진짜 패턴을 배울 여지가 생긴다는 판단.
    const int kMlTrainingDays = 750;
    const int kMlLabelLookaheadDays = 5;
    MlModelStore mlStore("ml_models");
    std::vector<std::string> newsFeeds = cfg.value("news_feeds", std::vector<std::string>{
        "https://www.mk.co.kr/rss/50200011/",
        "https://www.hankyung.com/feed/economy",
        "https://www.yna.co.kr/rss/economy.xml",
    });
    // Optional -- free registration at developers.naver.com. Blank means Naver search is
    // silently skipped (logged once below, not per-scan, so a missing key doesn't look
    // identical to "no results today").
    std::string naverClientId = cfg.value("naver_client_id", "");
    std::string naverClientSecret = cfg.value("naver_client_secret", "");
    NewsCrawler news(newsFeeds, naverClientId, naverClientSecret);
    StockTagStore tagStore("stock_tags.json");
    // 배당일/법률·정치 이벤트 등 "날짜가 정해진" 재료 -- 무료 API로 안정적으로 커버가
    // 안 돼서(DART 배당, 선거/입법 일정 전부 별도 키/스크래핑 필요) 수동 큐레이션 파일로
    // 둠. events.json.example 참고, 파일 없으면 그냥 빈 목록(배수 항상 1.0).
    auto eventCalendar = loadEventCalendar("events.json");
    log("이벤트 캘린더 " + std::to_string(eventCalendar.size()) + "건 로드");

    if (strategyMode == "rl") {
        log("starting trading bot: mode=" + mode + " strategy_mode=rl (rl/live/kr_rl.py 모델, 월 1회 리밸런스, 매일 장마감 카톡 보고)");
    } else if (strategyMode == "focus") {
        std::string symList;
        for (auto& s : focusSymbols) symList += (symList.empty() ? "" : ",") + s;
        log("starting trading bot: mode=" + mode + " strategy_mode=focus 종목=[" + symList +
            "] 이평(주" + std::to_string(focusWeeklyMaWeeks) + ") 기울기 기반 비중조절");
    } else {
        log("starting trading bot: watchlist=" + std::to_string(watchlistSize) + " sma(" +
            std::to_string(shortPeriod) + "," + std::to_string(longPeriod) + ") take_profit=" +
            std::to_string(takeProfitPct * 100) + "% mode=" + mode + " probability_mode=" + probabilityMode);
        if (naverClientId.empty() || naverClientSecret.empty())
            log("네이버뉴스 비활성화: naver_client_id/naver_client_secret 미설정");
    }

    // KIS (especially 모의투자) rate-limits aggressively (EGW00201, "초당 거래건수를
    // 초과하였습니다") -- transient, resolves on its own within a couple seconds. Retry
    // indefinitely rather than giving up, since this call runs once at startup and the
    // trading loop must not start against a stale/empty view of the account.
    auto retryUntilSuccess = [&](auto&& fn, const std::string& what) {
        for (int fails = 1;; fails++) {
            try {
                return fn();
            } catch (const std::exception& e) {
                log(what + " 실패, 재시도: " + e.what());
                if (fails == 10) rlAlert(what + " 10회 연속 실패: " + e.what());
                std::this_thread::sleep_for(std::chrono::seconds(3));
            }
        }
    };

    // 인증도 같은 이유로 재시도 대상 -- 2026-09-14 09:00:14에 WinHTTP 타임아웃
    // (GetLastError=12002) 한 번으로 authenticate()가 예외를 던지고 main()이 그대로
    // 종료돼서, 그날 하루 봇이 통째로 안 뜬 채 다음 날 09:00까지 멈춰 있었던 사례가 있음
    // (appkey/appsecret이 실제로 잘못된 경우에도 계속 재시도하게 되지만, 15:35 자동종료
    // 스케줄이 그 경우의 백스톱 역할을 함).
    retryUntilSuccess([&] { client->authenticate(); return true; }, "KIS 인증");
    if (mode == "mock") log("using local mock broker (no network, no account)");
    else if (mode == "sim") log("authenticated with KIS API (live quotes, orders fill locally, no real money)");
    else log("authenticated with KIS API");

    if (mode != "mock") {
        try {
            log("매수가능금액: " + krw(client->getBuyableCash()));
        } catch (const std::exception& e) {
            log(std::string("매수가능금액 조회 실패: ") + e.what());
        }
    }

    // KIS (especially 모의투자) rate-limits to roughly 1 call/sec; space out requests generously.
    // Mock mode is local computation, not a real API, so there's nothing to pace.
    const auto apiPause = std::chrono::milliseconds(mode == "mock" ? 0 : 1100);

    // Daily loss circuit breaker state -- restored from trades.log so a restart on the
    // same calendar day doesn't reset the counter and let more risk back in.
    std::string todayDate = timestamp().substr(0, 10);
    double todayRealizedPnl = loadTodaysRealizedPnl(todayDate);
    if (todayRealizedPnl != 0.0)
        log("오늘(" + todayDate + ") 누적 실현손익 복원: " + krw(todayRealizedPnl));
    auto rolloverIfNewDay = [&]() {
        std::string nowDate = timestamp().substr(0, 10);
        if (nowDate != todayDate) {
            todayDate = nowDate;
            todayRealizedPnl = 0.0;
            log("날짜 변경 감지 (" + todayDate + ") -- 일일 손실 한도 카운터 초기화");
        }
    };

    SharedState shared;

    // Orders from a previous run that never got confirmed (see fill-confirmation below)
    // can still be sitting unfilled in the account -- cancel them before doing anything
    // else, so a restart doesn't start with old orders lurking that could fill later on
    // their own and silently create a position the bot never decided to open. KIS has no
    // API to *list* pending orders on a paper account (confirmed live: rejected outright),
    // so the local ledger of "orders this bot placed but never resolved" is the only way
    // to know what to clean up there; live accounts get that cross-checked against the
    // real listing API too, in case something outside this ledger (e.g. a manual order)
    // is also outstanding.
    if (mode == "paper" || mode == "live") {
        auto toCancel = ledgerLoad();
        if (mode == "live") {
            auto listed = retryUntilSuccess([&] { return client->getPendingOrders(); }, "미체결 주문 조회");
            std::this_thread::sleep_for(apiPause);
            for (auto& order : listed)
                if (std::find(toCancel.begin(), toCancel.end(), order.odno) == toCancel.end())
                    toCancel.push_back(order.odno);
        }

        if (toCancel.empty()) {
            log("취소할 미체결 주문 없음");
        } else {
            log("미체결 주문 " + std::to_string(toCancel.size()) + "건 취소 시도...");
            for (auto& odno : toCancel) {
                bool cancelled = false;
                for (int attempt = 0; attempt < 5 && !cancelled; attempt++) {
                    try {
                        client->cancelOrder(odno);
                        cancelled = true;
                    } catch (const std::exception& e) {
                        log("  주문번호 " + odno + " 취소 시도 실패(" + std::to_string(attempt + 1) +
                            "/5): " + e.what());
                        std::this_thread::sleep_for(std::chrono::seconds(2));
                    }
                }
                std::this_thread::sleep_for(apiPause);
                if (cancelled) {
                    log("  취소: 주문번호 " + odno);
                    ledgerRemove(odno);
                } else {
                    log("  주문번호 " + odno + " 취소 최종 실패 -- 이미 체결/취소됐을 수 있음, "
                        "장부에서 제거(재시도해도 계속 실패할 주문을 매 실행마다 다시 시도하지 않도록)");
                    ledgerRemove(odno);
                }
            }
        }
    }

    // The bot keeps no local persistence -- a restart otherwise starts from a blank
    // `positions` map even though the real KIS account still holds whatever a previous
    // run bought. Rebuild in-memory positions from the account itself before the main
    // loop starts, so a restart doesn't orphan (stop monitoring/selling) existing holdings.
    if (mode == "paper" || mode == "live") {
        auto holdings = retryUntilSuccess([&] { return client->getHoldings(); }, "실계좌 보유 종목 조회");
        std::this_thread::sleep_for(apiPause);
        if (holdings.empty()) {
            log("실계좌 보유 종목 없음 (빈 상태로 시작)");
        } else {
            log("실계좌 보유 종목 " + std::to_string(holdings.size()) + "개 발견 -- 포지션 복원 중...");
            for (auto& h : holdings) {
                std::string label = h.name + "(" + h.code + ")";
                auto bars = retryUntilSuccess([&] { return client->getDailyBars(h.code, longPeriod + 5); },
                                              "  " + label + " 일봉 조회");
                std::this_thread::sleep_for(apiPause);
                Position p;
                p.code = h.code;
                p.name = h.name;
                p.qty = h.qty;
                p.avgBuyPrice = h.avgBuyPrice;
                p.lastKnownPrice = h.avgBuyPrice;
                // rl은 15:22 보고 전까지 현재가를 안 읽음 -- 평단가로 두면 재시작 뒤 평가손익이 0으로 보임
                if (strategyMode == "rl" && !bars.empty()) p.lastKnownPrice = bars.back().close;
                for (auto& bar : bars) p.baseCloses.push_back(bar.close);
                p.baseBars = bars;
                { std::lock_guard<std::mutex> lock(shared.mtx); shared.positions[h.code] = p; }
                log("  복원: " + label + " " + std::to_string(h.qty) + "주, 평단가 " + krw(h.avgBuyPrice));
            }
        }
    }

    try {
        double startCash = strategyMode == "rl" ? client->getAccountCash() : client->getBuyableCash();
        std::lock_guard<std::mutex> lock(shared.mtx);
        shared.cash = startCash;
    } catch (const std::exception&) {
        // best-effort -- holdings.txt shows 0 until the first poll cycle refreshes it below
    }

    std::atomic<bool> stopStatusWriter{false};
    std::thread statusThread(statusWriterLoop, &shared, &stopStatusWriter, initialCash, feeRate,
                             strategyMode == "rl");

    // Only paper/live actually submit orders to KIS, which rejects everything outside
    // regular hours ("모의투자 장종료 입니다") -- gate on it so a closed market doesn't
    // burn a full scan's worth of API calls (and pacing time) on a guaranteed rejection.
    bool needsMarketHours = (mode == "paper" || mode == "live");

    // Only meaningful for paper/live -- mock/sim fill synchronously inside
    // placeMarketOrder itself, and their getHoldings() always returns empty (their
    // "account" is just this process's memory, nothing external to poll). Confirms
    // whether an order actually matched (not just got accepted) by polling the real
    // account's held qty for `code` every 2s until it reaches `targetQty` or time runs
    // out. Returns the qty actually observed (may equal, be between, or still equal the
    // pre-order qty -- caller interprets full/partial/no fill from that), or -1 if every
    // single poll's query itself failed (network trouble, not a fill-status answer).
    auto pollForQty = [&](const std::string& code, int targetQty, int timeoutSeconds) -> int {
        int observed = -1;
        for (int elapsed = 0; elapsed < timeoutSeconds; elapsed += 2) {
            std::this_thread::sleep_for(std::chrono::seconds(2));
            try {
                auto holdings = client->getHoldings();
                observed = 0;
                for (auto& h : holdings) {
                    if (h.code == code) { observed = h.qty; break; }
                }
                if (observed == targetQty) return observed;
            } catch (const std::exception&) {
                // transient query failure -- leave `observed` as-is and try again next tick
            }
        }
        return observed;
    };

    // Shared by Phase A (held-position monitoring) and Phase B (scan candidates): dispatches
    // on probabilityMode. "wave" is a pure local computation (no extra API call). "ml"
    // retrains `code`'s model if it's due (fetches kMlTrainingDays of history -- several extra
    // paginated API calls since that's well past getDailyBars' ~100-row-per-call cap, see
    // kis_client.cpp, but only on the rare cycle a retrain is actually due, not every poll) and
    // predicts with it; returns -1 when the symbol simply doesn't have enough trading
    // history to ever train a model (e.g. a recent IPO like 마키나락스/477850) -- callers
    // treat that as "exclude this symbol" instead of quietly reusing the technical
    // heuristic ml mode was turned on to replace. Anything else (including "basic") just
    // returns the technical-signal probability already computed by the caller.
    auto resolveProbability = [&](const std::string& code, const std::string& label,
                                   const MlFeatures& features, double technicalProbability,
                                   const std::vector<DailyBar>& bars, double currentPrice) -> double {
        if (probabilityMode == "wave") return probabilityFromWaveAnalysis(bars, currentPrice);
        if (probabilityMode != "ml") return technicalProbability;
        std::string today = timestamp().substr(0, 10);
        bool insufficientData = false;
        if (mlStore.needsRetrain(code, mlRetrainDays, today)) {
            try {
                auto trainBars = client->getDailyBars(code, kMlTrainingDays);
                std::this_thread::sleep_for(apiPause);
                int n = mlStore.train(code, trainBars, takeProfitPct, stopLossPct,
                                       kMlLabelLookaheadDays, shortPeriod, longPeriod, today);
                if (n > 0) {
                    log("  " + label + " ML 모델 재학습 완료 (표본 " + std::to_string(n) + "개)");
                } else {
                    log("  " + label + " ML 학습 데이터 부족(표본 부족) -- 매수/로테이션 대상에서 제외");
                    insufficientData = true;
                }
            } catch (const std::exception& e) {
                log("  " + label + " ML 학습용 일봉 조회 실패: " + e.what());
            }
        }
        double mlProb = mlStore.predict(code, features);
        if (mlProb >= 0) return mlProb;
        if (insufficientData) return -1.0; // never trainable so far -- exclude, don't fall back
        return technicalProbability; // transient fetch failure / not due yet -- fall back as before
    };

    // Shared by Phase A (dead-cross/take-profit/stop-loss sells), Phase B (rotation
    // evictions), and focus mode's scale-out -- places the sell order, confirms the fill
    // (paper/live), logs it, and updates/removes the position + frees cash for whatever
    // runs next. `sellQty` defaults to the whole position (Phase A/B always fully exit);
    // focus mode passes a smaller qty to scale a position down gradually instead of
    // liquidating it in one shot.
    auto sellPosition = [&](const Position& p, double current, const std::string& reason, int sellQty = -1) -> int {
        int qtyToSell = sellQty < 0 ? p.qty : sellQty;
        auto odno = client->placeMarketOrder(p.code, IBroker::Side::Sell, qtyToSell, feeRate, taxRate);
        std::string label = p.name + "(" + p.code + ")";
        bool tracked = (mode == "paper" || mode == "live");
        if (tracked) ledgerAppend(odno);

        int targetRemaining = p.qty - qtyToSell; // 0 for a full exit, >0 for a partial scale-out
        int remainingQty = targetRemaining; // mock/sim: synchronous, always fully filled
        if (tracked) {
            int observed = pollForQty(p.code, targetRemaining, fillConfirmTimeoutSeconds);
            remainingQty = observed < 0 ? p.qty : observed; // couldn't confirm -> assume nothing sold
        }
        int soldQty = p.qty - remainingQty;

        if (tracked) {
            if (remainingQty > targetRemaining) {
                // Anything still unfilled after the confirmation window doesn't get left
                // dangling -- cancel it now rather than letting it sit and maybe fill
                // asynchronously later, invisibly to whatever the bot decides next.
                try {
                    client->cancelOrder(odno);
                    ledgerRemove(odno);
                } catch (const std::exception& e) {
                    log("  " + label + " 잔여 미체결분 취소 실패(다음 실행에서 재시도): " + e.what());
                }
            } else {
                ledgerRemove(odno);
            }
        }

        if (soldQty <= 0) {
            log("매도 미체결: " + label + " " + std::to_string(qtyToSell) + "주 주문했으나 " +
                std::to_string(fillConfirmTimeoutSeconds) + "초 내 체결 확인 안 됨 (주문번호 " + odno +
                "), 포지션 유지 -- 다음 poll에서 다시 판단");
            return 0;
        }

        double netPct = netProfitPct(p.avgBuyPrice, current, feeRate, taxRate);
        double netProfit = netPct * p.avgBuyPrice * soldQty;
        std::string fillNote = soldQty < qtyToSell
            ? " (부분체결 " + std::to_string(soldQty) + "/" + std::to_string(qtyToSell) + "주)" : "";
        log("<<< 매도 체결: " + label + " " + std::to_string(soldQty) + "주 @ " + krw(current) +
            " (주문번호 " + odno + ", 사유 " + reason + ")" + fillNote +
            ", 수수료/세금 차감 순손익 " + krw(netProfit));
        logTrade("SELL", p.code, p.name, soldQty, current, feeRate, taxRate, netProfit, reason);
        todayRealizedPnl += netProfit;

        std::lock_guard<std::mutex> lock(shared.mtx);
        if (remainingQty <= 0) {
            shared.positions.erase(p.code);
            shared.recentlySold[p.code] = std::chrono::steady_clock::now();
        } else {
            auto it = shared.positions.find(p.code);
            if (it != shared.positions.end()) it->second.qty = remainingQty;
        }
        return soldQty;
    };

    // focus 모드 전용 매수 헬퍼(Phase B의 매수 코드는 topUps/밸류에이션 부기까지 같이
    // 하므로 그대로 재사용하지 않고 따로 둠) -- 주문/체결확인/장부 처리는 Phase B와 동일한
    // 패턴, 포지션 갱신만 단순화(가중평균 평단가만 유지).
    auto buyIntoPosition = [&](const std::string& code, const std::string& name, double current,
                               int qty, const std::string& reason) -> int {
        auto odno = client->placeMarketOrder(code, IBroker::Side::Buy, qty, feeRate, taxRate);
        std::string label = name + "(" + code + ")";
        bool tracked = (mode == "paper" || mode == "live");
        if (tracked) ledgerAppend(odno);

        int filledQty = qty; // mock/sim: synchronous, always fully filled
        if (tracked) {
            int priorQty = 0;
            { std::lock_guard<std::mutex> lock(shared.mtx);
              auto it = shared.positions.find(code);
              if (it != shared.positions.end()) priorQty = it->second.qty; }
            int observed = pollForQty(code, priorQty + qty, fillConfirmTimeoutSeconds);
            filledQty = observed < 0 ? 0 : std::max(0, observed - priorQty);
        }

        if (tracked) {
            if (filledQty < qty) {
                try {
                    client->cancelOrder(odno);
                    ledgerRemove(odno);
                } catch (const std::exception& e) {
                    log("  " + label + " 잔여 미체결분 취소 실패(다음 실행에서 재시도): " + e.what());
                }
            } else {
                ledgerRemove(odno);
            }
        }

        if (filledQty < 1) {
            log("매수 미체결: " + label + " " + std::to_string(qty) + "주 주문했으나 " +
                std::to_string(fillConfirmTimeoutSeconds) + "초 내 체결 확인 안 됨 (주문번호 " + odno + ")");
            return 0;
        }

        bool toppedUp = false;
        {
            std::lock_guard<std::mutex> lock(shared.mtx);
            auto& p = shared.positions[code];
            if (p.qty > 0) {
                p.avgBuyPrice = (p.avgBuyPrice * p.qty + current * filledQty) / (p.qty + filledQty);
                p.qty += filledQty;
                toppedUp = true;
            } else {
                p.code = code;
                p.name = name;
                p.qty = filledQty;
                p.avgBuyPrice = current;
            }
            p.lastKnownPrice = current;
        }
        std::string fillNote = filledQty < qty
            ? " (부분체결 " + std::to_string(filledQty) + "/" + std::to_string(qty) + "주)" : "";
        log(">>> " + std::string(toppedUp ? "비중확대" : "매수") + " 체결: " + label + " " +
            std::to_string(filledQty) + "주 @ " + krw(current) + fillNote + " (주문번호 " + odno +
            ", 사유 " + reason + ")");
        logTrade("BUY", code, name, filledQty, current, feeRate, 0.0, 0.0, reason);
        return filledQty;
    };

    // focus 모드: 같은 종목에 연속으로 비중을 조정하는 사이 focus_rescale_interval_seconds
    // 만큼 간격을 두기 위한 마지막 조정 시각 기록 -- 메인 루프가 단일 스레드라 SharedState에
    // 안 넣고 로컬 변수로 충분함(scan 모드의 recentlySold와 같은 발상, 다만 그건 여러
    // 스레드가 읽는 holdings.txt 리포트와 무관해서 굳이 shared에 안 넣음).
    std::map<std::string, std::chrono::steady_clock::time_point> lastFocusScale;

    // ---- strategy_mode "rl" 헬퍼 ----
    // 상태(rl_state.json): rebalanced(마지막 리밸런스일)/rebalanced_month/reported, base_equity/base_date(RL 시작 자산),
    // open_equity(리밸런스 직전 자산), last_close_equity(직전 장마감 자산), trades(오늘 매매 목록)
    // -- 재시작해도 같은 달 두 번 리밸런스하지 않게 파일로 남김.
    const std::string kRlState = "rl_state.json";
    auto rlLoadState = [&]() {
        json s = json::object();
        std::ifstream f(kRlState);
        if (f) { try { s = json::parse(f); } catch (...) {} }
        return s;
    };
    auto rlSaveState = [&](const json& s) { std::ofstream(kRlState) << s.dump(1); };
    auto rlPy = [&](const std::string& args) {
        // cmd /c 규칙상 전체를 한 번 더 따옴표로 감쌈. 출력은 rl_python.log에 누적.
        std::string cmd = "\"\"" + rlPython + "\" -m rl.live.kr_rl " + args + " >> rl_python.log 2>&1\"";
        return std::system(cmd.c_str());
    };
    auto rlNotify = [&](const std::string& msg) {
        { std::ofstream f("rl_message.txt", std::ios::binary); f << msg; }
        int rc = rlPy("send --file rl_message.txt");
        if (rc != 0) log("[RL] 카톡 전송 스크립트 실패(rc=" + std::to_string(rc) + ") -- 매매와 무관, 계속");
    };
    auto pct = [](double v) {
        std::ostringstream o; o << std::showpos << std::fixed << std::setprecision(2) << v * 100 << "%";
        return o.str();
    };
    // 계좌를 다시 읽어 포지션/현금을 실계좌 기준으로 맞추고 보유 종목 현재가로 총자산 계산.
    // mock/sim은 getHoldings가 비어 있으므로 메모리 포지션을 그대로 씀.
    auto rlSnapshot = [&](std::map<std::string, double>& prices, double& cash) -> double {
        bool tracked = (mode == "paper" || mode == "live");
        if (tracked) {
            auto holdings = client->getHoldings();
            std::this_thread::sleep_for(apiPause);
            std::lock_guard<std::mutex> lock(shared.mtx);
            std::map<std::string, Position> fresh;
            for (auto& h : holdings) {
                if (h.qty <= 0) continue;
                Position p = shared.positions.count(h.code) ? shared.positions[h.code] : Position{};
                p.code = h.code; p.name = h.name; p.qty = h.qty; p.avgBuyPrice = h.avgBuyPrice;
                if (p.lastKnownPrice <= 0) p.lastKnownPrice = h.avgBuyPrice;
                fresh[h.code] = p;
            }
            shared.positions = fresh;
        }
        cash = client->getAccountCash(); // 주문가능금액(99.5%)이 아니라 실제 예수금
        std::this_thread::sleep_for(apiPause);
        std::vector<Position> snap;
        { std::lock_guard<std::mutex> lock(shared.mtx); shared.cash = cash;
          for (auto& [c, p] : shared.positions) snap.push_back(p); }
        double equity = cash;
        for (auto& p : snap) {
            double px = p.lastKnownPrice;
            try { px = client->getCurrentPrice(p.code); } catch (const std::exception& e) {
                log("[RL] " + p.name + "(" + p.code + ") 현재가 조회 실패, 직전가 사용: " + e.what());
            }
            std::this_thread::sleep_for(apiPause);
            prices[p.code] = px;
            equity += px * p.qty;
            std::lock_guard<std::mutex> lock(shared.mtx);
            if (shared.positions.count(p.code)) shared.positions[p.code].lastKnownPrice = px;
        }
        return equity;
    };

    // 월 1회 리밸런스. true = 이번 달 완료(성공 처리), false = 나중에 재시도.
    auto rlRebalance = [&](json& st, const std::string& today) -> bool {
        std::map<std::string, double> px;
        double cash = 0;
        double equity = rlSnapshot(px, cash);
        log("[RL] 리밸런스 시작: 현금 " + krw(cash) + ", 총자산 " + krw(equity));
        if (equity <= 0) { log("[RL] 총자산 0 -- 계좌 확인 필요"); rlAlert("계좌 총자산 0원으로 조회됨"); return false; }

        json tg;
        auto readTargets = [&] {
            std::ifstream f("rl_targets.json");
            if (!f) return false;
            try { tg = json::parse(f); } catch (...) { return false; }
            return tg.value("generated", std::string()) == today;
        };
        if (!readTargets()) {
            json hj; hj["cash"] = cash; hj["values"] = json::object();
            { std::lock_guard<std::mutex> lock(shared.mtx);
              for (auto& [c, p] : shared.positions) hj["values"][c] = px[c] * p.qty; }
            std::ofstream("rl_holdings.json") << hj.dump();
            log("[RL] 목표비중 계산 중(python -m rl.live.kr_rl targets, 수 분 소요)...");
            int rc = rlPy("targets --holdings rl_holdings.json --out rl_targets.json");
            if (rc != 0 || !readTargets()) {
                log("[RL] 목표비중 계산 실패(rc=" + std::to_string(rc) + ", rl_python.log 확인) -- 나중에 재시도");
                rlAlert("목표비중 계산 실패(rl_python.log 확인, 데이터 소스 문제 가능)");
                return false;
            }
        }
        std::map<std::string, double> w;
        for (auto& [c, v] : tg["weights"].items()) w[c] = v.get<double>();
        log("[RL] 목표: " + std::to_string(w.size()) + "종목, 현금비중 " + pct(tg.value("cash_weight", 0.0)) +
            " (기준 종가 " + tg.value("asof", std::string("?")) + ")");

        struct Plan { std::string code; int delta; double price; };
        std::vector<Plan> sells, buys;
        std::set<std::string> codes;
        std::map<std::string, Position> held;
        { std::lock_guard<std::mutex> lock(shared.mtx); held = shared.positions; }
        for (auto& [c, p] : held) codes.insert(c);
        for (auto& [c, x] : w) codes.insert(c);
        double investable = equity * (1 - rlCashReserve);
        std::map<std::string, double> quote;
        for (auto& c : codes) {
            double price = 0;
            if (px.count(c)) price = px[c];
            else {
                try { price = client->getCurrentPrice(c); } catch (const std::exception& e) {
                    log("[RL] " + c + " 현재가 조회 실패 -- 이번엔 건너뜀: " + e.what());
                }
                std::this_thread::sleep_for(apiPause);
            }
            if (price > 0) quote[c] = price;
        }
        auto shares = rlWholeShares(w, quote, investable, rlAllocCap, rlAllocFill);
        double planned = 0;
        for (auto& [c, q] : shares) planned += q * quote[c];
        log("[RL] 정수주 배분: 목표 투자비중 " + pct(planned / equity) + ", 시세 " + std::to_string(quote.size()) + "/" +
            std::to_string(codes.size()) + "종목");
        for (auto& [c, price] : quote) {
            int cur = held.count(c) ? held[c].qty : 0;
            int tgt = shares.count(c) ? shares[c] : 0;
            int delta = tgt - cur;
            if (delta == 0) continue;
            double dv = std::abs(delta) * price;
            // 전량 정리는 항상, 그 외 작은 조정은 생략(학습 때보다 비용을 줄이는 쪽)
            if (tgt > 0 && (dv < rlMinTradeKrw || dv < rlMinTradeFrac * std::max(tgt, cur) * price)) continue;
            (delta < 0 ? sells : buys).push_back({c, delta, price});
        }
        log("[RL] 계획: 매도 " + std::to_string(sells.size()) + "건, 매수 " + std::to_string(buys.size()) + "건");

        // 종목명: 매도는 계좌 잔고의 이름, 매수는 rl_targets.json의 names(KIS 모의투자 현재가 API는 이름을 안 줌)
        auto nameOf = [&](const std::string& c) {
            if (held.count(c) && !held[c].name.empty() && held[c].name != c) return held[c].name;
            if (tg.contains("names") && tg["names"].contains(c)) return tg["names"][c].get<std::string>();
            return c;
        };
        // 카톡 표 한 줄: 종목 | 수량 | 가격 | 금액 (가격 = 주문 직전 조회가, 시장가라 실제 체결가와 약간 다를 수 있음)
        auto row = [&](const std::string& name, int q, int planned, double price) {
            return name + " | " + std::to_string(q) + "주" +
                   (q < planned ? "(" + std::to_string(q) + "/" + std::to_string(planned) + ")" : "") +
                   " | " + krwc(price) + " | " + krwc(price * q);
        };
        std::vector<std::string> sold, bought, failed;
        double soldAmt = 0, boughtAmt = 0;
        int attempted = 0, errors = 0;
        for (auto& o : sells) {
            attempted++;
            Position p = held[o.code];
            p.name = nameOf(o.code);
            try {
                int q = sellPosition(p, o.price, "RL리밸런스", -o.delta);
                if (q > 0) { sold.push_back(row(p.name, q, -o.delta, o.price)); soldAmt += q * o.price; }
                else failed.push_back(p.name + " 매도 미체결");
            } catch (const std::exception& e) {
                errors++; failed.push_back(p.name + " 매도 실패");
                log("[RL] " + p.name + "(" + o.code + ") 매도 실패: " + e.what());
            }
            std::this_thread::sleep_for(apiPause);
        }
        try { cash = client->getBuyableCash(); } catch (const std::exception&) {}
        std::this_thread::sleep_for(apiPause);
        std::sort(buys.begin(), buys.end(), [](const Plan& a, const Plan& b) { return a.delta * a.price > b.delta * b.price; });
        for (auto& o : buys) {
            double unit = o.price * (1 + feeRate) * 1.005; // 시장가 체결 슬리피지 여유
            int q = std::min(o.delta, (int)std::floor(cash / unit));
            if (q < 1) { failed.push_back(nameOf(o.code) + " 현금 부족"); continue; }
            attempted++;
            std::string name = nameOf(o.code);
            try {
                int f = buyIntoPosition(o.code, name, o.price, q, "RL리밸런스");
                if (f > 0) {
                    bought.push_back(row(name, f, q, o.price));
                    boughtAmt += f * o.price;
                    cash -= f * unit;
                } else failed.push_back(name + " 매수 미체결");
            } catch (const std::exception& e) {
                errors++; failed.push_back(name + " 매수 실패");
                log("[RL] " + name + "(" + o.code + ") 매수 실패: " + e.what());
            }
            std::this_thread::sleep_for(apiPause);
        }
        if (attempted > 0 && errors == attempted) {
            log("[RL] 주문 전부 거부(휴장일/장운영 문제 가능) -- 나중에 재시도");
            rlAlert("리밸런스 주문 " + std::to_string(attempted) + "건 전부 거부(휴장일이면 무시, 아니면 계좌 확인)");
            return false;
        }

        if (!st.contains("base_equity")) { st["base_equity"] = equity; st["base_date"] = today; }
        st["rebalanced"] = today;
        st["rebalanced_month"] = today.substr(0, 7);
        if (!st.contains("last_close_equity")) st["open_equity"] = equity;
        st["trades"] = {{"sold", sold}, {"bought", bought}, {"failed", failed}};
        rlSaveState(st);

        auto table = [](const std::vector<std::string>& v) {
            if (v.empty()) return std::string("-\n");
            std::string s = "종목 | 수량 | 가격 | 금액\n";
            for (auto& x : v) s += x + "\n";
            return s;
        };
        std::string msg = "[국내 RL 모의투자] " + today + " 리밸런스\n" +
            "기준 종가 " + tg.value("asof", std::string("?")) + " / 총자산 " + krwc(equity) + " (리밸런스 전)\n\n" +
            "■ 매도 " + std::to_string(sold.size()) + "건 (" + krwc(soldAmt) + ")\n" + table(sold) + "\n" +
            "■ 매수 " + std::to_string(bought.size()) + "건 (" + krwc(boughtAmt) + ")\n" + table(bought);
        if (!failed.empty()) {
            msg += "\n■ 미체결/실패 " + std::to_string(failed.size()) + "건\n";
            for (auto& x : failed) msg += x + "\n";
        }
        msg += "\n목표 " + std::to_string(w.size()) + "종목, 현금비중 " + pct(tg.value("cash_weight", 0.0)) +
               "\n(가격 = 주문 직전 조회가, 시장가 체결가와 약간 다를 수 있음)";
        log(msg);
        rlNotify(msg);
        return true;
    };

    // 장마감 보고: 총자산, 일일 수익률(직전 장마감 대비, 첫날은 리밸런스 직전 대비), 누적 수익률(RL 시작 대비).
    auto rlReport = [&](json& st, const std::string& today) {
        std::map<std::string, double> px;
        double cash = 0;
        double equity = rlSnapshot(px, cash);
        double prev = st.value("last_close_equity", st.value("open_equity", equity));
        double base = st.value("base_equity", equity);
        std::vector<std::pair<double, std::string>> top;
        { std::lock_guard<std::mutex> lock(shared.mtx);
          for (auto& [c, p] : shared.positions) top.push_back({px[c] * p.qty, p.name}); }
        std::sort(top.rbegin(), top.rend());
        std::string tops;
        for (size_t i = 0; i < top.size() && i < 5; i++) {
            std::ostringstream o; o << std::fixed << std::setprecision(1) << top[i].first / equity * 100;
            tops += (tops.empty() ? "" : ", ") + top[i].second + " " + o.str() + "%";
        }
        bool tradedToday = st.value("rebalanced", std::string()) == today;
        auto n = [&](const char* k) { return tradedToday && st["trades"].contains(k) ? st["trades"][k].size() : 0; };
        std::string msg = "[국내 RL 모의투자] " + today + " 장마감\n" +
            "총자산 " + krw(equity) + " (현금 " + krw(cash) + ", 보유 " + std::to_string(top.size()) + "종목)\n" +
            "일일 수익률 " + pct(prev > 0 ? equity / prev - 1 : 0) + "\n" +
            "누적 수익률 " + pct(base > 0 ? equity / base - 1 : 0) + " (" + st.value("base_date", today) + " 시작 " + krw(base) + " 대비)\n" +
            (tradedToday ? "오늘 리밸런스: 매수 " + std::to_string(n("bought")) + "건, 매도 " + std::to_string(n("sold")) + "건\n"
                         : "오늘 매매 없음(월 1회 리밸런스, 최근 " + st.value("rebalanced", std::string("-")) + ")\n") +
            "비중 상위: " + (tops.empty() ? "-" : tops);
        st["last_close_equity"] = equity;
        st["reported"] = today;
        rlSaveState(st);
        std::ofstream("rl_equity.csv", std::ios::app) << today << "," << std::fixed << std::setprecision(0) << equity << "\n";
        log(msg);
        rlNotify(msg);
    };
    std::chrono::steady_clock::time_point rlRetryAt{};

    while (true) {
        try {
            rolloverIfNewDay();

            if (needsMarketHours && !isMarketOpen()) {
                log("정규장 시간(평일 09:00~15:30) 외 -- 스캔 건너뜀");
                std::this_thread::sleep_for(std::chrono::seconds(pollSeconds));
                continue;
            }

            // strategy_mode: "rl" -- 하루 1회 목표비중 리밸런스 + 장마감 보고만 하고 나머지 poll은 대기.
            if (strategyMode == "rl") {
                std::string today = timestamp().substr(0, 10);
                int nowMin = std::stoi(timestamp().substr(11, 2)) * 60 + std::stoi(timestamp().substr(14, 2));
                json st = rlLoadState();
                // 리밸런스는 매월 첫 거래일(그 달에 아직 안 했으면) 1회, 장마감 보고는 매일.
                // KIS 조회/주문 예외(계좌 만료 등)는 카톡 알림 후 20분 뒤 재시도.
                try {
                    if (std::chrono::steady_clock::now() < rlRetryAt) {
                    } else if (st.value("rebalanced_month", std::string()) != today.substr(0, 7)) {
                        if (!rlRebalance(st, today))
                            rlRetryAt = std::chrono::steady_clock::now() + std::chrono::minutes(20);
                    } else if (nowMin >= rlReportMinute && st.value("reported", std::string()) != today) {
                        rlReport(st, today);
                    }
                } catch (const std::exception& e) {
                    log(std::string("[RL] KIS 조회/주문 오류: ") + e.what());
                    rlAlert(std::string("KIS 조회/주문 오류: ") + e.what());
                    rlRetryAt = std::chrono::steady_clock::now() + std::chrono::minutes(20);
                }
                std::this_thread::sleep_for(std::chrono::seconds(pollSeconds));
                continue;
            }

            // strategy_mode: "focus" -- 거래량순위 스캔/EV 계산/골든크로스를 전부 건너뛰고
            // focus_symbols만 이동평균선(주) 기울기 모양으로 비중을 점진적으로 조절함.
            // Phase A/B(아래)는 scan 모드 전용이라 이 분기가 그 자리를 대신함.
            if (strategyMode == "focus") {
                double buyableCash = client->getBuyableCash();
                std::this_thread::sleep_for(apiPause);
                double positionsValue = 0.0;
                { std::lock_guard<std::mutex> lock(shared.mtx);
                  shared.cash = buyableCash;
                  for (auto& [code, p] : shared.positions) positionsValue += p.qty * p.lastKnownPrice; }
                double totalEquity = buyableCash + positionsValue;

                // scan 모드와 같은 서킷브레이커 -- 신호원(골든크로스 vs 이평 기울기)이
                // 달라도 "오늘 이미 크게 잃었으면 신규 리스크를 안 늘린다"는 계좌 차원
                // 안전장치는 모드와 무관하게 동일하게 적용.
                bool lossLimitHit = dailyLossLimitEnabled && todayRealizedPnl <= -dailyLossLimitPct * totalEquity;
                bool newRiskAllowed = !lossLimitHit;
                if (lossLimitHit)
                    log("일일 손실 한도 도달 (오늘 실현손익 " + krw(todayRealizedPnl) + ", 한도 -" +
                        krw(dailyLossLimitPct * totalEquity) + ") -- 오늘은 비중확대 중단, 비중축소는 계속");

                for (auto& code : focusSymbols) {
                    std::string name = code;
                    try {
                        name = client->getStockName(code);
                        std::this_thread::sleep_for(apiPause);
                        double current = client->getCurrentPrice(code);
                        std::this_thread::sleep_for(apiPause);
                        auto bars = client->getDailyBars(code, focusHistoryDays);
                        std::this_thread::sleep_for(apiPause);
                        std::vector<double> closes;
                        closes.reserve(bars.size());
                        for (auto& bar : bars) closes.push_back(bar.close);

                        auto weeklyMa = weeklySmaSeries(closes, focusWeeklyMaWeeks);
                        FocusAction action = focusWeeklySlopeSignal(weeklyMa);
                        std::string label = name + "(" + code + ")";

                        Position existing;
                        bool existed;
                        { std::lock_guard<std::mutex> lock(shared.mtx);
                          auto it = shared.positions.find(code);
                          existed = it != shared.positions.end();
                          if (existed) { existing = it->second; it->second.lastKnownPrice = current; } }

                        std::string actionStr = action == FocusAction::ScaleIn ? "비중확대신호" :
                                                 action == FocusAction::ScaleOut ? "비중축소신호" : "HOLD";
                        log(label + " 현재가=" + krw(current) + " 이평(주" + std::to_string(focusWeeklyMaWeeks) +
                            ") 기울기신호=" + actionStr + (existed ? (" 보유=" + std::to_string(existing.qty) + "주") : " 미보유"));

                        if (action == FocusAction::Hold) continue;
                        if (action == FocusAction::ScaleIn && !newRiskAllowed) continue; // 손실한도 -- 비중축소만 허용

                        auto lastIt = lastFocusScale.find(code);
                        if (lastIt != lastFocusScale.end()) {
                            double sinceSeconds = std::chrono::duration_cast<std::chrono::seconds>(
                                std::chrono::steady_clock::now() - lastIt->second).count();
                            if (sinceSeconds < focusRescaleIntervalSeconds) continue; // 아직 재조정 간격 안 지남
                        }

                        double maxPositionValue = maxPositionValueFraction * totalEquity;
                        double stepValue = focusScaleStepFraction * maxPositionValue;

                        if (action == FocusAction::ScaleIn) {
                            double currentValue = existed ? existing.avgBuyPrice * existing.qty : 0.0;
                            double room = maxPositionValue - currentValue;
                            if (room <= 0) continue; // 이미 목표 비중 도달
                            double unitCost = current * (1 + feeRate);
                            int buyQty = (int)std::floor(std::min(stepValue, room) / unitCost);
                            if (buyQty < 1 && buyableCash >= unitCost && room >= unitCost) buyQty = 1;
                            if (buyQty < 1) {
                                log("  " + label + " 비중확대 신호이나 목표 비중에 근접(여유 " + krw(room) +
                                    ") -- 이번 스텝 건너뜀");
                                continue;
                            }
                            if (buyableCash < unitCost * buyQty) {
                                log("  " + label + " 비중확대 신호이나 매수가능금액 부족 -- 건너뜀");
                                continue;
                            }
                            buyIntoPosition(code, name, current, buyQty, "비중확대");
                            buyableCash -= unitCost * buyQty; // 이번 사이클 내 다른 focus 종목 매수와 겹치지 않게 근사 차감
                            lastFocusScale[code] = std::chrono::steady_clock::now();
                        } else { // ScaleOut
                            if (!existed || existing.qty < 1) continue; // 줄일 보유분 자체가 없음
                            int sellQty = std::clamp((int)std::floor(stepValue / current), 1, existing.qty);
                            sellPosition(existing, current, "비중축소", sellQty);
                            lastFocusScale[code] = std::chrono::steady_clock::now();
                        }
                    } catch (const std::exception& e) {
                        log(name + "(" + code + ") focus 모드 처리 실패: " + e.what());
                    }
                }

                std::this_thread::sleep_for(std::chrono::seconds(pollSeconds));
                continue;
            }

            // Phase A: refresh every held position, sell on dead-cross/take-profit/stop-loss.
            // Positions that survive get their freshly computed EV cached in heldEv so a
            // Phase B rotation decision can reuse it instead of re-fetching price/technicals.
            std::vector<Position> heldSnapshot;
            { std::lock_guard<std::mutex> lock(shared.mtx);
              for (auto& [code, p] : shared.positions) heldSnapshot.push_back(p); }

            std::map<std::string, double> heldEv;
            for (auto& p : heldSnapshot) {
                std::string label = p.name + "(" + p.code + ")";
                try {
                    double current = client->getCurrentPrice(p.code);
                    std::this_thread::sleep_for(apiPause);
                    auto closes = p.baseCloses;
                    closes.push_back(current);

                    Signal sig = smaCrossSignal(closes, shortPeriod, longPeriod);
                    double pnl = (current - p.avgBuyPrice) * p.qty;
                    double netPct = netProfitPct(p.avgBuyPrice, current, feeRate, taxRate);

                    // 뉴스 감성 대신 기술적 신호(거래량/추세/매물대 위치)로 확률 추정 --
                    // 단타인데 뉴스는 장기 재료인 경우가 많아 오히려 손실 유발(사용자 확인,
                    // 2026-07-24). p.baseBars는 매수 시점에 캐시된 값(매 poll 재조회 안 함,
                    // baseCloses와 같은 방식).
                    double trendPct = p.baseCloses.empty() ? 0.0 : (current - p.baseCloses.front()) / p.baseCloses.front();
                    double belowRatio = belowPriceVolumeRatio(p.baseBars, current);

                    log(label + " 현재가=" + krw(current) + " 시그널=" + signalStr(sig) + " 보유=" +
                        std::to_string(p.qty) + "주, 평단가 " + krw(p.avgBuyPrice) + ", 평가손익 " + krw(pnl) +
                        ", 순손익률 " + std::to_string(netPct * 100) + "%" +
                        ", 매물대비중(하단) " + std::to_string(belowRatio) +
                        ", 추세 " + std::to_string(trendPct * 100) + "%");

                    { std::lock_guard<std::mutex> lock(shared.mtx);
                      auto it = shared.positions.find(p.code);
                      if (it != shared.positions.end()) it->second.lastKnownPrice = current; }

                    bool takeProfitHit = netPct >= takeProfitPct;
                    bool stopLossHit = netPct <= -stopLossPct;

                    // Dead-cross only acts on its second consecutive poll (see
                    // Position::deadCrossPending) -- 익절/손절 bypass this and fire immediately,
                    // since those protect capital and shouldn't wait a poll to confirm.
                    bool deadCrossNow = sig == Signal::Sell;
                    bool deadCrossConfirmed = false;
                    { std::lock_guard<std::mutex> lock(shared.mtx);
                      auto it = shared.positions.find(p.code);
                      if (it != shared.positions.end()) {
                          deadCrossConfirmed = deadCrossNow && it->second.deadCrossPending;
                          it->second.deadCrossPending = deadCrossNow;
                      } }

                    if (takeProfitHit || stopLossHit || deadCrossConfirmed) {
                        std::string reason = takeProfitHit ? "익절" : stopLossHit ? "손절" : "데드크로스";
                        sellPosition(p, current, reason);
                    } else {
                        if (deadCrossNow)
                            log(label + " 데드크로스 감지 -- 다음 poll에서 재확인되면 매도(노이즈성 순간크로스 방지)");
                        // 100.0 = "거래량 변화 없음"(vol_inrt 중립값), dayChangePct도 0.0(중립) --
                        // 보유 종목은 거래량순위 랭킹 데이터를 다시 조회하지 않으므로(스캔에서
                        // 벗어났을 수도 있어서 애초에 못 구함) 매물대/추세/SMA모멘텀만 실측값으로 씀.
                        MlFeatures feat;
                        feat.trendPct = trendPct;
                        feat.belowRatio = belowRatio;
                        feat.volumeSurgePct = 100.0;
                        feat.smaMomentumVal = smaMomentum(closes, shortPeriod, longPeriod);
                        feat.dayChangePct = 0.0;
                        double technicalProbability = probabilityFromTechnicals(100.0, trendPct, belowRatio);
                        double probability = resolveProbability(p.code, label, feat, technicalProbability,
                                                                  p.baseBars, current);
                        if (probability < 0) {
                            log(label + " ML 학습 데이터 부족 -- 로테이션 비교 대상에서 제외 (보유는 유지, 익절/손절/데드크로스는 계속 적용)");
                        } else {
                            double gain = current * takeProfitPct;
                            heldEv[p.code] = gain * probability;
                        }
                    }
                } catch (const std::exception& e) {
                    log(label + " 모니터링 실패: " + e.what());
                }
            }

            // Daily loss circuit breaker: if today's cumulative realized P&L has already
            // breached the limit, skip Phase B entirely (including the expensive scan) --
            // no new risk today, but Phase A above still runs every poll so existing
            // positions keep getting monitored/sold normally (take-profit/stop-loss/dead
            // cross/bad-news all still fire).
            double buyableCash = client->getBuyableCash();
            std::this_thread::sleep_for(apiPause);
            double otherValue = 0.0;
            { std::lock_guard<std::mutex> lock(shared.mtx);
              shared.cash = buyableCash;
              for (auto& [code, p] : shared.positions) otherValue += p.qty * p.lastKnownPrice; }
            double totalEquity = buyableCash + otherValue;

            if (dailyLossLimitEnabled && todayRealizedPnl <= -dailyLossLimitPct * totalEquity) {
                log("일일 손실 한도 도달 (오늘 실현손익 " + krw(todayRealizedPnl) + ", 한도 -" +
                    krw(dailyLossLimitPct * totalEquity) + ") -- 오늘은 신규 매수 중단, 모니터링/매도만 계속");
                std::this_thread::sleep_for(std::chrono::seconds(pollSeconds));
                continue;
            }

            // Phase B: scan for this cycle's single best opportunity and act on it -- top up
            // an existing position, open a new one if there's room, or evict the
            // worst-performing holding when a clearly better candidate needs the room.
            log("종목 스캔 중 (거래량 상위 " + std::to_string(watchlistSize) + "개)...");
            auto candidates = client->getTopVolumeStocks(watchlistSize);
            std::this_thread::sleep_for(apiPause);
            if ((int)candidates.size() < watchlistSize) {
                log("참고: " + std::to_string(candidates.size()) + "개만 확보됨 (KIS 거래량순위 API는 세그먼트당 "
                    "최대 약 30개까지만 주고, 3개 세그먼트를 합쳐도 최대 약 90개 -- 거기서 레버리지/인버스 "
                    "ETF·ETN을 필터링으로 뺀 나머지만 후보가 됨. watchlist_size를 더 키워도 이 이상은 못 늘어남)");
            }

            // Cheap pre-filter using data the ranking call already gave us for free:
            // only the top `deepScanLimit` by today's % change get the expensive
            // per-candidate daily-close fetch (a golden cross is far more likely on a
            // stock already trending up today than one that's flat or down).
            if ((int)candidates.size() > deepScanLimit) {
                std::sort(candidates.begin(), candidates.end(),
                          [](const StockInfo& a, const StockInfo& b) { return a.dayChangePct > b.dayChangePct; });
                log("전일대비율 기준 상위 " + std::to_string(deepScanLimit) + "개만 정밀 분석 (" +
                    std::to_string(candidates.size() - deepScanLimit) + "개 스킵)");
                candidates.resize(deepScanLimit);
            }

            // mock mode stays fully offline -- no real HTTP calls, including news.
            auto headlines = (mode == "mock") ? std::vector<NewsItem>{} : news.fetchHeadlines();
            log("뉴스 " + std::to_string(headlines.size()) + "건 수집");

            struct BuyCandidate {
                std::string code, name;
                double current;
                double ev;
                std::vector<double> closes;
                // EV 정교화용: probability는 감성 전용으로 그대로 두고(안 건드림), 나머지
                // 3개 신호는 gain에 곱하는 독립적인 배수로 적용 -- 하나의 clamp된
                // probability에 다 합치면 강한 신호가 다른 신호를 집어삼키거나 클램프에서
                // 정보가 사라지는 문제가 있어서(랭킹 동점 처리가 엉망이 됨), 이렇게 분리.
                double gain = 0.0, probability = 0.0;
                double per = 0.0, pbr = 0.0;
                std::vector<DailyBar> bars; // for Position.baseBars once bought (volume-profile input)
                std::string sector;
                double valuationMult = 1.0;  // ①: 동종업계 대비 저평가, buyCandidates 확정 후 2차 계산
                double momentumMult = 1.0;   // ③: 연관종목(태그) 모멘텀 전이
                double interestMult = 1.0;   // ⑤: 뉴스 언급량 + 거래량 급증률
                double eventMult = 1.0;      // 배당일/법률/정치 이벤트 캘린더 (수동 큐레이션)
            };
            std::vector<BuyCandidate> buyCandidates;

            for (auto& c : candidates) {
                std::string label = c.name + "(" + c.code + ")";
                try {
                    // c.price came from the ranking call itself -- no separate quote needed.
                    auto bars = client->getDailyBars(c.code, longPeriod + 5);
                    std::this_thread::sleep_for(apiPause);
                    std::vector<double> closes;
                    closes.reserve(bars.size() + 1);
                    for (auto& bar : bars) closes.push_back(bar.close);
                    closes.push_back(c.price);

                    Signal sig = smaCrossSignal(closes, shortPeriod, longPeriod);

                    if (sig == Signal::Buy) {
                        // 기댓값 = 얻을 이득 x 얻을 확률. 뉴스 감성 대신 기술적 신호로 확률
                        // 추정(사용자 확인, 2026-07-24): 단타 봇인데 뉴스는 장기 재료인 경우가
                        // 많아 오히려 손실을 유발했음 -- 거래량 급증률(이미 있는 c.volumeSurgePct),
                        // 최근 구간 추세, 매물대(가격대별 거래량) 위치로 교체. 매물대 위치가
                        // "실제로 거래된 물량이 지금 가격보다 위/아래 어디 쏠려있나"를 가장
                        // 직접적으로 보여줘서 가장 크게 반영됨(strategy.hpp 참고).
                        double trendPct = bars.empty() ? 0.0 : (c.price - bars.front().close) / bars.front().close;
                        double belowRatio = belowPriceVolumeRatio(bars, c.price);
                        double technicalProbability = probabilityFromTechnicals(c.volumeSurgePct, trendPct, belowRatio);
                        MlFeatures feat;
                        feat.trendPct = trendPct;
                        feat.belowRatio = belowRatio;
                        feat.volumeSurgePct = c.volumeSurgePct;
                        feat.smaMomentumVal = smaMomentum(closes, shortPeriod, longPeriod);
                        feat.dayChangePct = c.dayChangePct;
                        double probability = resolveProbability(c.code, label, feat, technicalProbability,
                                                                  bars, c.price);
                        if (probability < 0) continue; // ML 학습 데이터 부족 -- 이번 사이클 매수 후보에서 제외
                        double gain = c.price * takeProfitPct;

                        // ① PER + 업종(fundamentals) -- BUY 후보에게만 조회(비용 통제).
                        // 밸류에이션 배수는 buyCandidates가 다 모인 뒤 동종업계 평균과
                        // 비교해서 계산(아래 2차 패스).
                        Fundamentals fund;
                        try {
                            fund = client->getFundamentals(c.code);
                            std::this_thread::sleep_for(apiPause);
                        } catch (const std::exception& e) {
                            log("  " + label + " 재무정보 조회 실패: " + e.what());
                        }

                        // ③ 태그 지연 채우기 -- 처음 보는 종목이면 업종 + 헤드라인
                        // co-occurrence로 휴리스틱 태그를 붙여서 저장(근사치, PROGRESS.md 참고).
                        const StockTags* existingTags = tagStore.find(c.code);
                        std::vector<std::string> tagsForC;
                        if (existingTags) {
                            tagsForC = existingTags->tags;
                        } else {
                            if (!fund.sector.empty()) tagsForC.push_back(fund.sector);
                            for (auto& kw : extractCooccurringKeywords(headlines, c.name))
                                if (std::find(tagsForC.begin(), tagsForC.end(), kw) == tagsForC.end())
                                    tagsForC.push_back(kw);
                            tagStore.set(c.code, StockTags{c.name, tagsForC, "", timestamp().substr(0, 10)});
                            if (!tagsForC.empty()) {
                                std::string joined;
                                for (auto& t : tagsForC) joined += (joined.empty() ? "" : ",") + t;
                                log("  " + label + " 휴리스틱 태그 부여: [" + joined + "]");
                            }
                        }

                        // ③ 모멘텀 전이 -- 같은 스캔의 다른 종목 중 오늘 이미 급등했고(임계값
                        // 이상 dayChangePct, 이미 공짜로 있음) 태그가 겹치는 종목이 있으면
                        // 그만큼 가중치를 더함. 태그를 모르는 종목은(아직 안 만난 종목)
                        // 기여분 없음 -- 오류가 아니라 정보 없음으로 취급.
                        const double kSurgeThresholdPct = 5.0; // "오늘 이미 오른" 기준, 튜닝 대상
                        const int kEventLookaheadDays = 14; // 이 안에 든 이벤트만 반영, 튜닝 대상
                        double momentumScore = 0.0;
                        if (!tagsForC.empty()) {
                            for (auto& other : candidates) {
                                if (other.code == c.code || other.dayChangePct < kSurgeThresholdPct) continue;
                                auto* otherTags = tagStore.find(other.code);
                                if (!otherTags) continue;
                                int overlap = 0;
                                for (auto& t : tagsForC)
                                    if (std::find(otherTags->tags.begin(), otherTags->tags.end(), t) !=
                                        otherTags->tags.end())
                                        overlap++;
                                if (overlap > 0) momentumScore += overlap * other.dayChangePct;
                            }
                        }
                        double momentumMult = std::clamp(1.0 + momentumScore * 0.002, 0.8, 1.3);

                        // ⑤ 관심도 -- 이번 스캔에서 이미 모은 헤드라인 풀에서 언급 횟수(단순
                        // 카운트, 롤링 추세는 2단계) + 거래량 급증률(vol_inrt, 100 = 전일과
                        // 동일, 그 이상이면 급증 -- 역시 이미 공짜로 있음).
                        int mentionCount = 0;
                        for (auto& item : headlines) {
                            std::string text = item.title + " " + item.description;
                            if (text.find(c.name) != std::string::npos) mentionCount++;
                        }
                        double interestMult = std::clamp(
                            1.0 + 0.03 * mentionCount + 0.0005 * (c.volumeSurgePct - 100.0), 0.8, 1.3);

                        // 이벤트 배수 -- 종목코드/업종·테마 태그/"ALL" 중 하나로 매칭되는
                        // 예정된 이벤트(배당일/법률/정치 일정)가 event_lookahead_days 이내면
                        // 날짜에 가까울수록 크게 반영(events.json.example 참고).
                        double eventMult = eventMultiplier(eventCalendar, c.code, tagsForC,
                                                            timestamp().substr(0, 10), kEventLookaheadDays);

                        log("  " + label + " 현재가=" + krw(c.price) + " 시그널=" + signalStr(sig) +
                            " 매물대비중(하단)=" + std::to_string(belowRatio) + " 추세=" +
                            std::to_string(trendPct * 100) + "% PER=" + std::to_string(fund.per) +
                            " PBR=" + std::to_string(fund.pbr) +
                            " 업종=" + (fund.sector.empty() ? "?" : fund.sector) + " 모멘텀×" +
                            std::to_string(momentumMult) + " 관심도×" + std::to_string(interestMult) +
                            "(언급 " + std::to_string(mentionCount) + "건, 거래량비 " +
                            std::to_string(c.volumeSurgePct) + "%) 이벤트×" + std::to_string(eventMult));

                        BuyCandidate cand;
                        cand.code = c.code; cand.name = c.name; cand.current = c.price;
                        cand.closes = closes; cand.bars = bars; cand.gain = gain; cand.probability = probability;
                        cand.per = fund.per; cand.pbr = fund.pbr; cand.sector = fund.sector;
                        cand.momentumMult = momentumMult; cand.interestMult = interestMult;
                        cand.eventMult = eventMult;
                        cand.ev = gain * probability; // 밸류에이션 배수 반영 전 임시값, 2차 패스에서 확정
                        buyCandidates.push_back(std::move(cand));
                    } else {
                        log("  " + label + " 현재가=" + krw(c.price) + " 시그널=" + signalStr(sig));
                    }
                } catch (const std::exception& e) {
                    log("  " + label + " 조회 실패: " + e.what());
                }
            }

            // ① 밸류에이션 배수 2차 패스 -- 후보들이 다 모여야 "동종업계 평균"을 낼 수 있음.
            // 같은 업종을 공유하는 다른 후보가 2개 이상(본인 포함 3개 이상)일 때만 적용 --
            // 그 미만이면 "평균"이라는 말이 무의미해서 배수 1.0(미적용).
            // PER(이익 기준)만 보면 "PER이 높다 = 비싸다"로 단정하게 되는데, 이익 기준과
            // 자산 기준(PBR)이 서로 반대로 갈리는 경우를 놓침 -- 예: 이익이 일시적으로
            // 눌려서 PER은 동종업계보다 높아 보이지만, 순자산 대비로는(PBR) 동종업계보다
            // 훨씬 싸게 거래되는 종목. 그래서 PER 비율과 PBR 비율을 각각 구해서(둘 다
            // "peer 평균 ÷ 본인", 크면 저평가) 평균낸 값을 최종 밸류에이션 배수로 씀 --
            // 한쪽 지표만으로 비싸다고 판정됐어도 다른 쪽이 충분히 싸면 상쇄됨.
            for (auto& cand : buyCandidates) {
                if (cand.sector.empty()) continue;
                std::vector<double> peerPers, peerPbrs;
                for (auto& other : buyCandidates) {
                    if (other.code == cand.code || other.sector != cand.sector) continue;
                    if (other.per > 0) peerPers.push_back(other.per);
                    if (other.pbr > 0) peerPbrs.push_back(other.pbr);
                }
                double ratioSum = 0.0;
                int ratioCount = 0;
                if (cand.per > 0 && peerPers.size() >= 2) {
                    double peerAvg = 0.0;
                    for (double p : peerPers) peerAvg += p;
                    peerAvg /= peerPers.size();
                    double perRatio = peerAvg / cand.per;
                    ratioSum += perRatio; ratioCount++;
                    log("  " + cand.name + "(" + cand.code + ") 동종업계(" + cand.sector + ") 평균PER " +
                        std::to_string(peerAvg) + " vs 본인 " + std::to_string(cand.per) + " -> PER비율 " +
                        std::to_string(perRatio));
                }
                if (cand.pbr > 0 && peerPbrs.size() >= 2) {
                    double peerAvg = 0.0;
                    for (double p : peerPbrs) peerAvg += p;
                    peerAvg /= peerPbrs.size();
                    double pbrRatio = peerAvg / cand.pbr;
                    ratioSum += pbrRatio; ratioCount++;
                    log("  " + cand.name + "(" + cand.code + ") 동종업계(" + cand.sector + ") 평균PBR " +
                        std::to_string(peerAvg) + " vs 본인 " + std::to_string(cand.pbr) + " -> PBR비율 " +
                        std::to_string(pbrRatio));
                }
                if (ratioCount == 0) {
                    log("  " + cand.name + "(" + cand.code + ") 동종업계(" + cand.sector +
                        ") PER/PBR 비교 대상 부족 -- 밸류에이션 배수 미적용");
                    continue;
                }
                cand.valuationMult = std::clamp(ratioSum / ratioCount, 0.8, 1.3);
                log("  " + cand.name + "(" + cand.code + ") 밸류에이션×" + std::to_string(cand.valuationMult) +
                    " (PER/PBR " + std::to_string(ratioCount) + "개 신호 평균)");
            }
            // 네 배수를 gain에 곱해 최종 기댓값 확정. probability는 감성 전용으로 안 건드림.
            for (auto& cand : buyCandidates) {
                double adjustedGain = cand.gain * cand.valuationMult * cand.momentumMult *
                                       cand.interestMult * cand.eventMult;
                cand.ev = adjustedGain * cand.probability;
                log("  " + cand.name + "(" + cand.code + ") 최종 기댓값=" + std::to_string(cand.ev) +
                    " (밸류에이션×" + std::to_string(cand.valuationMult) + " 모멘텀×" +
                    std::to_string(cand.momentumMult) + " 관심도×" + std::to_string(cand.interestMult) +
                    " 이벤트×" + std::to_string(cand.eventMult) + ")");
            }

            // BUY 시그널이 여러 개 떠도 사이클당 실제 매수는 하나만 실행하되, 기댓값 1등이
            // 상한(추가매수 횟수/투입비율/자금부족)에 막히면 2등, 3등으로 계속 넘어가며
            // 시도함 -- 안 그러면 1등 종목 하나가 계속 막혀있는 동안 다른 후보들이 전부
            // 무시돼서 max_positions로 분산할 기회 자체가 없어짐.
            std::sort(buyCandidates.begin(), buyCandidates.end(),
                      [](const BuyCandidate& a, const BuyCandidate& b) { return a.ev > b.ev; });

            if (buyCandidates.empty()) {
                log("매수 신호를 보이는 종목 없음, 다음 스캔까지 대기");
            } else {
                // `buyableCash` was already fetched above for the daily-loss-limit check --
                // reused here (refreshed only if this cycle ends up evicting a position).
                bool evictedThisCycle = false; // at most one eviction per cycle, however many candidates we walk through
                bool acted = false;

                for (size_t ci = 0; ci < buyCandidates.size() && !acted; ci++) {
                    auto& cand = buyCandidates[ci];
                    std::string label = cand.name + "(" + cand.code + ")";

                    bool alreadyHeld;
                    int positionCount;
                    bool inCooldown = false;
                    { std::lock_guard<std::mutex> lock(shared.mtx);
                      alreadyHeld = shared.positions.count(cand.code) > 0;
                      positionCount = (int)shared.positions.size();
                      auto soldIt = shared.recentlySold.find(cand.code);
                      if (soldIt != shared.recentlySold.end()) {
                          double sinceSeconds = std::chrono::duration_cast<std::chrono::seconds>(
                              std::chrono::steady_clock::now() - soldIt->second).count();
                          inCooldown = sinceSeconds < rebuyCooldownSeconds;
                      } }
                    if (!alreadyHeld && inCooldown) {
                        log("재매수 쿨다운 중: " + label + " (최근 매도 후 " + std::to_string(rebuyCooldownSeconds) +
                            "초 이내 재진입 금지, 과매매 방지) -- 다음 후보로");
                        continue;
                    }

                    bool canAct = alreadyHeld || positionCount < maxPositions;
                    if (!canAct) {
                        if (evictedThisCycle) {
                            log("이번 사이클에 이미 교체매도 1건 진행함, " + label + " 은(는) 다음 사이클로 미룸");
                            continue;
                        }
                        // At capacity with a brand-new symbol -- only make room by evicting
                        // the worst current holding if the candidate clearly beats it net of
                        // the cost of switching (sell fee+tax out, buy fee in). Candidates are
                        // EV-sorted, so if the best-EV one can't clear this bar, none of the
                        // weaker ones behind it can either -- but they may still be eligible
                        // via the alreadyHeld top-up path above, so keep walking the list.
                        if (heldEv.empty()) {
                            log("최대 보유 종목수(" + std::to_string(maxPositions) + ") 도달, 교체 판단할 보유 종목 없음 -- " +
                                label + " 건너뜀");
                            continue;
                        }
                        auto worstIt = std::min_element(heldEv.begin(), heldEv.end(),
                            [](const auto& a, const auto& b) { return a.second < b.second; });
                        Position worstPos;
                        bool found;
                        { std::lock_guard<std::mutex> lock(shared.mtx);
                          auto it = shared.positions.find(worstIt->first);
                          found = it != shared.positions.end();
                          if (found) worstPos = it->second; }
                        if (!found) continue;
                        double switchCost = worstPos.qty * worstPos.lastKnownPrice * (feeRate * 2 + taxRate);
                        if (cand.ev > worstIt->second + switchCost) {
                            log("교체매도 판단: " + worstPos.name + "(" + worstPos.code + ") 기댓값 " +
                                std::to_string(worstIt->second) + " < 신규후보 " + label + " 기댓값 " +
                                std::to_string(cand.ev) + " (교체비용 " + krw(switchCost) + " 반영)");
                            sellPosition(worstPos, worstPos.lastKnownPrice, "교체매도");
                            evictedThisCycle = true;
                            buyableCash = client->getBuyableCash(); // refreshed post-eviction
                            std::this_thread::sleep_for(apiPause);
                            { std::lock_guard<std::mutex> lock(shared.mtx); shared.cash = buyableCash; }
                            canAct = true;
                        } else {
                            log("최대 보유 종목수 도달, 신규후보 " + label + " 기댓값(" + std::to_string(cand.ev) +
                                ")이 최저 보유종목 기댓값+교체비용(" +
                                std::to_string(worstIt->second + switchCost) + ")을 못 넘어 교체 안 함");
                            continue;
                        }
                    }

                    // Snapshot the existing position (if any) and total account value up
                    // front, so a symbol that keeps winning "best EV" cycle after cycle
                    // (a legitimately persistent BUY signal, not a bug) can't quietly
                    // absorb the whole account through unlimited top-ups.
                    Position existing;
                    bool existed;
                    double otherValue = 0.0;
                    { std::lock_guard<std::mutex> lock(shared.mtx);
                      for (auto& [code, p] : shared.positions) otherValue += p.qty * p.lastKnownPrice;
                      auto it = shared.positions.find(cand.code);
                      existed = it != shared.positions.end();
                      if (existed) existing = it->second; }

                    double unitCost = cand.current * (1 + feeRate);
                    double totalEquity = buyableCash + otherValue;

                    // 고정비율 리스크 모델(fixed-fractional risk model): 이 트레이드가
                    // stop_loss_pct에서 손절되면 총자산의 risk_per_trade_pct만 잃도록 수량을
                    // 역산 -- 변동성/가격이 큰 종목일수록 더 적게 사게 됨. position_cash_fraction
                    // 은 그 위에 안전판으로 계속 적용(둘 중 더 작은 쪽으로 결정) -- 손절선이
                    // 아주 타이트하게 설정된 경우에도 한 트레이드가 계좌를 과도하게 잠식하지
                    // 않도록.
                    double riskBudget = totalEquity * riskPerTradePct;
                    double lossPerShare = cand.current * stopLossPct;
                    int riskQty = lossPerShare > 0 ? (int)std::floor(riskBudget / lossPerShare) : 0;
                    int cashFractionQty = (int)std::floor(positionCashFraction * buyableCash / unitCost);
                    int buyQty = std::min(riskQty, cashFractionQty);
                    if (buyQty < 1 && buyableCash >= unitCost) buyQty = 1;

                    if (existed && existing.topUps >= maxTopupsPerSymbol) {
                        log("추가매수 보류: " + label + " 종목당 추가매수 횟수 상한(" +
                            std::to_string(maxTopupsPerSymbol) + "회) 도달 -- 다음 후보로");
                        continue;
                    }
                    if (buyQty >= 1) {
                        double currentPositionValue = existed ? existing.avgBuyPrice * existing.qty : 0.0;
                        double room = maxPositionValueFraction * totalEquity - currentPositionValue;
                        int roomQty = room > 0 ? (int)std::floor(room / unitCost) : 0;
                        if (roomQty < buyQty) {
                            log("종목당 총 투입비율 상한(" + std::to_string(maxPositionValueFraction * 100) +
                                "%) 근접: " + label + " 매수 수량 " + std::to_string(buyQty) +
                                " -> " + std::to_string(roomQty) + "주로 축소");
                            buyQty = roomQty;
                        }
                    }

                    if (buyQty < 1) {
                        log("자금 부족 또는 투입비율 상한으로 매수 불가: " + label + " 필요 " + krw(unitCost) +
                            ", 매수가능금액 " + krw(buyableCash) + " -- 다음 후보로");
                        continue;
                    }

                    auto odno = client->placeMarketOrder(cand.code, IBroker::Side::Buy, buyQty, feeRate, taxRate);
                    bool tracked = (mode == "paper" || mode == "live");
                    if (tracked) ledgerAppend(odno);

                    int filledQty = buyQty; // mock/sim: synchronous, always fully filled
                    if (tracked) {
                        int priorQty = existed ? existing.qty : 0;
                        int observed = pollForQty(cand.code, priorQty + buyQty, fillConfirmTimeoutSeconds);
                        filledQty = observed < 0 ? 0 : std::max(0, observed - priorQty);
                    }

                    if (tracked) {
                        if (filledQty < buyQty) {
                            // Whatever didn't fill within the window doesn't get left
                            // dangling -- cancel the remainder now.
                            try {
                                client->cancelOrder(odno);
                                ledgerRemove(odno);
                            } catch (const std::exception& e) {
                                log("  " + label + " 잔여 미체결분 취소 실패(다음 실행에서 재시도): " + e.what());
                            }
                        } else {
                            ledgerRemove(odno);
                        }
                    }

                    if (filledQty < 1) {
                        log("매수 미체결: " + label + " " + std::to_string(buyQty) + "주 주문했으나 " +
                            std::to_string(fillConfirmTimeoutSeconds) + "초 내 체결 확인 안 됨 (주문번호 " +
                            odno + "), 포지션 반영 안 함");
                    } else {
                        bool toppedUp = false;
                        {
                            std::lock_guard<std::mutex> lock(shared.mtx);
                            auto& p = shared.positions[cand.code];
                            if (p.qty > 0) {
                                p.avgBuyPrice = (p.avgBuyPrice * p.qty + cand.current * filledQty) / (p.qty + filledQty);
                                p.qty += filledQty;
                                p.topUps += 1;
                                toppedUp = true;
                            } else {
                                p.code = cand.code;
                                p.name = cand.name;
                                p.qty = filledQty;
                                p.avgBuyPrice = cand.current;
                                p.baseCloses = std::vector<double>(cand.closes.begin(), cand.closes.end() - 1);
                                p.baseBars = cand.bars;
                            }
                            p.lastKnownPrice = cand.current;
                        }
                        std::string fillNote = filledQty < buyQty
                            ? " (부분체결 " + std::to_string(filledQty) + "/" + std::to_string(buyQty) + "주)" : "";
                        log(">>> " + std::string(toppedUp ? "추가매수" : "매수") + " 체결: " + label + " " +
                            std::to_string(filledQty) + "주 @ " + krw(cand.current) + fillNote + " (주문번호 " +
                            odno + ", 기댓값 " + std::to_string(cand.ev) + ")");
                        logTrade("BUY", cand.code, cand.name, filledQty, cand.current, feeRate, 0.0, 0.0,
                                 toppedUp ? "추가매수" : "매수");
                    }
                    acted = true;
                }
            }
        } catch (const std::exception& e) {
            log(std::string("ERROR: ") + e.what());
        }
        std::this_thread::sleep_for(std::chrono::seconds(pollSeconds));
    }
}
