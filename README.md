# 冷库探头入仓 / 核查 / 供数 API

冷库探头试用新固件后又退回旧版，日志没有记录两次固件切换的位置。本服务用
FastAPI + SQLite 实现入仓、核查和版本化供数：

- 每批固定同一探头，最多 200 条原始记录；每条含唯一采样号和整数温度码，入仓后按采样号排序。
- 只有**中间一段连续且非空**的记录使用新固件 0.01 ℃ 分辨率，其余（含首尾）使用旧固件 0.1 ℃。
- 切换位置未知，因此把所有“严格位于中间、连续、非空”的区段都当作候选试运行区段。
- 质检员携带**所见核查版号**，为单笔采样补录/更正现场测得的摄氏温度**闭区间**。
- 候选区段通过全部核查才算符合核查；某采样在所有符合核查的区段下换算温度都相同，才供下游，否则列入待核。
- 没有任何符合核查的区段时，整批停供并返回核查冲突。
- **错单回查**：给定批次、核查单号（`check_id`）和指定采样号，从错单入库版到它被首次更正前
  （未更正则到本次快照版），逐版对照“实际供数”与“假设错单从未提交（错单采样沿用上一张核查单）”
  的供数，只列出有差异的版号和两边温度；未供一侧为 `null`。

## 换算与核查规则

- 温度码 `code` 的换算：
  - 位于试运行区段内：`℃ = code × 0.01`
  - 位于区段外（含首尾）：`℃ = code × 0.1`
- 候选区段为排序后位置 `[start, end)`（半开区间），要求 `1 ≤ start < end ≤ n-1`，
  即不得包含首条或尾条记录。
- 一笔核查是某个采样号的闭区间 `[low_c, high_c]`；候选区段内该采样的换算温度落在区间内，
  这笔核查才通过。区段必须通过当前版的**全部**核查。
- 对每个采样，取所有通过区段下的换算温度集合：
  - 集合只有一个值 → `available`，输出该摄氏温度；
  - 集合有多个值 → `pending`（原因 `inconsistent_conversion`）；
  - 没有通过区段 → `pending`（原因 `no_segment_passed`），且整批返回 409 核查冲突。
- 同一采样的多次核查以最新版为准（旧版区间被更正取代）。
- 内部所有比较用整数百分之一度（centi-degree）和 `Decimal`，避免浮点误差。

## 版本与并发

- 每批核查版号从 0 开始，每成功写入一笔核查 +1。
- 写核查必须带 `seen_version` 且等于当前版，否则返回 `409 stale_version`，不产生新版。
- 写入失败时事务回滚，核查与供数都保留原版（测试中以注入故障验证）。
- SQLite 写事务使用 `BEGIN IMMEDIATE` 串行化，避免并发下的版号竞争。
- 全量取数返回当前核查版版号、可用采样（含摄氏温度）和待核名单。
- 带 `since_version` 时，增量返回相对该版的 `added` / `changed` / `withdrawn`，并附当前版号；
  引用不存在的版号返回 409。

## 启动（Docker Compose）

```bash
docker compose up --build
# 服务监听 http://localhost:8000，SQLite 数据存于命名卷 cold-store-data
# 交互式文档: http://localhost:8000/docs
```

本地（无 Docker 时）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/batches` | 入仓一批原始记录（≤200 条，采样号唯一） |
| `GET` | `/api/batches` | 批次列表 |
| `GET` | `/api/batches/{batch_id}` | 批次元数据与排序后的记录 |
| `POST` | `/api/batches/{batch_id}/checks` | 补录/更正单笔采样的闭区间核查（乐观锁） |
| `GET` | `/api/batches/{batch_id}/supply` | 全量供数；带 `?since_version=N` 为增量 |
| `GET`/`POST` | `/api/batches/{batch_id}/trace` | 错单影响回查（`check_id` + `sample_id`） |
| `GET` | `/api/batches/{batch_id}/checks/{check_id}/trace?sample_id=N` | 同上，核查单号在路径中 |
| `GET` | `/healthz` | 健康检查 |

### 可直接试的请求

```bash
# 1) 入仓（乱序提交，服务按采样号排序存储）
curl -sS -X POST http://localhost:8000/api/batches \
  -H 'Content-Type: application/json' -d '{
    "batch_id":"batch-001","probe_id":"probe-7",
    "records":[
      {"sample_id":5,"temp_code":50},
      {"sample_id":1,"temp_code":10},
      {"sample_id":3,"temp_code":30},
      {"sample_id":2,"temp_code":25},
      {"sample_id":4,"temp_code":40}
    ]}'

