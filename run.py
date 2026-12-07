#!/usr/bin/env python3
"""本地开发/自测入口：python run.py 后访问 http://127.0.0.1:8000。

容器内由 gunicorn 使用 ``app.server:app`` 启动，不经过本文件。
"""

import os

from app.server import app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    app.run(host=host, port=port, threaded=True)
