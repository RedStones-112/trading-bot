"""선행지표 1시간봉 수집(야후): 미국 선물(ES, NQ), 원/달러, 필라델피아 반도체. 약 2년치.
python -m rl.collect_leads -> rl/data/leads.parquet (index = 값을 알 수 있게 된 KST 시각, 즉 봉 시작 + 1시간)"""
import pandas as pd
import yfinance as yf

OUT = "rl/data/leads.parquet"
TICKERS = {"es": "ES=F", "nq": "NQ=F", "krw": "KRW=X", "sox": "^SOX"}


def main():
    cols = {}
    for name, t in TICKERS.items():
        d = yf.download(t, interval="1h", period="730d", progress=False, auto_adjust=False)
        c = d["Close"].squeeze().dropna()
        c.index = (c.index.tz_convert("Asia/Seoul") + pd.Timedelta(hours=1)).tz_localize(None)
        cols[name] = c[~c.index.duplicated(keep="last")]
        print(name, len(c), c.index.min(), c.index.max())
    pd.DataFrame(cols).sort_index().to_parquet(OUT)


if __name__ == "__main__":
    main()
