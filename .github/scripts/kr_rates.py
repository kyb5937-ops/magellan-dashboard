"""국고채 3·10년과 원/달러 — 정규장 스냅샷과 따로, 하루에 여러 번 갱신한다.

국고채: 목표는 금융투자협회 '오후' 최종호가수익률.
  - KRX 장외 수익률은 낮에 오전값을 주다가 16:22~16:31 쯤 오후값으로 바뀐다.
  - ECOS 817Y002 의 당일 값은 오후값이다(2026-06~10월 81일 대조에서 KRX 저녁값과 모두 일치).
  - 정규장 스냅샷 때 받은 오전 표(treasuryMorning)와 비교해 달라졌으면 오후값으로 본다.
원/달러: 목표는 서울 외환시장 15:30 종가(ECOS 731Y003/0000003).
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta

from kr_session import KST
from krx_login import relogin

ECOS_BASE = "https://ecos.bok.or.kr/api/StatisticSearch"
TREASURY = {
    "kr3y": {"krx": "국고채 3년", "ecos": "010200000"},
    "kr10y": {"krx": "국고채 10년", "ecos": "010210000"},
}
FIELDS = ("treasuryMorning", "kr3y", "kr10y", "usdkrw")
SOURCE_ECOS_YIELD = "한국은행 ECOS 817Y002"
SOURCE_KRX_YIELD = "KRX 장외 채권수익률"
SOURCE_ECOS_FX = "한국은행 ECOS 731Y003(원/달러 종가 15:30)"
SOURCE_YAHOO_FX = "Yahoo USDKRW=X"


def _iso_date(ymd):
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"


def _stamp(t):
    return t.isoformat(timespec="seconds")


# ── 출처별 조회 ──

def fetch_krx_yields(date):
    """KRX 장외 채권수익률 표 전체. {'국고채 3년': [수익률, 대비], ...}"""
    for attempt in range(2):
        try:
            from pykrx import bond      # 처음 불러올 때 로그인하므로 실패할 수 있다

            df = bond.get_otc_treasury_yields(date)
            rows = {
                str(idx): [round(float(row["수익률"]), 3), round(float(row["대비"]), 3)]
                for idx, row in df.iterrows()
            }
        except Exception as e:
            print(f"  ⚠️ KRX 국고채 조회 실패: {type(e).__name__}: {e}", file=sys.stderr)
            rows = {}
        if rows or attempt:
            return rows
        relogin()


def fetch_ecos(stat, item, date):
    """ECOS 일별 시계열 최근 2주. [(YYYYMMDD, 값), ...] 오름차순. 키가 없거나 실패하면 []."""
    key = (os.environ.get("ECOS_API_KEY") or "").strip()
    if not key:
        return []
    start = (datetime.strptime(date, "%Y%m%d") - timedelta(days=14)).strftime("%Y%m%d")
    url = f"{ECOS_BASE}/{key}/json/kr/1/50/{stat}/D/{start}/{date}/{item}"
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            rows = json.loads(r.read()).get("StatisticSearch", {}).get("row", [])
        return sorted((r["TIME"], float(r["DATA_VALUE"])) for r in rows if r.get("DATA_VALUE"))
    except Exception as e:
        # URL 에 키가 들어 있으므로 예외 내용은 찍지 않는다.
        print(f"  ⚠️ ECOS {stat}/{item} 조회 실패: {type(e).__name__}", file=sys.stderr)
        return []


def parse_yahoo_fx(data):
    """Yahoo 차트 응답 → (현재가, 시세 시각, 직전 거래일 날짜, 직전 거래일 종가).

    meta.chartPreviousClose 는 조회 범위가 시작되기 직전의 종가라 며칠 전 값이다. 쓰지 않는다.
    """
    result = data["chart"]["result"][0]
    meta = result["meta"]
    as_of = datetime.fromtimestamp(meta["regularMarketTime"], KST)
    closes = result["indicators"]["quote"][0]["close"]
    daily = {}
    for ts, close in zip(result["timestamp"], closes):
        if close is not None:
            daily[datetime.fromtimestamp(ts, KST).date()] = float(close)
    before = [d for d in daily if d < as_of.date()]
    prev_day = max(before) if before else None
    return float(meta["regularMarketPrice"]), as_of, prev_day, daily.get(prev_day)


def fetch_yahoo_fx():
    url = "https://query1.finance.yahoo.com/v8/finance/chart/USDKRW=X?interval=1d&range=1mo"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return parse_yahoo_fx(json.loads(r.read()))
    except Exception as e:
        print(f"  ⚠️ 원/달러 Yahoo 조회 실패: {e}", file=sys.stderr)
        return None


# ── 판정 ──

def decide_yield(key, date, now, sched, krx, ecos_rows, morning):
    """kr3y/kr10y 한 건. 오후값을 확인하지 못하면 session 을 '오전' 또는 'unknown' 으로 둔다."""
    fetched = _stamp(now)
    if now >= sched.afternoon_yield_from and len(ecos_rows) >= 2 and ecos_rows[-1][0] == date:
        value, prev = ecos_rows[-1][1], ecos_rows[-2][1]
        return {
            "value": round(value, 3),
            "change_bp": round((value - prev) * 100, 1),
            "tradeDate": date,
            "session": "오후",
            "source": SOURCE_ECOS_YIELD,
            "fetchedAt": fetched,
        }
    row = krx.get(TREASURY[key]["krx"])
    if not row:
        return None
    if not morning:
        session = "unknown"
    elif any(name in krx and krx[name][0] != v for name, v in morning.items()):
        session = "오후"
    else:
        session = "오전"
    return {
        "value": row[0],
        "change_bp": round(row[1] * 100, 1),
        "tradeDate": date,
        "session": session,
        "source": SOURCE_KRX_YIELD,
        "fetchedAt": fetched,
    }


def decide_usdkrw(date, now, sched, ecos_rows, yahoo):
    if len(ecos_rows) >= 2 and ecos_rows[-1][0] == date:
        value, (prev_date, prev) = ecos_rows[-1][1], ecos_rows[-2]
        return {
            "value": round(value, 2),
            "change": round(value - prev, 2),
            "prevClose": round(prev, 2),
            "basis": "seoul_close_1530",
            "prevBasis": "seoul_close_1530",
            "source": SOURCE_ECOS_FX,
            "asOf": _stamp(sched.market_close),
            "prevDate": _iso_date(prev_date),
            "fetchedAt": _stamp(now),
        }
    if not yahoo:
        return None
    price, as_of, yahoo_prev_day, yahoo_prev = yahoo
    if ecos_rows and ecos_rows[-1][0] < date:
        prev_date, prev = _iso_date(ecos_rows[-1][0]), ecos_rows[-1][1]
        prev_basis = "seoul_close_1530"
    elif yahoo_prev is not None:
        prev_date, prev = yahoo_prev_day.isoformat(), yahoo_prev
        prev_basis = "yahoo_daily_close"
    else:
        return None
    return {
        "value": round(price, 2),
        "change": round(price - prev, 2),
        "prevClose": round(prev, 2),
        "basis": "yahoo_live",
        "prevBasis": prev_basis,
        "source": SOURCE_YAHOO_FX,
        "asOf": _stamp(as_of),
        "prevDate": prev_date,
        "fetchedAt": _stamp(now),
    }


def yields_final(index_data, date):
    return all(
        index_data.get(k, {}).get("session") == "오후" and index_data[k].get("tradeDate") == date
        for k in TREASURY
    )


def fx_final(index_data, date):
    fx = index_data.get("usdkrw", {})
    return fx.get("basis") == "seoul_close_1530" and fx.get("asOf", "")[:10] == _iso_date(date)


def refresh_rates(index_data, date, now, sched,
                  krx_fn=fetch_krx_yields, ecos_fn=fetch_ecos, yahoo_fn=fetch_yahoo_fx):
    """index_data 의 kr3y·kr10y·usdkrw(와 treasuryMorning)만 고친다. 바뀐 게 있으면 True.

    한 번 확정된 값(오후 최종호가, 15:30 종가)은 같은 날 다시 덮어쓰지 않는다.
    """
    before = json.dumps(index_data, ensure_ascii=False, sort_keys=True)

    if not yields_final(index_data, date):
        krx = krx_fn(date)
        morning = index_data.get("treasuryMorning") or {}
        if morning.get("date") != date:
            index_data.pop("treasuryMorning", None)
            morning = {}
            if krx and now < sched.morning_yield_until:
                morning = {
                    "date": date,
                    "fetchedAt": _stamp(now),
                    "note": "오전 최종호가(오후값 판정용). 보고서에는 kr3y·kr10y 를 쓴다",
                    "yields": {name: row[0] for name, row in krx.items()},
                }
                index_data["treasuryMorning"] = morning
        for key, ids in TREASURY.items():
            current = index_data.get(key, {})
            if current.get("session") == "오후" and current.get("tradeDate") == date:
                continue
            entry = decide_yield(key, date, now, sched, krx,
                                 ecos_fn("817Y002", ids["ecos"], date), morning.get("yields"))
            if entry:
                index_data[key] = entry

    if not fx_final(index_data, date):
        fx = decide_usdkrw(date, now, sched, ecos_fn("731Y003", "0000003", date), yahoo_fn())
        if fx:
            index_data["usdkrw"] = fx

    for key in TREASURY:
        print(f"    {key}: {index_data.get(key)}")
    print(f"    usdkrw: {index_data.get('usdkrw')}")
    return json.dumps(index_data, ensure_ascii=False, sort_keys=True) != before
