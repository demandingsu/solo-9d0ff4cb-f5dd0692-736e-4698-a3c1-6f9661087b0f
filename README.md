# 活字排印工坊 · FastAPI 排印服务

用有限的活字印完一批页的排产 / 还字服务。FastAPI + SQLite，按 **(字形, 字号)** 计数散字与每页用字表，
支持**对样页**延迟拆版、DFS 排产求解、开排闸门、完工实收登记与幂等入账。

## 业务规则（与需求逐条对应）

1. 一批最多 **14 页**，每页一张用字表（`字形 + 字号 → 数量`）；部分页可指定 `pair_code` 构成**对样页**（自动双向成对）。
2. 散字池 `loose_type` 是工坊全部可动用活字；开排某页必须**一次性发齐**该页用字（按用字表全额扣减）。
3. 每页印完报完工后本可拆版还字；**有对样页的必须等两页都印完**，两版才在同一轮一起拆、一起按实收字数还入散字。
4. `GET /api/batches/{id}/plan`：在当前局面（空台时即种子散字）上模拟“发字 → 印完 → 按规则还字”，
   用带回溯 + 记忆化的 DFS 排出能印完余页的顺序；无解时返回中文原因、缺口明细与贪心卡点。
5. `POST /api/batches/{id}/dispatch` 是**开排闸门**：必须
   - 本批**工位空闲**（没有 `dispatched` 未报完工的页）；
   - 所选页仍待排；
   - **所选页打头**存在能印完余页的顺序。
   全部满足才扣散字、置“已发字开排”；否则返回 `409 head_cannot_finish`，**事务回滚，散字照旧、页面状态不变**。
6. `POST /api/batches/{id}/complete`：报完工，登记本轮各页**实收字数**（可与用字表不同，允许损耗为 0）。
   - 同一页重复上报只入账一次（`page_actuals.page_id`、`return_records.page_id` 双唯一约束 + 状态机 + 重复流水）；
   - 对样未齐的页，实收先暂存，待伙伴报完工的那一轮一并入账；
   - **同拆报工**：对样页报完工的**同一请求**里可一并点报留版页实收（两版先后顺序不限）——
     填了以本次为准（填 0 计零），没填沿用先前登记的数；两版一起入账。
     留版页的对样页不在同一请求完工时，重报仍标 `already_reported_waiting_pair` 重复；
   - 同一请求中任一上报非法（如夹带未开排页），整单回滚：各页状态、散字与已登记实收保持不变；
   - **实报即使让余页变得无解也照收**（200），之后 `plan` 自动按真实散字（实数）重新试排。
7. 每次散字变动都写 `loose_ledger`（seed / issue / return / adjust），可用 `/api/batches/{id}/ledger` 核对。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 打开交互文档：
open http://localhost:8000/docs
```

- 服务监听 `8000`，SQLite 数据在容器内 `/data/printing.db`，由命名卷 `printing-data` 持久化。
- 首次启动自动写入演示批次 `demo-qianziwen`（《千字文》10 页，含 P03↔P04、P07↔P08 两对样页，50 种字形字号散字）。
- 健康检查：`curl http://localhost:8000/health`。
- 想恢复初始演示数据：`curl -X POST http://localhost:8000/api/admin/reset-demo`。

## 本地直接运行（无需 Docker）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# 可选：安装测试依赖
.venv/bin/pip install -r requirements-dev.txt

export PRINTING_DB=$PWD/data/printing.db   # 不设则默认 ./data/printing.db
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

然后访问 <http://localhost:8000/docs>（根路径 `/` 会跳转 `/docs`）。

## /docs 演示路径（建议顺序）

1. `GET /health` —— 服务与批次数。
2. `GET /api/batches/demo-qianziwen` —— 看 10 页、用字表、对样关系与状态。
3. `GET /api/batches/demo-qianziwen/plan` —— 得到顺序
   `P03 → P04 → P07 → P08 → P05 → P06 → P09 → P10 → P01 → P02`，
   每步含 `issued`（发字）、`released`（本步还字）、`released_codes`（同拆的版）、`pool_after`。
4. 按 `order` 逐页：
   - `POST /api/batches/demo-qianziwen/dispatch`，body `{"page_id": "<步骤里的 page_id>"}`；
   - `POST /api/batches/demo-qianziwen/complete`，body
     `{"reports": [{"page_id": "<同一 page_id>", "actual": <该页 usage 原样复制>}]}`。
   - 打印 P03 完工后看响应 `waiting_pair`（P03 留版不还字）；打印 P04 完工时 `posted` 一次含 P03、P04 两版。
   - **同拆报工**：P03 留版后，开排 P04，然后一次 `complete` 的 `reports` 里同时放
     `{"page_id": "<P03>", "actual": <P03 实收>}` 和 `{"page_id": "<P04>", "actual": <P04 实收>}`
     （先后顺序不限）——P03 按本次实收入账（`accepted` 中 `same_split: true`），不再被误判重复按估数还字；
     P03 的 `actual` 留空则沿用先前登记数。