# 2) 尚无核查时取数：全部待核，版本 0
curl -sS http://localhost:8000/api/batches/batch-001/supply

# 3) 首笔核查（seen_version=0）：采样 2 现场测得 0.20~0.30 ℃
curl -sS -X POST http://localhost:8000/api/batches/batch-001/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"0.20","high_c":"0.30","seen_version":0}'

# 4) 全量取数：返回当前版号、可用采样（温度）与待核名单
curl -sS http://localhost:8000/api/batches/batch-001/supply

# 5) 过期版号更正 -> 409，版号不变
curl -sS -X POST http://localhost:8000/api/batches/batch-001/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":3,"low_c":"0.10","high_c":"0.50","seen_version":0}'

# 6) 基于最新版补录第二笔核查
curl -sS -X POST http://localhost:8000/api/batches/batch-001/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":3,"low_c":"0.25","high_c":"0.35","seen_version":1}'

# 7) 增量取数（相对版 1 的新增/改值/撤回，附当前版号）
curl -sS "http://localhost:8000/api/batches/batch-001/supply?since_version=1"

# 8) 写入不可能满足的区间 -> 整批停供，供数返回 409 check_conflict
curl -sS -X POST http://localhost:8000/api/batches/batch-001/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"9.00","high_c":"9.50","seen_version":2}'
curl -sS -i http://localhost:8000/api/batches/batch-001/supply
```

也可以一键跑冒烟脚本：

```bash
BASE=http://localhost:8000 bash scripts/smoke.sh
```

### 典型结果说明（5 条记录，码值 10/25/30/40/50）

首笔核查要求采样 2 在 `0.20~0.30 ℃`：

- 通过区段为 `[1,2) [1,3) [1,4)`（采样 2 在这些区段内按 0.01 ℃ 换算为 0.25 ℃）。
- 采样 1、5 是首尾，任何候选区段都不含它们，恒为 1.0 ℃ / 5.0 ℃ → 可用。
- 采样 2 在所有通过区段下都是 0.25 ℃ → 可用。
- 采样 3、4 在部分通过区段内（0.01 分辨率）、部分在外（0.1 分辨率），换算值不一致 → 待核。

## 错单影响回查（trace）

质检判定某张现场测温单有误后，用回查查清**指定采样**的供数温度在哪些供数（核查）版受到影响。

### 接口

```
GET  /api/batches/{batch_id}/trace?check_id={核查单号}&sample_id={采样号}
POST /api/batches/{batch_id}/trace        # JSON: {"check_id":..,"sample_id":..}
GET  /api/batches/{batch_id}/checks/{check_id}/trace?sample_id={采样号}
```

（另有 `/traceback`、`/retro`、`/impact`、`/affected-versions` 路径别名；GET 也接受
`check_order_id` / `check_sheet_id` 作为核查单号参数名。）

### 判定规则

- **查询区间**：从错单自身的入库版 `start_version` 起，到该单对应采样被**之后第一张核查单
  更正**的前一版（`correction_version - 1`，响应里为 `end_version`）；一直未更正，就查到
  本次请求钉住的核查版上限 `upper_version`。
- **反事实供数**：假设错单从未提交——错单采样回退到它的上一张核查单（若存在；不存在则该
  采样无核查），其余核查（含其他采样与后续版本）一律按原版号生效，版本号不重排。
- **逐版对照**：只输出实际温度 `actual_temperature_c` 与假设温度 `assumed_temperature_c`
  不相等的版本；`hypothetical_temperature_c` 是假设温度的同义词。
- **未供填 `null`**：采样 `pending`（换算不一致）、`no_segment_passed`、整批核查冲突停供，
  或反事实下该版尚无任何核查，两侧温度都为 `null`；两边都未供（`null == null`）不算差异，
  不列出版号。
- **归属校验**：批次不存在返回 404；核查单号不属于该批（含他批单号）或采样号不属于该批，
  均返回 `404` 且不做任何改动。
- **快照上限 / 并发**：请求先取 `upper_version = MAX(version)`，随后只读 `version <=
  upper_version` 的核查流水。回查期间他人可继续提交核查，新版本号更高，被条件直接排除，
  不会混入本次结果；响应明确给出 `upper_version`。回查是只读操作，不写核查、不改供数。
- **上万版的性能**：核查流水每批只读一次（两条 SQL：取版号 + 取 `version <= upper` 的全部
  核查），不逐版重读流水；也不逐版重算整批供数。对目标采样，只需在每版的“最新核查约束”
  上用一次 O(n) 扫描判断是否存在把目标包含在内 / 排除在外的通过区段（n ≤ 200），整体
  O(V·n + 流水读取)。万版实测回查计算约 0.2 s（见测试中的万版用例）。

### 可直接试的回查请求

下面这段自建一个 `trace-demo` 批次：v1 是采样 2 的上一张核查单 `2.40~2.60 ℃`，v2 是
**错单** `0.20~0.30 ℃`（`check_id` 取建单响应里的实际值，全新数据卷下依次为 1/2/3），
v3 把它更正回 `2.40~2.60 ℃`：

```bash
B=trace-demo
curl -sS -X POST http://localhost:8000/api/batches -H 'Content-Type: application/json' -d '{
  "batch_id":"'$B'","probe_id":"probe-7",
  "records":[
    {"sample_id":5,"temp_code":50},{"sample_id":1,"temp_code":10},
    {"sample_id":3,"temp_code":30},{"sample_id":2,"temp_code":25},
    {"sample_id":4,"temp_code":40}
  ]}'

