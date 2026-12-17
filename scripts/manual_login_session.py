# -*- coding: utf-8 -*-
"""兼容转发入口：人工登录会话已迁入 app/manual_login.py 并接进添加账号流程。

保留本文件是为了旧的手工运维命令不失效；新流程由 worker 以
`python3 -m app.manual_login` 运行。手动运行时需在 worker 镜像内、
工作目录 /app 下执行，并设置 MANUAL_LOGIN_SESSION_ID / EPIC_EMAIL 等 env。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.manual_login import main

if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
