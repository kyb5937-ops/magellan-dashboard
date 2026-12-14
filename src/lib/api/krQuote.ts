// 한국 종목 시세 (/api/quote 의 6자리 코드)
//
// Why: 16:00~20:00 애프터마켓 때문에 '지금 가격'과 '공식 종가'가 달라졌고, Yahoo 응답은
//   캐시 탓에 며칠 전 값이 나간 적이 있다. 그래서 정규장 스냅샷이 저장된 뒤부터 다음 거래일
//   장 시작 전까지는 public/data/kr-close-prices.json(KRX 15:30 종가)을 먼저 쓴다.
//   장중에는 지금처럼 Yahoo(15분 지연)를 쓴다.

import { promises as fs } from "node:fs";
import path from "node:path";
import { fetchQuote, type QuoteData } from "./yahoo";

/** [종가, 전일 대비, 등락률 %, 시가, 고가, 저가, 거래량, 시장] */
type CloseRow = [number, number, number, number, number, number, number, "KOSPI" | "KOSDAQ"];

export interface KrCloseFile {
  date: string;           // YYYYMMDD
  basis: string;          // "regular_session"
  snapshotAt: string;
  snapshotEndAt: string;
  closeAt: string;        // 정규장 마감 시각
  stocks: Record<string, CloseRow>;
}

export interface KrQuote extends QuoteData {
  /** 시세 날짜(KST, YYYY-MM-DD) */
  tradeDate: string | null;
  /** "regular_session": KRX 정규장 종가 / "yahoo_live": Yahoo 시세(15분 지연) */
  basis: string;
  source: string;
  /** 최신 거래일 값이 아니면 true */
  stale: boolean;
  warning?: string;
}

const DAY_MS = 86_400_000;
const KST_MS = 9 * 3_600_000;

function kstDate(t: number): string {
  return new Date(t + KST_MS).toISOString().slice(0, 10);
}

function isoDate(ymd: string): string {
  return `${ymd.slice(0, 4)}-${ymd.slice(4, 6)}-${ymd.slice(6, 8)}`;
}

/** 입력에서 6자리 종목코드를 뽑는다. "051910", "196170.KQ", "0004Y0" → 코드, 그 외 null. */
export function krCode(input: string): string | null {
  return input.trim().toUpperCase().match(/^(\d[0-9A-Z]{5})(\.K[SQ])?$/)?.[1] ?? null;
}

/**
 * 종가 파일이 곧 최신 시세인 시간대인가: 스냅샷 이후 ~ 다음 평일 09:00(KST) 전.
 * 다음 평일이 휴장일이면 09:00 부터 Yahoo 를 거치는데, 그때도 파일보다 새 값이 없으면 파일을 쓴다.
 */
export function isCloseWindow(file: KrCloseFile, now: number): boolean {
  if (now < Date.parse(file.snapshotEndAt)) return false;
  let next = Date.parse(`${isoDate(file.date)}T09:00:00+09:00`) + DAY_MS;
  while ([0, 6].includes(new Date(next + KST_MS).getUTCDay())) next += DAY_MS;
  return now < next;
}

// ── public/data/*.json 읽기 — krxIndex.ts 와 같은 전략(fs 우선, 실패 시 배포 URL) ──

const TTL_MS = 60_000;
const cache = new Map<string, { data: unknown; expiresAt: number }>();

async function loadPublicJson<T>(fileName: string): Promise<T | null> {
  const hit = cache.get(fileName);
  if (hit && hit.expiresAt > Date.now()) return hit.data as T;

  let data: T | null = null;
  try {
    const p = path.join(process.cwd(), "public", "data", fileName);
    data = JSON.parse(await fs.readFile(p, "utf-8")) as T;
  } catch {
    const base =
      process.env.NEXT_PUBLIC_SITE_URL ||
      (process.env.VERCEL_URL ? `https://${process.env.VERCEL_URL}` : null);
    if (base) {
      try {
        const res = await fetch(`${base}/data/${fileName}`, { cache: "no-store" });
        if (res.ok) data = (await res.json()) as T;
      } catch {
        // 파일을 못 읽으면 Yahoo 로 간다
      }
    }
  }
  if (data) cache.set(fileName, { data, expiresAt: Date.now() + TTL_MS });
  return data;
}

