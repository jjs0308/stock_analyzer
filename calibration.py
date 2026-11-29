"""나스닥 상장 종목으로 시뮬레이션 방식이 실제로 얼마나 맞았는지 검증 (표준 라이브러리만 사용).

종목마다 과거 몇 개 시점에서 '그 시점까지의 데이터만으로' 시뮬레이션을 돌리고,
실제 결과가 예측 범위(90%, 80% …) 안에 들었는지 센다. 범위가 정직하다면
90% 범위는 약 90%의 경우에 맞아야 한다.
"""
import bisect
import json
import os
import random
import re
import sys
import threading
import traceback
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import analysis
import data

LIST_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
CACHE_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "StockAnalyzer" / "calibration.json"
CACHE_DAYS = 7  # 검증 결과를 다시 쓰는 기간
HISTORY_DAYS = 5 * analysis.TRADING_DAYS  # 각 시점에서 시뮬레이션에 쓰는 과거 데이터 (약 5년)
SIMS = 500
WORKERS = 6
RANGES = (90, 80, 70, 60, 50, 40, 30, 20)
SAMPLE_SIZES = (300, 1000, 0)  # 0 = 전체
# 보통주만 남긴다 (워런트·유닛·권리·우선주·채권 제외)
EXCLUDE = re.compile(r"warrant|\bunits?\b|\brights?\b|preferred|notes? due|debenture", re.I)

_lock = threading.Lock()
_job = None  # {"key", "done", "total", "error"}


def _test_points(horizon):
    """종목마다 검증할 시점 수. 짧은 예측 기간은 시점을 늘려 특정 시기에 결과가 쏠리지 않게 한다."""
    return min(6, max(3, 756 // horizon))


def nasdaq_symbols():
    """나스닥 상장 보통주 티커 목록."""
    text = data.request_text(LIST_URL)
    symbols = []
    for line in text.splitlines()[1:]:
        cols = line.split("|")
        if len(cols) < 8 or line.startswith("File Creation Time"):
            continue
        symbol, name, test_issue, etf = cols[0], cols[1], cols[3], cols[6]
        if test_issue == "Y" or etf == "Y" or EXCLUDE.search(name):
            continue
        symbols.append(symbol.replace(".", "-"))  # Yahoo 형식 (BRK.B → BRK-B)
    if not symbols:
        raise data.DataError("나스닥 종목 목록을 받지 못했습니다. 잠시 후 다시 시도하세요.")
    return symbols


def _key(model, sample):
    return f"{model.horizon}|{model.method}|{model.drift}|{int(model.recent_vol)}|{sample}"


def _load_cache():
    try:
        return json.loads(CACHE_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def _cached(key):
    hit = _load_cache().get(key)
    if hit and datetime.now() - datetime.fromisoformat(hit["created"]) < timedelta(days=CACHE_DAYS):
        return hit
    return None


def _save(key, result):
    cache = _load_cache()
    cache[key] = result
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), "utf-8")


def _evaluate(symbol, model, end):
    """한 종목의 검증 결과: [(실제 결과의 시뮬레이션 내 위치 0~1, 방향 적중 여부), ...]"""
    points = _test_points(model.horizon)
    days = (HISTORY_DAYS + points * model.horizon) * 365.25 / analysis.TRADING_DAYS + 30
    series = data.load_prices(symbol, end - timedelta(days=int(days)), end, cache=False)
    prices = series["prices"]
    out = []
    for k in range(1, points + 1):
        cut = len(prices) - 1 - k * model.horizon
        lo = max(0, cut - HISTORY_DAYS)
        if cut - lo < analysis.MIN_HISTORY:
            break
        final = analysis.simulate_final(prices[lo : cut + 1], model, zlib.crc32(symbol.encode()) + k)
        actual = prices[cut + model.horizon] / prices[cut] - 1
        median = analysis.percentile(final, 50)
        out.append((bisect.bisect_left(final, actual) / len(final), (median > 0) == (actual > 0)))
    return out


def _run(key, model, sample):
    global _job
    try:
        universe = nasdaq_symbols()
        symbols = universe if not sample or sample >= len(universe) else random.Random(sample).sample(universe, sample)
        with _lock:
            _job["total"] = len(symbols)
        end = date.today()
        tests, stocks = [], 0

        def work(symbol):
            try:
                return _evaluate(symbol, model, end)
            except Exception:  # 상장폐지·데이터 없음·네트워크 오류는 건너뛴다
                return None

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for res in pool.map(work, symbols):
                if res:
                    stocks += 1
                    tests += res
                with _lock:
                    _job["done"] += 1

        if not tests:
            raise data.DataError("검증할 수 있는 종목이 없습니다. 인터넷 연결을 확인하세요.")
        ranks = [r for r, _ in tests]
        hist = [0] * 10
        for r in ranks:
            hist[min(9, int(r * 10))] += 1
        result = {
            "created": datetime.now().isoformat(timespec="seconds"),
            "end": end.isoformat(),
            "universe": len(universe),
            "sampled": len(symbols),
            "stocks": stocks,
            "skipped": len(symbols) - stocks,  # 데이터를 못 받았거나 상장 기간이 짧은 종목
            "tests": len(tests),
            "points": _test_points(model.horizon),
            "hit": {
                str(p): sum((100 - p) / 200 <= r <= (100 + p) / 200 for r in ranks) / len(ranks) for p in RANGES
            },
            "below": sum(r < 0.05 for r in ranks) / len(ranks),  # 90% 범위 아래로 벗어난 비율
            "above": sum(r > 0.95 for r in ranks) / len(ranks),
            "direction": sum(ok for _, ok in tests) / len(tests),
            "rank_hist": [n / len(ranks) for n in hist],
        }
        _save(key, result)
        with _lock:
            _job = None
    except Exception as e:
        if sys.stderr:
            traceback.print_exc()
        with _lock:
            _job["error"] = str(e)


def status(model, sample, start=False):
    """검증 상태. start=True 면 (결과가 없고 다른 검증이 돌고 있지 않을 때) 새로 시작한다."""
    global _job
    key = _key(model, sample)
    hit = _cached(key)
    if hit:
        return {"state": "done", "result": hit}
    with _lock:
        if _job and _job.get("error"):
            if _job["key"] == key:
                error, _job = _job["error"], None
                return {"state": "error", "error": error}
        elif _job:
            state = "running" if _job["key"] == key else "busy"
            return {"state": state, "done": _job["done"], "total": _job["total"]}
        if not start:
            return {"state": "idle"}
        _job = {"key": key, "done": 0, "total": 0}
    threading.Thread(target=_run, args=(key, model, sample), daemon=True).start()
    return {"state": "running", "done": 0, "total": 0}
