#!/usr/bin/env bash
# 把 latest 指到「main 上最新、而且 api 與 web 都已發佈」的那一版。
#
# 兩個 commit 接連進 main 時，兩個 build 同時跑，舊的可能比較晚完成；直接把自己貼成
# latest 會蓋掉新版（2026-12-29 發生過，樹莓派停在舊版）。重跑舊的 build 也一樣。
#
# 前提：每個 build 都先貼自己的 <sha> 標籤，才來跑這支。貼完 latest 會再查一次，
# 所以兩個 build 同時跑到這裡，最後也會停在較新的那一版。
#
# 不用 concurrency 排隊：同一組只留一個等待中的 job，後到的舊 build 會把新的取消掉。
#
# 需要：REGISTRY、GITHUB_SHA、有完整歷史的 checkout、已登入的 docker。
# 要退回舊版請 revert，重跑舊的 build 不會退版。
set -euo pipefail

IMAGES=(agenda-management-api agenda-management-web)

published() {
  local i
  for i in "${IMAGES[@]}"; do
    docker buildx imagetools inspect "$REGISTRY/$i:$1" >/dev/null 2>&1 || return 1
  done
}

newest() {
  local c
  git fetch --quiet origin main
  for c in $(git rev-list --first-parent "$GITHUB_SHA..origin/main"); do
    if published "$c"; then echo "$c"; return; fi
  done
  echo "$GITHUB_SHA"
}

tagged=""
for _ in 1 2 3 4 5; do
  target=$(newest)
  if [[ "$target" == "$tagged" ]]; then
    echo "latest = $tagged"
    exit 0
  fi
  [[ "$target" == "$GITHUB_SHA" ]] || echo "main 上已有較新的版本 $target，latest 用那一版"
  for i in "${IMAGES[@]}"; do
    docker buildx imagetools create -t "$REGISTRY/$i:latest" "$REGISTRY/$i:$target"
  done
  tagged=$target
done
echo "latest 一直有更新的版本出現，停在 $tagged" >&2
exit 1
