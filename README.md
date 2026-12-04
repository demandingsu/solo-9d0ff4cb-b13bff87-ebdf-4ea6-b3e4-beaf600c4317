# 公交联运清分服务（FastAPI + SQLite + Docker Compose）

公交联运试点的票款清分服务：车载机离线期间产生的旧刷卡可在恢复后补传，
服务按“每卡每天、60 分钟窗口成组、组票款取最高原价、按原价比例分款、
余分按余数/流水号补齐”的规则，按日期开账并把票款分到各运营方。

车载机对同一自然日可能用三种写法上报：`2026-12-03`（ISO 日历日期）、
`20261203`（紧凑写法）、`2026-W49-4`（ISO 周日历）。服务在入口校验并
**按自然日归一化**：三种写法指同一天时，流水一起分组清分、按日查全、
开同一张自然日账；原始写法仍保留在流水与旧账快照中。

所有金额一律以 **整数分** 存储与计算（无浮点误差）。

## 规则实现对照

| 需求 | 实现 |
| --- | --- |
| SQLite 保存流水号、卡号、日期、当天分钟、运营方、原价（正整数分） | `transactions` 表，`original_price INTEGER CHECK(>0)`，`minute_of_day 0..1439`；`tx_date` 保留上报原始写法，`day` 存归一化自然日 `YYYY-MM-DD` |
| 同一自然日三种日期写法等价 | `2026-12-03` / `20261203` / `2026-W49-4` 由 `app/dates.py` 归一到同一天；按日录入、查询、开账均按 `day` 口径，混写法一起分组清分、查全 |
| 批量录入 | `POST /api/transactions/batch`（每批 1–5000 笔） |
| 同号同值忽略 | 库内已存在或同批重复且原价相同 → 计 `ignored`，不新增 |
| 异值整批退回 | 同流水号原价不同（含库内冲突、同批冲突）→ `409 batch_conflict`，`BEGIN IMMEDIATE` 事务整体回滚，一条不落库 |
| 每卡每天按分钟、流水号排序 | 组内排序键 `(minute_of_day, 流水号自然序)`；流水号自然序兼容 `S-2 < S-10`、`1 < 10` |
| 从首笔起算不足 60 分钟归组，余下再开组 | 组首锚定窗口：`minute - group_start < 60` 入组；**恰好 60 分钟另开新组**（严格小于） |
| 组票款取最高原价 | `group_fare_cents = max(original_price)` |
| 按原价比例向下取整到分 | 整数除法 `divmod(fare * price, sum_price)`，`base_share_cents` |
| 余下的分按小数余数从大到小每笔补 1 分，平局按流水号 | 余数 = `(fare*price) mod sum_price`（同分母可直接比余数）；排序 `(-remainder, serial_natural_key)`，前 `leftover` 笔 `bonus_cents=1` |
| 按日期开账，一次确定所用流水 | `POST /api/bills {"tx_date":"YYYY-MM-DD"}`（也接受 `YYYYMMDD`、`YYYY-Www-D` 与别名 `{"date": ...}`）在一个事务内读取该自然日全部已录入流水，计算并**快照落库** |
| 账序按自然日连续、并发不重号 | 新账账期与账单号均用归一化日 `BYYYYMMDD-NNN`，序号从该自然日 `MAX(seq)+1` 续编；`BEGIN IMMEDIATE` 事务串行化，并发开账各拿一个号 |
| 旧库平滑升级 | 启动时自动迁移：旧表补 `day` 列并按历史写法回填；旧账单凭原号查到的汇总与各页明细保持原样（账期列保留旧写法），新账才用 `YYYY-MM-DD` |
| 返回账单号和各运营方应收合计 | 账单号 `BYYYYMMDD-NNN`（当日账序号）；`operator_totals` 为各运营方名下各笔 `share_cents` 之和 |
| 凭号按固定顺序分页取各笔所属组及分款 | `GET /api/bills/{bill_no}/items?page=&page_size=`，按固化的 `seq` 分页；每行含 `group_no`、`group_fare_cents`、`base/bonus/share_cents`、`fraction_rank` |
| 补传期间仍能续取原账明细 | 账单为不可变快照，补传只影响新账；旧账分页随时可续取，内容永不变化 |
| 重启后原样取全 | 全部账/组/明细在 SQLite 文件中，Compose 用命名卷 `clearing-data:/data` 持久化；重启/重建容器后哈希一致 |
| 新账纳入开账前已成功录入的流水 | 每次开账读取开账时刻当日**所有已提交**流水；补传后可再开 `B...-002` 新账 |
| Docker Compose 启动，/docs 试算 | `docker compose up -d --build` 后访问 `http://localhost:8000/docs` |

