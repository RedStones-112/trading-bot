"""국내 RL 모의투자 봇 -- C++ trading_bot.exe의 strategy_mode "rl"을 파이썬으로 옮긴 것(라즈베리파이용, 2026-12-05).

    python -m rl.live.kr_bot tick      # cron 평일 장중 20분마다: 이번 달 리밸런스를 아직 안 했고 개장일이면 리밸런스
    python -m rl.live.kr_bot report    # cron 평일 15:30(+15:33 재시도) -- 파이 수집기 15:21 회차(~15:29)와 KIS 호출이 안 겹치게, 종가로 계산: 오늘 장마감 보고(하루 1회)
    python -m rl.live.kr_bot plan      # 점검용: 지금 시세로 리밸런스 계획만 출력(주문/상태/카톡 없음)
    python -m rl.live.kr_bot status    # 점검용: 계좌 총자산만 계산해 출력(상태/카톡 없음)

동작은 src/main.cpp의 rlRebalance/rlReport/rlAlert와 같음:
  - 월 1회(그 달 첫 개장일) 리밸런스: 계좌 동기화 -> rl.live.kr_rl targets(목표비중) -> 정수주 배분(rl_alloc_cap배까지 올림 +
    남은 돈 재배분, src/rl_alloc.hpp와 같은 규칙) -> 작은 조정 생략 -> 매도 먼저, 시장가 + 잔고로 체결 확인, 미체결 잔량 취소.
  - 장마감 보고: 총자산(D+2 예수금 + 평가액), 일일/누적 수익률, 비중 상위 5.
  - 상태/기록: 저장소 루트의 rl_state.json, rl_equity.csv, trades-YYYY-MM.log(C++과 같은 형식), rl_bot.log.
  - 카톡: rl.live.kakao_outbox 보낼함에 넣음 -> PC가 켜져 있을 때 PC kakao_bridge로 전송(PC 꺼져 있으면 보관).
  - 오류 알림은 하루 1회(rl_alert_date.txt). 휴장일은 삼성전자 오늘 1분봉 유무로 판단해 리밸런스/보고를 건너뜀.
config.json(저장소 루트, 모의투자 키)에서 rl_* / fee_rate / tax_rate / fill_confirm_timeout_seconds를 읽음. mode는 paper만."""
import argparse, datetime as dt, json, math, os, subprocess, sys, time, traceback

from rl.live.alloc import whole_shares
from rl.live.kakao_outbox import enqueue
from rl.live.kis_overseas import KisOverseasPaper, load_config

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATE, EQUITY, ALERT, LOG = (os.path.join(ROOT, f) for f in ("rl_state.json", "rl_equity.csv", "rl_alert_date.txt", "rl_bot.log"))
HOLD_IN, TARGETS, LEDGER = (os.path.join(ROOT, f) for f in ("rl_holdings.json", "rl_targets.json", "pending_orders.txt"))
TAG = "[국내 RL 모의투자]"


def log(*a):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} " + " ".join(str(x) for x in a)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def krw(v):  # 로그/장마감 보고용(C++ krw)
    return f"{round(v)}원"


def krwc(v):  # 리밸런스 표용(C++ krwc)
    return f"{round(v):,}원"


def pct(v):
    return f"{v * 100:+.2f}%"


