#!/usr/bin/env bash
# 一键用 Docker Compose 启动清分服务并跑完整实测：
#   录入/幂等/整批退回 -> 第一账 -> 补传 -> 旧账续页 -> 第二账重新分组
#   -> 重启容器 -> 旧账/新账原样取全。
# 用法：bash scripts/demo_compose.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
SNAP="${SNAPSHOT:-/tmp/clearing-demo/snapshot.json}"
mkdir -p "$(dirname "$SNAP")"

wait_health() {
  python3 - "$1" <<'PY'
import sys, time, urllib.request
base = sys.argv[1]
for _ in range(90):
    try:
        with urllib.request.urlopen(base + "/api/health", timeout=2) as r:
            if r.status == 200:
                sys.exit(0)
    except Exception:
        time.sleep(2)
sys.exit("service not healthy in time")
PY
}

echo "== 1/4 清理旧容器与数据卷并构建启动 =="
docker compose down -v --remove-orphans || true
docker compose up -d --build
wait_health http://127.0.0.1:8000
echo "服务已就绪：http://127.0.0.1:8000/docs"

echo "== 2/4 运行端到端剧情实测 =="
python3 scripts/e2e_verify.py --base http://127.0.0.1:8000 --snapshot "$SNAP"

echo "== 3/4 重启容器（模拟进程/机器重启，数据在命名卷中） =="
docker compose restart clearing
wait_health http://127.0.0.1:8000

echo "== 4/4 重启后比对快照，验证原样取全 =="
python3 scripts/e2e_verify.py --verify-restart --base http://127.0.0.1:8000 --snapshot "$SNAP"

echo
echo "全部完成。可在浏览器打开 http://127.0.0.1:8000/docs 手工试算；"
echo "查看数据卷中的 SQLite：docker compose exec clearing python -c \"import sqlite3;print(sqlite3.connect('/data/clearing.db').execute('select count(*) from transactions').fetchone())\""