## 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 应用、路由、错误处理、/docs
│   ├── clearing.py    # 分组与分款核心算法（纯标准库、纯函数）
│   ├── dates.py       # 三种日期写法归一化（YYYY-MM-DD / YYYYMMDD / YYYY-Www-D）
│   ├── database.py    # SQLite 连接、建表、旧库迁移、立即写事务
│   ├── schemas.py      # Pydantic 请求/响应模型
│   ├── services.py     # 批量录入、开账快照、分页查询
│   └── config.py      # 数据库路径（CLEARING_DB_PATH）
├── tests/
│   ├── test_clearing.py  # 引擎边界/余分/2000 组随机不变量
│   ├── test_api.py       # API + 临时库 + 模拟重启的端到端测试
│   └── test_dates_mixed.py # 日期归一化/混写法/旧库迁移/并发开账测试
├── scripts/
│   ├── e2e_verify.py          # 仅用标准库的完整剧情实测（含重启比对模式）
│   ├── demo_compose.sh        # Docker Compose 一键：启动→实测→重启→比对
│   ├── demo_legacy_compose.sh # Compose 版旧库迁移一键演示
│   └── legacy/
│       ├── build_legacy_db.py   # 生成修复前旧库（无 day 列、混写法、含旧账）
│       └── verify_legacy_db.py  # 旧库迁移/续号/旧账原样实测
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── VERIFICATION.md      # 本轮实测结果记录
└── README.md
```

## 快速开始

### 方式一：Docker Compose（推荐，与任务要求一致）

```bash
docker compose up -d --build
# 服务就绪后：
#   交互试算：http://localhost:8000/docs
#   健康检查：http://localhost:8000/api/health
#   OpenAPI ：http://localhost:8000/openapi.json
```

数据库位于容器内 `/data/clearing.db`，由命名卷 `clearing-data` 持久化。
停止/清理：

```bash
docker compose stop          # 停止，数据保留
docker compose down          # 删容器，数据卷保留
docker compose down -v       # 连数据卷一起删除（慎用）
docker compose restart clearing   # 重启服务进程，验证持久化
```

一键完整实测（会自动 `down -v` 重建、跑剧情、重启容器、做快照比对）：

```bash
bash scripts/demo_compose.sh
```

### 方式二：本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# 可选：CLEARING_DB_PATH=/path/to/clearing.db
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 在 /docs 试算（典型调用顺序）

Swagger UI 中可直接按下面顺序 Try it out；等价 curl：

```bash
BASE=http://localhost:8000

# 1) 批量录入（首批 4 笔；分钟为当天分钟数，也接受 "HH:MM"）
curl -X POST $BASE/api/transactions/batch -H 'Content-Type: application/json' -d '{
  "transactions": [
    {"serial_no":"S-001","card_no":"C001","tx_date":"2026-12-03","minute_of_day":600,"operator":"一公司","original_price":200},
    {"serial_no":"S-002","card_no":"C001","tx_date":"2026-12-03","minute_of_day":659,"operator":"二公司","original_price":100},
    {"serial_no":"S-101","card_no":"C002","tx_date":"2026-12-03","minute_of_day":480,"operator":"一公司","original_price":300},
    {"serial_no":"S-102","card_no":"C002","tx_date":"2026-12-03","minute_of_day":500,"operator":"二公司","original_price":300}
  ]}'

# 2) 同号同值再发一次 -> ignored=1
curl -X POST $BASE/api/transactions/batch -H 'Content-Type: application/json' -d '{
  "transactions": [
    {"serial_no":"S-001","card_no":"C001","tx_date":"2026-12-03","minute_of_day":600,"operator":"一公司","original_price":200}
  ]}'