class KisDomesticPaper(KisOverseasPaper):
    """국내주식 모의투자(같은 모의계좌/토큰). tr_id는 src/kis_client.cpp의 paper 값과 같음."""

    def holdings(self):
        rows = self._paged("/uapi/domestic-stock/v1/trading/inquire-balance", "VTTC8434R", {
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "AFHR_FLPR_YN": "N", "OFL_YN": "", "INQR_DVSN": "02",
            "UNPR_DVSN": "01", "FUND_STTL_ICLD_YN": "N", "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "00",
            "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""}, "output1", fk="CTX_AREA_FK100", nk="CTX_AREA_NK100")
        out = {}
        for r in rows:
            q = int(float(r.get("hldg_qty", 0) or 0))
            if q > 0:
                out[r["pdno"]] = {"name": r.get("prdt_name", r["pdno"]), "qty": q, "avg": float(r.get("pchs_avg_pric", 0) or 0)}
        return out

    def account_cash(self):
        """D+2 예수금(prvs_rcdl_excc_amt) -- 주문가능금액(실제의 99.5%)이 아니라 실제 예수금."""
        j, _ = self._call("GET", "/uapi/domestic-stock/v1/trading/inquire-balance", "VTTC8434R", {
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "AFHR_FLPR_YN": "N", "OFL_YN": "", "INQR_DVSN": "02",
            "UNPR_DVSN": "01", "FUND_STTL_ICLD_YN": "N", "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "00",
            "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""})
        return float(j["output2"][0]["prvs_rcdl_excc_amt"])

    def buyable_cash(self):
        j, _ = self._call("GET", "/uapi/domestic-stock/v1/trading/inquire-psbl-order", "VTTC8908R", {
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "PDNO": "005930", "ORD_UNPR": "0", "ORD_DVSN": "01",
            "CMA_EVLU_AMT_ICLD_YN": "N", "OVRS_ICLD_YN": "N"})
        return float(j["output"].get("ord_psbl_cash", 0) or 0)

    def price(self, code):
        j, _ = self._call("GET", "/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                          {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
        return float(j["output"]["stck_prpr"])

    def open_today(self):
        """오늘 삼성전자 1분봉이 있으면 개장일(pi_collector와 같은 방법). 09:01 전에는 판단 불가 -> True."""
        if dt.datetime.now().strftime("%H%M") < "0901":
            return True
        ds = dt.date.today().strftime("%Y%m%d")
        j, _ = self._call("GET", "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice", "FHKST03010230", {
            "FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": "005930", "FID_INPUT_HOUR_1": "153000",
            "FID_INPUT_DATE_1": ds, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""})
        return any(x.get("stck_bsop_date") == ds and x.get("stck_cntg_hour") for x in j.get("output2") or [])

    def market_order(self, side, code, qty):
        j, _ = self._call("POST", "/uapi/domestic-stock/v1/trading/order-cash", "VTTC0802U" if side == "buy" else "VTTC0801U",
                          body={"CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "PDNO": code, "ORD_DVSN": "01",
                                "ORD_QTY": str(int(qty)), "ORD_UNPR": "0"})
        return j["output"]["ODNO"]

    def cancel_order(self, odno):
        self._call("POST", "/uapi/domestic-stock/v1/trading/order-rvsecncl", "VTTC0803U", body={
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "KRX_FWDG_ORD_ORGNO": "", "ORGN_ODNO": odno, "ORD_DVSN": "01",
            "RVSE_CNCL_DVSN_CD": "02", "ORD_QTY": "0", "ORD_UNPR": "0", "QTY_ALL_ORD_YN": "Y"})


class Bot:
    def __init__(self):
        self.cfg = load_config()
        if self.cfg.get("mode") != "paper":
            raise SystemExit("mode가 paper가 아님 -- 중단")
        c = self.cfg
        self.fee, self.tax = c.get("fee_rate", 0.00015), c.get("tax_rate", 0.0018)
        self.reserve, self.min_krw = c.get("rl_cash_reserve", 0.02), c.get("rl_min_trade_krw", 30000.0)
        self.min_frac, self.cap, self.fill = c.get("rl_min_trade_frac", 0.25), c.get("rl_alloc_cap", 2.0), c.get("rl_alloc_fill", True)
        self.fill_timeout = c.get("fill_confirm_timeout_seconds", 10)
        self.k = KisDomesticPaper(c)

    # ---- 상태/알림 ----
    @staticmethod
    def load_state():
        try:
            return json.load(open(STATE, encoding="utf-8"))
        except Exception:
            return {}

    @staticmethod
    def save_state(s):
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE)

    @staticmethod
    def notify(msg):
        log(msg)
        log("카톡 보낼함:", enqueue(msg))

    @staticmethod
    def alert(what):
        today = str(dt.date.today())
        try:
            if open(ALERT).read().strip() == today:
                return
        except Exception:
            pass
        open(ALERT, "w").write(today)
        enqueue(f"{TAG} 오류 -- 확인 필요\n{what}\n(모의투자 기간 만료/앱키 만료/KIS 장애 가능 -- eFriend 모의투자, KIS Developers에서 계좌 상태 확인)")
        log("오류 카톡 알림:", what)

    # ---- 계좌 ----
    def snapshot(self):
        """(보유 {code: {name, qty, avg}}, 현재가 {code: px}, 현금, 총자산)."""
        held = self.k.holdings()
        cash = self.k.account_cash()
        px, equity = {}, cash
        for c, h in held.items():
            try:
                p = self.k.price(c)
            except Exception as e:
                p = h["avg"]
                log(f"{h['name']}({c}) 현재가 조회 실패, 평단가 사용: {e}")
            px[c] = p
            equity += p * h["qty"]
        return held, px, cash, equity

    def _qty(self, code):
        return self.k.holdings().get(code, {}).get("qty", 0)

    def _poll(self, code, target):
        """2초 간격으로 잔고 수량이 target이 될 때까지(최대 fill_timeout초). 마지막 관측 수량, 전부 실패면 None."""
        seen = None
        for _ in range(max(1, int(self.fill_timeout // 2))):
            time.sleep(2)
            try:
                seen = self._qty(code)
                if seen == target:
                    break
            except Exception:
                pass
        return seen

    def _ledger(self, odno, add):
        rows = [l.strip() for l in open(LEDGER)] if os.path.exists(LEDGER) else []
        rows = [r for r in rows if r and r != odno] + ([odno] if add else [])
        open(LEDGER, "w").write("".join(r + "\n" for r in rows))

    def cancel_leftovers(self):
        """지난 실행이 취소 못 하고 남긴 주문번호를 취소(C++ 시작 시 정리와 같음)."""
        if not os.path.exists(LEDGER):
            return
        for odno in [l.strip() for l in open(LEDGER) if l.strip()]:
            try:
                self.k.cancel_order(odno)
                log("남은 주문 취소:", odno)
            except Exception as e:
                log("남은 주문 취소 실패(이미 체결/취소로 보고 장부에서 뺌):", odno, str(e)[:120])
            self._ledger(odno, False)

    def _trade_log(self, side, code, name, qty, price, tax, pnl):
        now = dt.datetime.now()
        with open(os.path.join(ROOT, f"trades-{now:%Y-%m}.log"), "a", encoding="utf-8") as f:
            f.write(f"{now:%Y-%m-%d %H:%M:%S},{side},{code},{name},{qty},{price:g},{self.fee:g},{tax:g},{pnl:g},RL리밸런스\n")

    def _order(self, side, code, name, qty, price, prior, avg=0.0):
        """시장가 주문 -> 잔고로 체결 확인 -> 미체결 잔량 취소. 체결 수량 반환."""
        odno = self.k.market_order(side, code, qty)
        self._ledger(odno, True)
        target = prior + qty if side == "buy" else prior - qty
        seen = self._poll(code, target)
        filled = (0 if seen is None else max(0, seen - prior)) if side == "buy" else (0 if seen is None else max(0, prior - seen))
        if filled < qty:
            try:
                self.k.cancel_order(odno)
                self._ledger(odno, False)
            except Exception as e:
                log(f"{name}({code}) 잔여 미체결분 취소 실패(다음 실행에서 재시도): {e}")
        else:
            self._ledger(odno, False)
        if filled > 0:
            pnl = 0.0
            if side == "sell":
                net = (price * (1 - self.fee - self.tax) - avg * (1 + self.fee)) / (avg * (1 + self.fee)) if avg > 0 else 0.0
                pnl = net * avg * filled
            self._trade_log("BUY" if side == "buy" else "SELL", code, name, filled, price, self.tax if side == "sell" else 0.0, pnl)
            log(f"{'>>> 매수' if side == 'buy' else '<<< 매도'} 체결: {name}({code}) {filled}/{qty}주 @ {krw(price)} (주문번호 {odno})")
        else:
            log(f"{'매수' if side == 'buy' else '매도'} 미체결: {name}({code}) {qty}주 (주문번호 {odno})")
        return filled

    # ---- 리밸런스 ----
    def compute_plan(self, held, px, cash, equity, today):
        tg = None
        try:
            tg = json.load(open(TARGETS, encoding="utf-8"))
            if tg.get("generated") != today:
                tg = None
        except Exception:
            tg = None
        if tg is None:
            json.dump({"cash": cash, "values": {c: px[c] * h["qty"] for c, h in held.items()}}, open(HOLD_IN, "w"))
            log("목표비중 계산 중(python -m rl.live.kr_rl targets)...")
            with open(os.path.join(ROOT, "rl_python.log"), "a", encoding="utf-8") as lf:
                rc = subprocess.run([sys.executable, "-m", "rl.live.kr_rl", "targets", "--holdings", HOLD_IN, "--out", TARGETS],
                                    cwd=ROOT, stdout=lf, stderr=subprocess.STDOUT, timeout=1800).returncode
            try:
                tg = json.load(open(TARGETS, encoding="utf-8"))
            except Exception:
                tg = None
            if rc != 0 or not tg or tg.get("generated") != today:
                raise RuntimeError(f"목표비중 계산 실패(rc={rc}, rl_python.log 확인, 데이터 소스 문제 가능)")
        w = {c: float(v) for c, v in tg["weights"].items()}
        quote = {}
        for c in sorted(set(held) | set(w)):
            if c in px:
                quote[c] = px[c]
                continue
            try:
                p = self.k.price(c)
                if p > 0:
                    quote[c] = p
            except Exception as e:
                log(f"{c} 현재가 조회 실패 -- 이번엔 건너뜀: {e}")
        shares = whole_shares(w, quote, equity * (1 - self.reserve), self.cap, self.fill)
        planned = sum(q * quote[c] for c, q in shares.items())
        log(f"목표: {len(w)}종목, 현금비중 {pct(tg.get('cash_weight', 0))} (기준 종가 {tg.get('asof')}), "
            f"정수주 목표 투자비중 {pct(planned / equity)}, 시세 {len(quote)}/{len(set(held) | set(w))}종목")
        sells, buys = [], []
        for c, p in sorted(quote.items()):
            cur, tgt = held.get(c, {}).get("qty", 0), shares.get(c, 0)
            d = tgt - cur
            if d == 0:
                continue
            dv = abs(d) * p
            if tgt > 0 and (dv < self.min_krw or dv < self.min_frac * max(tgt, cur) * p):
                continue
            (sells if d < 0 else buys).append((c, d, p))
        buys.sort(key=lambda o: -o[1] * o[2])
        names = tg.get("names", {})
        name = lambda c: held[c]["name"] if c in held and held[c]["name"] and held[c]["name"] != c else names.get(c, c)
        return tg, w, sells, buys, name

    def rebalance(self, st, today):
        held, px, cash, equity = self.snapshot()
        log(f"리밸런스 시작: 현금 {krw(cash)}, 총자산 {krw(equity)}")
        if equity <= 0:
            self.alert("계좌 총자산 0원으로 조회됨")
            return False
        tg, w, sells, buys, name = self.compute_plan(held, px, cash, equity, today)
        log(f"계획: 매도 {len(sells)}건, 매수 {len(buys)}건")
        row = lambda n, q, planned, p: f"{n} | {q}주" + (f"({q}/{planned})" if q < planned else "") + f" | {krwc(p)} | {krwc(p * q)}"
        sold, bought, failed = [], [], []
        sold_amt = bought_amt = 0.0
        attempted = errors = 0
        for c, d, p in sells:
            attempted += 1
            n = name(c)
            try:
                q = self._order("sell", c, n, -d, p, held[c]["qty"], held[c]["avg"])
                if q > 0:
                    sold.append(row(n, q, -d, p)); sold_amt += q * p
                else:
                    failed.append(f"{n} 매도 미체결")
            except Exception as e:
                errors += 1; failed.append(f"{n} 매도 실패"); log(f"{n}({c}) 매도 실패: {e}")
        try:
            cash = self.k.buyable_cash()
        except Exception:
            pass
        for c, d, p in buys:
            n = name(c)
            unit = p * (1 + self.fee) * 1.005  # 시장가 체결 슬리피지 여유
            q = min(d, math.floor(cash / unit))
            if q < 1:
                failed.append(f"{n} 현금 부족")
                continue
            attempted += 1
            try:
                f = self._order("buy", c, n, q, p, held.get(c, {}).get("qty", 0))
                if f > 0:
                    bought.append(row(n, f, q, p)); bought_amt += f * p; cash -= f * unit
                else:
                    failed.append(f"{n} 매수 미체결")
            except Exception as e:
                errors += 1; failed.append(f"{n} 매수 실패"); log(f"{n}({c}) 매수 실패: {e}")
        if attempted > 0 and errors == attempted:
            self.alert(f"리밸런스 주문 {attempted}건 전부 거부(휴장일이면 무시, 아니면 계좌 확인)")
            return False
        if "base_equity" not in st:
            st["base_equity"], st["base_date"] = equity, today
        st["rebalanced"], st["rebalanced_month"] = today, today[:7]
        if "last_close_equity" not in st:
            st["open_equity"] = equity
        st["trades"] = {"sold": sold, "bought": bought, "failed": failed}
        self.save_state(st)
        table = lambda v: "-\n" if not v else "종목 | 수량 | 가격 | 금액\n" + "".join(x + "\n" for x in v)
        msg = (f"{TAG} {today} 리밸런스\n기준 종가 {tg.get('asof', '?')} / 총자산 {krwc(equity)} (리밸런스 전)\n\n"
               f"■ 매도 {len(sold)}건 ({krwc(sold_amt)})\n{table(sold)}\n■ 매수 {len(bought)}건 ({krwc(bought_amt)})\n{table(bought)}")
        if failed:
            msg += f"\n■ 미체결/실패 {len(failed)}건\n" + "".join(x + "\n" for x in failed)
        msg += f"\n목표 {len(w)}종목, 현금비중 {pct(tg.get('cash_weight', 0))}\n(가격 = 주문 직전 조회가, 시장가 체결가와 약간 다를 수 있음)"
        self.notify(msg)
        return True

    # ---- 장마감 보고 ----
    def report(self, st, today):
        held, px, cash, equity = self.snapshot()
        prev = st.get("last_close_equity", st.get("open_equity", equity))
        base = st.get("base_equity", equity)
        top = sorted(((px[c] * h["qty"], h["name"]) for c, h in held.items()), reverse=True)
        tops = ", ".join(f"{n} {v / equity * 100:.1f}%" for v, n in top[:5])
        traded = st.get("rebalanced") == today
        n = lambda k: len(st.get("trades", {}).get(k, [])) if traded else 0
        msg = (f"{TAG} {today} 장마감\n총자산 {krw(equity)} (현금 {krw(cash)}, 보유 {len(top)}종목)\n"
               f"일일 수익률 {pct(equity / prev - 1 if prev > 0 else 0)}\n"
               f"누적 수익률 {pct(equity / base - 1 if base > 0 else 0)} ({st.get('base_date', today)} 시작 {krw(base)} 대비)\n"
               + (f"오늘 리밸런스: 매수 {n('bought')}건, 매도 {n('sold')}건\n" if traded
                  else f"오늘 매매 없음(월 1회 리밸런스, 최근 {st.get('rebalanced', '-')})\n")
               + f"비중 상위: {tops or '-'}")
        st["last_close_equity"], st["reported"] = equity, today
        self.save_state(st)
        with open(EQUITY, "a") as f:
            f.write(f"{today},{equity:.0f}\n")
        self.notify(msg)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["tick", "report", "plan", "status"])
    a = ap.parse_args()
    os.chdir(ROOT)
    today, now = str(dt.date.today()), dt.datetime.now().strftime("%H%M")
    try:
        bot = Bot()
        if a.cmd == "status":
            held, px, cash, eq = bot.snapshot()
            print(f"보유 {len(held)}종목, 현금 {krw(cash)}, 총자산 {krw(eq)}")
            return
        if a.cmd == "plan":
            held, px, cash, eq = bot.snapshot()
            tg, w, sells, buys, name = bot.compute_plan(held, px, cash, eq, today)
            print(f"총자산 {krwc(eq)}, 매도 {len(sells)}건 {krwc(sum(-d * p for _, d, p in sells))}, "
                  f"매수 {len(buys)}건 {krwc(sum(d * p for _, d, p in buys))}")
            for c, d, p in sells + buys:
                print(f"  {'매도' if d < 0 else '매수'} {name(c)}({c}) {abs(d)}주 @ {krwc(p)}")
            return
        if dt.date.today().weekday() >= 5:
            return
        st = bot.load_state()
        if a.cmd == "tick":
            if st.get("rebalanced_month") == today[:7] or not ("0900" <= now < "1520"):
                return
            if not bot.k.open_today():
                log("휴장일 -- 리밸런스 안 함")
                return
            bot.cancel_leftovers()
            bot.rebalance(st, today)  # False면 다음 tick(cron 20분 뒤)에 재시도
        else:
            if st.get("reported") == today:
                return
            if not bot.k.open_today():
                log("휴장일 -- 장마감 보고 안 함")
                return
            bot.report(st, today)
    except SystemExit:
        raise
    except Exception as e:
        log(f"오류: {e}\n{traceback.format_exc()}")
        Bot.alert(f"KIS 조회/주문 오류: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
