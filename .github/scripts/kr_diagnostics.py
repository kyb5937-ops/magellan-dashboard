"""[임시] 정규장 스냅샷 시각을 정하기 위한 진단. Actions 로그에만 남기고 파일에는 쓰지 않는다.

1) 종목 TOP10 자료가 몇 시에 처음 나오는지 — 스냅샷 실행(15:40)이 기다리는 동안 1분마다 확인
2) 16시 이후 수급·시세가 스냅샷과 같은지 — 16:05 실행은 16:14 까지 2분마다, 16:20 실행은 한 번
   수급도 시세처럼 20분 늦게 보인다면 snapshotDeadline 을 16:15 로 늦출 수 있다.

로그에서 "[진단]" 으로 찾는다. 시각이 정해지면 이 파일과, fetch_market_data.py 의 Top10Probe
사용처, data-update.yml 의 진단 단계를 지우면 된다.
"""

import json
import os
import sys
from datetime import timedelta

from kr_session import BASIS_REGULAR, Clock, load_schedule

PROBE_LEAD = timedelta(minutes=10)      # snapshotStart 몇 분 전부터 TOP10 을 확인할지
PROBE_AFTER = timedelta(minutes=5)      # 스냅샷이 실패하면 마감 뒤 몇 분까지 더 확인할지
COMPARE_STEP = timedelta(minutes=2)
COMPARE_LIMIT = timedelta(minutes=45)   # 스냅샷 마감 뒤 이 시간이 지나면 비교하지 않음

TOP10_KINDS = [(m, inv) for m in ("KOSPI", "KOSDAQ") for inv in ("외국인", "기관합계", "개인")]
SAMPLE_STOCKS = {"005930": "삼성전자", "000660": "SK하이닉스", "051910": "LG화학",
                 "196170": "알테오젠", "247540": "에코프로비엠"}


def say(text):
    print(f"[진단] {text}", flush=True)


class Top10Probe:
    """투자자별 종목 순매수 6종(시장 2 × 투자자 3)이 처음 나오는 시각을 기록한다."""

    def __init__(self, date, fetch):
        self.date, self.fetch = date, fetch
        self.missing = list(TOP10_KINDS)

    def check(self, clock):
        if not self.missing:
            return
        found = []
        for market, investor in self.missing:
            try:
                df = self.fetch(self.date, self.date, market, investor)
                if df is not None and not df.empty:
                    found.append((market, investor))
            except Exception:
                pass    # 진단이 수집을 막으면 안 된다
        self.missing = [k for k in self.missing if k not in found]
        names = ", ".join(f"{m} {i}" for m, i in found)
        say(f"{clock.now():%H:%M:%S} 종목 TOP10 — "
            + (f"새로 나옴: {names}" if found else "새로 나온 것 없음")
            + f" (남은 {len(self.missing)}종)")

    def watch(self, clock, until):
        """모두 나오거나 until 이 될 때까지 1분마다 확인한다."""
        while self.missing and clock.now() + timedelta(minutes=1) <= until:
            self.check(clock)
            if self.missing:
                clock.sleep(60)


def compare_once(clock, date, out_dir, fmd):
    """지금 KRX 값을 저장된 마감 파일과 비교해 찍는다."""
    def load(name):
        data = fmd.read_json(os.path.join(out_dir, name))
        return data if data.get("date") == date else {}

    saved, closes = load("market-flow.json"), load("kr-close-prices.json").get("stocks", {})
    began = clock.now()
    flows = fmd.collect_flows(date)
    prices = {**fmd.fetch_prices(date, "KOSPI"), **fmd.fetch_prices(date, "KOSDAQ")}
    label = "스냅샷" if saved.get("basis") == BASIS_REGULAR else f"저장값({saved.get('basis')})"
    say(f"── {began:%H:%M:%S}~{clock.now():%H:%M:%S} 조회, 비교 대상: {label} {saved.get('snapshotAt')}")

    if flows and "kospi" in saved:
        base = {m: saved[m] for m in ("kospi", "kosdaq")}
        say(f"수급 최대 차이 {fmd.flow_diff(base, flows)}억원")
        for m in ("kospi", "kosdaq"):
            total = [sum(r["sell"] for i, r in f[m].items() if i != "기관합계") for f in (base, flows)]
            nets = " / ".join(f"{i} {base[m][i]['net']:,.1f}→{flows[m][i]['net']:,.1f}"
                              for i in ("외국인", "기관합계", "개인"))
            say(f"  {m} 매도합계 {total[0]:,.1f}→{total[1]:,.1f}억원({total[1] - total[0]:+,.1f}) | 순매수 {nets}")
    else:
        say("수급: 비교할 값 없음")

    if closes and prices:
        both = closes.keys() & prices.keys()
        moved = sum(closes[c][0] != prices[c][0] for c in both)
        traded = sum(closes[c][6] != prices[c][6] for c in both)
        say(f"종가가 다른 종목 {moved}/{len(both)}, 거래량이 다른 종목 {traded}/{len(both)}")
    for code, name in SAMPLE_STOCKS.items():
        now, old = prices.get(code), closes.get(code)
        if now:
            say(f"  {name} {f'{old[0]:,}원({old[2]:+.2f}%)→' if old else ''}{now[0]:,}원({now[2]:+.2f}%)"
                + (f", 거래량 {now[6] - old[6]:+,}" if old else ""))


def compare_after_close(clock, out_dir, fmd):
    sched = load_schedule(clock.now())
    date = clock.now().strftime("%Y%m%d")
    if clock.now().weekday() >= 5 \
            or not sched.snapshot_deadline <= clock.now() < sched.snapshot_deadline + COMPARE_LIMIT:
        say("비교 시간대가 아님 — 건너뜀")
        return
    if fmd.read_json(os.path.join(out_dir, "market-flow.json")).get("date") != date:
        say("오늘 자 마감 파일 없음(휴장일 등) — 건너뜀")
        return
    fmd.connect_krx()
    # 국고채 대기(ratesPollFrom)와 다음 실행(16:20)에 걸리지 않게 그 1분 전에 끝낸다.
    limit = sched.rates_poll_from - timedelta(minutes=1)
    while True:
        started = clock.now()
        compare_once(clock, date, out_dir, fmd)
        if started + COMPARE_STEP > limit:
            return
        clock.sleep_until(started + COMPARE_STEP)


if __name__ == "__main__":
    import fetch_market_data

    compare_after_close(Clock(), os.path.join(os.getcwd(), "public", "data"), fetch_market_data)