5. 再对任意已入账页发一次 `complete`（可故意填 `count: 999`）——响应 `duplicates` 标记 `already_returned`，
   `GET /api/batches/demo-qianziwen/returns` 仍是 10 条，散字不变。
6. 损耗 → 无解 → 按实数重排：
   - `POST /api/admin/reset-demo` 重来；
   - 自建小批次（或用 `scripts/selftest.py` 第 6 节的报文）：某单页需 `丙(16)×3`，库存 `丙(16)=5`；
     开排该页后报实收 `丙×1`，散字变 3；
   - `GET .../plan` 返回 `feasible:false` 与中文缺口；完工上报本身始终 200；
   - `POST /api/loose/adjust` 补 `丙 +2` 后再 `plan` 即恢复可行。

也可以直接跑自动化自测（对已启动的服务发真实 HTTP）：

```bash
python3 scripts/selftest.py http://127.0.0.1:8000
```

## 主要 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/loose` | 当前散字清单 |
| POST | `/api/loose/adjust` | 补字 / 扣减（`[{char,size,delta}]`，记账本） |
| GET | `/api/batches` | 批次列表 |
| POST | `/api/batches` | 建批（`pages` 1–14；`pair_code` 指定对样） |
| GET | `/api/batches/{id}` | 批次详情（页状态 + 用字表 + 实收） |
| GET/POST | `/api/batches/{id}/plan` | 求顺序；`first_page_id` 可强制打头（只读） |
| POST | `/api/batches/{id}/dispatch` | 开排闸门 + 发齐用字 |
| POST | `/api/batches/{id}/complete` | 报完工 / 登记实收 / 拆版入账（幂等） |
| GET | `/api/batches/{id}/returns` | 每页还字入账记录 |
| GET | `/api/batches/{id}/ledger` | 散字变动账本 |
| POST | `/api/admin/reset-demo` | 重建演示种子 |

错误响应统一为 `{"error": {"code", "message", "details"}}`，常见码：
`batch_not_found`(404)、`page_not_found`(404)、`station_busy`(409)、
`head_cannot_finish`(409)、`not_dispatched`(409)、`loose_insufficient`(409)、
`pair_not_found/pair_conflict/duplicate_page_code/too_many_pages`(400)、
请求体校验失败 422（含超过 14 页）。

## 测试

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -v
```

- `tests/test_solver.py`：求解器纯逻辑（对样峰值、强制打头陷阱、14 页无解性能、资源不足）。
- `tests/test_api_flow.py`：17 个端到端用例，覆盖幸福路径守恒、幂等、闸门陷阱、实报无解照收、
  工位占用、14 页上限、对样同拆、**同拆报工（留版实收以本次为准/顺序无关/空表沿用登记/填 0 计零/失败整单回滚/对样未同报仍重复）**、404/409、重置等。
- `scripts/selftest.py`：144 项真实 HTTP 断言（标准库实现，可对 Docker 起来的服务直接跑）。

## 目录结构

```
app/
  solver.py    # 资源向量 + 对样延迟还字模拟 + DFS/记忆化 + 诊断
  database.py  # SQLite schema、连接、散字与账本操作
  schemas.py   # Pydantic 请求/响应模型
  service.py   # 业务规则与事务（建批/规划/开排/完工/重置）
  seed.py      # 《千字文》演示种子
  main.py      # FastAPI 路由、异常处理、启动播种
tests/         # pytest 套件（23 用例）
scripts/selftest.py  # 对运行中服务的 144 项 HTTP 自测
Dockerfile / docker-compose.yml / requirements*.txt
```

## 设计说明与边界

- 求解器在 `n ≤ 14` 下使用“状态键含剩余页集合 + 资源池 + 在版向量”的记忆化 DFS；
  启发式排序（能立刻拆对样版优先、资源最紧优先）保证演示数据与构造的难例都秒级返回。
- 规划中的未来还字按用字表（预计）；已经报完工但因对样留版的页按登记实收；已入账实收直接体现在散字池。
- 服务为单工坊单机演示形态：每请求一个 SQLite 连接，写操作使用 `BEGIN IMMEDIATE` 事务；
  工位串行开排（同一批次同时至多一页 `dispatched`），与“工位空闲才发下一页”的规则一致。
