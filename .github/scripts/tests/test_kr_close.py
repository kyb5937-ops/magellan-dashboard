"""국내 마감 데이터 수집 시험. KRX·ECOS·Yahoo 에 접속하지 않는다.

실행: python -m unittest discover -s .github/scripts/tests -v
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(HERE, ".."))

import fetch_market_data as fmd  # noqa: E402
import kr_diagnostics  # noqa: E402
import kr_rates  # noqa: E402
from kr_session import KST, load_schedule  # noqa: E402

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
    """KRX 대역. 시세는 실제처럼 20분 늦게 보인다(15:50 전에는 종가가 아님)."""

    def __init__(self, clock, flows=lambda t: -9618.4, seconds_per_table=80, holiday=False,
                 top_ready="15:45"):
        self.clock, self.flow_at, self.cost = clock, flows, seconds_per_table
        self.holiday, self.top_ready = holiday, top_ready
        self.calls = 0

    def collect_flows(self, date):
        self.calls += 1
        self.clock.t += timedelta(seconds=3)
        if self.holiday:
            return None
        net = self.flow_at(self.clock.now())
        row = {"sell": 100.0, "buy": 100.0 + net, "net": net}
        return {m: {inv: dict(row) for inv in ("외국인", "기관합계", "개인")}
                for m in ("kospi", "kosdaq")}

    def index_closes(self, date):
        seen = self.clock.now() - timedelta(minutes=20)
        kospi = 5131.24 if seen >= at("15:30", date) else 5120.00
        return {"kospi": kospi, "kosdaq": 734.17}

    def collect_tables(self, date):
        self.calls += 1
        closes = self.index_closes(date)
        iso = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        ready = self.clock.now() >= at(self.top_ready, date)
        self.clock.t += timedelta(seconds=self.cost)
        top = {"buy": [{"code": "051910", "name": "LG화학", "change_pct": 6.3, "amount": 1.0}],
               "sell": [{"code": "196170", "name": "알테오젠", "change_pct": 8.42, "amount": -1.0}]}
        return {
            "index": {k: {"value": v, "change_pct": 1.0, "tradeDate": iso}
                      for k, v in closes.items()},
            "tradingValue": {"tradeDate": date,
                             "kospi": {"value": 12.18, "raw": 12175588521558},
                             "kosdaq": {"value": 6.45, "raw": 6445346605037}},
            "prevDate": "20261211",
            "breadth": {"tradeDate": date, "kospi": {"total": 934}, "kosdaq": {"total": 1837}},
            "prices": {"051910": [261500, 15500, 6.3, 250000, 263500, 246500, 254990, "KOSPI"],
                       "196170": [182900, 14200, 8.42, 170300, 186300, 169500, 475485, "KOSDAQ"]},
            "top": {m: {i: (top if ready else {"buy": [], "sell": []})
                        for i in ("외국인", "기관", "개인")} for m in ("kospi", "kosdaq")},
            "sectors": {m: [{"code": "1", "name": "a", "change_pct": 1.0}]
                        for m in ("kospi", "kosdaq")},
        }

    def get_market_net_purchases_of_equities(self, start, end, market, investor):
        ready = self.clock.now() >= at(self.top_ready, start)
        return pd.DataFrame({"순매수거래대금": [1]} if ready else {})

    def ensure_business_day(self, date):
        if self.holiday:
            raise fmd.Holiday(date)
        raise fmd.CollectError("KRX 확인 필요")


class RunCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def run_at(self, hhmm, day=TODAY, force=False, **krx_args):
        self.clock = FakeClock(at(hhmm, day))
        self.krx = FakeKrx(self.clock, **krx_args)
        patches = {n: getattr(self.krx, n) for n in
                   ("collect_flows", "collect_tables", "index_closes", "ensure_business_day")}
        patches.update(connect_krx=lambda: None, relogin=lambda: True, stock=self.krx)
        self.log = io.StringIO()
        with mock.patch.multiple(fmd, **patches), \
                mock.patch.object(kr_rates, "refresh_rates", lambda *a, **k: False), \
                contextlib.redirect_stdout(self.log), \
                contextlib.redirect_stderr(io.StringIO()):
            return fmd.run(self.clock, self.dir, force=force, pull=lambda c: None)

    def read(self, name):
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            return json.load(f)

    def files(self):
        return sorted(os.listdir(self.dir))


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
        tv = self.read("index-kr.json")["tradingValue"]["kospi"]
        self.assertIsNone(tv["change_pct"])
        self.assertIn("after_market_mixed", tv["changeNote"])
        # 비상용 값은 종가 파일과 이력에 남기지 않는다.
        self.assertEqual(self.files(), ["index-kr.json", "market-flow.json"])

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
        self.assertEqual(self.clock.slept[0], 57 * 60)  # 진단이 시작되는 16:37 까지
        self.assertEqual(self.read("index-kr.json")["snapshotAt"], "2026-11-19T16:47:00+09:00")


class SnapshotStability(RunCase):
    def test_retries_until_flows_settle(self):
        """공표 직후 값이 바뀌면 같아질 때까지 다시 받는다."""
        self.run_at("15:47", flows=lambda t: -9000.0 if t < at("15:53") else -9618.4)
        d = self.read("market-flow.json")
        self.assertEqual(d["kospi"]["외국인"]["net"], -9618.4)
        self.assertEqual(d["snapshotCheck"], {"rounds": 2, "flowIdentical": True, "flowMaxDiff": 0.0})

    def test_small_drift_is_accepted_at_the_end_and_recorded(self):
        self.run_at("15:47", flows=lambda t: round(-9600 - t.minute - t.second / 60, 1))
        check = self.read("market-flow.json")["snapshotCheck"]
        self.assertFalse(check["flowIdentical"])
        self.assertLessEqual(check["flowMaxDiff"], 30)
        self.assertLessEqual(self.read("index-kr.json")["snapshotEndAt"], "2026-12-14T15:59:00+09:00")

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


class Diagnostics(RunCase):
    def test_logs_when_top10_first_appears(self):
        self.run_at("15:40", top_ready="15:49")
        lines = [l for l in self.log.getvalue().splitlines() if "종목 TOP10" in l]
        first = next(l for l in lines if "새로 나옴" in l)
        self.assertRegex(first, r"\[진단\] 15:49:\d\d .*KOSDAQ 개인 \(남은 0종\)")
        self.assertIs(lines[-1], first)     # 다 나온 뒤에는 더 묻지 않는다
        self.assertEqual(self.read("index-kr.json")["snapshotAt"], "2026-12-14T15:47:00+09:00")

    def test_keeps_watching_until_1604_when_top10_is_late(self):
        with self.assertRaises(fmd.CollectError):
            self.run_at("15:40", top_ready="16:02")
        self.assertRegex(self.log.getvalue(), r"\[진단\] 16:02:\d\d 종목 TOP10 — 새로 나옴")
        self.assertLess(self.clock.now(), at("16:05"))
        self.assertEqual(self.files(), [])

    def test_no_extra_wait_when_failure_is_not_about_top10(self):
        with self.assertRaises(fmd.CollectError):
            self.run_at("15:40", flows=lambda t: -9000.0 - t.minute * 100)
        self.assertLessEqual(self.clock.now(), at("16:00"))

    def compare_at(self, hhmm):
        clock, log = FakeClock(at(hhmm)), io.StringIO()
        krx = FakeKrx(clock, flows=lambda t: -9618.4 if t < at("16:11") else -9600.0)
        prices = krx.collect_tables(TODAY)["prices"]
        clock.t = at(hhmm)
        fake = types.SimpleNamespace(
            connect_krx=lambda: None, read_json=fmd.read_json, flow_diff=fmd.flow_diff,
            collect_flows=krx.collect_flows,
            fetch_prices=lambda d, m: {c: r for c, r in prices.items() if r[7] == m})
        with contextlib.redirect_stdout(log):
            kr_diagnostics.compare_after_close(clock, self.dir, fake)
        return clock, log.getvalue()

    def test_compares_every_two_minutes_until_1614(self):
        self.run_at("15:47")
        before = {n: self.read(n) for n in self.files()}
        clock, log = self.compare_at("16:06")
        self.assertEqual(log.count("── 16:"), 5)   # 16:06·08·10·12·14
        self.assertEqual(log.count("수급 최대 차이 0.0억원"), 3)
        self.assertIn("수급 최대 차이 18.4억원", log)
        self.assertIn("종가가 다른 종목 0/2", log)
        self.assertLess(clock.now(), at("16:15"))
        self.assertEqual({n: self.read(n) for n in self.files()}, before)

    def test_compares_once_at_1620(self):
        self.run_at("15:47")
        self.assertEqual(self.compare_at("16:20")[1].count("── 16:20"), 1)

    def test_skips_other_hours_and_missing_files(self):
        self.assertIn("마감 파일 없음", self.compare_at("16:06")[1])
        self.assertIn("비교 시간대가 아님", self.compare_at("10:30")[1])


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