async function quoteFromFile(file: KrCloseFile, code: string, input: string): Promise<KrQuote> {
  const [close, change, changePct, open, high, low, volume, market] = file.stocks[code];
  const names = await loadPublicJson<Record<string, string>>("stock-names.json");
  const kospi = market === "KOSPI";
  return {
    symbol: `${code}.${kospi ? "KS" : "KQ"}`,
    originalInput: input,
    name: names?.[code] ?? code,
    exchange: kospi ? "KSC" : "KOE",
    currency: "KRW",
    price: close,
    previousClose: close - change,
    change,
    changePercent: changePct,
    // 거래정지 종목은 시가·고가·저가가 0 으로 온다
    dayHigh: high || close,
    dayLow: low || close,
    dayOpen: open || close,
    volume,
    dataTimestamp: new Date(file.closeAt).toISOString(),
    tradeDate: isoDate(file.date),
    basis: file.basis,
    source: "KRX 정규장 종가(kr-close-prices.json)",
    stale: false,
  };
}

/** 가장 최근 거래일. 휴장일 달력 대신 코스피 지수의 마지막 시세 날짜와 종가 파일 날짜로 안다. */
async function latestTradeDate(file: KrCloseFile | null): Promise<string | null> {
  const dates = file ? [isoDate(file.date)] : [];
  try {
    const index = await fetchQuote("^KS11", { noStore: true });
    if (index.dataTimestamp) dates.push(kstDate(Date.parse(index.dataTimestamp)));
  } catch {
    // 지수 조회 실패 — 파일 날짜만으로 판단
  }
  return dates.sort().pop() ?? null;
}

function markStale(quote: KrQuote, latest: string | null): KrQuote {
  if (quote.tradeDate && latest && quote.tradeDate >= latest) return quote;
  return {
    ...quote,
    stale: true,
    warning:
      quote.tradeDate && latest
        ? `최신 거래일(${latest}) 값이 아닙니다 — ${quote.tradeDate} 시세`
        : "시세 날짜를 확인하지 못했습니다",
  };
}

export async function fetchKrQuote(
  code: string,
  input: string,
  now: number = Date.now()
): Promise<KrQuote> {
  const file = await loadPublicJson<KrCloseFile>("kr-close-prices.json");
  const row = file?.stocks[code];

  if (file && row && isCloseWindow(file, now)) return quoteFromFile(file, code, input);

  let yahoo: KrQuote | null = null;
  let failure: unknown;
  try {
    // 시장을 알면 그 접미사로, 모르면 .KS → .KQ 순서로 찾는다.
    // noStore: 캐시가 있으면 한동안 조회가 없던 종목의 첫 요청에 며칠 전 값이 나간다.
    const q = await fetchQuote(row ? `${code}.${row[7] === "KOSPI" ? "KS" : "KQ"}` : `${code}.KS`, {
      noStore: true,
    });
    yahoo = {
      ...q,
      originalInput: input,
      tradeDate: q.dataTimestamp ? kstDate(Date.parse(q.dataTimestamp)) : null,
      basis: "yahoo_live",
      source: "Yahoo Finance",
      stale: false,
    };
  } catch (err) {
    failure = err;
  }

  if (yahoo?.tradeDate === kstDate(now)) return yahoo;

  // Yahoo 가 오늘 값이 아니다(휴장일·장 시작 직후·갱신 지연). 같은 날이거나 더 새로우면 종가 파일을 쓴다.
  const latest = await latestTradeDate(file);
  if (file && row && (!yahoo?.tradeDate || yahoo.tradeDate <= isoDate(file.date))) {
    return markStale(await quoteFromFile(file, code, input), latest);
  }
  if (yahoo) return markStale(yahoo, latest);
  throw failure;
}
