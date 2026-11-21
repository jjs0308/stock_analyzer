"""수익률 계산과 몬테카를로 시뮬레이션 (표준 라이브러리만 사용)."""
import bisect
import math
import random
import statistics
import zlib
from datetime import date, timedelta

TRADING_DAYS = 252
MIN_HISTORY = 120  # 시뮬레이션에 필요한 최소 거래일 수
BAND_QUANTILES = (5, 25, 50, 75, 95)
TRAILING = (("1개월", 30), ("3개월", 91), ("6개월", 182), ("1년", 365), ("3년", 1095), ("5년", 1826))


def percentile(sorted_vals, q):
    """정렬된 리스트의 q 백분위수 (선형 보간)."""
    k = (len(sorted_vals) - 1) * q / 100
    lo = math.floor(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def log_returns(prices):
    return [math.log(b / a) for a, b in zip(prices, prices[1:])]


def summarize(dates, prices):
    """기간 수익률, 연환산 수익률, 변동성, 최대낙폭, 최근 구간별 수익률."""
    first, last = prices[0], prices[-1]
    d0, d1 = date.fromisoformat(dates[0]), date.fromisoformat(dates[-1])
    years = (d1 - d0).days / 365.25
    rets = log_returns(prices)

    peak, mdd = first, 0.0
    for p in prices:
        peak = max(peak, p)
        mdd = min(mdd, p / peak - 1)

    def return_since(target):
        if target < d0:
            return None
        i = bisect.bisect_right(dates, target.isoformat()) - 1
        return last / prices[i] - 1

    trailing = {label: return_since(d1 - timedelta(days=days)) for label, days in TRAILING}
    trailing["YTD"] = return_since(date(d1.year - 1, 12, 31))

    return {
        "start_date": dates[0],
        "end_date": dates[-1],
        "start_price": first,
        "end_price": last,
        "total_return": last / first - 1,
        "cagr": (last / first) ** (1 / years) - 1 if years >= 1 else None,
        "volatility": statistics.stdev(rets) * math.sqrt(TRADING_DAYS) if len(rets) > 1 else None,
        "max_drawdown": mdd,
        "trailing": trailing,
    }


def period_returns(dates, prices, key_len):
    """기간별 수익률. key_len=4 이면 연도별, 7 이면 월별 ('YYYY-MM')."""
    out = []
    prev_close, cur_key, cur_last = prices[0], None, None
    for d, p in zip(dates, prices):
        k = d[:key_len]
        if cur_key is None:
            cur_key = k
        elif k != cur_key:
            out.append([cur_key, cur_last / prev_close - 1])
            prev_close, cur_key = cur_last, k
        cur_last = p
    out.append([cur_key, cur_last / prev_close - 1])
    return out


def _simulate(rets, horizon, sims, method, rng, with_bands):
    """누적 로그수익률 경로를 시뮬레이션한다.

    bootstrap: 과거 일별 수익률을 무작위로 재추출 (급등락 분포를 그대로 반영)
    gbm: 과거 평균·표준편차를 갖는 정규분포 (기하 브라운 운동)
    """
    if method == "gbm":
        mu, sd = statistics.fmean(rets), statistics.stdev(rets)

        def draw():
            return [rng.gauss(mu, sd) for _ in range(sims)]
    else:
        def draw():
            return rng.choices(rets, k=sims)

    logs = [0.0] * sims
    bands = {q: [] for q in BAND_QUANTILES}
    for _ in range(horizon):
        logs = [a + b for a, b in zip(logs, draw())]
        if with_bands:
            ordered = sorted(logs)
            for q in BAND_QUANTILES:
                bands[q].append(math.exp(percentile(ordered, q)) - 1)
    return bands, sorted(math.exp(x) - 1 for x in logs)


def _business_days(after, count):
    out, d = [], after
    while len(out) < count:
        d += timedelta(days=1)
        if d.weekday() < 5:
            out.append(d.isoformat())
    return out


def forecast(dates, prices, horizon, sims, method, seed):
    rets = log_returns(prices)
    if len(rets) < MIN_HISTORY:
        return None
    bands, final = _simulate(rets, horizon, sims, method, random.Random(seed), True)
    return {
        "dates": _business_days(date.fromisoformat(dates[-1]), horizon),
        "bands": {str(q): [round(v, 5) for v in bands[q]] for q in BAND_QUANTILES},
        "percentiles": {str(q): percentile(final, q) for q in BAND_QUANTILES},
        "mean": statistics.fmean(final),
        "prob_gain": sum(v > 0 for v in final) / len(final),
        "final_returns": [round(v, 4) for v in final],
    }


def backtest(dates, prices, horizon, sims, method, seed):
    """horizon 거래일 전 시점의 데이터만으로 같은 시뮬레이션을 했을 때 실제 결과와 비교한다."""
    cut = len(prices) - 1 - horizon
    if cut < MIN_HISTORY:
        return None
    _, final = _simulate(log_returns(prices[: cut + 1]), horizon, sims, method, random.Random(seed), False)
    actual = prices[-1] / prices[cut] - 1
    return {
        "from_date": dates[cut],
        "to_date": dates[-1],
        "actual": actual,
        "p5": percentile(final, 5),
        "p50": percentile(final, 50),
        "p95": percentile(final, 95),
        "rank": bisect.bisect_left(final, actual) / len(final),
    }


def analyze_series(series, horizon, sims, method):
    dates, prices = series["dates"], series["prices"]
    seed = zlib.crc32(series["symbol"].encode())  # 같은 입력이면 같은 결과가 나오도록 고정
    return {
        "input": series["input"],
        "symbol": series["symbol"],
        "name": series["name"],
        "currency": series["currency"],
        "dates": dates,
        "prices": [round(p, 4) for p in prices],
        "summary": summarize(dates, prices),
        "yearly": period_returns(dates, prices, 4),
        "monthly": period_returns(dates, prices, 7),
        "forecast": forecast(dates, prices, horizon, sims, method, seed),
        "backtest": backtest(dates, prices, horizon, sims, method, seed),
    }


def correlation(series_list):
    """공통 거래일 기준 일별 수익률의 상관계수 행렬."""
    if len(series_list) < 2:
        return None
    maps = [dict(zip(s["dates"], s["prices"])) for s in series_list]
    common = sorted(set.intersection(*(set(m) for m in maps)))
    if len(common) < 30:
        return None
    rets = [[m[b] / m[a] - 1 for a, b in zip(common, common[1:])] for m in maps]

    def corr(a, b):
        try:
            return statistics.correlation(a, b)
        except statistics.StatisticsError:
            return None

    n = len(rets)
    return {
        "labels": [s["input"] for s in series_list],
        "matrix": [[1.0 if i == j else corr(rets[i], rets[j]) for j in range(n)] for i in range(n)],
        "days": len(common),
    }
