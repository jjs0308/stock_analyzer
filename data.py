"""주가 데이터 수집 (Yahoo Finance 차트 API, 표준 라이브러리만 사용)."""
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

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
# 조회할 때마다 쌓아 두는 월별 목표주가: {종목코드: {"YYYY-MM": [날짜, 목표주가]}}
TARGET_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "StockAnalyzer" / "target_history.json"
_target_lock = threading.Lock()
# SEC EDGAR는 자동 요청에 연락처(이메일)가 담긴 User-Agent를 요구한다.
# 주소가 공개 저장소에 올라가지 않도록 코드에 적지 않고, 각 PC에서 앱 화면(⚙ 설정)으로 입력받아
# settings.json 에 저장한다. 환경 변수 STOCK_ANALYZER_SEC_CONTACT 도 읽는다(설정 파일이 우선).
# 둘 다 없으면 미국 종목 EPS(SEC)를 건너뛴다.
SETTINGS_FILE = TARGET_FILE.parent / "settings.json"
_settings_lock = threading.Lock()
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _load_settings():
    try:
        return json.loads(SETTINGS_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def sec_contact():
    """SEC 요청에 쓸 연락처. 설정 파일 → 환경 변수 순서."""
    return (_load_settings().get("sec_contact") or os.environ.get("STOCK_ANALYZER_SEC_CONTACT", "")).strip()


def set_sec_contact(email):
    """화면에서 입력한 SEC 연락처를 이 PC에만 저장한다. 빈 값이면 지운다.
    저장하기 전에 SEC에 작은 요청을 보내 봐서 거부(403)되는 주소면 저장하지 않는다.
    반환: (저장한 주소, 확인 결과 'ok' | 'unchecked'(네트워크 문제로 확인 못 함) | None(지움))"""
    email = (email or "").strip()
    if email and (len(email) > 254 or not _EMAIL_RE.match(email)):
        raise ValueError("이메일 형식이 올바르지 않습니다.")
    check = None
    if email:
        try:
            _sec_json(SEC_PROBE_URL, contact=email)
            check = "ok"
        except SecRejected:
            raise ValueError("SEC가 이 이메일을 받아들이지 않았습니다(HTTP 403). "
                             "네이버 메일 주소는 거부되는 것을 확인했습니다. Gmail 등 다른 주소를 입력해 보세요.") from None
        except DataError:
            check = "unchecked"
    with _settings_lock:
        settings = _load_settings()
        if email:
            settings["sec_contact"] = email
        else:
            settings.pop("sec_contact", None)
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(settings, ensure_ascii=False, indent=2), "utf-8")
    # 연락처 없이(또는 거부된 주소로) 받아 둔 재무 지표가 10분 캐시에 남아 있으면 저장 직후 다시 분석해도 EPS가 비어 나온다
    with _cache_lock:
        for key in [k for k in _cache if k[0] == "fundamentals"]:
            del _cache[key]
    return email, check
SEC_TICKER_FILE = TARGET_FILE.parent / "sec_tickers.json"  # 티커 → CIK 목록, 7일마다 새로 받음
_sec_lock = threading.Lock()
# 조회할 때마다 쌓아 두는 한국 종목 분기 EPS 실적: {종목코드: {"YYYY/MM": EPS}}
EPS_Q_FILE = TARGET_FILE.parent / "eps_quarterly.json"
_eps_q_lock = threading.Lock()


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


def _request(url, timeout, accept, user_agent=_USER_AGENT, referer=None):
    """응답 본문(bytes). 400/404 이면 None. 요청이 너무 많다(429)고 하면 잠시 쉬었다가 다시 시도한다."""
    headers = {"User-Agent": user_agent, "Accept": accept}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
            if e.code == 429 and attempt < 3:
                time.sleep(2 * 2 ** attempt)
                continue
            raise DataError(f"데이터 서버 오류 (HTTP {e.code}). 잠시 후 다시 시도하세요.") from e
        except (urllib.error.URLError, TimeoutError) as e:
            reason = getattr(e, "reason", e)
            raise DataError(f"데이터 서버에 연결할 수 없습니다. 인터넷 연결을 확인하세요. ({reason})") from e


