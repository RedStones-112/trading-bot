#include "kis_client.hpp"
#include "http_client.hpp"
#include "../third_party/json.hpp"
#include <ctime>
#include <sstream>
#include <iomanip>
#include <stdexcept>
#include <algorithm>
#include <set>
#include <thread>
#include <chrono>

using json = nlohmann::json;

namespace {
std::wstring toWide(const std::string& s) { return std::wstring(s.begin(), s.end()); }

std::string dateOffset(int daysAgo) {
    std::time_t t = std::time(nullptr) - (std::time_t)daysAgo * 86400;
    std::tm tmBuf;
    localtime_s(&tmBuf, &t);
    std::ostringstream oss;
    oss << std::put_time(&tmBuf, "%Y%m%d");
    return oss.str();
}

// `yyyymmdd` minus `daysBack` calendar days, also YYYYMMDD -- used to page
// inquire-daily-itemchartprice backward past its per-call row cap (see getDailyBars).
// noon avoids a DST transition nudging the result a day off (not that KST observes DST,
// but mktime/localtime_s go through the local zone regardless).
std::string dateBefore(const std::string& yyyymmdd, int daysBack) {
    std::tm tmBuf{};
    tmBuf.tm_year = std::stoi(yyyymmdd.substr(0, 4)) - 1900;
    tmBuf.tm_mon = std::stoi(yyyymmdd.substr(4, 2)) - 1;
    tmBuf.tm_mday = std::stoi(yyyymmdd.substr(6, 2));
    tmBuf.tm_hour = 12;
    std::time_t t = std::mktime(&tmBuf) - (std::time_t)daysBack * 86400;
    std::tm out;
    localtime_s(&out, &t);
    std::ostringstream oss;
    oss << std::put_time(&out, "%Y%m%d");
    return oss.str();
}

// 연속조회 키(CTX_AREA_*)는 공백/특수문자가 섞여 있어 그대로 쿼리에 넣을 수 없음
std::string urlEncode(const std::string& s) {
    std::ostringstream o;
    o << std::hex << std::uppercase << std::setfill('0');
    for (unsigned char c : s) {
        if (std::isalnum(c)) o << c;
        else o << '%' << std::setw(2) << (int)c;
    }
    return o.str();
}
}

KisClient::KisClient(std::string appkey, std::string appsecret,
                      std::string cano, std::string acntPrdtCd, bool paperTrading)
    : appkey_(std::move(appkey)), appsecret_(std::move(appsecret)),
      cano_(std::move(cano)), acntPrdtCd_(std::move(acntPrdtCd)), paper_(paperTrading) {
    host_ = paper_ ? L"openapivts.koreainvestment.com" : L"openapi.koreainvestment.com";
    port_ = paper_ ? 29443 : 9443;
}

void KisClient::authenticate() {
    json body = {{"grant_type", "client_credentials"}, {"appkey", appkey_}, {"appsecret", appsecret_}};
    std::string headers = "Content-Type: application/json";
    auto resp = http::request(host_, port_, L"/oauth2/tokenP", "POST", headers, body.dump());
    if (resp.status != 200) throw std::runtime_error("auth failed: HTTP " + std::to_string(resp.status) + " " + resp.body);
    auto j = json::parse(resp.body);
    accessToken_ = j.at("access_token").get<std::string>();
}

