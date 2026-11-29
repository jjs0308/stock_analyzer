"""주식 수익률 분석기 - 로컬 웹 서버.

실행: python server.py  (앱 창이 자동으로 열리고, 창을 닫으면 종료됩니다)
"""
import json
import os
import re
import subprocess
import sys
import threading
import traceback
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import analysis
import calibration
import data

STATIC_DIR = Path(__file__).parent / "static"
MAX_SYMBOLS = 8
METHODS = ("bootstrap", "gbm")
APP_ID = "stock-analyzer"
PORTS = range(8000, 8011)
PROFILE_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "StockAnalyzer" / "browser-profile"
BROWSERS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
)


def _int_param(params, name, default, lo, hi):
    try:
        value = int(params.get(name, [default])[0])
    except ValueError:
        value = default
    return max(lo, min(hi, value))


def _date_param(params, name, default):
    text = params.get(name, [""])[0]
    if not text:
        return default
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"날짜 형식이 올바르지 않습니다: {text}") from None


def analyze(params):
    codes = []
    for c in re.split(r"[,\s]+", params.get("symbols", [""])[0]):
        if c and c.upper() not in codes:
            codes.append(c.upper())
    if not codes:
        raise ValueError("종목 코드를 하나 이상 입력하세요.")
    if len(codes) > MAX_SYMBOLS:
        raise ValueError(f"종목은 최대 {MAX_SYMBOLS}개까지 비교할 수 있습니다.")

    today = date.today()
    end = min(_date_param(params, "end", today), today)
    start = _date_param(params, "start", date(end.year - 5, end.month, 1))
    if start >= end:
        raise ValueError("시작일은 종료일보다 앞이어야 합니다.")

    model = _model(params)

    # 거래량 분석은 분석 기간과 상관없이 종료일 기준 최근 1년을 보므로 그만큼은 받아 둔다
    fetch_start = min(start, end - timedelta(days=analysis.VOLUME_LOOKBACK_DAYS))

    def work(code):
        series = data.load_prices(code, fetch_start, end)
        result = analysis.analyze_series(series, start.isoformat(), model)
        try:
            result["fundamentals"] = data.load_fundamentals(code)
        except Exception:  # 네이버 응답 형식이 바뀌어도 수익률 분석은 보여준다
            result["fundamentals"] = None
        return result

    results, errors = [], []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for future in [pool.submit(work, c) for c in codes]:
            try:
                results.append(future.result())
            except (data.DataError, ValueError) as e:
                errors.append(str(e))
    if not results:
        raise data.DataError(" / ".join(errors))

    return {
        "series": results,
        "correlation": analysis.correlation(results),
        "errors": errors,
        "params": {
            "horizon": model.horizon, "sims": model.sims, "method": model.method,
            "drift": model.drift, "recent_vol": model.recent_vol,
        },
    }


def _model(params, sims=None):
    method = params.get("method", ["bootstrap"])[0]
    return analysis.Model(
        horizon=_int_param(params, "horizon", 252, 5, 1260),
        sims=sims or _int_param(params, "sims", 1000, 100, 5000),
        method=method if method in METHODS else "bootstrap",
        drift=_int_param(params, "drift", 50, 0, 100) / 100,
        recent_vol=params.get("vol", ["full"])[0] == "recent",
    )


def calibrate(params):
    sample = _int_param(params, "sample", 300, 0, 100000)
    if sample not in calibration.SAMPLE_SIZES:
        sample = 300
    start = params.get("run", ["0"])[0] == "1"
    return calibration.status(_model(params, sims=calibration.SIMS), sample, start)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            self._send(200, (STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/favicon.ico":
            self._send(200, (Path(__file__).parent / "app.ico").read_bytes(), "image/x-icon")
        elif url.path == "/api/ping":
            self._send(200, json.dumps({"app": APP_ID}).encode(), "application/json")
        elif url.path == "/api/settings":
            self._json(200, {"sec_contact": data.sec_contact()})
        elif url.path == "/api/search":
            query = parse_qs(url.query).get("q", [""])[0]
            body = json.dumps({"items": data.search(query)}, ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
        elif url.path in ("/api/analyze", "/api/calibrate"):
            api = analyze if url.path == "/api/analyze" else calibrate
            try:
                status, body = 200, api(parse_qs(url.query))
            except (data.DataError, ValueError) as e:
                status, body = 400, {"error": str(e)}
            except Exception as e:
                if sys.stderr:  # pythonw(콘솔 없음)로 실행하면 None
                    traceback.print_exc()
                status, body = 500, {"error": f"내부 오류가 발생했습니다: {e}"}
            payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self._send(status, payload, "application/json; charset=utf-8")
        else:
            self._send(404, b"Not found", "text/plain")

    def do_POST(self):
        # 설정 저장. JSON 요청만 받아서 다른 웹사이트가 몰래 값을 바꾸지 못하게 한다(브라우저가 사전 확인 요청을 보내는데 이 서버는 허용하지 않음)
        if urlparse(self.path).path != "/api/settings":
            return self._send(404, b"Not found", "text/plain")
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            return self._json(415, {"error": "JSON 요청만 받습니다."})
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 4096)
            body = json.loads(self.rfile.read(length) or b"{}")
            email, check = data.set_sec_contact(body.get("sec_contact"))
            self._json(200, {"sec_contact": email, "check": check})
        except (ValueError, AttributeError) as e:
            self._json(400, {"error": str(e) or "요청 형식이 올바르지 않습니다."})
        except OSError as e:
            self._json(500, {"error": f"설정을 저장하지 못했습니다: {e}"})

    def _json(self, status, body):
        self._send(status, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _send(self, status, payload, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass


def _find_running():
    """이미 실행 중인 분석기가 있으면 그 주소를 반환한다."""
    for port in PORTS:
        url = f"http://127.0.0.1:{port}/"
        try:
            with urllib.request.urlopen(url + "api/ping", timeout=0.5) as resp:
                if json.load(resp).get("app") == APP_ID:
                    return url
        except (OSError, ValueError):
            continue
    return None


def open_app_window(url):
    """Edge/Chrome 앱 모드(주소창 없는 독립 창)로 연다. 없으면 기본 브라우저를 쓴다."""
    for exe in BROWSERS:
        if Path(exe).exists():
            return subprocess.Popen([
                exe, f"--app={url}", f"--user-data-dir={PROFILE_DIR}",
                "--window-size=1300,900", "--no-first-run", "--no-default-browser-check",
            ])
    webbrowser.open(url)
    return None


def main():
    running = _find_running()
    if running:
        open_app_window(running)
        return

    for port in PORTS:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    else:
        raise SystemExit("사용 가능한 포트(8000~8010)가 없습니다.")

    url = f"http://127.0.0.1:{port}/"
    print(f"주식 수익률 분석기 실행 중: {url}")
    print("앱 창을 닫거나 Ctrl+C 를 누르면 종료됩니다.")
    window = open_app_window(url)
    if window:
        # 전용 프로필을 쓰므로 앱 창이 모두 닫히면 브라우저 프로세스가 끝난다 → 서버도 종료
        threading.Thread(target=lambda: (window.wait(), server.shutdown()), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