def _request_json(url, timeout=20):
    body = _request(url, timeout, "application/json")
    return None if body is None else json.loads(body)


def request_text(url, timeout=20, referer=None):
    body = _request(url, timeout, "text/plain", referer=referer)
    return "" if body is None else body.decode("utf-8", "replace")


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
    quote = (indicators.get("quote") or [{}])[0]
    prices = adjclose or quote.get("close")
    if not timestamps or not prices:
        return None
    volume = quote.get("volume") or [None] * len(timestamps)

    # 거래량은 수정되지 않은 값이므로, 액면분할 이전 거래량에 분할 비율을 곱해 맞춘다
    splits = [
        (s["date"], s["numerator"] / s["denominator"])
        for s in ((r.get("events") or {}).get("splits") or {}).values()
        if s.get("date") and s.get("numerator") and s.get("denominator")
    ]

    def split_factor(ts):
        return math.prod(ratio for when, ratio in splits if ts < when)

    meta = r.get("meta") or {}
    offset = meta.get("gmtoffset") or 0
    dates, values, volumes = [], [], []
    for ts, p, v in zip(timestamps, prices, volume):
        if p is None or p <= 0:
            continue
        d = datetime.fromtimestamp(ts + offset, timezone.utc).date().isoformat()
        v = round(v * split_factor(ts)) if v else None  # 0(거래정지·지수)은 결측으로 본다
        if dates and dates[-1] == d:
            values[-1], volumes[-1] = p, v
            continue
        dates.append(d)
        values.append(p)
        volumes.append(v)
    if len(dates) < 2:
        return None

    return {
        "symbol": symbol,
        "name": meta.get("longName") or meta.get("shortName") or symbol,
        "currency": meta.get("currency") or "",
        "dates": dates,
        "prices": values,
        "volumes": volumes,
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


def _num(text):
    """'31,809원', '5.69배', '465,714' → 숫자. 'N/A', '-' 처럼 값이 없으면 None."""
    m = re.search(r"-?[\d,]*\d(?:\.\d+)?", text or "")
    return float(m.group().replace(",", "")) if m else None


def _annual(payload):
    """네이버 연간 재무 표 → [{"period", "consensus", "EPS", "BPS", "PER", "ROE"}, ...] (오래된 해부터)."""
    info = (payload or {}).get("financeInfo") or payload or {}
    rows = {r.get("title"): r.get("columns") or {} for r in info.get("rowList") or []}
    out = []
    for col in info.get("trTitleList") or []:
        year = {"period": col.get("title", "").rstrip("."), "consensus": col.get("isConsensus") == "Y"}
        for name in ("EPS", "BPS", "PER", "ROE"):
            year[name] = _num((rows.get(name, {}).get(col.get("key")) or {}).get("value"))
        out.append(year)
    return out


def _naver_world_code(code):
    """미국 티커 → 네이버 해외주식 코드 (AAPL → AAPL.O, BRK-B → BRKb)."""
    url = "https://ac.stock.naver.com/ac?target=stock&q=" + urllib.parse.quote(code.replace("-", " "))
    for item in (_request_json(url, timeout=5) or {}).get("items", []):
        if item.get("nationCode") == "USA" and re.sub(r"[ .]", "-", item.get("code", "")).upper() == code.upper():
            return item.get("reutersCode")
    return None


def _save_targets(code, points):
    """조회한 목표주가를 앱 폴더에 달마다 하나씩 쌓아 두고, 저장된 전체 이력을 돌려준다.

    같은 달에 다시 조회하면 더 최근 날짜의 값으로 바꾼다. 네이버는 최근 12개월만 주므로
    이렇게 저장해 두면 앱을 쓸수록 이력이 길어진다. 미국 종목은 현재 목표주가만 쌓인다.
    """
    with _target_lock:
        try:
            store = json.loads(TARGET_FILE.read_text("utf-8"))
        except (OSError, ValueError):
            store = {}
        months = store.setdefault(code, {})
        changed = False
        for d, v in points:
            old = months.get(d[:7])
            if not old or (d, v) != tuple(old) and d >= old[0]:
                months[d[:7]] = [d, v]
                changed = True
        if changed:
            try:
                TARGET_FILE.parent.mkdir(parents=True, exist_ok=True)
                tmp = TARGET_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(store, ensure_ascii=False, indent=1), "utf-8")
                tmp.replace(TARGET_FILE)
            except OSError:
                pass  # 저장에 실패해도 이번 조회 결과는 보여준다
        return [months[m] for m in sorted(months)]


