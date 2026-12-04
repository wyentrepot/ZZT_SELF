#!/bin/bash
# simcon 反复 open→写→close 的 EIO 复现/回归脚本（2026-12-04）
#   用法：/tmp/repro_simcon_eio.sh [轮数，默认 200]
#   每轮：wb simcon step（内部 open→发一帧 10H-F2→close），只读查询，不动档案/固件
WB=/home/02-skill-fc/skills/shared/hardware-in-the-loop/wb-base/scripts/wb.py
N=${1:-200}
fail=0; first=""
t0=$(date +%s)
for i in $(seq 1 $N); do
  out=$(timeout 30 python3 "$WB" simcon step --send '10 F2 {}' --mapping simcon \
        --expect-afn 10 --expect-fn F2 --expect-timeout 5 2>&1)
  if echo "$out" | grep -qE "Input/output error|Errno 5|无法解析串口映射|通道假死"; then
    fail=$((fail+1))
    [ -z "$first" ] && first="$i: $(echo "$out" | tail -1 | cut -c1-140)"
  fi
  [ $((i % 50)) -eq 0 ] && echo "  第 $i 轮，失败 $fail"
done
echo "=== $N 轮，失败 $fail 次，耗时 $(( $(date +%s) - t0 ))s ==="
[ -n "$first" ] && echo "首次失败：$first"
exit $([ $fail -eq 0 ] && echo 0 || echo 1)
