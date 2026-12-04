"""运行配置：数据库路径可由环境变量覆盖。

容器内由 docker-compose 注入 ``CLEARING_DB_PATH=/data/clearing.db``
并挂命名卷；本地直跑默认使用工作目录下 ``data/clearing.db``。
"""

from __future__ import annotations

import os
from pathlib import Path


def db_path() -> Path:
    raw = os.environ.get("CLEARING_DB_PATH") or os.environ.get("DB_PATH") or "data/clearing.db"
    return Path(raw)


SERVICE_NAME = "bus-interline-clearing"
