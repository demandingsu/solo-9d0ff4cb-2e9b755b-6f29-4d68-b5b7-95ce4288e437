# 陶壶配盖 API（FastAPI + SQLite）

师傅烧制陶壶后，需要给每个壶身（壶体）配一个口径合适的盖。本服务按**批次**
保存壶身与盖的件号、口径，自动计算余件最多能配多少套，并登记师傅的试配结果。

## 业务规则

1. **录入**：每个壶身登记可接受的盖口径范围 `[min_caliber, max_caliber]`；
   每个盖登记实测口径 `caliber`，件号批次内唯一。
2. **配盖查询**：壶身与盖构成二分图，盖口径落在壶身接受范围内就连边；
   用 **Kuhn 增广路算法求二分图最大匹配**，得到余件能配出的**最多套数**
   和一种达到该套数的配对（`GET /batches/{batch_no}/matching`）。
3. **试配登记**（师傅任选一对尚未成套、口径相合且未被排除的壶身和盖）：
   - **试不合 `fit_ok=false`**：排除这一对（写入 `exclusions`），
     两件仍为余件，可各自另配；
   - **试合 `fit_ok=true`**：先锁定这一对，对剩余余件重新求最大匹配，
     **仅当 `1 + 剩余最大匹配 == 原最大套数`**（即该对属于某个最优匹配）
     才登记成套；否则拒绝，两件保持余件。该对**不必出现在配盖查询给出的
     那一种配对里**——只要换这对仍能保住原先的最多套数，就照常登记。
4. **拒绝与原记录保留**：已成套、已排除、口径不合、成套会降低最大套数等
   情况一律返回 `409` 并说明 `reason_code` 与中文原因；拒绝只写一条
   `rejected` 审计流水，**不改动任何壶身/盖状态、不递增状态版本**。
5. **旧单 / 并发回报**：所有判定都在写事务内基于**最新已入账状态**重新计算；
   请求可携带 `expected_version`，与当前 `state_version` 不一致时回执标记
   `version_stale=true`，但仍按最新状态决定接受或拒绝。写操作由进程锁 +
   SQLite `BEGIN IMMEDIATE` 写锁串行化。
6. **进程内整批求解复用**：同一服务进程内，每个批次在某个已入账状态下的
   整批 Kuhn 求解结果（余件邻接表、最多套数、最优配对）只算一次并缓存，
   配盖查询与试合登记共用这份结果：
   - 连续查询/试配命中缓存时不再整批求解；试合只对“锁定该对”后的余件图
     补一次**残量求解**，登记成功后直接把残量结果发布为新状态缓存，
     下一次查询或试配无须从头求解；
   - 试合被拒绝不改变状态，缓存保持有效；试不合排除、补录壶身/盖会令缓存
     失效（补录即使不递增 `state_version` 也失效，状态指纹含各类件数兜底）；
   - 缓存以库文件 + 批次 id 为键并带状态指纹，另一连接/进程改库后指纹不符
     会自动重新求解，不会复用过期结果。计数见 `GET /metrics/solver-stats`。

## 启动

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开演示页
open http://localhost:8000/docs   # Linux: xdg-open http://localhost:8000/docs
```

SQLite 数据保存在命名卷 `teapot-data`（容器内 `/data/teapot.db`）。

### 本地直接运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
TEAPOT_DB=data/teapot.db uvicorn app.main:app --reload
```

## /docs 演示流程

Swagger UI（`/docs`）可直接调用全部接口，或运行脚本：

```bash
bash scripts/demo.sh           # 建批、录入、查询、试合/试不合全流程
bash scripts/verify_cache.sh   # 优化实测：建议外试合、连续成套求解次数、补录/试不合后判定
```

`GET /metrics/solver-stats` 返回本进程累计的整批求解 `full`、残量求解
`residual`、缓存命中/未命中次数与缓存条目数，可在 `/docs` 或脚本中核对
“查询与试合共用整批求解结果”的优化效果（只读，不触碰业务数据）。

典型顺序：

| 步骤 | 接口 | 说明 |
| --- | --- | --- |
| 1 | `POST /batches` | 建批 |
| 2 | `POST /batches/{b}/bodies` | 录壶身（件号、口径范围） |
| 3 | `POST /batches/{b}/lids` | 录盖（件号、实测口径） |
| 4 | `GET /batches/{b}/matching` | 查最多套数与最优配对、当前版本 |
| 5 | `POST /batches/{b}/attempts` | 登记试合/试不合（可带 `expected_version`） |
| 6 | `GET /batches/{b}/attempts` | 回报流水（含拒绝记录与原因） |
| 7 | `GET /batches/{b}/exclusions` | 已排除配对清单 |

### 试配请求示例

```json
POST /batches/demo/attempts
{
  "body_piece_no": "B2",
  "lid_piece_no": "L1",
  "fit_ok": true,
  "expected_version": 3
}
```

拒绝响应示例（HTTP 409，`receipt` 为已入账的审计回执，原记录保持不变）：

```json
{
  "detail": "拒绝成套：锁定该对后最多只能配 2 套，少于当前余件最多套数 3 套……",
  "reason_code": "WOULD_REDUCE_MAX_SETS",
  "state_version": 2,
  "receipt": { "id": 2, "outcome": "rejected", "observed_version": 2, ... }
}
```

拒绝原因码：`BODY_ALREADY_MATCHED` / `LID_ALREADY_MATCHED` /
`CALIBER_MISMATCH` / `PAIR_EXCLUDED` / `WOULD_REDUCE_MAX_SETS` /
`PIECE_EXISTS` / `BATCH_EXISTS` / `INVALID_CALIBER_RANGE`。

## 数据模型（SQLite）

- `batches`：批次，含单调递增的 `state_version`（成套/排除成功才 +1）
- `bodies`：壶身（件号、最小/最大可接受口径）
- `lids`：盖（件号、实测口径）
- `exclusions`：试不合排除的壶身-盖对（唯一约束防重复）
- `matched_sets`：已登记成套（壶身、盖各有唯一约束，保证一件只能成套一次）
- `attempts`：全部试配回报流水，含 `outcome`、拒绝原因、新旧版本对照

进程内还有一份**不落库**的整批求解缓存（`app/solver.py`）：按
`(库文件, 批次 id)` 保存当前状态指纹下的余件邻接表、最大套数与最优配对，
服务重启即清空；它只是数据库状态的派生结果，任何时刻都可由库重建。

## 测试

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

- `tests/test_matching.py`：最大匹配、排除边、成套可行性判定等算法单测；
- `tests/test_api.py`：录入/查询、试合试不合规则、拒绝保留原记录、
  旧单版本标记、并发回报串行化、端到端全流程共 13 个 API 测试；
- `tests/test_solver_cache.py`：建议外试合照常登记、连续成套整批只求解一次、
  重复查询全命中缓存、补录（不涨版本）/试不合/库外改动后的失效与重算、
  多库缓存隔离共 8 个缓存专项测试。