std::string KisClient::request(const std::string& path, const std::string& method,
                                const std::string& trId, const std::string& queryOrBody, bool isQuery,
                                std::string* trCont) {
    if (accessToken_.empty()) throw std::runtime_error("call authenticate() first");

    std::string headers = "Content-Type: application/json\r\n"
                           "authorization: Bearer " + accessToken_ + "\r\n"
                           "appkey: " + appkey_ + "\r\n"
                           "appsecret: " + appsecret_ + "\r\n"
                           "tr_id: " + trId + "\r\n"
                           "custtype: P";
    if (trCont && !trCont->empty()) headers += "\r\ntr_cont: " + *trCont;

    std::wstring wpath = toWide(path);
    std::string body;
    if (isQuery) {
        wpath += L"?" + toWide(queryOrBody);
    } else {
        body = queryOrBody;
        // hashkey 헤더는 KIS가 폐지(EGW00318 "Hashkey는 더이상 사용하지 않습니다") -- /uapi/hashkey
        // 호출이 500을 내며 모든 POST 주문이 실패하던 문제(2026-11-25)로 제거.
    }

    // 초당 거래건수 초과(EGW00201/EGW00215)는 KIS가 요청을 처리하지 않고 거부한 것이라(주문도 접수 안 됨)
    // 재시도해도 중복 주문 위험이 없음 -- 모의투자에서 1.1초 간격으로도 간헐적으로 나서(2026-11-25 봇 시작
    // 직후 잔고조회가 매번 걸려 rl 리밸런스가 20분씩 밀림) 여기서 짧게 백오프 재시도.
    for (int attempt = 1;; attempt++) {
        auto resp = http::request(host_, port_, wpath, method, headers, body);
        if (resp.status == 200) {
            if (trCont) *trCont = resp.trCont;
            return resp.body;
        }
        bool rateLimited = resp.body.find("EGW00201") != std::string::npos ||
                           resp.body.find("EGW00215") != std::string::npos;
        if (!rateLimited || attempt >= 5)
            throw std::runtime_error("KIS API error: HTTP " + std::to_string(resp.status) + " " + resp.body);
        std::this_thread::sleep_for(std::chrono::milliseconds(1500 * attempt));
    }
}

double KisClient::getCurrentPrice(const std::string& code) {
    std::string query = "FID_COND_MRKT_DIV_CODE=J&FID_INPUT_ISCD=" + code;
    auto body = request("/uapi/domestic-stock/v1/quotations/inquire-price", "GET", "FHKST01010100", query, true);
    auto j = json::parse(body);
    return std::stod(j.at("output").at("stck_prpr").get<std::string>());
}

std::string KisClient::getStockName(const std::string& code) {
    std::string query = "FID_COND_MRKT_DIV_CODE=J&FID_INPUT_ISCD=" + code;
    auto body = request("/uapi/domestic-stock/v1/quotations/inquire-price", "GET", "FHKST01010100", query, true);
    auto j = json::parse(body);
    return j.at("output").value("hts_kor_isnm", code);
}

std::vector<StockInfo> KisClient::getTopVolumeStocks(int count) {
    // 거래량순위 (volume rank) -- candidate universe for "which stock looks best right now".
    // The API caps each query at ~30 rows regardless of FID_VOL_CNT. FID_INPUT_ISCD "0000" /
    // "1001" / "2001" each return a different ~30-row list (confirmed live: near-zero overlap,
    // "0000" skews toward the most liquid leveraged/inverse ETFs) -- querying all three and
    // merging gets a meaningfully bigger, less ETF-heavy candidate pool than any one alone.
    static const std::vector<std::string> segments = {"0000", "1001", "2001"};

    // Leveraged/inverse ETFs & ETNs dominate raw volume rankings but decay over time and are
    // far riskier than ordinary shares for a plain SMA-crossover strategy -- exclude them.
    static const std::vector<std::string> etfMarkers = {
        "레버리지", "인버스", "KODEX", "TIGER", "KBSTAR", "SOL ", "ARIRANG", "KINDEX", "HANARO", "KOSEF"
    };
    auto looksLikeEtf = [&](const std::string& name) {
        for (auto& marker : etfMarkers)
            if (name.find(marker) != std::string::npos) return true;
        return false;
    };

    std::vector<StockInfo> result;
    std::set<std::string> seen;
    for (size_t i = 0; i < segments.size() && (int)result.size() < count; i++) {
        if (i > 0) std::this_thread::sleep_for(std::chrono::milliseconds(1100));

        std::string query =
            "FID_COND_MRKT_DIV_CODE=J&FID_COND_SCR_DIV_CODE=20171&FID_INPUT_ISCD=" + segments[i] +
            "&FID_DIV_CLS_CODE=0&FID_BLNG_CLS_CODE=0&FID_TRGT_CLS_CODE=111111111"
            "&FID_TRGT_EXLS_CLS_CODE=000000000&FID_INPUT_PRICE_1=0&FID_INPUT_PRICE_2=0"
            "&FID_VOL_CNT=0&FID_INPUT_DATE_1=0";
        auto body = request("/uapi/domestic-stock/v1/quotations/volume-rank", "GET", "FHPST01710000", query, true);
        auto j = json::parse(body);

        for (auto& row : j.at("output")) {
            if ((int)result.size() >= count) break;
            std::string c = row.value("mksc_shrn_iscd", "");
            if (c.empty() || seen.count(c)) continue;
            std::string name = row.value("hts_kor_isnm", c);
            if (looksLikeEtf(name)) continue;
            seen.insert(c);
            double price = std::stod(row.value("stck_prpr", "0"));
            double dayChangePct = std::stod(row.value("prdy_ctrt", "0"));
            // vol_inrt: 전일 거래량 대비 오늘 거래량 비율(%) -- confirmed live, matches
            // inquire-price's prdy_vrss_vol_rate for the same stock. Free from this same
            // ranking call, no separate request needed for the volume-surge signal.
            double volumeSurgePct = std::stod(row.value("vol_inrt", "0"));
            result.push_back({c, name, price, dayChangePct, volumeSurgePct});
        }
    }
    return result;
}