def _consensus_point(consensus):
    """현재 목표주가 평균을 이력에 넣을 [[날짜, 값]] 형태로."""
    mean, created = _num(consensus.get("priceTargetMean")), consensus.get("createDate")
    return [[created, mean]] if mean and created else []


WISE_URL = "https://navercomp.wisereport.co.kr/v2/company/"


def _clean(fragment):
    return re.sub(r"<[^>]+>|\s|&nbsp;", "", fragment)


def _wisereport_page(code):
    """네이버 증권 '기업분석'(wisereport) 기업현황 페이지. 실패하면 빈 문자열."""
    try:
        return request_text(f"{WISE_URL}c1010001.aspx?cmp_cd={code}", timeout=10)
    except DataError:
        return ""  # 없어도 나머지 적정주가 계산은 보여준다


def _wise_eps(code, html, freq):
    """기업현황 '주요재무정보' 표의 EPS 행. freq: "Y"(연간) 또는 "Q"(분기). [("2025/09", 추정치 여부, EPS), ...]

    표는 페이지에 박힌 encparam·id 값으로 따로 불러오며, 분기 표는 기업현황 페이지를 Referer로 보내야 내용이 온다.
    """
    enc, cid = re.search(r"encparam\s*:\s*'([^']+)'", html), re.search(r"\bid\s*:\s*'([^']+)'", html)
    if not enc:
        return []
    url = (f"{WISE_URL}ajax/cF1001.aspx?cmp_cd={code}&fin_typ=0&freq_typ={freq}"
           f"&encparam={enc.group(1)}&id={cid.group(1) if cid else ''}")
    try:
        table = request_text(url, timeout=10, referer=f"{WISE_URL}c1010001.aspx?cmp_cd={code}")
    except DataError:
        return []
    periods = []
    for th in re.findall(r"<th[^>]*>(.*?)</th>", table, re.S):
        m = re.match(r"(\d{4}/\d{2})(\(E\))?", _clean(th))
        if m and m.group(1) not in [p[0] for p in periods]:
            periods.append((m.group(1), bool(m.group(2))))
    for tr in re.findall(r"<tr.*?</tr>", table, re.S):
        head = re.findall(r"<th[^>]*>(.*?)</th>", tr, re.S)
        if head and _clean(head[0]).startswith("EPS("):
            cells = [_num(_clean(td)) for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(cells) != len(periods):
                return []  # 표 모양이 바뀌었으면 엉뚱한 기간에 값을 붙이지 않는다
            return [(p, e, v) for (p, e), v in zip(periods, cells) if v is not None]
    return []


def _eps_history_kr(code, html):
    """연간 EPS (최근 5년 실적 + 증권사 추정 최대 3년). [{"year": "2021", "eps": 5777.0, "estimate": False}, ...]"""
    return [{"year": p[:4], "end": p.replace("/", "-"), "eps": v, "estimate": e} for p, e, v in _wise_eps(code, html, "Y")]


def _eps_quarterly_kr(code, html):
    """분기 EPS. [{"period": "2025/09", "eps", "estimate", "derived": False}, ...]

    네이버는 실적 5분기 + 추정 3분기만 주므로, 실적은 조회할 때마다 앱 폴더에 쌓아 두고 합쳐서 돌려준다
    (앱을 쓸수록 이력이 길어져 전년 동기 대비 성장률을 볼 수 있는 분기가 늘어난다).
    """
    rows = _wise_eps(code, html, "Q")
    actual = {p: v for p, e, v in rows if not e}
    with _eps_q_lock:
        try:
            store = json.loads(EPS_Q_FILE.read_text("utf-8"))
        except (OSError, ValueError):
            store = {}
        saved = store.setdefault(code, {})
        if any(saved.get(p) != v for p, v in actual.items()):
            saved.update(actual)
            try:
                EPS_Q_FILE.parent.mkdir(parents=True, exist_ok=True)
                tmp = EPS_Q_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(store, ensure_ascii=False, indent=1), "utf-8")
                tmp.replace(EPS_Q_FILE)
            except OSError:
                pass  # 저장에 실패해도 이번 조회 결과는 보여준다
        merged = dict(saved)
    out = [{"period": p, "eps": v, "estimate": False, "derived": False} for p, v in sorted(merged.items())]
    last = out[-1]["period"] if out else ""
    out += [{"period": p, "eps": v, "estimate": True, "derived": False} for p, e, v in rows if e and p > last]
    return out[-24:]