curl -sS -X POST http://localhost:8000/api/batches/$B/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"2.40","high_c":"2.60","seen_version":0}'
curl -sS -X POST http://localhost:8000/api/batches/$B/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"0.20","high_c":"0.30","seen_version":1}'   # 错单 check_id=2
curl -sS -X POST http://localhost:8000/api/batches/$B/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"2.40","high_c":"2.60","seen_version":2}'   # 更正版 v3

# 回查：错单 check_id=2 对采样 2 的影响
curl -sS "http://localhost:8000/api/batches/$B/trace?check_id=2&sample_id=2"
# 等价写法
curl -sS -X POST http://localhost:8000/api/batches/$B/trace \
  -H 'Content-Type: application/json' -d '{"check_id":2,"sample_id":2}'
curl -sS "http://localhost:8000/api/batches/$B/checks/2/trace?sample_id=2"
```

预期响应（只在 v2 有差异：实际按错单约束供 `0.25 ℃`，假设错单不存在则沿用上一张供
`2.5 ℃`；v3 已更正，不查）。下面只列关键字段；完整响应还带 `from_version` /
`to_version` 以及 `version` / `snapshot_version` / `version_upper_bound`（均等于
`upper_version`）等别名，`affected_versions` 是与 `differences` 同内容的对象列表：

```json
{
  "batch_id": "trace-demo",
  "check_id": 2,
  "sample_id": 2,
  "wrong_sample_id": 2,
  "start_version": 2,
  "correction_version": 3,
  "end_version": 2,
  "upper_version": 3,
  "difference_count": 1,
  "differences": [
    {
      "version": 2,
      "sample_id": 2,
      "actual_temperature_c": 0.25,
      "assumed_temperature_c": 2.5,
      "hypothetical_temperature_c": 2.5
    }
  ],
  "affected_version_numbers": [2]
}
```

未供为 `null` 的例子：若错单是该批第一张核查单且一直未更正，回查其采样时，假设侧回退到
“无核查”状态（未供），v1、v2 实际供 `0.25 ℃` 而假设侧均为 `null`，两版都会列出；若某版
两边都未供（例如实际整批停供、假设下仍 pending），则该版不列出。一键脚本
`BASE=http://localhost:8000 bash scripts/smoke.sh` 末尾也包含回查请求。

## 测试

```bash
pip install -r requirements.txt pytest httpx
pytest -q
```

覆盖：候选区段枚举、分辨率换算、一致性判定、冲突停供、同采样更正取代、
版号增量差异（新增/改值/撤回）、过期版号拒绝、写入失败回滚、200/201 条边界与输入校验；
回查覆盖归属拒绝、上一张核查单回退、双边温度翻转、`null` 未供（无核查 / pending / 停供）、
更正截断、快照版号不混入新提交、只读不改数据、GET/POST/嵌套/别名路由，以及
“快速算法 vs 逐版 `evaluate_batch` 暴力重算”的随机等价性测试和 10000 版常量查询/耗时测试。

## 目录

```
app/
  main.py        FastAPI 路由与事务（含 /trace 回查路由）
  services.py    纯领域逻辑（候选区段、核查判定、快照、差异）
  traceback.py   回查领域引擎（反事实逐版对照，O(V·n)，万版不重读流水）
  db.py          SQLite 连接、建表、仓储函数
  models.py      Pydantic 模型（含 TraceQueryIn/TraceResponse）
tests/           pytest 套件（33 个用例：原 17 + 回查 16）
scripts/smoke.sh  端到端冒烟脚本（末尾含回查）
Dockerfile / docker-compose.yml
```
