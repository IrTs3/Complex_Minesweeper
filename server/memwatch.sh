#!/bin/bash
# memwatch.sh — cmsdist 内存水位看门（2026-12-21）：cgroup 内存超过 650M 才重启，否则跳过。
# 背景：每次领单都整份序列化+重写 state.json，glibc 攥着释放的碎片不还，RSS 只涨不跌；
# MemoryHigh=700M 顶满后会回收抖动到 /ping 卡死（12-21 16:06 实弹 DOWN）。
# 固定班次重启会白亏进行中任务的算力（舰队 24h 无低谷），所以按水位触发。
# unit 里已配 MALLOC_ARENA_MAX=2 + MALLOC_TRIM_THRESHOLD_=16M 让 glibc 主动归还内存；
# 理想情况是 trim 生效后永远到不了 650M，本脚本成为纯观察哨。
set -u
CG=/sys/fs/cgroup/system.slice/cmsdist.service/memory.current
LIMIT_KB=$((650 * 1024))
cur=$(cat "$CG" 2>/dev/null) || { echo "SKIP: 读不到 cgroup 内存（cmsdist 没在跑？）"; exit 0; }
cur_kb=$((cur / 1024))
if [ "$cur_kb" -gt "$LIMIT_KB" ]; then
    echo "WATERMARK HIT: cgroup 内存 ${cur_kb}KB > ${LIMIT_KB}KB，重启 cmsdist 释放碎片（进行中任务等 lease 过期回队重做）"
    if ! systemctl restart cmsdist.service; then
        echo "RESTART FAILED: cmsdist 重启命令失败，内存 ${cur_kb}KB 仍高，下一班重试"
        exit 1
    fi
    sleep 5
    new=$(cat "$CG" 2>/dev/null || echo 0)
    echo "重启后 cgroup 内存 $((new / 1024))KB"
else
    echo "SKIP: cgroup 内存 ${cur_kb}KB 未超 ${LIMIT_KB}KB 水位，不重启"
fi
