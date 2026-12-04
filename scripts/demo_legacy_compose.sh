#!/usr/bin/env bash
# 用 Docker Compose 演示“修复前旧库”的在线迁移与续号：
#   造无 day 列、混三种日期写法且带旧账的旧 SQLite 库
#   -> 灌入容器数据卷 -> 启动服务（lifespan 自动补列迁移）
#   -> 旧账凭原号原样、新账按自然日续号、混写法查全/开账不 500
#   -> 重启容器再验一遍（迁移幂等、快照不变）。
# 用法：bash scripts/demo_legacy_compose.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
TMPDIR_LEGACY="$(mktemp -d)"
LEGACY_DB="$TMPDIR_LEGACY/legacy.db"
SNAP="${SNAPSHOT:-/tmp/clearing-legacy/snapshot.json}"
mkdir -p "$(dirname "$SNAP")"
trap 'rm -rf "$TMPDIR_LEGACY"' EXIT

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

echo "== 1/5 清理旧环境，构建镜像并创建（但不启动）容器 =="
docker compose down -v --remove-orphans || true
docker compose build
docker compose up --no-start

echo "== 2/5 宿主侧生成修复前旧库（无 day 列、混三种日期写法、含旧账 B20261203-001） =="
python3 -I scripts/legacy/build_legacy_db.py "$LEGACY_DB"
docker compose cp "$LEGACY_DB" clearing:/data/clearing.db

echo "== 3/5 启动服务：lifespan 自动迁移旧库 =="
docker compose start
wait_health http://127.0.0.1:8000
echo "服务已就绪：http://127.0.0.1:8000/docs"

echo "== 4/5 旧库迁移实测（查全/旧账原样/续号/错误码） =="
python3 -I scripts/legacy/verify_legacy_db.py --base http://127.0.0.1:8000

echo "== 5/5 重启容器后复测（迁移幂等、旧账快照不变） =="
docker compose restart clearing
wait_health http://127.0.0.1:8000
python3 -I scripts/legacy/verify_legacy_db.py --base http://127.0.0.1:8000

echo
echo "全部完成。可在浏览器打开 http://127.0.0.1:8000/docs 手工试算。"
