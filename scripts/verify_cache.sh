#!/usr/bin/env bash
# 优化项端到端实测（真实 HTTP，配合 uvicorn / docker compose 启动的服务）：
#   A. 建议之外的试合：不在配盖建议里、但能保住原最多套数的对照常登记；
#   B. 连续成套的整批求解次数：查询与试合共用整批结果，成套后用余件残量结果；
#   C. 补录（不涨版本）/试不合入账后，查询与试合判定立即反映新的可配关系。
#
# 求解次数通过进程内计数核对（app/solver.py 的 get_counters），
# 由只读运维端点 GET /metrics/solver-stats 暴露，不改变任何业务数据。
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
BATCH="e2e-$(date +%H%M%S)"
j() { python3 -m json.tool; }
post() { curl -sS -X POST "$BASE_URL$1" -H 'Content-Type: application/json' -d "$2"; }
get() { curl -sS "$BASE_URL$1"; }
stats() { get "/metrics/solver-stats" | python3 -c 'import sys,json;print(json.load(sys.stdin))'; }

echo "== 建批 + 录入：B1(8~9) B2(8~8.2) B3(8.8~9.2)；L1=8.1 L2=8.9 L3=8.15 L4=8.95 =="
post "/batches" "{\"batch_no\":\"$BATCH\",\"note\":\"优化实测批\"}" >/dev/null
for b in 'B1 8.0 9.0' 'B2 8.0 8.2' 'B3 8.8 9.2'; do
  set -- $b
  post "/batches/$BATCH/bodies" \
    "{\"piece_no\":\"$1\",\"min_caliber\":$2,\"max_caliber\":$3}" >/dev/null
done
for l in 'L1 8.1' 'L2 8.9' 'L3 8.15' 'L4 8.95'; do
  set -- $l
  post "/batches/$BATCH/lids" "{\"piece_no\":\"$1\",\"caliber\":$2}" >/dev/null
done

echo
echo "== A. 配盖查询（整批求解 1 次）=="
get "/batches/$BATCH/matching" | j
echo "-- 计数：$(stats)"

echo
echo "== A. 登记建议之外的 B1-L3（Kuhn 建议里 B1 拿 L1），应 200 成套且套数口径 3->3 =="
post "/batches/$BATCH/attempts" \
  '{"body_piece_no":"B1","lid_piece_no":"L3","fit_ok":true}' | j
echo "-- 计数（期望 full 不增、residual +1）：$(stats)"

echo
echo "== B. 再查建议：命中成套后发布的余件缓存，不产生新求解，余件最多 2 套 =="
get "/batches/$BATCH/matching" | j
echo "-- 计数（期望 full 仍为 1）：$(stats)"

echo
echo "== B. 连续登记 B2-L1、B3-L2，最后余件 0 套；全程整批求解始终 1 次 =="
post "/batches/$BATCH/attempts" \
  '{"body_piece_no":"B2","lid_piece_no":"L1","fit_ok":true}' | j
post "/batches/$BATCH/attempts" \
  '{"body_piece_no":"B3","lid_piece_no":"L2","fit_ok":true}' | j
get "/batches/$BATCH/matching" | j
echo "-- 计数（期望 full=1，residual=3）：$(stats)"

echo
echo "== B. 回执/流水套数口径核对（应依次 3/3、2/2、1/1）=="
get "/batches/$BATCH/attempts" | python3 -c '
import sys, json
for a in json.load(sys.stdin):
    print(a["outcome"], a["body_piece_no"], a["lid_piece_no"],
          "before=", a["max_sets_before"], "if_done=", a["max_sets_if_done"])'

echo
echo "== C. 补录新批次：先 BX/LY 一套；补录不合口径盖 LZ（版本不涨）后判定不变 =="
B2="e2e-sup-$(date +%H%M%S)"
post "/batches" "{\"batch_no\":\"$B2\"}" >/dev/null
post "/batches/$B2/bodies" '{"piece_no":"BX","min_caliber":8.0,"max_caliber":9.0}' >/dev/null
post "/batches/$B2/lids" '{"piece_no":"LY","caliber":8.1}' >/dev/null
get "/batches/$B2/matching" | j
post "/batches/$B2/lids" '{"piece_no":"LZ","caliber":12.0}' >/dev/null
echo "补录后 state_version（期望仍为 1）：$(get "/batches/$B2" | python3 -c 'import sys,json;print(json.load(sys.stdin)["state_version"])')"
get "/batches/$B2/matching" | j
echo "-- 计数（补录触发失效，full 增加，最多套数仍为 1）：$(stats)"

echo
echo "== C. 试不合入账后同对再试合 -> PAIR_EXCLUDED；查询排除数 +1 =="
post "/batches/$B2/attempts" \
  '{"body_piece_no":"BX","lid_piece_no":"LY","fit_ok":false}' | j
get "/batches/$B2/exclusions" | j
post "/batches/$B2/attempts" \
  '{"body_piece_no":"BX","lid_piece_no":"LY","fit_ok":true}' | j || true

echo
echo "实测批次: $BATCH / $B2"