# 3) 同号异值 -> 409，整批退回（夹带的新流水也不会入库）
curl -i -X POST $BASE/api/transactions/batch -H 'Content-Type: application/json' -d '{
  "transactions": [
    {"serial_no":"S-001","card_no":"C001","tx_date":"2026-12-03","minute_of_day":600,"operator":"一公司","original_price":999},
    {"serial_no":"S-EVIL","card_no":"C009","tx_date":"2026-12-03","minute_of_day":700,"operator":"二公司","original_price":50}
  ]}'

# 4) 按日期开第一账 -> 账单号 + 各运营方应收合计
curl -X POST $BASE/api/bills -H 'Content-Type: application/json' -d '{"tx_date":"2026-12-03"}'

# 5) 凭账单号按固定顺序分页取明细（page_size=2 演示分页/续页）
curl "$BASE/api/bills/B20261203-001/items?page=1&page_size=2"
curl "$BASE/api/bills/B20261203-001/items?page=2&page_size=2"

# 6) 离线机补传旧刷卡（含 09:00 距 S-001 恰好 60 分钟的边界笔等）
curl -X POST $BASE/api/transactions/batch -H 'Content-Type: application/json' -d '{
  "transactions": [
    {"serial_no":"S-000","card_no":"C001","tx_date":"2026-12-03","minute_of_day":540,"operator":"三公司","original_price":500},
    {"serial_no":"S-003","card_no":"C001","tx_date":"2026-12-03","minute_of_day":630,"operator":"三公司","original_price":300},
    {"serial_no":"S-201","card_no":"C003","tx_date":"2026-12-03","minute_of_day":450,"operator":"三公司","original_price":501},
    {"serial_no":"S-202","card_no":"C003","tx_date":"2026-12-03","minute_of_day":465,"operator":"一公司","original_price":501}
  ]}'

# 7) 补传期间旧账原样续取；然后开第二账（重新分组）
curl "$BASE/api/bills/B20261203-001/items?page=1&page_size=100"
curl -X POST $BASE/api/bills -H 'Content-Type: application/json' -d '{"date":"2026-12-03"}'
curl "$BASE/api/bills/B20261203-002/items?page=1&page_size=3"
curl "$BASE/api/bills/B20261203-002/groups"
```

### 三种日期写法（同一自然日等价）

```bash
# 同一天的 3 笔刷卡，车载机用了三种写法
curl -X POST $BASE/api/transactions/batch -H 'Content-Type: application/json' -d '{
  "transactions": [
    {"serial_no":"M-1","card_no":"CM","tx_date":"2026-12-04","minute_of_day":600,"operator":"一公司","original_price":200},
    {"serial_no":"M-2","card_no":"CM","tx_date":"20261204","minute_of_day":610,"operator":"二公司","original_price":100},
    {"serial_no":"M-3","card_no":"CM","tx_date":"2026-W49-5","minute_of_day":620,"operator":"三公司","original_price":100}
  ]}'

# 任一写法按日查询都查全 3 笔（响应里 tx_date 保留原写法，day 为归一化日）
curl "$BASE/api/transactions?tx_date=2026-W49-5&page_size=10"

# 任一写法开账都是同一张自然日账：3 笔一起清分，账期统一为 2026-12-04
curl -X POST $BASE/api/bills -H 'Content-Type: application/json' -d '{"tx_date":"20261204"}'
# 再用周日期写法开账 -> 账序续为 B20261204-002，不会撞号 500
curl -X POST $BASE/api/bills -H 'Content-Type: application/json' -d '{"tx_date":"2026-W49-5"}'
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查（含数据库路径） |
| POST | `/api/transactions/batch` | 批量录入（主路径；别名 `POST /api/transactions`、`POST /api/ingest/batch`；请求信封也接受 `items`/`flows`） |
| GET | `/api/transactions?tx_date=&card_no=&page=&page_size=` | 查询已录入原始流水；`tx_date` 接受三种写法，按归一化自然日查全，返回含原始 `tx_date` 与归一化 `day` |
| POST | `/api/bills` | 按自然日开账并冻结快照（body `{"tx_date": "..."}`，三种写法均可，也接受 `{"date": "..."}`） |
| GET | `/api/bills?tx_date=` | 账单列表（按自然日、账序升序；过滤参数接受三种写法） |
| GET | `/api/bills/{bill_no}` | 账单汇总 + 各运营方应收合计 |
| GET | `/api/bills/{bill_no}/items?page=&page_size=` | **固定顺序分页明细**：每笔所属组与分款（别名 `/details`） |
| GET | `/api/bills/{bill_no}/groups` | 按组返回全部分组与组内明细 |