Fundamentals KisClient::getFundamentals(const std::string& code) {
    // Confirmed live (2026-07-23): per/pbr/eps/bps and bstp_kor_isnm (KRX 업종 한글명) all
    // present in inquire-price's output -- 005930/000660 both came back "전기·전자".
    std::string query = "FID_COND_MRKT_DIV_CODE=J&FID_INPUT_ISCD=" + code;
    auto body = request("/uapi/domestic-stock/v1/quotations/inquire-price", "GET", "FHKST01010100", query, true);
    auto j = json::parse(body);
    auto& out = j.at("output");
    Fundamentals f;
    f.per = std::stod(out.value("per", "0"));
    f.pbr = std::stod(out.value("pbr", "0"));
    f.sector = out.value("bstp_kor_isnm", "");
    return f;
}

std::vector<DailyBar> KisClient::getDailyBars(const std::string& code, int count) {
    // Confirmed live (2026-08-15): inquire-daily-itemchartprice caps output2 at 100 rows no
    // matter how wide [FID_INPUT_DATE_1, FID_INPUT_DATE_2] is -- a 900-day-wide window still
    // only returned the most recent 100 trading days. So DATE_1 doesn't extend the result,
    // only DATE_2 does (by sliding the "most recent" window further back) -- count > ~100
    // (ML training's multi-year window, see kMlTrainingDays in main.cpp) needs multiple calls,
    // each one paging DATE_2 back to just before the oldest date the previous call returned.
    std::vector<DailyBar> all; // built oldest-first as pages accumulate
    std::string pageEnd = dateOffset(0);
    bool firstPage = true;
    const int kMaxPages = 30; // generous safety cap (30*100 = 3000 trading days ~ 12 years) --
                               // guards against an infinite loop if a malformed response ever
                               // stopped the date from moving backward; not expected to trigger.
    for (int page = 0; page < kMaxPages && (int)all.size() < count; page++) {
        if (!firstPage) std::this_thread::sleep_for(std::chrono::milliseconds(1100));
        firstPage = false;

        std::string query = "FID_COND_MRKT_DIV_CODE=J&FID_INPUT_ISCD=" + code +
                             "&FID_INPUT_DATE_1=" + dateBefore(pageEnd, 200) +
                             "&FID_INPUT_DATE_2=" + pageEnd +
                             "&FID_PERIOD_DIV_CODE=D&FID_ORG_ADJ_PRC=1";
        auto body = request("/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice", "GET",
                             "FHKST03010100", query, true);
        auto j = json::parse(body);

        // stck_hgpr/stck_lwpr/acml_vol confirmed live (2026-07-24) in the same output2 rows as
        // stck_clpr -- no separate call needed for the volume-profile signal (strategy.hpp).
        // KIS returns most-recent-first within a page.
        std::vector<DailyBar> pageBars;
        std::string oldestDateInPage;
        for (auto& row : j.at("output2")) {
            if (!row.contains("stck_clpr")) continue;
            std::string s = row.at("stck_clpr").get<std::string>();
            if (s.empty()) continue;
            DailyBar b;
            b.close = std::stod(s);
            b.high = std::stod(row.value("stck_hgpr", "0"));
            b.low = std::stod(row.value("stck_lwpr", "0"));
            b.volume = std::stod(row.value("acml_vol", "0"));
            b.date = row.value("stck_bsop_date", "");
            pageBars.push_back(b);
            oldestDateInPage = b.date; // last row in the loop = oldest (most-recent-first)
        }
        if (pageBars.empty() || oldestDateInPage.empty()) break; // no more history before pageEnd

        all.insert(all.begin(), pageBars.rbegin(), pageBars.rend()); // reverse this page to oldest-first, prepend
        pageEnd = dateBefore(oldestDateInPage, 1); // next page ends the day before this page's oldest bar
    }
    if ((int)all.size() > count) all.erase(all.begin(), all.end() - count);
    return all;
}

