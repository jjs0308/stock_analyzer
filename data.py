"""주가 데이터 수집 (Yahoo Finance 차트 API, 표준 라이브러리만 사용)."""
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta, timezone

# 사용자가 입력하기 쉬운 지수 별칭
INDEX_ALIASES = {
    "KOSPI": "^KS11",
    "KOSDAQ": "^KQ11",
    "KOSPI200": "^KS200",
    "SP500": "^GSPC",
    "S&P500": "^GSPC",
    "NASDAQ": "^IXIC",
    "DOW": "^DJI",
}

# 이름 검색용 지수 목록: (입력 코드, 표시 이름, 검색어)
INDEX_SEARCH = (
    ("KOSPI", "코스피 지수", ("코스피", "kospi")),
    ("KOSDAQ", "코스닥 지수", ("코스닥", "kosdaq")),
    ("KOSPI200", "코스피 200", ("코스피200", "kospi200")),
    ("SP500", "S&P 500", ("s&p500", "sp500", "에스앤피", "snp500")),
    ("NASDAQ", "나스닥 종합", ("나스닥", "nasdaq")),
    ("DOW", "다우존스 산업평균", ("다우", "dow")),
)
SEARCH_LIMIT = 10

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
_CACHE_TTL = 600  # 초
_cache = {}
_cache_lock = threading.Lock()


class DataError(Exception):
    """사용자에게 그대로 보여줄 수 있는 데이터 오류."""


def _candidates(code):
    """입력 코드를 Yahoo 심볼 후보로 변환한다. 한국 6자리 코드는 코스피 → 코스닥 순으로 시도."""
    s = code.strip().upper()
    if s in INDEX_ALIASES:
        return [INDEX_ALIASES[s]]
    if re.fullmatch(r"\d[0-9A-Z]{5}", s):
        return [s + ".KS", s + ".KQ"]
    return [s]


def _request_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            return None
        raise DataError(f"데이터 서버 오류 (HTTP {e.code}). 잠시 후 다시 시도하세요.") from e
    except urllib.error.URLError as e:
        raise DataError(f"데이터 서버에 연결할 수 없습니다. 인터넷 연결을 확인하세요. ({e.reason})") from e


def _fetch_chart(symbol, start, end):
    p1 = int(datetime.combine(start, dtime.min, timezone.utc).timestamp())
    p2 = int(datetime.combine(end + timedelta(days=1), dtime.min, timezone.utc).timestamp())
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        f"?period1={p1}&period2={p2}&interval=1d&events=div%2Csplit&includeAdjustedClose=true"
    )
    payload = _request_json(url)
    results = ((payload or {}).get("chart") or {}).get("result")
    if not results:
        return None

    r = results[0]
    timestamps = r.get("timestamp") or []
    indicators = r.get("indicators") or {}
    # 배당·액면분할이 반영된 수정주가를 우선 사용
    adjclose = (indicators.get("adjclose") or [{}])[0].get("adjclose")
    close = (indicators.get("quote") or [{}])[0].get("close")
    prices = adjclose or close
    if not timestamps or not prices:
        return None

    meta = r.get("meta") or {}
    offset = meta.get("gmtoffset") or 0
    dates, values = [], []
    for ts, p in zip(timestamps, prices):
        if p is None or p <= 0:
            continue
        d = datetime.fromtimestamp(ts + offset, timezone.utc).date().isoformat()
        if dates and dates[-1] == d:
            values[-1] = p
            continue
        dates.append(d)
        values.append(p)
    if len(dates) < 2:
        return None

    return {
        "symbol": symbol,
        "name": meta.get("longName") or meta.get("shortName") or symbol,
        "currency": meta.get("currency") or "",
        "dates": dates,
        "prices": values,
    }


def _search_indexes(query):
    q = query.replace(" ", "").lower()
    return [
        {"code": code, "name": name, "market": "지수"}
        for code, name, keywords in INDEX_SEARCH
        if any(q in k or k in q for k in keywords)
    ]


def _search_naver(query):
    """네이버 증권 자동완성: 한글 이름으로 한국·미국 종목을 모두 찾을 수 있다."""
    url = "https://ac.stock.naver.com/ac?target=stock&q=" + urllib.parse.quote(query)
    out = []
    for item in (_request_json(url, timeout=5) or {}).get("items", []):
        code, name, market = item.get("code"), item.get("name"), item.get("typeCode") or ""
        if not code or not name:
            continue
        if item.get("nationCode") == "KOR":
            out.append({"code": code, "name": name, "market": market})
        elif item.get("nationCode") == "USA":
            # 네이버는 'BRK B'·'BRK.B', Yahoo는 'BRK-B' 형식
            out.append({"code": re.sub(r"[ .]", "-", code), "name": name, "market": market})
    return out


def _search_yahoo(query):
    """Yahoo 검색: 영문 이름·티커로 한국·미국 종목과 지수를 찾는다."""
    url = (
        "https://query2.finance.yahoo.com/v1/finance/search?newsCount=0&quotesCount=15&q="
        + urllib.parse.quote(query)
    )
    alias_of = {v: k for k, v in INDEX_ALIASES.items() if "&" not in k}
    out = []
    for quote in (_request_json(url, timeout=5) or {}).get("quotes", []):
        symbol = quote.get("symbol") or ""
        if quote.get("quoteType") not in ("EQUITY", "ETF", "INDEX") or not symbol:
            continue
        name = (quote.get("longname") or quote.get("shortname") or symbol).strip()
        market = quote.get("exchDisp") or quote.get("exchange") or ""
        if symbol.endswith((".KS", ".KQ")):
            symbol, market = symbol[:-3], "KOSPI" if symbol.endswith(".KS") else "KOSDAQ"
        elif "." in symbol:
            continue  # 한국·미국 외 거래소 (토론토 .TO, 프랑크푸르트 .F 등)
        out.append({"code": alias_of.get(symbol, symbol), "name": name, "market": market})
    return out


def search(query):
    """종목 이름 또는 코드로 검색한다. [{code, name, market}, ...]"""
    query = query.strip()
    if not query:
        return []
    sources = [_search_naver]
    if query.isascii():
        sources.append(_search_yahoo)

    results, seen = _search_indexes(query), set()
    for source in sources:
        try:
            results += source(query)
        except DataError:
            continue  # 한쪽 검색이 실패해도 다른 쪽 결과는 보여준다

    unique = []
    for r in results:
        if r["code"].upper() not in seen:
            seen.add(r["code"].upper())
            unique.append(r)
    return unique[:SEARCH_LIMIT]


def load_prices(code, start, end):
    """종목 코드(예: 005930, AAPL, KOSPI)의 일별 수정주가를 반환한다."""
    key = (code.strip().upper(), start, end)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < _CACHE_TTL:
            return hit[1]

    for symbol in _candidates(code):
        series = _fetch_chart(symbol, start, end)
        if series:
            series["input"] = key[0]
            with _cache_lock:
                _cache[key] = (time.time(), series)
            return series
    raise DataError(f"'{code}' 종목의 데이터를 찾을 수 없습니다. 코드와 기간을 확인하세요.")