错误约定：请求体校验失败 `422`（含不支持/越界的日期写法）；同号异值整批退回 `409`（响应含冲突明细）；
日期无流水开账 `400`；查询参数日期写法非法 `400`；账单不存在 `404`。

## 旧库升级与日期写法的存储口径

- 升级前的库没有 `day` 列。服务启动（`init_db` → `migrate`）会自动给
  `transactions`、`bills` 补 `day` 列，按每种历史 `tx_date` 写法归一化回填，
  并补建 `idx_tx_day_card` 索引；旧索引与全部数据保留，迁移幂等可重复执行。
- `transactions.tx_date` 与 `bill_items.tx_date` 始终保留**上报/开账时的原始写法**；
  自然日口径只存在新增的 `day` 列。旧账单的 `bills.tx_date` 也保持原写法
  （例如 `20261203`），因此旧账凭原号查到的汇总与各页明细与升级前逐字段一致；
  只有新账的账期与账单号使用归一化 `YYYY-MM-DD`。
- 旧库实测见 `scripts/legacy/`（造数 + 校验）与 `scripts/demo_legacy_compose.sh`
  （Compose 一键），日志见 [docs/legacy-migration.log](docs/legacy-migration.log)。

## 固定分页顺序与分款字段

账单内每笔有一个从 1 开始、永不改变的 `seq`，分页即 `ORDER BY seq LIMIT/OFFSET`。
`seq` 的固化顺序为：

1. 卡号自然序（`C001`、`C002`……）；
2. 同一卡号内按组首分钟先后分配 `group_no`；
3. 组内按 `(minute_of_day, 流水号自然序)`。

每行金额字段：`original_price`（原价）、`group_fare_cents`（组票款=最高原价）、
`base_share_cents`（比例向下取整）、`bonus_cents`（余分补 1，0/1）、
`share_cents`（最终分款 = base + bonus）、`fraction_rank`（组内小数余数名次，1 最大；
同余时按流水号排序决定名次与补分归属）。

不变量（测试中以 2000 组随机数据验证）：

- 每组 `Σ share_cents == group_fare_cents`；每张账单 `Σ share == Σ group_fare`；
- 每笔 `0 ≤ share_cents ≤ original_price`；
- 补分笔数等于余分池 `fare - Σ base`。

## 测试与实测

```bash
# 单元 + API 测试（需要 fastapi/pydantic；引擎本身仅用标准库）
pip install -r requirements.txt httpx
python3 -m unittest discover -s tests -v

# 对已运行的服务跑剧情实测（纯标准库）
python3 scripts/e2e_verify.py --base http://127.0.0.1:8000 \
    --snapshot /tmp/clearing-demo/snapshot.json
# 重启服务/容器后：
python3 scripts/e2e_verify.py --verify-restart \
    --snapshot /tmp/clearing-demo/snapshot.json

# 修复前旧库的迁移/续号/旧账原样实测（先用 build_legacy_db.py 造库并让服务指向它）
python3 -I scripts/legacy/build_legacy_db.py /tmp/legacy-demo/legacy.db
CLEARING_DB_PATH=/tmp/legacy-demo/legacy.db \
    uvicorn app.main:app --host 127.0.0.1 --port 8000   # 启动即自动迁移
python3 -I scripts/legacy/verify_legacy_db.py --base http://127.0.0.1:8000
```

本轮在交付环境中的真实运行结果见 [VERIFICATION.md](VERIFICATION.md)。