class SecRejected(DataError):
    """SEC가 연락처(User-Agent)를 받아들이지 않음 (HTTP 403). 네이버 메일 주소가 이렇게 거부된 것을 확인했다."""


SEC_PROBE_URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/EarningsPerShareDiluted.json"


def _sec_json(url, contact=None):
    contact = contact or sec_contact()
    if not contact:  # 연락처 없이 요청하면 SEC가 거부하므로 아예 보내지 않는다
        return None
    try:
        body = _request(url, 20, "application/json", f"StockAnalyzer/1.0 {contact}")
    except DataError as e:
        if getattr(e.__cause__, "code", None) == 403:
            raise SecRejected("SEC가 이 연락처 이메일을 받아들이지 않았습니다.") from e
        raise
    return None if body is None else json.loads(body)


def _sec_cik(ticker):
    """미국 티커 → SEC CIK 번호. 목록은 앱 폴더에 저장해 두고 7일마다 새로 받는다."""
    with _sec_lock:
        try:
            fresh = time.time() - SEC_TICKER_FILE.stat().st_mtime < 7 * 86400
            table = json.loads(SEC_TICKER_FILE.read_text("utf-8")) if fresh else None
        except (OSError, ValueError):
            table = None
        if table is None:
            raw = _sec_json("https://www.sec.gov/files/company_tickers.json") or {}
            table = {v["ticker"].upper(): v["cik_str"] for v in raw.values()}
            try:
                if table:  # 받지 못했으면(연락처 없음·네트워크 오류) 빈 목록을 7일 동안 저장하지 않는다
                    SEC_TICKER_FILE.parent.mkdir(parents=True, exist_ok=True)
                    SEC_TICKER_FILE.write_text(json.dumps(table), "utf-8")
            except OSError:
                pass
    return table.get(ticker.upper().replace(".", "-"))


