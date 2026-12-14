#!/usr/bin/env bash
# 바뀐 데이터 파일을 커밋하고 push 한다. 다른 워크플로가 먼저 push 했으면 rebase 후 다시 시도한다.
# 사용법: commit_push.sh "커밋 메시지" 파일...
set -euo pipefail

message="$1"
shift

git config --local user.email "github-actions[bot]@users.noreply.github.com"
git config --local user.name "github-actions[bot]"

for file in "$@"; do
  if [ -e "$file" ]; then git add -- "$file"; fi
done
if git diff --staged --quiet; then
  echo "변경사항 없음 - skip"
  exit 0
fi
git commit -m "$message"

for i in 1 2 3 4 5; do
  if git pull --rebase origin main && git push; then
    echo "✅ 갱신 완료"
    exit 0
  fi
  git rebase --abort 2>/dev/null || true
  echo "Push 실패, 재시도 $i/5"
  sleep 5
done
echo "::error::push 5회 실패 — 데이터가 저장소에 올라가지 않음"
exit 1