double KisClient::getBuyableCash() {
    // 매수가능조회 -- ord_psbl_cash is account-wide buyable cash, not gated by PDNO's
    // price (PDNO is required by the endpoint but doesn't restrict the returned amount).
    // Field name is a best guess from docs; verify against a live paper-account call.
    std::string trId = paper_ ? "VTTC8908R" : "TTTC8908R";
    std::string query = "CANO=" + cano_ + "&ACNT_PRDT_CD=" + acntPrdtCd_ +
                         "&PDNO=005930&ORD_UNPR=0&ORD_DVSN=01"
                         "&CMA_EVLU_AMT_ICLD_YN=N&OVRS_ICLD_YN=N";
    auto body = request("/uapi/domestic-stock/v1/trading/inquire-psbl-order", "GET", trId, query, true);
    auto j = json::parse(body);
    return std::stod(j.at("output").value("ord_psbl_cash", "0"));
}

double KisClient::getAccountCash() {
    // prvs_rcdl_excc_amt = D+2 예수금(결제 전 매매까지 반영). dnca_tot_amt는 결제 전 매매가 빠져 있음.
    std::string query = "CANO=" + cano_ + "&ACNT_PRDT_CD=" + acntPrdtCd_ +
                         "&AFHR_FLPR_YN=N&OFL_YN=&INQR_DVSN=02&UNPR_DVSN=01"
                         "&FUND_STTL_ICLD_YN=N&FNCG_AMT_AUTO_RDPT_YN=N&PRCS_DVSN=00"
                         "&CTX_AREA_FK100=&CTX_AREA_NK100=";
    auto body = request("/uapi/domestic-stock/v1/trading/inquire-balance", "GET",
                        paper_ ? "VTTC8434R" : "TTTC8434R", query, true);
    auto j = json::parse(body);
    if (j.value("rt_cd", "1") != "0")
        throw std::runtime_error("balance query rejected: " + j.value("msg_cd", "") + " " + j.value("msg1", body));
    return std::stod(j.at("output2").at(0).at("prvs_rcdl_excc_amt").get<std::string>());
}

std::vector<HeldStock> KisClient::getHoldings() {
    // 잔고조회 -- lists everything currently held in the account, independent of
    // whatever this process remembers locally. Used at startup to recover positions
    // bought in a previous run. Field names are a best guess from docs; verify against
    // a live paper-account call.
    // 한 번에 일부 행만 줌(모의투자 20행 확인, 2026-11-27) -- 응답 헤더 tr_cont가 F/M이면
    // ctx_area_fk100/nk100을 넘겨 다음 페이지를 이어 받아야 함. 안 그러면 21번째 종목부터 누락됨.
    std::string trId = paper_ ? "VTTC8434R" : "TTTC8434R";
    std::vector<HeldStock> result;
    std::string fk, nk, trCont;
    for (int page = 0; page < 20; page++) {
        if (page > 0) std::this_thread::sleep_for(std::chrono::milliseconds(1100));
        std::string query = "CANO=" + cano_ + "&ACNT_PRDT_CD=" + acntPrdtCd_ +
                             "&AFHR_FLPR_YN=N&OFL_YN=&INQR_DVSN=02&UNPR_DVSN=01"
                             "&FUND_STTL_ICLD_YN=N&FNCG_AMT_AUTO_RDPT_YN=N&PRCS_DVSN=00"
                             "&CTX_AREA_FK100=" + urlEncode(fk) + "&CTX_AREA_NK100=" + urlEncode(nk);
        auto body = request("/uapi/domestic-stock/v1/trading/inquire-balance", "GET", trId, query, true, &trCont);
        auto j = json::parse(body);

        if (j.value("rt_cd", "1") != "0")
            throw std::runtime_error("balance query rejected: " + j.value("msg_cd", "") + " " + j.value("msg1", body));

        for (auto& row : j.at("output1")) {
            int qty = std::stoi(row.value("hldg_qty", "0"));
            if (qty <= 0) continue; // KIS keeps zero-qty rows for stocks fully sold earlier
            result.push_back({row.value("pdno", ""), row.value("prdt_name", ""), qty,
                               std::stod(row.value("pchs_avg_pric", "0"))});
        }
        if (trCont != "F" && trCont != "M") return result;
        trCont = "N";
        fk = j.value("ctx_area_fk100", "");
        nk = j.value("ctx_area_nk100", "");
    }
    // 잘린 잔고를 전부인 것처럼 돌려주면 총자산/리밸런스가 틀어지므로 실패 처리
    throw std::runtime_error("inquire-balance: too many pages");
}

