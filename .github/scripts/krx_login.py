"""KRX 로그인 관리.

pykrx 는 import 할 때 로그인한다. KRX 는 같은 계정으로 다시 로그인하면 앞 세션을 끊으므로
(실적 워크플로가 같은 계정을 쓴다), 조회가 빈 값으로 돌아오면 새로 로그인해서 다시 받는다.
"""

import os
import sys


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
