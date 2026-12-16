"""
GitHub Actions 환경에서 실행되는 국내 시장 데이터 수집 스크립트

[2026-12 정규장 기준]
  KRX 애프터마켓(16:00~20:00)이 생겨 16시 이후 시세·수급에는 정규장이 아닌 체결이 섞인다.
  그래서 장 마감 직후(KST 15:47~15:59)에 하루 한 번 '정규장 스냅샷'을 찍고,
  그 뒤 실행은 스냅샷을 덮어쓰지 않고 금리·환율만 갱신한다.

  실행 시각별 동작은 kr_session.decide(), 시각 값은 .github/config/kr_market_schedule.json.

저장 파일(public/data/)
  market-flow.json       투자자별 수급·종목 TOP10·업종
  index-kr.json          지수·거래대금·상승하락·국고채·원달러
  kr-close-prices.json   전 종목 정규장 종가(/api/quote 가 읽음) — 정규장 스냅샷일 때만
  kr-close-history.json  일별 거래대금·수급 합계(전일비 계산용) — 정규장 스냅샷일 때.
                         비상용 저장이면 16:20 전에 받은 거래대금만 남긴다

환경변수
  KRX_ID, KRX_PW   필수
  ECOS_API_KEY     선택 — 없으면 원/달러는 Yahoo, 국고채는 KRX 값만 쓴다
  FORCE=true       정해진 시각 밖에서도 수집(workflow_dispatch 입력)
  KST_NOW          시험용 현재 시각(ISO 8601). OUTPUT_DIR 와 함께 써야 한다
  OUTPUT_DIR       저장 위치(기본 public/data)

사용법
  python fetch_market_data.py                마감 데이터 수집
  python fetch_market_data.py --poll-yields  국고채 오후 최종호가가 나올 때까지 기다려 갱신
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import numpy as np

import kr_rates
from kr_session import (
    BASIS_FORCED, BASIS_MIXED, BASIS_REGULAR,
    FORCED, MIXED, RATES, SKIP, SNAPSHOT, WAIT,
    Clock, decide, load_schedule,
)
from krx_login import log_bad_responses, relogin

# pykrx 는 import 하는 순간 KRX 에 로그인한다. 기다리는 동안 세션이 만료되지 않도록
# 수집 직전에 connect_krx() 로 불러온다.
stock = None

HISTORY_DAYS = 60

BASIS_NOTES = {
    BASIS_REGULAR: "정규장 기준(15:30 종가·KRX 정규장 투자자별 자료). 16:00 애프터마켓 체결 제외",
    BASIS_MIXED: "정규장 스냅샷 실패로 16:00 이후 수집한 비상용 값. 수급에 애프터마켓 체결이 섞일 수 있고, "
                 "종목 등락률은 16:20 이후 수집분부터 섞인다(KRX 시세 20분 지연). "
                 "거래대금의 기준은 tradingValue.basis 에 따로 적는다",
    BASIS_FORCED: "수동 실행(force)으로 정해진 시각 밖에서 수집한 값. 종가가 아닐 수 있음",
}


class Holiday(Exception):
    """휴장일."""


class CollectError(Exception):
    """수집 실패 — 워크플로를 빨간색으로 끝낸다."""


INSTITUTIONS = ['은행', '금융투자', '보험', '투신', '사모', '기타금융', '연기금']

# 코스피·코스닥 본 지수 티커 (KRX 표준)
INDEX_TICKERS = {
    "kospi": "1001",   # 코스피 종합
    "kosdaq": "2001",  # 코스닥 종합
}

KOSPI_SECTOR_CODES = [
    "1005", "1006", "1007", "1008", "1009", "1010", "1011", "1012",
    "1013", "1014", "1015", "1016", "1017", "1018", "1019", "1020",
    "1021", "1024", "1025", "1026", "1045", "1046", "1047",
]

KOSDAQ_SECTOR_CODES = [
    "2012", "2026", "2027", "2029", "2031", "2037", "2056", "2058",
    "2062", "2063", "2065", "2066", "2067", "2068", "2070", "2072",
    "2074", "2075", "2077", "2114", "2118",
]


def connect_krx(clock, attempts=3):
    """pykrx 를 불러온다(= KRX 로그인). 로그인 응답이 비정상이면 import 자체가 실패한다."""
    global stock
    for attempt in range(1, attempts + 1):
        if stock is not None:
            return
        try:
            from pykrx import stock as krx_stock
            stock = krx_stock
        except Exception as e:
            print(f"  ⚠️ KRX 로그인 실패 {attempt}/{attempts}: {type(e).__name__}", file=sys.stderr)
            if attempt == attempts:
                raise CollectError("KRX 로그인 실패 — 로그의 [KRX 응답] 확인")
            clock.sleep(30)


def fetch_market_flow(date, market):
    df_sell = stock.get_market_trading_value_by_date(
        date, date, market, detail=True, on='매도'
    )
    df_buy = stock.get_market_trading_value_by_date(
        date, date, market, detail=True, on='매수'
    )
    df_net = stock.get_market_trading_value_by_date(
        date, date, market, detail=True, on='순매수'
    )
    return df_sell, df_buy, df_net


def format_amount(val):
    """원 → 억원. numpy 값을 그대로 두면 뒤의 비교 결과까지 numpy 값이 되어 저장할 때 실패한다."""
    return round(float(val) / 100_000_000, 1)


def get_investor_data(df_sell, df_buy, df_net, inv_key):
    try:
        return {
            "sell": format_amount(df_sell[inv_key].iloc[0]),
            "buy": format_amount(df_buy[inv_key].iloc[0]),
            "net": format_amount(df_net[inv_key].iloc[0]),
        }
    except KeyError:
        return None


def get_institution_total(df_sell, df_buy, df_net):
    sell_total = buy_total = net_total = 0
    for inst in INSTITUTIONS:
        if inst in df_sell.columns:
            sell_total += df_sell[inst].iloc[0]
            buy_total += df_buy[inst].iloc[0]
            net_total += df_net[inst].iloc[0]
    return {
        "sell": format_amount(sell_total),
        "buy": format_amount(buy_total),
        "net": format_amount(net_total),
    }


def get_top_stocks(date, market, investor, change_map, top_n=10):
    """change_map: KRX 공식 일간 등락률(전일 종가比) {종목코드: %} — fetch_prices() 결과.
    (종가-시가)/시가 시가比 fallback 은 잘못된 값이므로 절대 부활시키지 않는다."""
    df = stock.get_market_net_purchases_of_equities(
        date, date, market, investor
    )
    if df is None or df.empty:
        return {"buy": [], "sell": []}

    name_map = {}
    for code in df.index:
        try:
            name_map[code] = stock.get_market_ticker_name(code)
        except Exception:
            name_map[code] = code

    net_col = None
    for col in ['순매수거래대금', '순매수']:
        if col in df.columns:
            net_col = col
            break
    if net_col is None:
        return {"buy": [], "sell": []}

    items = []
    for code, row in df.iterrows():
        items.append({
            "code": code,
            "name": name_map.get(code, code),
            "change_pct": round(float(change_map.get(code, 0)), 2),
            "amount": format_amount(row[net_col]),
        })

    buy_top = sorted(items, key=lambda x: x['amount'], reverse=True)[:top_n]
    sell_top = sorted(items, key=lambda x: x['amount'])[:top_n]
    return {"buy": buy_top, "sell": sell_top}


def fetch_index_quote(date, code):
    """코스피·코스닥 본 지수의 KRX 공식 종가 + 전일 대비 등락률.

    get_sector_changes()와 동일한 검증된 패턴:
      14일 윈도우를 받아 마지막 두 거래일 종가로 등락률을 계산한다.
    Yahoo와 달리 KRX는 거래일을 누락하지 않으므로 전일 종가가 항상 정확하다.
    """
    target = datetime.strptime(date, "%Y%m%d")
    start = target - timedelta(days=14)
    start_str = start.strftime("%Y%m%d")

    df = stock.get_index_ohlcv_by_date(start_str, date, code)
    if df is None or len(df) < 2:
        return None

    prev_close = float(df['종가'].iloc[-2])
    curr_close = float(df['종가'].iloc[-1])
    last_date = df.index[-1].strftime("%Y-%m-%d")

    if prev_close == 0:
        return None

    change_pct = (curr_close - prev_close) / prev_close * 100
    change_pt = curr_close - prev_close

    return {
        "value": round(curr_close, 2),
        "change_pct": round(float(change_pct), 2),
        "change_pt": round(float(change_pt), 2),
        "prevClose": round(prev_close, 2),
        "tradeDate": last_date,
    }


def get_sector_changes(date, sector_codes):
    """전일 종가 대비 등락률 (KRX 표준)"""
    target = datetime.strptime(date, "%Y%m%d")
    start = target - timedelta(days=14)
    start_str = start.strftime("%Y%m%d")

    items = []
    for code in sector_codes:
        try:
            df = stock.get_index_ohlcv_by_date(start_str, date, code)
            if df is None or len(df) < 2:
                continue

            prev_close = df['종가'].iloc[-2]
            curr_close = df['종가'].iloc[-1]

            if prev_close == 0:
                continue

            change_pct = (curr_close - prev_close) / prev_close * 100
            name = stock.get_index_ticker_name(code)

            items.append({
                "code": code,
                "name": name,
                "change_pct": round(float(change_pct), 2),
            })
        except Exception as e:
            print(f"  ⚠️ 업종 {code} 조회 실패: {e}", file=sys.stderr)

    items.sort(key=lambda x: x['change_pct'], reverse=True)
    return items


def fetch_trading_value(date):
    """코스피·코스닥 당일 거래대금(index_ohlcv '거래대금', 원 단위)과 직전 거래일 날짜.

    KRX 일별 기록의 전일 거래대금은 애프터마켓까지 합산된 최종치라 비교에 쓰지 않는다.
    전일비는 apply_trading_value_change() 가 같은 기준의 이력과 비교해 채운다."""
    target = datetime.strptime(date, "%Y%m%d")
    start_str = (target - timedelta(days=14)).strftime("%Y%m%d")

    out = {"tradeDate": date}
    prev_date = None
    for key, code in INDEX_TICKERS.items():
        try:
            df = stock.get_index_ohlcv(start_str, date, code)
            if df is None or len(df) < 1 or "거래대금" not in df.columns:
                continue
            # 마지막 행이 대상일인지 확인. 아니면 그 시장은 생략.
            last_date = df.index[-1].strftime("%Y%m%d")
            if last_date != date:
                print(f"    ⚠️ 거래대금 {key} 최신 {last_date} ≠ 대상 {date} — skip",
                      file=sys.stderr)
                continue
            if len(df) >= 2:
                prev_date = df.index[-2].strftime("%Y%m%d")
            value_raw = int(df["거래대금"].iloc[-1])           # 원 단위
            out[key] = {
                "value": round(value_raw / 1e12, 2),           # 조원, 소수 2자리
                "raw": value_raw,
                "change_pct": None,
                "prevRaw": None,
            }
        except Exception as e:
            # 개별 시장 실패는 그 시장만 생략 (전체 중단 금지)
            print(f"    ⚠️ 거래대금 {key} 조회 실패: {e}", file=sys.stderr)
    return out, prev_date


def apply_trading_value_change(tv, basis, prev_date, history):
    """거래대금 전일비를 같은 기준(정규장)의 직전 거래일 값과 비교해 채운다.
    basis 는 거래대금의 기준이라 파일 전체의 basis 와 다를 수 있다.
    비교할 값이 없으면 change_pct 는 null 로 두고 changeNote 에 이유를 쓴다."""
    tv["basis"] = basis
    prev = next((d for d in history.get("days", []) if d["date"] == prev_date), None)
    for key in INDEX_TICKERS:
        entry = tv.get(key)
        if not entry:
            continue
        entry.update(change_pct=None, prevRaw=None, prevDate=prev_date, prevBasis=None)
        entry.pop("changeNote", None)
        prev_raw = ((prev or {}).get("tradingValue") or {}).get(key)
        if basis != BASIS_REGULAR:
            entry["changeNote"] = f"당일 값이 정규장 기준이 아님({basis}) — 전일비 계산 안 함"
        elif not prev_raw:
            entry["changeNote"] = f"직전 거래일({prev_date}) 정규장 기준 거래대금 이력 없음"
        else:
            entry["change_pct"] = round((entry["raw"] - prev_raw) / prev_raw * 100, 1)
            entry["prevRaw"] = prev_raw
            entry["prevBasis"] = prev["basis"]
            origin = {"git_backfill": "git 기록에서 가져온 {} 커밋 값",
                      BASIS_MIXED: "비상용 수집 때 {} 에 받은 값"}.get(prev.get("source"))
            if origin:
                entry["changeNote"] = "전일값은 " + origin.format(prev["snapshotAt"][11:16])


def fetch_market_breadth(date):
    """코스피·코스닥 상승/하락/보합 종목 수. get_market_price_change 의 '등락률' 집계."""
    out = {"tradeDate": date}
    for key, market in (("kospi", "KOSPI"), ("kosdaq", "KOSDAQ")):
        try:
            df = stock.get_market_price_change(date, date, market=market)
            if df is None or len(df) == 0 or "등락률" not in df.columns:
                continue
            # numpy int 는 JSON 직렬화 안 되므로 int() 캐스팅 필수.
            up = int((df["등락률"] > 0).sum())
            down = int((df["등락률"] < 0).sum())
            flat = int((df["등락률"] == 0).sum())   # 보합(거래정지 포함) — KRX 관례상 정상, 별도 제외 안 함
            total = int(len(df))
            out[key] = {"up": up, "down": down, "flat": flat, "total": total}
        except Exception as e:
            # 개별 시장 실패는 그 시장만 생략 (전체 중단 금지)
            print(f"    ⚠️ 상승하락 {key} 조회 실패: {e}", file=sys.stderr)
    return out


def tick_size(price):
    """KRX 호가 단위."""
    for limit, tick in ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50),
                        (200_000, 100), (500_000, 500)):
        if price < limit:
            return tick
    return 1_000


def change_from_pct(close, pct):
    """종가와 등락률(소수 2자리)로 전일 대비(원)를 되돌린다. 전일 종가는 호가 단위로 맞춘다."""
    if not pct or pct <= -100:
        return 0
    prev = close / (1 + pct / 100)
    tick = tick_size(prev)
    return int(close - round(prev / tick) * tick)


def fetch_prices(date, market):
    """전 종목 시세. {코드: [종가, 전일 대비, 등락률, 시가, 고가, 저가, 거래량, 시장]}"""
    df = stock.get_market_ohlcv(date, market=market)
    if df is None or df.empty or '등락률' not in df.columns:
        return {}
    out = {}
    for code, row in df.iterrows():
        close, pct = int(row['종가']), round(float(row['등락률']), 2)
        if close <= 0:
            continue
        out[str(code)] = [close, change_from_pct(close, pct), pct, int(row['시가']),
                          int(row['고가']), int(row['저가']), int(row['거래량']), market]
    return out


# ───────────────────────────────────────────
# 수집 단위
# ───────────────────────────────────────────

FLOW_INVESTORS = ['은행', '금융투자', '보험', '투신', '사모', '기타금융',
                  '연기금', '기관합계', '외국인', '개인', '기타법인']


def collect_flows(date):
    """시장별 투자자 수급(억원). 아직 자료가 없으면 None."""
    out = {}
    for key, market in (("kospi", "KOSPI"), ("kosdaq", "KOSDAQ")):
        sell, buy, net = fetch_market_flow(date, market)
        if sell.empty:
            return None
        out[key] = {}
        for inv in FLOW_INVESTORS:
            row = (get_institution_total(sell, buy, net) if inv == '기관합계'
                   else get_investor_data(sell, buy, net, inv))
            if row:
                out[key][inv] = row
    return out


def collect_tables(date, clock):
    """지수·거래대금·상승하락·종목 TOP10·업종·전 종목 시세."""
    print("  지수·거래대금·상승하락...")
    data = {"index": {}}
    for key, code in INDEX_TICKERS.items():
        try:
            q = fetch_index_quote(date, code)
            if q:
                data["index"][key] = q
                print(f"    {key}: {q['value']} ({q['change_pct']:+.2f}%) "
                      f"[전일 {q['prevClose']}, {q['tradeDate']}]")
            else:
                print(f"    ⚠️ {key} 지수 데이터 부족 — skip", file=sys.stderr)
        except Exception as e:
            print(f"    ⚠️ {key} 지수 조회 실패: {e}", file=sys.stderr)
    data["tradingValue"], data["prevDate"] = fetch_trading_value(date)
    data["tradingValueAt"] = clock.now()
    data["breadth"] = fetch_market_breadth(date)

    print("  전 종목 시세·종목 TOP10...")
    data["prices"], data["top"] = {}, {}
    for key, market in (("kospi", "KOSPI"), ("kosdaq", "KOSDAQ")):
        prices = fetch_prices(date, market)
        data["prices"].update(prices)
        change_map = {code: row[2] for code, row in prices.items()}
        data["top"][key] = {
            "외국인": get_top_stocks(date, market, "외국인", change_map),
            "기관": get_top_stocks(date, market, "기관합계", change_map),
            "개인": get_top_stocks(date, market, "개인", change_map),
        }

    print(f"  업종({len(KOSPI_SECTOR_CODES) + len(KOSDAQ_SECTOR_CODES)}개)...")
    data["sectors"] = {
        "kospi": get_sector_changes(date, KOSPI_SECTOR_CODES),
        "kosdaq": get_sector_changes(date, KOSDAQ_SECTOR_CODES),
    }
    return data


def index_closes(date):
    """지수 종가만 다시 받는다 — 수집하는 동안 값이 바뀌지 않았는지 확인용."""
    out = {}
    for key, code in INDEX_TICKERS.items():
        q = fetch_index_quote(date, code)
        out[key] = q["value"] if q else None
    return out


def ensure_business_day(date):
    """수급이 비었을 때 "휴장일이라 없음"(정상)과 "고장나서 없음"(실패)을 구분한다."""
    try:
        nearest = stock.get_nearest_business_day_in_a_week(date)
    except Exception as e:
        raise CollectError(f"{date} 데이터 없음 — 영업일 판정 함수 예외({e}). "
                           "KRX 접근/로그인 확인 필요")
    if not isinstance(nearest, str) or len(nearest) != 8 or not nearest.isdigit():
        raise CollectError(f"{date} 데이터 없음 — 영업일 판정 결과 비정상(nearest={nearest!r}). "
                           "KRX 접근/로그인 확인 필요")
    if nearest != date:
        raise Holiday(date)


# ───────────────────────────────────────────
# 정규장 스냅샷
# ───────────────────────────────────────────

def flow_diff(a, b):
    """두 수급 자료의 최대 차이(억원). 항목 구성이 다르면 무한대."""
    worst = 0.0
    for market in ("kospi", "kosdaq"):
        if a[market].keys() != b[market].keys():
            return float("inf")
        for inv, row in a[market].items():
            for side, value in row.items():
                worst = max(worst, abs(value - b[market][inv][side]))
    return round(worst, 1)


def find_gaps(date, flows, data):
    """정규장 스냅샷으로 저장하기에 모자란 항목 목록."""
    iso = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    gaps = []
    for m in ("kospi", "kosdaq"):
        if not all(inv in flows[m] for inv in ("외국인", "기관합계", "개인")) \
                or sum(row["sell"] for row in flows[m].values()) <= 0:
            gaps.append(f"{m} 수급")
        if data["index"].get(m, {}).get("tradeDate") != iso:
            gaps.append(f"{m} 지수")
        if not data["tradingValue"].get(m, {}).get("raw"):
            gaps.append(f"{m} 거래대금")
        if not data["breadth"].get(m, {}).get("total"):
            gaps.append(f"{m} 상승하락")
        if not data["sectors"][m]:
            gaps.append(f"{m} 업종")
        if not any(row[7] == m.upper() for row in data["prices"].values()):
            gaps.append(f"{m} 종목 시세")
        for inv, top in data["top"][m].items():
            if not top["buy"] or not top["sell"]:
                gaps.append(f"{m} {inv} TOP10")
    return gaps


def try_collect(label, fn, *args):
    """수집이 예외나 빈 값으로 끝나면 다시 로그인하고 None 을 돌려준다. 재시도는 부르는 쪽에서 한다."""
    try:
        result = fn(*args)
    except Exception as e:
        print(f"  ⚠️ {label} 수집 실패: {type(e).__name__}: {e}", file=sys.stderr)
        result = None
    if result is None:
        relogin()
    return result


def collect_snapshot(date, clock, sched):
    """정규장 스냅샷. 마감 시각까지 끝내지 못하면 CollectError.

    1) snapshotStart 부터 수급 합계를 1분 간격으로 받아 공표가 끝났는지 본다.
    2) priceReady 부터 시세 계열을 받는다. KRX 시세는 20분 지연이라 그 전에는
       15:30 종가가 아니라 종가 단일가 진행 중의 값이 나온다.
    3) 수급과 지수를 다시 받아 확인한다. 모자란 항목이 없고 수급 차이가 허용 오차
       (flowToleranceEok) 안이면 바로 저장하고, 아니면 2)부터 되풀이한다.
       장후 시간외 종가매매(~16:00) 때문에 수급 차이가 0 이 되기는 어렵다.
    """
    deadline = sched.snapshot_deadline
    gap = timedelta(seconds=sched.flow_recheck_seconds)
    started = clock.now()

    flows = None
    while True:
        latest = try_collect("수급", collect_flows, date)
        latest_at = clock.now()
        if latest is None:
            try:
                ensure_business_day(date)
            except CollectError as e:
                print(f"  ⚠️ {e}", file=sys.stderr)
        elif flows is not None:
            print(f"  수급 재확인 {latest_at:%H:%M:%S} — 최대 차이 {flow_diff(flows, latest)}억원")
        flows, flows_at = latest, latest_at
        if flows is not None and clock.now() + gap > sched.price_ready:
            break
        if clock.now() + gap > deadline:
            raise CollectError(f"{deadline:%H:%M} 까지 수급 자료가 나오지 않음")
        clock.sleep_until(latest_at + gap)

    clock.sleep_until(sched.price_ready)
    checks = 0
    while True:
        round_started = clock.now()
        data = try_collect("시세", collect_tables, date, clock)
        clock.sleep_until(flows_at + gap)
        latest = try_collect("수급", collect_flows, date)
        latest_at = clock.now()
        closes = try_collect("지수", index_closes, date)
        ended = clock.now()
        checks += 1
        if ended > deadline:
            raise CollectError(f"{deadline:%H:%M} 까지 수집을 끝내지 못함({ended:%H:%M:%S})")

        diff = flow_diff(flows, latest) if latest else float("inf")
        if latest and data:
            gaps = find_gaps(date, latest, data)
            if closes != {k: data["index"].get(k, {}).get("value") for k in INDEX_TICKERS}:
                gaps.append("지수 값이 수집 중에 바뀜")
        else:
            gaps = ["수급" if data else "시세"]
        print(f"  확인 {checks}회차 {ended:%H:%M:%S} — 수급 최대 차이 {diff}억원, "
              f"모자란 항목 {gaps or '없음'}")

        if not gaps and diff <= sched.flow_tolerance_eok:
            data["flows"] = latest
            data["check"] = {"rounds": checks, "flowIdentical": diff == 0, "flowMaxDiff": diff}
            return data, started, ended
        if ended + (ended - round_started) > deadline:
            raise CollectError(f"{deadline:%H:%M} 전에 값이 확정되지 않음 — "
                               f"수급 차이 {diff}억원, 모자란 항목 {gaps or '없음'}")
        if latest:
            flows, flows_at = latest, latest_at


def collect_once(date, clock):
    """비상용·force 수집. 한 번만 받는다."""
    started = clock.now()
    flows = try_collect("수급", collect_flows, date) or try_collect("수급", collect_flows, date)
    if flows is None:
        ensure_business_day(date)
        raise CollectError(f"{date}는 영업일인데 데이터가 비어있음 — KRX 접근/로그인 확인 필요")
    data = collect_tables(date, clock)
    data["flows"] = flows
    if not data["index"]:
        # 영업일인데 지수를 둘 다 못 받은 것은 KRX 접근 이상 신호 — 기존 파일을 두고 실패로 끝낸다.
        raise CollectError("코스피·코스닥 지수 둘 다 실패 — KRX 접근 확인 필요")
    return data, started, clock.now()


# ───────────────────────────────────────────
# 저장
# ───────────────────────────────────────────

def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def to_builtin(value):
    """json 이 모르는 값을 만났을 때 불린다. numpy 값은 파이썬 기본형으로 바꾸고 나머지는 오류로 둔다."""
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"JSON 으로 저장할 수 없는 값: {type(value).__module__}.{type(value).__name__}")


def write_json(path, data):
    # 파일을 열기 전에 변환한다. 변환에 실패해도 기존 파일이 반쯤 쓰인 채 남지 않는다.
    text = json.dumps(data, ensure_ascii=False, indent=2, default=to_builtin)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"✅ 저장: {path}")


def write_rows_json(path, data, rows_key):
    """rows_key 아래를 한 줄에 하나씩 쓴다 — 파일 크기와 git 차이를 줄이려는 것."""
    rest = {k: v for k, v in data.items() if k != rows_key}
    head = json.dumps(rest, ensure_ascii=False, indent=2, default=to_builtin).rstrip("}").rstrip()
    rows = data[rows_key]
    dump = lambda v: json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=to_builtin)
    if isinstance(rows, dict):
        body, (left, right) = [f"{dump(k)}:{dump(v)}" for k, v in rows.items()], "{}"
    else:
        body, (left, right) = [dump(v) for v in rows], "[]"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(f'{head},\n  "{rows_key}": {left}\n' + ",\n".join(body) + f"\n{right}\n}}\n")
    print(f"✅ 저장: {path} ({os.path.getsize(path) / 1024:.0f}KB)")


def utc_stamp(clock):
    return clock.now().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_basis(out_dir, date):
    """오늘 자 마감 파일의 basis. 두 파일이 모두 오늘 자이고 기준이 같을 때만 인정한다."""
    bases = set()
    for name in ("market-flow.json", "index-kr.json"):
        data = read_json(os.path.join(out_dir, name))
        bases.add(data.get("basis") if data.get("date") == date else None)
    return bases.pop() if len(bases) == 1 else None


def save_close(out_dir, date, basis, data, started, ended, clock, sched):
    """마감 파일 저장. 종가 파일은 정규장 스냅샷일 때만, 이력은 거래대금이 정규장 값일 때만 쓴다."""
    meta = {
        "basis": basis,
        "snapshotAt": started.isoformat(timespec="seconds"),
        "snapshotEndAt": ended.isoformat(timespec="seconds"),
        "basisNote": BASIS_NOTES[basis].replace("15:30", f"{sched.market_close:%H:%M}"),
    }
    history_path = os.path.join(out_dir, "kr-close-history.json")
    history = read_json(history_path)

    flow_file = {"date": date, **meta, "unit": "억원", **data["flows"],
                 "top": data["top"], "sectors": data["sectors"]}
    if "check" in data:
        flow_file["snapshotCheck"] = data["check"]

    index_path = os.path.join(out_dir, "index-kr.json")
    index_file = {"date": date, "updatedAt": utc_stamp(clock), **meta, **data["index"]}
    earlier = read_json(index_path)
    if earlier.get("date") == date:
        index_file.update({k: earlier[k] for k in kr_rates.FIELDS if k in earlier})
    try:
        kr_rates.refresh_rates(index_file, date, clock.now(), sched)
    except Exception as e:
        # 금리·환율은 나중에 다시 갱신된다. 여기서 실패해도 마감 파일은 저장한다.
        print(f"  ⚠️ 금리·환율 갱신 실패: {type(e).__name__}: {e}", file=sys.stderr)
    # 비상용이어도 애프터마켓 체결이 시세에 보이기 전(16:20)에 받은 거래대금은 정규장 값이다.
    tv, tv_basis = data["tradingValue"], basis
    if basis == BASIS_MIXED and data["tradingValueAt"] < sched.trading_value_until:
        tv_basis = BASIS_REGULAR
    if tv.get("kospi") or tv.get("kosdaq"):
        apply_trading_value_change(tv, tv_basis, data["prevDate"], history)
        index_file["tradingValue"] = tv
        print(f"    거래대금: {tv}")
    if data["breadth"].get("kospi") or data["breadth"].get("kosdaq"):
        index_file["breadth"] = data["breadth"]

    os.makedirs(out_dir, exist_ok=True)
    write_json(os.path.join(out_dir, "market-flow.json"), flow_file)
    write_json(index_path, index_file)
    if basis == BASIS_REGULAR:
        write_rows_json(os.path.join(out_dir, "kr-close-prices.json"), {
            "date": date,
            **meta,
            "closeAt": sched.market_close.isoformat(timespec="seconds"),
            "source": "KRX 전종목시세",
            "columns": ["close", "change", "changePct", "open", "high", "low", "volume", "market"],
            "count": len(data["prices"]),
            "stocks": data["prices"],
        }, "stocks")

    raw = {k: tv[k]["raw"] for k in INDEX_TICKERS if tv.get(k, {}).get("raw")}
    if tv_basis != BASIS_REGULAR or not raw:
        return
    day = {"date": date, "basis": BASIS_REGULAR, "source": "snapshot",
           "snapshotAt": meta["snapshotAt"], "tradingValue": raw,
           "flows": {m: {inv: row["net"] for inv, row in data["flows"][m].items()}
                     for m in ("kospi", "kosdaq")}}
    if basis == BASIS_MIXED:
        # 수급에는 애프터마켓 체결이 섞였을 수 있어 비워 둔다.
        day.update(source=BASIS_MIXED, flows=None,
                   snapshotAt=data["tradingValueAt"].isoformat(timespec="seconds"))
    days = [d for d in history.get("days", []) if d["date"] != date] + [day]
    write_rows_json(history_path, {
        "note": "정규장 기준 일별 거래대금(원)·투자자별 순매수(억원). 거래대금 전일비 계산용. "
                "source 가 git_backfill(2026-12-16 이전 16:06 무렵 커밋에서 가져옴)이거나 "
                "after_market_mixed(비상용 수집 중 16:20 전에 받음)이면 거래대금만 있고 수급은 비워 둠",
        "days": sorted(days, key=lambda d: d["date"])[-HISTORY_DAYS:],
    }, "days")


def update_rates(out_dir, date, clock, sched):
    """금리·환율만 갱신한다. 정규장 스냅샷 필드는 건드리지 않는다."""
    path = os.path.join(out_dir, "index-kr.json")
    index_file = read_json(path)
    if index_file.get("date") != date:
        print("ℹ️ index-kr.json 이 오늘 자가 아님 — 금리·환율 갱신 안 함")
        return None
    if kr_rates.refresh_rates(index_file, date, clock.now(), sched):
        index_file["updatedAt"] = utc_stamp(clock)
        write_json(path, index_file)
    return index_file


# ───────────────────────────────────────────
# 실행
# ───────────────────────────────────────────

def pull_remote(clock):
    """다른 실행이 올린 스냅샷을 놓치지 않도록 판정 직전에 원격 상태를 받는다."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for attempt in range(1, 4):
        r = subprocess.run(["git", "pull", "--ff-only", "origin", "main"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return
        print(f"  ⚠️ git pull 실패 {attempt}/3: {r.stderr.strip()[-200:]}", file=sys.stderr)
        clock.sleep(5)
    raise CollectError("git pull 실패 — 오늘 스냅샷이 있는지 확인할 수 없어 중단")


def run(clock, out_dir, force=False, pull=pull_remote):
    pull(clock)
    now = clock.now()
    sched = load_schedule(now)
    date = now.strftime("%Y%m%d")
    action, reason = decide(now, sched, today_basis(out_dir, date), force)
    print(f"▶ {now:%Y-%m-%d %H:%M:%S} KST — {action}: {reason}")

    if action == WAIT:
        clock.sleep_until(sched.snapshot_start)
        pull(clock)
        action, reason = decide(clock.now(), sched, today_basis(out_dir, date), force)
        print(f"▶ {clock.now():%H:%M:%S} KST — {action}: {reason}")

    if action in (SNAPSHOT, MIXED, FORCED):
        connect_krx(clock)
    if action == SNAPSHOT:
        save_close(out_dir, date, BASIS_REGULAR, *collect_snapshot(date, clock, sched), clock, sched)
    elif action in (MIXED, FORCED):
        basis = BASIS_MIXED if action == MIXED else BASIS_FORCED
        print(f"::warning::{BASIS_NOTES[basis]}")
        save_close(out_dir, date, basis, *collect_once(date, clock), clock, sched)
    elif action == RATES:
        update_rates(out_dir, date, clock, sched)
    return action


def poll_yields(clock, out_dir):
    """국고채 오후 최종호가가 나올 때까지 1분 간격으로 확인한다(ratesPollFrom~ratesPollUntil)."""
    sched = load_schedule(clock.now())
    date = clock.now().strftime("%Y%m%d")
    if clock.now().weekday() >= 5 \
            or not sched.rates_poll_from <= clock.now() < sched.rates_poll_until:
        print("ℹ️ 국고채 오후값 대기 시간대가 아님")
        return
    while True:
        index_file = update_rates(out_dir, date, clock, sched)
        if index_file is None:
            return
        if kr_rates.yields_final(index_file, date):
            print(f"✅ {clock.now():%H:%M:%S} 국고채 오후 최종호가 확인")
            return
        if clock.now() + timedelta(seconds=60) > sched.rates_poll_until:
            print(f"::warning::{sched.rates_poll_until:%H:%M} 까지 국고채 오후값을 확인하지 못함")
            return
        clock.sleep(60)


def main():
    if not os.environ.get("KRX_ID") or not os.environ.get("KRX_PW"):
        sys.exit("❌ KRX_ID 또는 KRX_PW 환경변수가 없습니다")
    fake_now, out_dir = os.environ.get("KST_NOW"), os.environ.get("OUTPUT_DIR")
    if fake_now and not out_dir:
        sys.exit("❌ KST_NOW 는 OUTPUT_DIR 와 함께만 쓸 수 있습니다(실제 파일 보호)")
    clock = Clock(fake_now)
    log_bad_responses()     # pykrx 를 불러오기(로그인) 전에 걸어야 로그인 응답도 기록된다
    out_dir = out_dir or os.path.join(os.getcwd(), "public", "data")
    try:
        if "--poll-yields" in sys.argv[1:]:
            poll_yields(clock, out_dir)
        else:
            run(clock, out_dir, force=os.environ.get("FORCE", "").lower() == "true")
    except Holiday as e:
        print(f"ℹ️ {e} 휴장일 — 정상 종료")
    except CollectError as e:
        print(f"::error::{e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
