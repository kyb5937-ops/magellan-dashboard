# 마젤란의 항해노트 · 모니터링 대시보드

한국 투자자를 위한 IB 관점 시장 모니터.
미국 10개 + 한국 5개 주요 지표를 한 페이지로 제공하고, 핵심 6개 지수는 딥다이브 차트로 확장 조회 가능.

## 기술 스택

- **Next.js 14** (App Router) + TypeScript
- **Tailwind CSS** (마젤란 브랜드 팔레트 커스텀)
- **Recharts** (차트)
- **Vercel** (배포)

## 데이터 소스

| 소스 | 지표 | 비용 | 키 |
|---|---|---|---|
| Yahoo Finance (비공식) | 지수·환율·원자재·BTC·EWY | 무료 | 불필요 |
| FRED | 미 2Y / 10Y 금리 | 무료 | 필요 (30초 발급) |
| 한국은행 ECOS | 국고채 3Y / 10Y | 무료 | 필요 (당일 승인) |

## 실행 방법

```bash
# 1. 의존성 설치
npm install

# 2. 환경변수 설정
cp .env.example .env.local
# .env.local 을 열어 FRED_API_KEY, ECOS_API_KEY 입력

# 3. 개발 서버 실행
npm run dev
# → http://localhost:3000
```

## 폴더 구조

```
src/
├── app/                       # Next.js App Router
│   ├── layout.tsx
│   ├── page.tsx
│   └── globals.css
├── components/
│   ├── cards/                 # 상단 요약 카드
│   ├── deepdive/              # 딥다이브 상세 차트
│   └── ui/                    # 공통 UI 요소
└── lib/
    ├── api/                   # 데이터 소스 어댑터 (Yahoo·FRED·ECOS)
    └── data/
        └── indicators.ts      # 15개 카드 + 6개 딥다이브 메타데이터
```

## 브랜드 팔레트

PPT 마스터 v4에서 추출:

| 역할 | Hex |
|---|---|
| 배경 (가장 진한) | `#0B1426` |
| 배경 (기본) | `#111E36` |
| 카드 배경 | `#162849` |
| 섹션 구분 | `#1E3A5F` |
| 텍스트 기본 | `#F1F5F9` |
| 텍스트 약한 | `#94A3B8` |
| 상승 | `#10B981` |
| 하락 | `#EF4444` |
| IB 관점 포인트 | `#F59E0B` |

## 국내 데이터 기준 (정규장)

KRX 애프터마켓(16:00~20:00) 때문에 16시 이후 시세·수급에는 정규장이 아닌 체결이 섞인다.
국내 마감 데이터는 **정규장 기준**(15:30 종가, 정규장 투자자별 자료)으로 하루 한 번 저장하고, 그 뒤에는 덮어쓰지 않는다.

| 파일 (`public/data/`) | 내용 | 갱신 |
|---|---|---|
| `market-flow.json` | 투자자별 수급·종목 TOP10·업종 | 정규장 스냅샷 |
| `index-kr.json` | 지수·거래대금·상승하락 / 국고채·원달러 | 정규장 스냅샷 / 따로 여러 번 |
| `kr-close-prices.json` | 전 종목 정규장 종가 (`/api/quote` 가 사용) | 정규장 스냅샷 |
| `kr-close-history.json` | 일별 거래대금·수급 합계, 최근 60거래일 | 정규장 스냅샷. 비상용 저장이면 16:20 전에 받은 거래대금만 |

**기준 표시 필드**

