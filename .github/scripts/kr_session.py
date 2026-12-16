"""국내 마감 데이터 수집 시각 판정.

시계와 판정을 수집 코드에서 떼어 두어, 현재 시각을 주입해 시험할 수 있게 한다.
시각은 모두 KST 이고 값은 .github/config/kr_market_schedule.json 에서 읽는다.

python kr_session.py 로 실행하면 지금이 마감 수집 시간대인지 busy=true/false 로 찍는다.
같은 KRX 계정을 쓰는 다른 워크플로(earnings-update.yml)가 로그인 전에 확인한다.
"""

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "config", "kr_market_schedule.json"
)

# 실행 종류
SKIP = "skip"                # 마감 파일을 건드리지 않고 끝낸다
WAIT = "wait"                # snapshotStart 까지 기다렸다가 정규장 스냅샷
SNAPSHOT = "snapshot"        # 바로 정규장 스냅샷
MIXED = "mixed"              # 스냅샷이 없는 날의 비상용(after_market_mixed)
RATES = "rates"              # 금리·환율만 갱신
FORCED = "forced"            # force 입력으로 정해진 시각 밖에서 수집

# 데이터 기준(basis)
BASIS_REGULAR = "regular_session"
BASIS_MIXED = "after_market_mixed"
BASIS_FORCED = "intraday_forced"


class Clock:
    """KST 시계. KST_NOW(ISO 8601)를 주면 그 시각에서 시작해 실제 속도로 흐른다."""

    def __init__(self, start=None):
        self._offset = timedelta(0)
        if start:
            fake = datetime.fromisoformat(start)
            if fake.tzinfo is None:
                fake = fake.replace(tzinfo=KST)
            self._offset = fake - datetime.now(KST)

    def now(self):
        return datetime.now(KST) + self._offset

    def sleep(self, seconds):
        if seconds > 0:
            time.sleep(seconds)

    def sleep_until(self, target):
        self.sleep((target - self.now()).total_seconds())


@dataclass(frozen=True)
class Schedule:
    """하루치 수집 시각."""

    market_close: datetime
    wait_from: datetime
    snapshot_start: datetime
    price_ready: datetime
    snapshot_deadline: datetime
    trading_value_until: datetime
    morning_yield_until: datetime
    afternoon_yield_from: datetime
    rates_poll_from: datetime
    rates_poll_until: datetime
    flow_recheck_seconds: int
    flow_tolerance_eok: float


def load_schedule(day, path=CONFIG_PATH):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    override = cfg.get("overrides", {}).get(day.strftime("%Y-%m-%d"), {})
    shift = timedelta(minutes=override.get("shiftMinutes", 0))
    base = cfg["default"]

    def at(key, shifted=True):
        h, m = map(int, base[key].split(":"))
        t = datetime(day.year, day.month, day.day, h, m, tzinfo=KST)
        return t + shift if shifted else t

    return Schedule(
        market_close=at("marketClose"),
        wait_from=at("waitFrom", shifted=False),
        snapshot_start=at("snapshotStart"),
        price_ready=at("priceReady"),
        snapshot_deadline=at("snapshotDeadline"),
        trading_value_until=at("tradingValueUntil"),
        morning_yield_until=at("morningYieldUntil"),
        afternoon_yield_from=at("afternoonYieldFrom"),
        rates_poll_from=at("ratesPollFrom"),
        rates_poll_until=at("ratesPollUntil"),
        flow_recheck_seconds=int(cfg["flowRecheckSeconds"]),
        flow_tolerance_eok=float(cfg["flowToleranceEok"]),
    )


def krx_reserved(now):
    """마감 수집(스냅샷·국고채 대기)이 KRX 세션을 쓰는 시간대인지. 평소 15:30~16:50.
    같은 계정의 다른 로그인이 수집을 방해하지 않도록, 이때는 다른 작업이 로그인하지 않는다.
    (2026-12-16 시험에서 같은 PC 의 재로그인은 앞 세션을 끊지 않았다. 다른 IP 에서는 확인하지 못했다.)"""
    sched = load_schedule(now)
    return sched.market_close <= now < sched.rates_poll_until + timedelta(minutes=5)


def decide(now, sched, today_basis, force=False):
    """지금 무엇을 할지 정한다. today_basis 는 오늘 자 마감 파일의 basis(없으면 None)."""
    if now.weekday() >= 5 and not force:
        return SKIP, "주말"
    if now < sched.wait_from:
        if force:
            return FORCED, "force — 정해진 시각 밖 수집"
        return SKIP, "마감 전 시각 — 마감 파일을 건드리지 않음"
    if now < sched.snapshot_deadline:
        if today_basis == BASIS_REGULAR and not force:
            return SKIP, "오늘 정규장 스냅샷이 이미 있음"
        if now < sched.snapshot_start:
            return WAIT, f"{sched.snapshot_start:%H:%M} 까지 대기"
        return SNAPSHOT, "정규장 스냅샷 수집"
    # 마감 시각이 지난 뒤: force 로도 정규장 스냅샷은 덮어쓰지 않는다(더 나쁜 값이 되므로).
    if today_basis == BASIS_REGULAR:
        return RATES, "정규장 스냅샷 있음 — 금리·환율만 갱신"
    if today_basis == BASIS_MIXED and not force:
        return RATES, "오늘 비상용 값이 이미 있음(먼저 받은 값이 정규장에 더 가까움) — 금리·환율만 갱신"
    return MIXED, "정규장 스냅샷 없음 — 비상용으로 저장"


if __name__ == "__main__":
    print(f"busy={str(krx_reserved(datetime.now(KST))).lower()}")
