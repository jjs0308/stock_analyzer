"""수익률 계산과 몬테카를로 시뮬레이션 (표준 라이브러리만 사용)."""
import bisect
import math
import random
import statistics
import zlib
from dataclasses import dataclass
from datetime import date, timedelta

TRADING_DAYS = 252
MIN_HISTORY = 120  # 시뮬레이션에 필요한 최소 거래일 수
# 화면에서 고를 수 있는 범위(90/80/70/60%와 그 안쪽 50/40/30/20%)의 양 끝 백분위수
BAND_QUANTILES = (5, 10, 15, 20, 25, 30, 35, 40, 50, 60, 65, 70, 75, 80, 85, 90, 95)
VOLUME_WINDOW = 21  # 한 달 ≈ 21거래일
VOLUME_SURGE = 2.0  # 직전 한 달 대비 이 배수 이상이면 급증
VOLUME_LOOKBACK_DAYS = 365 + 75  # 최근 1년 + 첫날 배수 계산에 필요한 앞선 두 달(42거래일)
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


@dataclass(frozen=True)
class Model:
    """시뮬레이션 설정."""
    horizon: int  # 예측 거래일 수
    sims: int
    method: str  # "bootstrap" 또는 "gbm"
    drift: float  # 과거 평균 상승률을 얼마나 반영할지 (1 = 그대로, 0.5 = 절반, 0 = 반영 안 함)
    recent_vol: bool  # True 면 변동성을 최근 1년 수준에 맞춘다


def model_returns(prices, model):
    """시뮬레이션에 쓸 일별 로그수익률.

    수익률 = 평균 × drift + (원래 수익률 - 평균) × (최근 1년 변동성 ÷ 전체 변동성)
    분포 모양(급등락 빈도)은 그대로 두고, 평균 상승률과 변동 폭만 조정한다.
    """
    rets = log_returns(prices)
    mu = statistics.fmean(rets)
    scale = 1.0
    if model.recent_vol and len(rets) > TRADING_DAYS:
        full_sd = statistics.stdev(rets)
        if full_sd > 0:
            scale = statistics.stdev(rets[-TRADING_DAYS:]) / full_sd
    return [mu * model.drift + (r - mu) * scale for r in rets]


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


def simulate_final(prices, model, seed):
    """가격 이력으로 model.horizon 거래일 뒤 수익률을 시뮬레이션한 결과 (정렬됨)."""
    rets = model_returns(prices, model)
    return _simulate(rets, model.horizon, model.sims, model.method, random.Random(seed), False)[1]


def forecast(dates, prices, model, seed):
    if len(prices) - 1 < MIN_HISTORY:
        return None
    rets = model_returns(prices, model)
    bands, final = _simulate(rets, model.horizon, model.sims, model.method, random.Random(seed), True)
    return {
        "dates": _business_days(date.fromisoformat(dates[-1]), model.horizon),
        "bands": {str(q): [round(v, 5) for v in bands[q]] for q in BAND_QUANTILES},
        "percentiles": {str(q): percentile(final, q) for q in BAND_QUANTILES},
        "mean": statistics.fmean(final),
        "prob_gain": sum(v > 0 for v in final) / len(final),
        "final_returns": [round(v, 4) for v in final],
    }


def backtest(dates, prices, model, seed):
    """horizon 거래일 전 시점의 데이터만으로 같은 시뮬레이션을 했을 때 실제 결과와 비교한다."""
    cut = len(prices) - 1 - model.horizon
    if cut < MIN_HISTORY:
        return None
    final = simulate_final(prices[: cut + 1], model, seed)
    actual = prices[-1] / prices[cut] - 1
    return {
        "from_date": dates[cut],
        "to_date": dates[-1],
        "actual": actual,
        "percentiles": {str(q): percentile(final, q) for q in BAND_QUANTILES},
        "rank": bisect.bisect_left(final, actual) / len(final),
    }


def volume_surge(dates, volumes):
    """최근 1년 동안 한 달 평균 거래량이 직전 한 달 평균의 2배 이상으로 늘어난 적이 있는지.

    각 거래일마다 '최근 21거래일 평균 ÷ 그 앞 21거래일 평균' 배수를 구하고,
    배수가 2 이상인 날이 이어진 구간을 급증 구간으로 묶는다.
    """
    pairs = [(d, v) for d, v in zip(dates, volumes) if v]
    w = VOLUME_WINDOW
    if len(pairs) < 2 * w:
        return None
    ds, vs = [d for d, _ in pairs], [v for _, v in pairs]
    cum = [0]
    for v in vs:
        cum.append(cum[-1] + v)

    def avg(i, j):  # vs[i:j] 평균
        return (cum[j] - cum[i]) / (j - i)

    year_start = (date.fromisoformat(ds[-1]) - timedelta(days=365)).isoformat()
    first = max(2 * w - 1, bisect.bisect_left(ds, year_start))
    days = []
    for t in range(first, len(vs)):
        cur, prev = avg(t - w + 1, t + 1), avg(t - 2 * w + 1, t - w + 1)
        days.append((ds[t], vs[t], cur, cur / prev))
    if not days:
        return None

    episodes, run = [], None
    for d, _, _, ratio in days:
        if ratio >= VOLUME_SURGE:
            if run is None:
                run = {"start": d, "end": d, "peak_date": d, "peak": ratio}
            run["end"] = d
            if ratio > run["peak"]:
                run["peak_date"], run["peak"] = d, ratio
        elif run is not None:
            episodes.append(run)
            run = None
    if run is not None:
        episodes.append(run)

    peak = max(days, key=lambda x: x[3])
    return {
        "from_date": days[0][0],
        "to_date": days[-1][0],
        "surged": bool(episodes),
        "episodes": episodes,
        "latest_avg": days[-1][2],
        "latest_ratio": days[-1][3],
        "max_ratio": peak[3],
        "max_ratio_date": peak[0],
        "year_avg": statistics.fmean(v for _, v, _, _ in days),
        "dates": [x[0] for x in days],
        "volumes": [x[1] for x in days],
        "avg": [round(x[2]) for x in days],
        "ratio": [round(x[3], 3) for x in days],
    }


def analyze_series(series, start, model):
    """start(ISO 날짜) 이후 가격만 분석한다. 거래량은 최근 1년을 보므로 그보다 앞선 데이터도 받는다."""
    i = bisect.bisect_left(series["dates"], start)
    dates, prices = series["dates"][i:], series["prices"][i:]
    if len(dates) < 2:
        raise ValueError(f"'{series['input']}' 종목은 분석 기간의 데이터가 부족합니다.")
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
        "forecast": forecast(dates, prices, model, seed),
        "backtest": backtest(dates, prices, model, seed),
        "volume": volume_surge(series["dates"], series["volumes"]),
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
