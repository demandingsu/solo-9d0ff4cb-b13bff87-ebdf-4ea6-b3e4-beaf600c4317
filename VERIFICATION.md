# 实测报告（2026-12-04，多日期写法日账修复）

本文件记录交付前在本工作环境中的真实验证结果。所有金额单位均为**分**。

## 1. 修复的问题

车载机对同一自然日可能用三种写法上报：`2026-12-03`、`20261203`、`2026-W49-4`。
修复前系统只按字符串 `tx_date` 匹配，导致：

1. **日账漏算**：按 `2026-12-03` 开账只冻结该写法的流水，另外两种写法的
   同日刷卡不参与分组清分；按日查流水/账单也只回一种写法的数据。
2. **换写法开账 500**：用 `20261203` 再开账时，账单号仍按当天日期拼成
   `B20261203-001`，与已存在账单撞 `PRIMARY KEY`，`sqlite3.IntegrityError`
   未被捕获，接口直接 500（已复现，见第 4 节）。
3. 实测中另发现并修复一个**并发 500 隐患**：Starlette 线程池在高并发下
   可能让同一请求的 SQLite 连接创建/关闭落在不同线程，触发
   `sqlite3.ProgrammingError: ... only be used in that same thread`。

## 2. 修复方案

| 改动 | 文件 | 说明 |
| --- | --- | --- |
| 新增日期归一化 | `app/dates.py` | 纯标准库把 `YYYY-MM-DD` / `YYYYMMDD` / `YYYY-Www-D` 统一换算为自然日 `YYYY-MM-DD`；非法/越界日期一律拒绝（紧凑与周日期自行严格解析，不依赖 `date.fromisoformat` 的宽松行为） |
| 入口校验 | `app/schemas.py` | 录入校验三种写法合法性但**保留原始写法**；开账入参直接归一化；流水响应增加 `day` 字段 |
| 存储口径 | `app/database.py` | 新表 `transactions`/`bills` 增加 `day` 列与 `idx_tx_day_card` 索引、唯一约束改为 `UNIQUE(day, seq)`；`tx_date` 继续存原始写法 |
| 旧库迁移 | `app/database.py::migrate` | 启动时给旧表补 `day` 列并按历史写法回填，迁移幂等；旧索引/旧数据/旧账单全部保留 |
| 清分开账 | `app/services.py` | 按 `day` 取当日**全部写法**的流水一起分组；账序 `MAX(seq)+1` 按自然日续编；新账账期与账单号 `BYYYYMMDD-NNN` 用归一化日；事务内完成，`BEGIN IMMEDIATE` 串行化 |
| 按日查询 | `app/services.py` | 流水/账单列表对入参归一化后按 `day` 查全，非法查询参数返回 400 |
| 并发连接 | `app/database.py::connect` | `check_same_thread=False`（连接仍每请求独占、不共享），配合 WAL + `busy_timeout` + IMMEDIATE 事务 |

兼容性约定：

- 旧账单凭原号查到的**汇总与各页明细逐字段不变**，旧账 `bills.tx_date`
  保留原写法（如 `20261203`）；只有新账使用 `YYYY-MM-DD`。
- 三种写法的录入、查询、开账入口全部继续可用；原有 ISO 写法行为不变。

## 3. 环境

- 宿主：Linux 6.8，Python 3.11.2（系统 Python 无 pip，经 `get-pip.py` 装到
  `/tmp/pylibs`，运行时 `PYTHONPATH=/tmp/pylibs/lib/python3.11/site-packages`）。
- 依赖与 `requirements.txt` 锁定版本一致：`fastapi==0.165.1`、
  `uvicorn[standard]==0.55.0`、`pydantic==2.14.4`，测试用 `httpx==0.29.0`。
- SQLite 运行库 3.40.1（WAL 模式）。
- 服务以与容器 `CMD` 等价的 uvicorn 命令真实启动并打真实 HTTP。
- 本沙箱**无 docker / docker compose 可执行文件**（`docker: command not found`），
  无法在本机实际构建镜像；Compose/Dockerfile/演示脚本已做 YAML 与
  `bash -n`/`py_compile` 静态校验，容器内运行的同一套代码与依赖已通过真实
  HTTP 实测。具备 Docker 的环境可直接 `bash scripts/demo_compose.sh` 与
  `bash scripts/demo_legacy_compose.sh` 复现。

## 4. 故障复现（修复前代码）

用三种写法各录 1 笔同自然日流水后（脚本 `/tmp/repro/repro.py`，对照测试已固化到
`tests/test_dates_mixed.py`）：

- `GET /api/transactions?tx_date=2026-12-03` 只回 `['T1']`（漏 T2/T3）；
- `POST /api/bills {"tx_date":"2026-12-03"}` 成功但 `tx_count=1`（应为 3）；
- `POST /api/bills {"tx_date":"20261203"}` 抛
  `sqlite3.IntegrityError: UNIQUE constraint failed: bills.bill_no` → HTTP 500。

修复后同一脚本输出：三种写法按日查询均回 3 笔；两次开账分别为
`B20261203-001`、`B20261203-002`，均 201、`tx_count=3`，无 500。

## 5. 自动化测试

命令：`PYTHONPATH=/tmp/pylibs/lib/python3.11/site-packages python3 -m unittest discover -s tests -v`
日志：[docs/unittest.log](unittest.log)。

结果：**Ran 26 tests … OK**（原 17 项无回归 + 新增 9 项）。

新增 `tests/test_dates_mixed.py` 覆盖：

- 归一化纯函数：三种写法等价、ISO 周年换算、空白容忍、非法/越界日期拒绝；
- 混写法 API：录入保留原写法且 `day` 归一、任一写法按日查全、
  任一写法开账同自然日且 3 笔同组、三种写法连开三账序号 001/002/003 不撞号、
  非法日期分别返回 422/400 而非 500；