def load_long_history(code):
    """최근 18년 월말 종가와 액면분할 이력 (Yahoo 차트 API, 월 단위).

    range=max 로 받으면 상장이 오래된 종목(애플 등)은 3개월 단위로 바뀌어 달이 빠지므로 기간을 정해 받는다.
    SEC 공시 EPS가 2009년 무렵부터라 그 전 분할은 필요 없다.

    {"monthly": {"YYYY-MM": 종가}, "splits": [("YYYY-MM-DD", 배수), ...]}
    종가는 액면분할만 반영하고 배당은 반영하지 않은 값이라, 분할 보정한 EPS로 그 시점 PER을 구할 수 있다.
    """
    key = ("long", code.upper())
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < _CACHE_TTL:
            return hit[1]
    p1 = int(datetime(datetime.now().year - 18, 1, 1, tzinfo=timezone.utc).timestamp())
    p2 = int(time.time()) + 86400
    for symbol in _candidates(code):  # 한국 종목은 코스피(.KS) → 코스닥(.KQ)
        payload = _request_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
                                f"?period1={p1}&period2={p2}&interval=1mo&events=split")
        results = ((payload or {}).get("chart") or {}).get("result")
        if results and results[0].get("timestamp"):
            break
    else:
        raise DataError(f"{code} 장기 주가를 받지 못했습니다.")
    r = results[0]
    offset = (r.get("meta") or {}).get("gmtoffset") or 0
    closes = (((r.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
    monthly = {}
    for ts, c in zip(r["timestamp"], closes):
        if c:
            # 월봉 시각은 그달 1일 0시(현지)인데 gmtoffset은 지금 기준이라, 미국 서머타임 달은 한 시간 어긋나
            # 전달 말일로 읽힌다. 반나절을 더해 확실히 그달 1일 안으로 넣는다.
            monthly[datetime.fromtimestamp(ts + offset + 43200, timezone.utc).strftime("%Y-%m")] = c
    splits = sorted(
        (datetime.fromtimestamp(s["date"], timezone.utc).date().isoformat(), s["numerator"] / s["denominator"])
        for s in ((r.get("events") or {}).get("splits") or {}).values()
        if s.get("date") and s.get("numerator") and s.get("denominator")
    )
    result = {"monthly": monthly, "splits": splits}
    with _cache_lock:
        _cache[key] = (time.time(), result)
    return result


def load_splits(code):
    """상장 이후 액면분할 이력 [("YYYY-MM-DD", 배수), ...]."""
    return load_long_history(code)["splits"]


def _monthly_close(code, years=12):
    """PEG 계산용 최근 years년 월말 종가 {"YYYY-MM": 종가}. 실패하면 빈 dict."""
    try:
        monthly = load_long_history(code)["monthly"]
    except (DataError, ValueError, KeyError):
        return {}
    since = f"{datetime.now().year - years}-01"
    return {m: round(c, 4) for m, c in monthly.items() if m >= since}


def _period_label(end, annual):
    """회계기간 말일 → "2026"(연간) 또는 "2026/06"(분기). 월초 며칠에 끝나는 52/53주 기간은 앞 달로 본다."""
    d = datetime.fromisoformat(end).date()
    if d.day <= 7:
        d = d.replace(day=1) - timedelta(days=1)
    return str(d.year) if annual else f"{d.year}/{d.month:02d}"


def _eps_us(ticker):
    """미국 종목 희석 EPS (SEC 공시). (연간 최근 10년, 분기 최근 20분기)

    - 같은 기간 값이 여러 보고서에 실리면 가장 최근 제출본(정정 반영)을 쓴다.
    - 보고서 제출일 뒤에 있었던 액면분할 배수로 나눠 지금 주식 수 기준으로 맞춘다.
    - 4분기는 10-Q가 없어 '연간 − 1~3분기 누적(9개월)'으로 계산한다 (주식 수가 달라 근사값, derived=True).
    """
    cik = _sec_cik(ticker)
    if not cik:
        return [], []
    units = None
    for concept in ("EarningsPerShareDiluted", "EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted"):
        payload = _sec_json(f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{concept}.json")
        units = payload and payload.get("units", {}).get("USD/shares")
        if units:
            break
    if not units:
        return [], []  # 외국 기업(20-F, IFRS) 등
    splits = load_splits(ticker)

    latest = {}  # (시작일, 말일) → (제출일, 분할 보정한 EPS)
    for u in units:
        if not u.get("start") or not u.get("form", "").startswith(("10-K", "10-Q")):
            continue
        k = (u["start"], u["end"])
        if k not in latest or u["filed"] > latest[k][0]:
            latest[k] = (u["filed"], u["val"] / math.prod(r for d, r in splits if d > u["filed"]))

    def span(lo, hi):
        return {k: v for k, (_, v) in latest.items()
                if lo <= (datetime.fromisoformat(k[1]) - datetime.fromisoformat(k[0])).days <= hi}
    annual, quarters, nine = span(350, 380), span(80, 100), span(260, 285)

    derived = set()
    for (fs, fe), fv in annual.items():
        if any(e == fe for _, e in quarters):
            continue  # 4분기 값이 따로 있으면 그대로 쓴다
        ytd = next((v for (s, e), v in nine.items() if s == fs and e < fe), None)
        if ytd is None:
            q3 = [v for (s, e), v in quarters.items() if s >= fs and e < fe]
            ytd = sum(q3) if len(q3) == 3 else None
        if ytd is not None:
            quarters[(fe, fe)] = fv - ytd
            derived.add(fe)

    def rows(values, annual_flag):
        out = {}
        for (_, end), v in sorted(values.items(), key=lambda kv: kv[0][1]):
            out[_period_label(end, annual_flag)] = (v, end in derived and not annual_flag, end[:7])
        return sorted(out.items())

    # end: 회계기간이 끝난 달 (PEG 계산 때 그달 종가로 PER을 구한다)
    yearly = [{"year": p, "end": m, "eps": round(v, 4), "estimate": False} for p, (v, _, m) in rows(annual, True)][-10:]
    quarterly = [{"period": p, "eps": round(v, 4), "estimate": False, "derived": d}
                 for p, (v, d, _) in rows(quarters, False)][-20:]
    return yearly, quarterly


def _target_history_kr(html):
    """월별 증권사 목표주가 평균 (최근 약 12개월). [[날짜, 목표주가], ...]

    기업현황 페이지의 '투자의견 및 목표주가' 차트 데이터를 읽는다.
    """
    m = re.search(r"var chartData2 = (\{.*?\});", html)
    if not m:
        return []
    out = []
    for p in json.loads(m.group(1)).get("target_price") or []:
        if p.get("x") and p.get("y"):
            d = datetime.fromtimestamp(p["x"] / 1000, timezone.utc).date().isoformat()
            out.append([d, p["y"]])
    return out


def _fundamentals_kr(code):
    base = f"https://m.stock.naver.com/api/stock/{code}"
    info = _request_json(base + "/integration", timeout=10)
    if not info:
        return None
    totals = {i.get("code"): i for i in info.get("totalInfos") or []}
    value = lambda k: _num((totals.get(k) or {}).get("value"))  # noqa: E731
    consensus = info.get("consensusInfo") or {}
    wise = _wisereport_page(code)
    eps_history = _eps_history_kr(code, wise)
    return {
        "warning": None,
        "eps_history": eps_history,
        "eps_quarterly": _eps_quarterly_kr(code, wise),
        "monthly_close": _monthly_close(code) if eps_history else {},
        "eps": value("eps"),
        "eps_date": (totals.get("eps") or {}).get("valueDesc", "").rstrip("."),
        "fwd_eps": value("cnsEps"),
        "bps": value("bps"),
        "bps_date": (totals.get("bps") or {}).get("valueDesc", "").rstrip("."),
        "annual": _annual(_request_json(base + "/finance/annual", timeout=10)),
        "target": {"mean": _num(consensus.get("priceTargetMean")), "date": consensus.get("createDate")}
        if consensus.get("priceTargetMean") else None,
        "target_history": _save_targets(
            code, (_target_history_kr(wise) if consensus.get("priceTargetMean") else []) + _consensus_point(consensus)
        ),
    }


def _fundamentals_us(code):
    world = _naver_world_code(code)
    if not world:
        return None
    base = f"https://api.stock.naver.com/stock/{urllib.parse.quote(world)}"
    basic = _request_json(base + "/basic", timeout=10)
    if not basic:
        return None
    totals = {i.get("code"): i for i in basic.get("stockItemTotalInfos") or []}
    value = lambda k: _num((totals.get(k) or {}).get("value"))  # noqa: E731
    consensus = (_request_json(base + "/integration", timeout=10) or {}).get("consensusInfo") or {}
    annual = _annual(_request_json(base + "/finance/annual", timeout=10))
    eps, bps, close = value("eps"), value("bps"), _num(basic.get("closePrice"))
    # 네이버 해외주식 재무 표에는 EPS 행이 없어 SEC 공시에서 가져온다
    sec_rejected = False
    try:
        eps_history, eps_quarterly = _eps_us(code)
    except SecRejected:
        eps_history, eps_quarterly, sec_rejected = [], [], True  # 화면에서 '다른 이메일 입력' 안내
    except (DataError, ValueError, KeyError):
        eps_history, eps_quarterly = [], []  # SEC가 응답하지 않아도 나머지 적정주가는 보여준다
    # 버크셔 B주처럼 EPS·BPS가 다른 주식 종류(A주) 기준으로 오는 경우가 있다.
    # 현재 PER(주가÷EPS)이 과거 PER과 5배 넘게 차이 나면 단위가 맞지 않는 것으로 보고 쓰지 않는다.
    warning = None
    past_per = sorted(y["PER"] for y in annual if y["PER"] and y["PER"] > 0)
    if eps and eps > 0 and close and past_per:
        ratio = close / eps / past_per[len(past_per) // 2]
        if not 0.2 < ratio < 5:
            eps = bps = None
            warning = "네이버의 EPS·BPS가 현재 주가와 단위가 맞지 않아(다른 주식 종류 기준 등) PER·S-RIM 계산에서 제외했습니다."
    return {
        "warning": warning,
        "sec_missing": not sec_contact(),  # 화면에서 'SEC 연락처 설정 필요' 안내를 띄운다
        "sec_rejected": sec_rejected,
        "eps_history": eps_history,
        "eps_quarterly": eps_quarterly,
        "monthly_close": _monthly_close(code) if eps_history else {},
        "eps": eps,
        "eps_date": (totals.get("eps") or {}).get("keyDesc", "").rstrip("."),
        "fwd_eps": None,
        "bps": bps,
        "bps_date": (totals.get("bps") or {}).get("keyDesc", "").rstrip("."),
        "annual": annual,
        "target": {
            "mean": _num(consensus.get("priceTargetMean")),
            "high": _num(consensus.get("priceTargetHigh")),
            "low": _num(consensus.get("priceTargetLow")),
            "date": consensus.get("createDate"),
        } if consensus.get("priceTargetMean") else None,
        # 미국 종목은 목표주가 이력을 주는 무료 출처가 없어, 조회할 때마다 저장한 값으로 이력을 만든다
        "target_history": _save_targets(code, _consensus_point(consensus)),
    }


def load_fundamentals(code):
    """적정주가 계산용 재무 지표 (네이버 증권). 지수·ETF 등 재무 지표가 없으면 None."""
    s = code.strip().upper()
    if s in INDEX_ALIASES or s.startswith("^"):
        return None
    key = ("fundamentals", s)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < _CACHE_TTL:
            return hit[1]
    result = _fundamentals_kr(s) if re.fullmatch(r"\d[0-9A-Z]{5}", s) else _fundamentals_us(s)
    if result and result["eps"] is None and result["bps"] is None and not result["target"]:
        result = None  # ETF 등
    with _cache_lock:
        _cache[key] = (time.time(), result)
    return result


def load_prices(code, start, end, cache=True):
    """종목 코드(예: 005930, AAPL, KOSPI)의 일별 수정주가와 거래량을 반환한다.

    수천 종목을 한 번씩만 읽는 경우(나스닥 검증)는 cache=False 로 메모리를 아낀다.
    """
    key = (code.strip().upper(), start, end)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < _CACHE_TTL:
            return hit[1]

    for symbol in _candidates(code):
        series = _fetch_chart(symbol, start, end)
        if series:
            series["input"] = key[0]
            if cache:
                with _cache_lock:
                    _cache[key] = (time.time(), series)
            return series
    raise DataError(f"'{code}' 종목의 데이터를 찾을 수 없습니다. 코드와 기간을 확인하세요.")