std::vector<PendingOrder> KisClient::getPendingOrders() {
    if (paper_) {
        // Confirmed via a live call: KIS 모의투자 rejects this *listing* outright
        // ("모의투자에서는 해당업무가 제공되지 않습니다", rt_cd=1) -- but cancelOrder()
        // below (a different endpoint) works fine on paper accounts. Paper just has no
        // API-level way to *discover* what's pending; cancelling a known order id is fine.
        return {};
    }
    std::string query = "CANO=" + cano_ + "&ACNT_PRDT_CD=" + acntPrdtCd_ +
                         "&CTX_AREA_FK100=&CTX_AREA_NK100=&INQR_DVSN_1=0&INQR_DVSN_2=0";
    auto body = request("/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl", "GET", "TTTC8036R", query, true);
    auto j = json::parse(body);
    if (j.value("rt_cd", "1") != "0")
        throw std::runtime_error("pending-order query rejected: " + j.value("msg1", body));

    std::vector<PendingOrder> result;
    for (auto& row : j.at("output")) {
        int qty = std::stoi(row.value("psbl_qty", "0"));
        if (qty <= 0) continue; // nothing left to cancel on this order
        result.push_back({row.value("odno", ""), row.value("pdno", ""),
                           row.value("prdt_name", row.value("pdno", "")), qty});
    }
    return result;
}

void KisClient::cancelOrder(const std::string& odno) {
    // KRX_FWDG_ORD_ORGNO left blank and ORD_QTY=0 + QTY_ALL_ORD_YN=Y (cancel whatever
    // quantity is still unfilled, regardless of amount) confirmed working live on a paper
    // account -- no need for the blocked listing endpoint's per-order detail at all.
    std::string trId = paper_ ? "VTTC0803U" : "TTTC0803U";
    json body = {
        {"CANO", cano_}, {"ACNT_PRDT_CD", acntPrdtCd_},
        {"KRX_FWDG_ORD_ORGNO", ""},
        {"ORGN_ODNO", odno},
        {"ORD_DVSN", "01"}, // this bot only ever places market (01) orders
        {"RVSE_CNCL_DVSN_CD", "02"}, // 02 = 취소
        {"ORD_QTY", "0"},
        {"ORD_UNPR", "0"},
        {"QTY_ALL_ORD_YN", "Y"}
    };
    auto respBody = request("/uapi/domestic-stock/v1/trading/order-rvsecncl", "POST", trId, body.dump(), false);
    auto j = json::parse(respBody);
    if (j.at("rt_cd").get<std::string>() != "0")
        throw std::runtime_error("cancel rejected: " + j.value("msg1", respBody));
}

std::string KisClient::placeMarketOrder(const std::string& code, Side side, int qty,
                                         double /*feeRate*/, double /*taxRate*/) {
    std::string trId = paper_ ? (side == Side::Buy ? "VTTC0802U" : "VTTC0801U")
                               : (side == Side::Buy ? "TTTC0802U" : "TTTC0801U");
    json body = {
        {"CANO", cano_}, {"ACNT_PRDT_CD", acntPrdtCd_}, {"PDNO", code},
        {"ORD_DVSN", "01"}, // 01 = market order
        {"ORD_QTY", std::to_string(qty)}, {"ORD_UNPR", "0"}
    };
    auto respBody = request("/uapi/domestic-stock/v1/trading/order-cash", "POST", trId, body.dump(), false);
    auto j = json::parse(respBody);
    if (j.at("rt_cd").get<std::string>() != "0")
        throw std::runtime_error("order rejected: " + j.value("msg1", respBody));
    return j.at("output").at("ODNO").get<std::string>();
}