- **旧库迁移**：手工构造无 `day` 列、混三种写法且带旧账 `B20261203-001`
  的修复前库，启动迁移后旧账汇总/逐页明细逐字段不变、新账从 001 续为 002
  且纳入全部 5 笔、重复“重启”迁移幂等；
- **并发开账**：5 线程同时开账，全部 201 且账序 1..5 唯一（TestClient 层）。

## 6. 端到端实测（真实 HTTP，全新库）

剧情脚本 `scripts/e2e_verify.py`（在原 34 项检查上新增“步骤 11b”混写法 10 项）。

- 首次运行：**44 项检查全部通过，退出码 0**，日志 [docs/e2e-run.log](e2e-run.log)。
  原有两张账单明细哈希与修复前完全相同，证明清分算法零回归：

  ```
  sha256(bill1 items) = 6d9575e5bdaead4943430b031c41edba7b646fedf0aeb11368b47e0ec8ce2537
  sha256(bill2 items) = 5eef3e98f55e2a4025787c09e9a6a3b8633aae409d03e293a6a0e91dfa3d2fec
  ```

- 混写法新增实测（自然日 2026-12-04，日志同上）：3 笔三种写法录入后，
  任一写法查询都查全；紧凑写法开账 201（修复前为 500），
  `3 笔 / 1 组 / 200 分`、账期归一为 `2026-12-04`；周日期写法再开账
  续号 `B20261204-002`；非法周日期 422、非法查询参数 400。
- 杀掉进程后用**同一 SQLite 文件**重启，`--verify-restart` **10 项全部通过**，
  日志 [docs/e2e-restart.log](e2e-restart.log)：两账汇总与全量明细 sha256
  与重启前逐字段一致，分款总和守恒，分页首页可用。

## 7. 并发开账实测（真实 HTTP，6 并行）

脚本 `/tmp/repro/concurrent_http.py`（逻辑同 `tests` 并发用例，走真实 uvicorn）：
对同一自然日以 6 个并行请求（三种写法各 2 次）同时开账。

- 修复前：6 个请求全部 500（线程检查异常，事务均回滚，库中无脏账单）。
- 修复后：**6 个全部 201，账序 `B20261205-001` … `B20261205-006` 各一个，
  无重号、无 500**，日志 [docs/concurrent-bill.log](concurrent-bill.log)；
  直查 SQLite 确认 6 行账单 `seq` 为 1..6。

## 8. 修复前旧库迁移实测（真实 HTTP）

- 造数：`python3 -I scripts/legacy/build_legacy_db.py <db>` 生成无 `day` 列、
  5 笔混三种写法流水、含旧账 `B20261203-001`（只冻结 2 笔，模拟漏算）的旧库。
- 服务指向旧库启动即自动迁移；`scripts/legacy/verify_legacy_db.py` 实测
  **15 项全部通过**，日志 [docs/legacy-migration.log](legacy-migration.log)：
  - 三种写法按日查询均查全 5 笔且 `day` 全为 `2026-12-03`；
  - 旧账凭原号：汇总（2 笔/1 组/200 分，运营方 133+67）、`page_size=1`
    两页明细与造数快照逐字段一致，账期列仍为 `20261203`；
  - 周日期写法开新账 → `B20261203-002`（从历史最大账序续号），
    账期 `2026-12-03`、纳入全部 5 笔（含旧账漏算的 3 笔），分款守恒；
  - 开完新账旧账仍原样；非法日期 422/400。
- 重启进程后再跑一遍：**15 项全部通过**，日志
  [docs/legacy-migration-restart.log](legacy-migration-restart.log)，
  服务日志无 error，证明迁移幂等、快照持久。
- 直查迁移后库结构：`transactions`/`bills` 均已补 `day` 列，三种历史写法
  回填到同一 `day`；新旧索引并存；`bill_items` 旧账两行内容未改。

## 9. 部署工件校验

- `docker-compose.yml` YAML 解析通过（命名卷 `clearing-data:/data`、
  `CLEARING_DB_PATH=/data/clearing.db`、端口 8000）；`Dockerfile` 未改，
  仍为 `python:3.12-slim` + 健康检查 + uvicorn 入口。
- `bash -n scripts/demo_compose.sh scripts/demo_legacy_compose.sh` 通过；
  `python3 -m py_compile app/*.py scripts/e2e_verify.py scripts/legacy/*.py` 通过；
  `GET /docs` 真实 HTTP 返回 200，OpenAPI 中日期字段描述已更新为三种写法。

## 10. 未完成项与已知限制

1. **未在本沙箱实际执行 Docker Compose 构建/启动**：环境无 docker CLI
   （与上一轮相同的限制）。已提供 `scripts/demo_compose.sh`（标准剧情）与
   `scripts/demo_legacy_compose.sh`（旧库迁移，含把造好的旧库 `cp` 进数据卷、
   重启复测），目标环境可直接复现；容器内同一代码/依赖已在本地等价跑通。
2. 日期归一化只识别约定的三种写法；其他写法（如 `2026/12/03`）在入口被
   422/400 拒绝，不会静默当成另一天。若后续车载机新增写法，只需扩展
   `app/dates.py`。
3. 旧库迁移为启动时在线补列回填（`ALTER TABLE ADD COLUMN` + 按写法 `UPDATE`），
   超大型旧库的回填耗时未做压测；试点数据量下无影响。
4. 账单仍为不可变快照，无冲正/删账接口；并发安全依赖单实例 SQLite
   （WAL + IMMEDIATE + busy_timeout），未涉及多实例共享存储场景。