- `basis` — `regular_session`(정규장) / `after_market_mixed`(스냅샷 실패 시 비상용) / `intraday_forced`(수동 force)
- `snapshotAt`·`snapshotEndAt` — 수집 시작·끝. `updatedAt` 은 파일을 마지막으로 쓴 시각이라 금리·환율만 갱신해도 바뀐다
- `tradingValue.*.change_pct` — 직전 거래일의 정규장 값과 비교. 비교할 값이 없으면 `null` 이고 이유는 `changeNote`
- `tradingValue.basis` — 거래대금만의 기준. 파일의 `basis` 가 `after_market_mixed` 여도 16:20 전에 받은 거래대금은 `regular_session` 이고 전일비도 계산한다(KRX 시세 20분 지연)
- `kr3y`·`kr10y` 의 `session` — 금융투자협회 최종호가 `오후` / `오전` / `unknown`
- `usdkrw.basis` — `seoul_close_1530`(서울 15:30 종가) / `yahoo_live`(15:30 종가가 아님)

**워크플로 시각표 (`data-update.yml`, KST 평일)**

| 시작 시각 | 하는 일 |
|---|---|
| ~15:00 | 없음 — 장중 값이 마감 파일에 들어가지 않게 바로 끝낸다 |
| 15:00~15:59 | 15:47 부터 수급, 15:52 부터 시세를 받아 15:59 전에 스냅샷 저장. 못 끝내면 실패(빨간색). 이미 있으면 바로 끝 |
| 15:59~ | 스냅샷이 있으면 금리·환율만 갱신. 없으면 `after_market_mixed` 로 저장 |
| 16:15~16:45 | 위 작업 뒤 국고채 오후 최종호가가 나올 때까지(보통 16:22~16:31) 1분마다 확인 |

- 시세를 15:52 부터 받는 이유: KRX 시세는 **20분 지연**이라 15:30 종가는 15:50 이후에 보인다.
- 모자란 항목이 없고 두 번 받은 수급의 차이가 30억원 이내면 바로 저장한다. 차이는 `market-flow.json` 의 `snapshotCheck.flowMaxDiff` 에 남는다.
- KRX 가 JSON 이 아닌 응답을 주면 Actions 로그에 `[KRX 응답]` 으로 상태 코드와 본문 앞부분이 남는다.
- 시각은 `.github/config/kr_market_schedule.json` 에서 바꾼다. 수능일처럼 장이 밀리는 날은 `overrides` 에 날짜와 `shiftMinutes` 를 적는다.
- GitHub 예약 실행은 2~20시간씩 늦게 시작되므로, 제시각 실행은 외부 트리거(cron-job.org → `workflow_dispatch`)로 건다.
  스냅샷용 **15:40** 이 반드시 필요하고, 16:05·16:20·17:30 은 금리·환율 확정용이다.
- `earnings-update.yml` 도 같은 KRX 계정을 쓴다. 마감 수집을 방해하지 않도록 15:30~16:50 에는 한국 실적 수집을 건너뛴다.
- 필요한 GitHub Secret: `KRX_ID`, `KRX_PW`, `ECOS_API_KEY`(원/달러 15:30 종가·국고채 오후값. 없으면 Yahoo·KRX 값만 쓴다)
- 시험: `python -m unittest discover -s .github/scripts/tests`

## 한국 실적 서프라이즈 (스냅샷 시스템)

네이버금융은 발표 후 forecast 컬럼이 actual로 덮어써져 같은 분기의 보존된 forecast가 없습니다.
이를 우회하기 위해 매일 KST 09:00 컨센서스를 `public/data/consensus-snapshots-kr.json`에
누적하고, 발표 시 직전 30일 내 가장 최근 스냅샷을 forecast로 사용해 surprise를 계산합니다.

- 워크플로우: `.github/workflows/consensus-snapshot.yml`
- 첫 한 달 정도는 누적이 부족해 한국 종목의 surprise(+/-)가 빈 값으로 남을 수 있습니다 (정상 동작)
- 한 달 이상 누적되면 발표 직전 forecast 기반으로 정확한 surprise를 채웁니다

## 배포

```bash
# Vercel CLI 설치 후
vercel
# → 프로덕션 배포: vercel --prod
```

Vercel 대시보드에서 환경변수 `FRED_API_KEY`, `ECOS_API_KEY` 를 등록해야 합니다.
