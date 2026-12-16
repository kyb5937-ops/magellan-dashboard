"""KRX 로그인 관리와 비정상 응답 기록.

pykrx 는 import 할 때 로그인한다. KRX 는 같은 계정으로 다시 로그인하면 앞 세션을 끊으므로
(실적 워크플로가 같은 계정을 쓴다), 조회가 빈 값으로 돌아오면 새로 로그인해서 다시 받는다.

KRX 가 JSON 대신 HTML 등을 주면 pykrx 는 JSONDecodeError 만 남긴다(2026-12-15 15:54 무렵 사례).
log_bad_responses() 를 걸어 두면 그때의 상태 코드와 본문 앞부분을 "[KRX 응답]" 으로 로그에 남긴다.
Actions 로그는 공개이므로 계정 정보와 세션 값은 지우고 찍는다.
"""

import html
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, quote_plus, urlsplit

KRX_HOST = "krx.co.kr"
KST = timezone(timedelta(hours=9))
BODY_CHARS = 300

_seen = {}


def redact(text):
    """계정·세션·개인정보로 보이는 부분을 지운다."""
    for name in ("KRX_ID", "KRX_PW"):
        value = os.environ.get(name) or ""
        forms = {value, quote(value), quote(value, safe=""), quote_plus(value), html.escape(value)}
        for form in sorted(filter(None, forms), key=len, reverse=True):
            text = re.sub(re.escape(form), "***", text, flags=re.IGNORECASE)
    text = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "***", text)
    text = re.sub(r"01\d[-. ]?\d{3,4}[-. ]?\d{4}", "***", text)
    text = re.sub(r"[가-힣A-Za-z*]{2,20}(?=\s*(님|회원님))", "***", text)
    return re.sub(r"(?i)(\w*(?:session|token|mbr|user|pw)\w*[\"']?\s*[=:]\s*[\"']?)[\w.!%-]+", r"\1***", text)


def _decode(resp):
    # 문자셋 표시가 없는 HTML 을 requests 는 ISO-8859-1 로 읽어 한글이 깨진다.
    try:
        return resp.content.decode("utf-8")
    except UnicodeDecodeError:
        return resp.content.decode("cp949", "replace")


def describe_response(resp):
    """JSON 이 아닌 응답을 몇 줄로 요약한다. 요청 본문·쿠키·주소의 쿼리는 넣지 않는다."""
    raw = _decode(resp)
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
    body = re.sub(r"(?is)<!--.*?-->|<(script|style)\b.*?</\1>|<[^>]+>", " ", raw)
    # 계정 정보가 잘린 채 남지 않도록 지운 다음에 자른다.
    clean = lambda s: " ".join(redact(html.unescape(s)).split())
    where = lambda url: redact(urlsplit(url).path.split(";")[0])
    lines = [
        f"HTTP {resp.status_code} {resp.request.method if resp.request else ''} {where(resp.url)}",
        f"{resp.headers.get('Content-Type', '형식 없음')}, {len(resp.content):,}바이트, "
        f"응답 {resp.elapsed.total_seconds():.1f}초, Server={resp.headers.get('Server', '-')}, "
        f"Retry-After={resp.headers.get('Retry-After', '-')}",
    ]
    if resp.history:
        lines.append("리다이렉트: " + " → ".join(f"{h.status_code} {where(h.url)}" for h in resp.history))
    lines.append(f"제목: {clean(title.group(1))[:100] if title else '없음'}")
    # 글자 없이 스크립트만 있는 페이지면 원문 앞부분을 그대로 본다.
    lines.append(f"본문: {(clean(body) or clean(raw))[:BODY_CHARS] or '없음'}")
    return lines


def _report(resp):
    host = urlsplit(resp.url or "").hostname or ""
    if host != KRX_HOST and not host.endswith("." + KRX_HOST):
        return
    lines = describe_response(resp)
    # 막히면 요청마다 같은 응답이 온다. 자세한 내용은 종류별로 한 번만 찍는다.
    kind = (lines[0], lines[-2])
    _seen[kind] = _seen.get(kind, 0) + 1
    now = f"{datetime.now(KST):%H:%M:%S}"
    if _seen[kind] == 1:
        print(f"  ⚠️ [KRX 응답] {now} JSON 이 아님 — " + "\n      ".join(lines),
              file=sys.stderr, flush=True)
    else:
        print(f"  ⚠️ [KRX 응답] {now} 같은 응답 {_seen[kind]}번째 — {lines[0]}", file=sys.stderr, flush=True)


def log_bad_responses():
    """requests 의 json() 이 실패하면 KRX 응답을 요약해 찍고, 예외는 그대로 다시 낸다."""
    import requests

    original = requests.Response.json
    if getattr(original, "logs_krx", False):
        return

    def json(self, **kwargs):
        try:
            return original(self, **kwargs)
        except ValueError:
            try:
                _report(self)
            except Exception as e:
                print(f"  ⚠️ [KRX 응답] 요약 실패: {type(e).__name__}", file=sys.stderr)
            raise

    json.logs_krx = True
    requests.Response.json = json


def relogin():
    try:
        from pykrx.website.comm import auth

        session = auth.build_krx_session(os.environ.get("KRX_ID"), os.environ.get("KRX_PW"))
        if session:
            auth.set_auth_session(session)
            return True
    except Exception as e:
        print(f"  ⚠️ KRX 재로그인 실패: {type(e).__name__}", file=sys.stderr)
    return False
