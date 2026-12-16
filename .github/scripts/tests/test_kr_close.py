"""국내 마감 데이터 수집 시험. KRX·ECOS·Yahoo 에 접속하지 않는다.

실행: python -m unittest discover -s .github/scripts/tests -v
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

import numpy as np
import pandas as pd
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(HERE, ".."))

import fetch_market_data as fmd  # noqa: E402
import kr_rates  # noqa: E402
import krx_login  # noqa: E402
from kr_session import KST, krx_reserved, load_schedule  # noqa: E402

TODAY = "20261214"


def at(hhmm, day=TODAY):
    return datetime.strptime(f"{day} {hhmm}", "%Y%m%d %H:%M").replace(tzinfo=KST)


class FakeClock:
    def __init__(self, start):
        self.t = start
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        if seconds > 0:
            self.slept.append(seconds)
            self.t += timedelta(seconds=seconds)

    def sleep_until(self, target):
        self.sleep((target - self.t).total_seconds())


class FakeKrx:
    """pykrx.stock 대역. 실제 pykrx 와 같은 열 이름·numpy 자료형의 표를 돌려준다.

    수집 함수(collect_*)가 아니라 이 자리를 바꿔치기해야 표를 파이썬 값으로 바꾸는 코드까지 시험된다.
    2026-12-16 에는 대역이 파이썬 값을 돌려줘서 numpy 참/거짓 때문에 저장이 실패하는 것을 놓쳤다.
    시세는 실제처럼 20분 늦게 보인다(15:50 전에는 종가가 아님)."""

    STOCKS = {  # 시가, 고가, 저가, 종가, 거래량, 등락률
        "KOSPI": ("051910", "LG화학", [250000, 263500, 246500, 261500, 254990, 6.300813]),
        "KOSDAQ": ("196170", "알테오젠", [170300, 186300, 169500, 182900, 475485, 8.417309]),
    }
    TRADING_VALUE = {"1001": 12175588521558, "2001": 6445346605037}

    def __init__(self, clock, flows=lambda t: -9618.4, seconds_per_call=1.3, holiday=False,
                 top_ready="15:45", broken_from="23:59"):
        self.clock, self.flow_at, self.cost = clock, flows, seconds_per_call
        self.holiday, self.top_ready, self.broken_from = holiday, top_ready, broken_from
        self.calls = 0

    def _call(self, date):
        self.calls += 1
        self.clock.t += timedelta(seconds=self.cost)
        if self.clock.now() >= at(self.broken_from, date):
            raise ValueError("Expecting value: line 13 column 1 (char 24)")

    def _days(self, date):
        today = pd.Timestamp(date)
        return pd.DatetimeIndex([today - pd.offsets.BDay(1), today], name="날짜")

    def get_market_trading_value_by_date(self, fromdate, date, market, detail, on):
        self._call(date)
        if self.holiday:
            return pd.DataFrame()
        net = self.flow_at(self.clock.now())
        nets = {"금융투자": 10.0, "보험": 10.0, "투신": 10.0, "사모": 10.0, "은행": 10.0, "기타금융": 10.0,
                "연기금": 10.0, "기타법인": 10.0, "개인": -net, "외국인": net, "기타외국인": 10.0, "전체": 0.0}
        eok = {"매도": lambda n: 50000.0, "매수": lambda n: 50000.0 + n, "순매수": lambda n: n}[on]
        return pd.DataFrame({k: [round(eok(n) * 1e8) + 1_234_567] for k, n in nets.items()},
                            index=self._days(date)[-1:]).astype(np.int64)

    def get_market_net_purchases_of_equities(self, fromdate, date, market, investor):
        self._call(date)
        if self.clock.now() < at(self.top_ready, date):
            return pd.DataFrame()
        code, name, _ = self.STOCKS[market]
        return pd.DataFrame({"종목명": [name], "순매수거래대금": np.array([12_345_678_900], np.int64)},
                            index=pd.Index([code], name="티커"))

    def get_market_ticker_name(self, code):
        return next(name for c, name, _ in self.STOCKS.values() if c == code)

    def get_index_ohlcv(self, fromdate, date, code):
        self._call(date)
        closed = self.clock.now() - timedelta(minutes=20) >= at("15:30", date)
        close = {"1001": 5131.24 if closed else 5120.00, "2001": 734.17}.get(code, 1010.0)
        value = self.TRADING_VALUE.get(code, 10**12)
        return pd.DataFrame({"종가": np.array([close / 1.01, close], np.float64),
                             "거래대금": np.array([value + 10**12, value], np.int64)},
                            index=self._days(date))

    get_index_ohlcv_by_date = get_index_ohlcv

    def get_index_ticker_name(self, code):
        return f"업종{code}"

    def get_market_price_change(self, fromdate, date, market):
        self._call(date)
        return pd.DataFrame({"등락률": np.array([6.3, -1.2, 0.0], np.float64)},
                            index=pd.Index(["1", "2", "3"], name="티커"))

    def get_market_ohlcv(self, date, market):
        self._call(date)
        code, _, row = self.STOCKS[market]
        df = pd.DataFrame([row], columns=["시가", "고가", "저가", "종가", "거래량", "등락률"],
                          index=pd.Index([code], name="티커"))
        return df.astype({c: np.float32 if c == "등락률" else np.int32 for c in df.columns})

    def get_nearest_business_day_in_a_week(self, date):
        self._call(date)
        return f"{self._days(date)[0 if self.holiday else 1]:%Y%m%d}"


class RunCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def run_at(self, hhmm, day=TODAY, force=False, **krx_args):
        self.clock = FakeClock(at(hhmm, day))
        self.krx = FakeKrx(self.clock, **krx_args)
        with mock.patch.multiple(fmd, stock=self.krx, relogin=lambda: True), \
                mock.patch.object(kr_rates, "refresh_rates", lambda *a, **k: False), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return fmd.run(self.clock, self.dir, force=force, pull=lambda c: None)

    def read(self, name):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return json.load(f)

    def files(self):
        return sorted(os.listdir(self.dir))

    def seed_history(self, until="20261211"):
        """실제 이력 파일에서 until 까지를 시험 폴더에 넣는다."""
        with open(os.path.join(REPO, "public", "data", "kr-close-history.json"), encoding="utf-8") as f:
            days = [d for d in json.load(f)["days"] if d["date"] <= until]
        with open(os.path.join(self.dir, "kr-close-history.json"), "w", encoding="utf-8") as f:
            json.dump({"days": days}, f)
        return days


class ScheduleBranches(RunCase):
    """지시문 3-2: 시각별 분기."""

    def test_1540_waits_until_1547_then_collects_regular(self):
        self.run_at("15:40")
        for name in ("market-flow.json", "index-kr.json"):
            d = self.read(name)
            self.assertEqual(d["basis"], "regular_session")
            self.assertEqual(d["snapshotAt"], "2026-12-14T15:47:00+09:00")
            self.assertLessEqual(d["snapshotEndAt"], "2026-12-14T15:59:00+09:00")
            self.assertIn("애프터마켓 체결 제외", d["basisNote"])

    def test_prices_are_the_1530_close_not_the_auction_value(self):
        """15:47 에 시작해도 시세는 20분 지연이 지난 뒤(15:52)에 받아 종가가 저장된다."""
        self.run_at("15:47")
        self.assertEqual(self.read("index-kr.json")["kospi"]["value"], 5131.24)

    def test_1550_collects(self):
        self.assertEqual(self.run_at("15:50"), "snapshot")
        self.assertEqual(self.read("index-kr.json")["basis"], "regular_session")
        self.assertEqual(self.read("kr-close-prices.json")["stocks"]["051910"][:3],
                         [261500, 15500, 6.3])

    def test_1550_exits_when_snapshot_exists(self):
        self.run_at("15:47")
        self.assertEqual(self.run_at("15:55"), "skip")
        self.assertEqual(self.krx.calls, 0)

    def test_1605_keeps_existing_snapshot(self):
        self.run_at("15:47")
        before = {n: self.read(n) for n in self.files()}
        self.assertEqual(self.run_at("16:05", flows=lambda t: -1.0), "rates")
        self.assertEqual(self.krx.calls, 0)
        self.assertEqual({n: self.read(n) for n in self.files()}, before)

    def test_1605_without_snapshot_is_mixed(self):
        self.assertEqual(self.run_at("16:05"), "mixed")
        self.assertEqual(self.read("market-flow.json")["basis"], "after_market_mixed")
        self.assertEqual(self.read("index-kr.json")["basis"], "after_market_mixed")
        # 비상용 값은 종가 파일에 남기지 않는다. 이력에는 거래대금만 남는다(MixedTradingValue).
        self.assertEqual(self.files(), ["index-kr.json", "kr-close-history.json", "market-flow.json"])

    def test_1620_keeps_earlier_mixed(self):
        self.run_at("16:05")
        before = self.read("market-flow.json")
        self.assertEqual(self.run_at("16:20", flows=lambda t: -1.0), "rates")
        self.assertEqual(self.read("market-flow.json"), before)

    def test_1030_does_not_touch_files(self):
        self.assertEqual(self.run_at("10:30"), "skip")
        self.assertEqual((self.files(), self.krx.calls), ([], 0))

    def test_1030_force(self):
        self.assertEqual(self.run_at("10:30", force=True), "forced")
        self.assertEqual(self.read("index-kr.json")["basis"], "intraday_forced")
        self.assertEqual(self.files(), ["index-kr.json", "market-flow.json"])

    def test_force_after_close_never_replaces_regular(self):
        self.run_at("15:47")
        self.assertEqual(self.run_at("17:00", force=True), "rates")
        self.assertEqual(self.read("market-flow.json")["basis"], "regular_session")

    def test_weekend_is_skipped(self):
        self.assertEqual(self.run_at("15:50", day="20261212"), "skip")

    def test_holiday(self):
        with self.assertRaises(fmd.Holiday):
            self.run_at("15:40", day="20261225", holiday=True)
        self.assertEqual(self.files(), [])

    def test_csat_day_shifts_one_hour(self):
        self.run_at("15:40", day="20261119")
        self.assertEqual(self.clock.slept[0], 67 * 60)
        self.assertEqual(self.read("index-kr.json")["snapshotAt"], "2026-11-19T16:47:00+09:00")


class MixedTradingValue(RunCase):
    """비상용 저장이어도 16:20 전에 받은 거래대금은 정규장 값으로 쓴다."""
    RAW = {"kospi": 12175588521558, "kosdaq": 6445346605037}

    def test_before_1620_goes_to_history_with_change(self):
        before = self.seed_history()
        self.assertEqual(self.run_at("16:05"), "mixed")
        d = self.read("index-kr.json")
        self.assertEqual((d["basis"], d["tradingValue"]["basis"]), ("after_market_mixed", "regular_session"))
        self.assertEqual([d["tradingValue"][m]["change_pct"] for m in self.RAW], [-14.9, -12.9])
        days = self.read("kr-close-history.json")["days"]
        self.assertEqual(days[:-1], before)
        self.assertRegex(days[-1].pop("snapshotAt"), r"^2026-12-14T16:05:\d\d\+09:00$")
        self.assertEqual(days[-1], {"date": TODAY, "basis": "regular_session", "source": "after_market_mixed",
                                    "tradingValue": self.RAW, "flows": None})

    def test_after_1620_is_left_out(self):
        before = self.seed_history()
        self.assertEqual(self.run_at("16:20"), "mixed")
        tv = self.read("index-kr.json")["tradingValue"]
        self.assertEqual(tv["basis"], "after_market_mixed")
        self.assertIsNone(tv["kospi"]["change_pct"])
        self.assertIn("after_market_mixed", tv["kospi"]["changeNote"])
        self.assertEqual(self.read("kr-close-history.json")["days"], before)

    def test_judged_by_when_the_value_was_received(self):
        """16:19 에 시작해 16:20 을 넘겨 끝나도 거래대금을 그 전에 받았으면 정규장 값이다."""
        self.run_at("16:19")
        d = self.read("index-kr.json")
        self.assertGreater(d["snapshotEndAt"], "2026-12-14T16:20:00+09:00")
        self.assertEqual(d["tradingValue"]["basis"], "regular_session")

    def test_csat_day_boundary_is_shifted(self):
        self.run_at("17:05", day="20261119")
        self.assertEqual(self.read("index-kr.json")["tradingValue"]["basis"], "regular_session")

    def test_next_day_compares_with_it(self):
        self.seed_history()
        self.run_at("16:05")
        self.run_at("15:47", day="20261215")
        tv = self.read("index-kr.json")["tradingValue"]["kospi"]
        self.assertEqual((tv["change_pct"], tv["prevDate"], tv["prevRaw"]), (0.0, TODAY, self.RAW["kospi"]))
        self.assertEqual(tv["changeNote"], "전일값은 비상용 수집 때 16:05 에 받은 값")


class SavedTypes(RunCase):
    """2026-12-16: snapshotCheck.flowIdentical 이 numpy 참/거짓이라 저장에 실패했다."""

    def check_plain(self, value, path):
        if type(value) is dict:
            for k, v in value.items():
                self.assertIs(type(k), str, path)
                self.check_plain(v, f"{path}.{k}")
        elif type(value) is list:
            for i, v in enumerate(value):
                self.check_plain(v, f"{path}[{i}]")
        else:
            self.assertIn(type(value), (bool, int, float, str, type(None)), path)

    def test_saved_values_are_plain_python(self):
        """numpy 실수는 json 이 그냥 통과시키므로 저장 함수에 들어가는 값의 형을 직접 본다."""
        saved = []

        def spy(write):
            def wrapped(path, data, *args):
                saved.append(os.path.basename(path))
                self.check_plain(data, saved[-1])
                write(path, data, *args)
            return wrapped

        drift = lambda t: -9618.4 - t.minute / 10      # 차이가 0 이 아니어야 numpy 값이 남는다
        with mock.patch.multiple(fmd, write_json=spy(fmd.write_json),
                                 write_rows_json=spy(fmd.write_rows_json)):
            self.run_at("16:05", flows=drift)
            self.run_at("15:47", day="20261215", flows=drift)
        self.assertEqual(saved, ["market-flow.json", "index-kr.json", "kr-close-history.json",
                                 "market-flow.json", "index-kr.json", "kr-close-prices.json",
                                 "kr-close-history.json"])
        self.assertIs(self.read("market-flow.json")["snapshotCheck"]["flowIdentical"], False)

    def test_writers_convert_numpy(self):
        numpy_values = {"b": np.bool_(True), "i": np.int64(3), "f": np.float32(0.5), "a": np.array([1, 2])}
        plain = {"b": True, "i": 3, "f": 0.5, "a": [1, 2]}
        path = os.path.join(self.dir, "x.json")
        with contextlib.redirect_stdout(io.StringIO()):
            fmd.write_json(path, numpy_values)
            self.assertEqual(self.read("x.json"), plain)
            for rows, expected in (({"r": numpy_values}, {"r": plain}), ([numpy_values], [plain])):
                fmd.write_rows_json(path, {**numpy_values, "rows": rows}, "rows")
                self.assertEqual(self.read("x.json"), {**plain, "rows": expected})

    def test_failed_write_keeps_the_old_file(self):
        path = os.path.join(self.dir, "x.json")
        with contextlib.redirect_stdout(io.StringIO()):
            fmd.write_json(path, {"old": 1})
            with self.assertRaisesRegex(TypeError, "datetime"):
                fmd.write_json(path, {"new": 1, "bad": at("16:05")})
        self.assertEqual(self.read("x.json"), {"old": 1})


class KrxReserved(unittest.TestCase):
    def test_window(self):
        for hhmm, busy in (("15:29", False), ("15:30", True), ("15:47", True), ("16:49", True),
                           ("16:50", False), ("06:30", False), ("20:30", False)):
            self.assertEqual(krx_reserved(at(hhmm)), busy, hhmm)

    def test_csat_day_is_shifted(self):
        self.assertFalse(krx_reserved(at("15:47", "20261119")))
        self.assertTrue(krx_reserved(at("16:47", "20261119")))


class SnapshotStability(RunCase):
    def test_retries_until_flows_settle(self):
        """공표 직후 값이 바뀌면 같아질 때까지 다시 받는다."""
        self.run_at("15:47", flows=lambda t: -9000.0 if t < at("15:53") else -9618.4)
        d = self.read("market-flow.json")
        self.assertEqual(d["kospi"]["외국인"]["net"], -9618.4)
        self.assertEqual(d["snapshotCheck"], {"rounds": 2, "flowIdentical": True, "flowMaxDiff": 0.0})

    def test_small_drift_is_saved_in_the_first_round(self):
        """2026-12-15 재현: 1회차에 차이 3.5억원, 그 뒤로 KRX 가 비정상 응답만 준다."""
        self.run_at("15:40", broken_from="15:54",
                    flows=lambda t: -9618.4 if t < at("15:52") else -9614.9)
        d = self.read("market-flow.json")
        self.assertEqual(d["basis"], "regular_session")
        self.assertEqual(d["snapshotCheck"], {"rounds": 1, "flowIdentical": False, "flowMaxDiff": 3.5})
        self.assertEqual(d["kospi"]["외국인"]["net"], -9614.9)
        self.assertLess(d["snapshotEndAt"], "2026-12-14T15:54:00+09:00")

    def test_tolerance_boundary(self):
        for drift, rounds in ((30.0, 1), (30.1, 2)):
            self.run_at("15:47", flows=lambda t: -9000.0 if t < at("15:52") else -9000.0 + drift)
            self.assertEqual(self.read("market-flow.json")["snapshotCheck"]["rounds"], rounds)
            for n in self.files():
                os.remove(os.path.join(self.dir, n))

    def test_large_drift_fails_without_saving(self):
        with self.assertRaises(fmd.CollectError):
            self.run_at("15:47", flows=lambda t: -9000.0 - t.minute * 100)
        self.assertEqual(self.files(), [])

    def test_missing_top10_fails_without_saving(self):
        with self.assertRaisesRegex(fmd.CollectError, "TOP10"):
            self.run_at("15:47", top_ready="16:05")
        self.assertEqual(self.files(), [])

    def test_too_late_to_finish_fails(self):
        with self.assertRaises(fmd.CollectError):
            self.run_at("15:58")
        self.assertEqual(self.files(), [])


class KrxResponseLog(unittest.TestCase):
    """KRX 가 JSON 이 아닌 응답을 줄 때 남기는 로그."""
    ENV = {"KRX_ID": "magellan01", "KRX_PW": "p&ss+W0rd!"}
    BLOCKED = ("\n" * 12 + "<html><head><title>서비스 이용 제한</title><script>var a='x';</script></head>"
               "<body>magellan01 님, 접속이 제한되었습니다. p&amp;ss+W0rd! a.b@krx.co.kr 010-1234-5678 "
               "JSESSIONID=AbC.12 your session expired " + "가" * 500 + "</body></html>")

    def setUp(self):
        for p in (mock.patch.dict(os.environ, self.ENV), mock.patch.dict(krx_login._seen, clear=True),
                  mock.patch.object(requests.Response, "json", requests.Response.json)):
            p.start()
            self.addCleanup(p.stop)
        krx_login.log_bad_responses()

    def parse(self, body, url="https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd;jsessionid=Zz9?mbrId=magellan01",
              status=403):
        r = requests.Response()
        r.status_code, r.url, r._content = status, url, body.encode("utf-8")
        r.headers["Content-Type"] = "text/html"
        r.request = requests.Request("POST", url).prepare()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            try:
                return r.json(), log.getvalue()
            except ValueError as e:
                return e, log.getvalue()

    def test_logs_status_and_body_without_account_info(self):
        error, log = self.parse(self.BLOCKED)
        self.assertIn("line 13 column 1", str(error))   # 2026-12-15 과 같은 예외가 그대로 나간다
        for text in ("HTTP 403 POST /comm/bldAttendant/getJsonData.cmd\n", "제목: 서비스 이용 제한",
                     "접속이 제한되었습니다", "your session expired"):
            self.assertIn(text, log)
        for secret in ("magellan01", "W0rd", "@krx", "1234-5678", "AbC.12", "Zz9", "var a"):
            self.assertNotIn(secret, log)
        self.assertLess(len(log), 800)

    def test_repeats_are_one_line(self):
        self.parse(self.BLOCKED)
        self.assertRegex(self.parse(self.BLOCKED)[1], r"^.*같은 응답 2번째.*\n$")

    def test_plain_text_and_script_only_bodies(self):
        self.assertIn("본문: LOGOUT", self.parse("LOGOUT", status=400)[1])
        self.assertIn("location.href", self.parse("<script>location.href='/x'</script>")[1])

    def test_silent_for_json_and_other_hosts(self):
        self.assertEqual(self.parse('{"output": []}'), ({"output": []}, ""))
        self.assertEqual(self.parse("<html>", url="https://example.com/krx.co.kr")[1], "")


@unittest.skipUnless(importlib.util.find_spec("pykrx"), "pykrx 없음")
class Relogin(unittest.TestCase):
    """pykrx 의 실제 로그인 코드를 가짜 KRX 에 붙여 로그인 → relogin → 조회를 확인한다."""

    def setUp(self):
        self.alive, self.issued, self.broken_logins, self.used = None, 0, 0, []
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("KRX_ID", None), os.environ.pop("KRX_PW", None)
        with contextlib.redirect_stdout(io.StringIO()):     # 계정 없이 불러와 접속하지 않게 한다
            from pykrx.website.comm import auth, webio
        self.auth, self.webio = auth, webio
        os.environ.update(KRX_ID="id", KRX_PW="pw")
        for p in (mock.patch.object(requests.Session, "request", self.krx),
                  mock.patch.object(auth, "_auth_session", None),
                  mock.patch.object(requests.Response, "json", requests.Response.json)):
            p.start()
            self.addCleanup(p.stop)
        krx_login.log_bad_responses()

    def krx(self, method, url, data=None, headers=None, **kwargs):
        """같은 계정의 세션은 하나만 살아 있고, 죽은 세션으로 조회하면 HTML 을 준다.
        가장 나쁜 경우를 가정한 것이다(2026-12-16 시험에서 실제 KRX 는 앞 세션을 끊지 않았다)."""
        r = requests.Response()
        r.status_code, r.url, r.request = 200, url, requests.Request(method, url).prepare()
        body = "<html><title>KRX</title></html>"
        session = sys._getframe(1).f_locals["self"]
        if url == self.auth.LOGIN_URL:
            if self.broken_logins:
                self.broken_logins -= 1
            elif self.alive and "skipDup" not in data:
                body = '{"_error_code": "CD011"}'
            else:
                self.issued += 1
                self.alive = f"S{self.issued}"
                session.cookies.set("JSESSIONID", self.alive)
                body = '{"_error_code": "CD001"}'
        elif method == "POST":
            self.used.append(headers["Cookie"])
            if headers["Cookie"] == f"JSESSIONID={self.alive}":
                body = '{"output": [1]}'
        r._content = body.encode()
        return r

    def quiet(self, fn):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return fn()

    def query(self):
        class Api(self.webio.Post):
            url = "https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd"
        return Api().read(bld="x").json()

    def test_login_relogin_query(self):
        self.assertEqual(self.quiet(self.query), {"output": [1]})
        self.assertTrue(self.quiet(krx_login.relogin))
        self.assertEqual(self.quiet(self.query), {"output": [1]})
        self.assertEqual(self.used, ["JSESSIONID=S1", "JSESSIONID=S2"])

    def test_recovers_after_session_is_killed(self):
        self.quiet(self.query)
        self.alive = "다른 곳에서 로그인"
        with self.assertRaises(ValueError):
            self.quiet(self.query)
        self.assertTrue(self.quiet(krx_login.relogin))
        self.assertEqual(self.quiet(self.query), {"output": [1]})

    def test_html_login_page_returns_false_then_recovers(self):
        self.quiet(self.query)
        self.broken_logins = 1
        self.assertFalse(self.quiet(krx_login.relogin))
        self.assertTrue(self.quiet(krx_login.relogin))


class ConnectKrx(unittest.TestCase):
    def connect(self, failures):
        clock, tries = FakeClock(at("15:47")), []

        def load(name, *args, **kwargs):
            if name == "pykrx":
                tries.append(name)
                if len(tries) <= failures:
                    raise ValueError("Expecting value: line 13 column 1")
                return types.SimpleNamespace(stock="STOCK")
            return real(name, *args, **kwargs)

        real = __import__
        with mock.patch.object(fmd, "stock", None), mock.patch("builtins.__import__", load), \
                contextlib.redirect_stderr(io.StringIO()):
            fmd.connect_krx(clock)
            return fmd.stock, clock.slept

    def test_retries_login(self):
        self.assertEqual(self.connect(failures=2), ("STOCK", [30, 30]))

    def test_gives_up_with_collect_error(self):
        with self.assertRaises(fmd.CollectError):
            self.connect(failures=3)


class TradingValueChange(unittest.TestCase):
    """지시문 3-3: 실제 이력 파일의 raw 값으로 계산."""

    def setUp(self):
        with open(os.path.join(REPO, "public", "data", "kr-close-history.json"), encoding="utf-8") as f:
            self.history = json.load(f)

    def entry(self, date, prev_date, basis="regular_session", history=None):
        day = next(d for d in self.history["days"] if d["date"] == date)
        tv = {k: {"raw": v} for k, v in day["tradingValue"].items()}
        fmd.apply_trading_value_change(tv, basis, prev_date, history or self.history)
        return tv

    def test_1214(self):
        tv = self.entry("20261214", "20261211")
        self.assertEqual((tv["kospi"]["change_pct"], tv["kosdaq"]["change_pct"]), (-14.9, -12.9))
        self.assertEqual((tv["kospi"]["prevDate"], tv["kospi"]["prevBasis"]),
                         ("20261211", "regular_session"))

    def test_1211(self):
        self.assertEqual(self.entry("20261211", "20261210")["kospi"]["change_pct"], -27.9)

    def test_1215_and_the_day_after(self):
        """12/15 는 스냅샷이 실패해 16:05 커밋 값으로 채웠다. 12/16 은 이 값과 비교한다."""
        tv = self.entry("20261215", "20261214")
        self.assertEqual((tv["kospi"]["change_pct"], tv["kosdaq"]["change_pct"]), (34.0, 4.7))
        tv = {"kospi": {"raw": 16317759966382}, "kosdaq": {"raw": 6745361303359 * 2}}
        fmd.apply_trading_value_change(tv, "regular_session", "20261215", self.history)
        self.assertEqual((tv["kospi"]["change_pct"], tv["kosdaq"]["change_pct"]), (0.0, 100.0))
        self.assertEqual((tv["kospi"]["prevDate"], tv["kospi"]["prevBasis"]),
                         ("20261215", "regular_session"))

    def test_1216(self):
        """12/16 도 스냅샷 저장이 실패해 16:05 커밋 값으로 채웠다."""
        tv = self.entry("20261216", "20261215")
        self.assertEqual((tv["kospi"]["change_pct"], tv["kosdaq"]["change_pct"]), (-13.9, 9.4))

    def test_missing_previous_day_is_null(self):
        tv = self.entry("20261209", "20261208")  # 12/08 은 그 시각대 커밋이 없다
        self.assertIsNone(tv["kospi"]["change_pct"])
        self.assertIn("20261208", tv["kospi"]["changeNote"])


class Treasury(unittest.TestCase):
    MORNING = {"국고채 3년": [3.562, 0.007], "국고채 10년": [3.642, 0.0], "국고채 5년": [3.6, 0.0]}
    AFTERNOON = {"국고채 3년": [3.558, 0.003], "국고채 10년": [3.623, -0.019], "국고채 5년": [3.59, 0.0]}
    ECOS = {"010200000": [("20261211", 3.555), ("20261214", 3.558)],
            "010210000": [("20261211", 3.642), ("20261214", 3.623)],
            "0000003": [("20261211", 1327.7), ("20261214", 1322.3)]}
    YAHOO = (1320.78, at("16:21"), at("09:00", "20261211").date(), 1325.91)

    def refresh(self, data, hhmm, krx=None, ecos=None):
        ecos = ecos or {}
        with contextlib.redirect_stdout(io.StringIO()):
            return kr_rates.refresh_rates(
                data, TODAY, at(hhmm), load_schedule(at(hhmm)),
                krx_fn=lambda d: krx or {}, ecos_fn=lambda s, i, d: ecos.get(i, []),
                yahoo_fn=lambda: self.YAHOO)

    def test_morning_then_afternoon_from_krx(self):
        d = {}
        self.refresh(d, "15:54", self.MORNING)
        self.assertEqual((d["kr3y"]["value"], d["kr3y"]["session"]), (3.562, "오전"))
        self.refresh(d, "16:20", self.MORNING)
        self.assertEqual(d["kr10y"]["session"], "오전")
        self.refresh(d, "16:31", self.AFTERNOON)
        self.assertEqual((d["kr3y"]["value"], d["kr3y"]["change_bp"], d["kr3y"]["session"]),
                         (3.558, 0.3, "오후"))
        self.assertEqual((d["kr10y"]["value"], d["kr10y"]["change_bp"]), (3.623, -1.9))
        self.assertTrue(kr_rates.yields_final(d, TODAY))

    def test_afternoon_detected_when_3y_10y_unchanged(self):
        """3·10년이 그대로여도 표의 다른 만기가 바뀌었으면 오후 표다."""
        d = {}
        self.refresh(d, "15:54", self.MORNING)
        self.refresh(d, "16:31", {**self.MORNING, "국고채 5년": [3.59, -0.01]})
        self.assertEqual((d["kr3y"]["value"], d["kr3y"]["session"]), (3.562, "오후"))

    def test_unknown_without_morning_table(self):
        d = {}
        self.refresh(d, "17:30", self.AFTERNOON)
        self.assertEqual(d["kr3y"]["session"], "unknown")

    def test_ecos_confirms_afternoon(self):
        d = {}
        self.refresh(d, "17:30", self.MORNING, self.ECOS)
        self.assertEqual((d["kr3y"]["value"], d["kr3y"]["change_bp"], d["kr3y"]["session"]),
                         (3.558, 0.3, "오후"))
        self.assertEqual(d["kr10y"]["change_bp"], -1.9)

    def test_confirmed_values_are_not_replaced(self):
        d = {}
        self.refresh(d, "17:30", self.AFTERNOON, self.ECOS)
        self.assertFalse(self.refresh(d, "18:00", self.MORNING))

    def test_usdkrw_seoul_close(self):
        d = {}
        self.refresh(d, "17:30", ecos=self.ECOS)
        fx = d["usdkrw"]
        self.assertEqual((fx["value"], fx["change"], fx["prevClose"]), (1322.3, -5.4, 1327.7))
        self.assertEqual((fx["basis"], fx["asOf"], fx["prevDate"]),
                         ("seoul_close_1530", "2026-12-14T15:30:00+09:00", "2026-12-11"))

    def test_usdkrw_before_ecos_is_published(self):
        d = {}
        self.refresh(d, "16:05", ecos={"0000003": [("20261210", 1321.2), ("20261211", 1327.7)]})
        fx = d["usdkrw"]
        self.assertEqual((fx["basis"], fx["prevBasis"], fx["change"]),
                         ("yahoo_live", "seoul_close_1530", -6.92))

    def test_usdkrw_without_ecos_key(self):
        d = {}
        self.refresh(d, "16:05")
        fx = d["usdkrw"]
        self.assertEqual((fx["basis"], fx["prevBasis"], fx["prevDate"], fx["change"]),
                         ("yahoo_live", "yahoo_daily_close", "2026-12-11", -5.13))

    def test_yahoo_ignores_chart_previous_close(self):
        ts = lambda d: int(at("09:00", d).timestamp())
        data = {"chart": {"result": [{
            "meta": {"regularMarketPrice": 1320.78, "chartPreviousClose": 1311.71,
                     "regularMarketTime": int(at("16:21").timestamp())},
            "timestamp": [ts("20261210"), ts("20261211"), int(at("16:21").timestamp())],
            "indicators": {"quote": [{"close": [1317.1, 1325.91, 1320.78]}]}}]}}
        price, _, prev_day, prev = kr_rates.parse_yahoo_fx(data)
        self.assertEqual((price, prev_day.isoformat(), prev), (1320.78, "2026-12-11", 1325.91))


class PollYields(RunCase):
    def poll(self, hhmm, confirmed_at):
        self.clock = FakeClock(at(hhmm))
        with open(os.path.join(self.dir, "index-kr.json"), "w", encoding="utf-8") as f:
            json.dump({"date": TODAY, "basis": "regular_session", "snapshotAt": "S"}, f)

        def refresh(data, date, now, sched):
            session = "오후" if now >= at(confirmed_at) else "오전"
            for k in ("kr3y", "kr10y"):
                data[k] = {"tradeDate": date, "session": session}
            return True

        with mock.patch.object(kr_rates, "refresh_rates", refresh), \
                contextlib.redirect_stdout(io.StringIO()):
            fmd.poll_yields(self.clock, self.dir)
        return self.read("index-kr.json")

    def test_waits_until_confirmed(self):
        d = self.poll("16:21", confirmed_at="16:31")
        self.assertEqual((self.clock.now(), d["kr3y"]["session"]), (at("16:31"), "오후"))
        self.assertEqual(d["snapshotAt"], "S")

    def test_gives_up_at_the_limit(self):
        d = self.poll("16:21", confirmed_at="18:00")
        self.assertLessEqual(self.clock.now(), at("16:45"))
        self.assertEqual(d["kr3y"]["session"], "오전")

    def test_outside_window_returns_at_once(self):
        self.poll("15:55", confirmed_at="15:00")
        self.assertEqual(self.clock.slept, [])


class KrxTables(unittest.TestCase):
    """pykrx 응답 모양 그대로의 표로 시세·거래대금 변환을 확인한다."""

    def test_change_from_pct(self):
        for close, pct, prev in ((261500, 6.30, 246000), (182900, 8.42, 168700),
                                 (35050, 14.54, 30600), (12270, 15.97, 10580), (500, 0, 500)):
            self.assertEqual(close - fmd.change_from_pct(close, pct), prev)

    def test_fetch_prices(self):
        df = pd.DataFrame({"시가": [250000, 0], "고가": [263500, 0], "저가": [246500, 0],
                           "종가": [261500, 3000], "거래량": [254990, 0],
                           "거래대금": [1, 0], "등락률": [6.300813, 0.0]},
                          index=["051910", "000001"])
        with mock.patch.object(fmd, "stock", types.SimpleNamespace(
                get_market_ohlcv=lambda date, market: df)):
            rows = fmd.fetch_prices(TODAY, "KOSPI")
        self.assertEqual(rows["051910"],
                         [261500, 15500, 6.3, 250000, 263500, 246500, 254990, "KOSPI"])
        json.dumps(rows)

    def test_trading_value_reports_previous_day_without_comparing(self):
        idx = pd.to_datetime(["2026-12-11", "2026-12-14"])
        df = pd.DataFrame({"거래대금": [15232938846519, 12175588521558]}, index=idx)
        with mock.patch.object(fmd, "stock", types.SimpleNamespace(
                get_index_ohlcv=lambda a, b, c: df)):
            tv, prev = fmd.fetch_trading_value(TODAY)
        self.assertEqual((tv["kospi"]["raw"], tv["kospi"]["change_pct"], prev),
                         (12175588521558, None, "20261211"))


if __name__ == "__main__":
    unittest.main()
