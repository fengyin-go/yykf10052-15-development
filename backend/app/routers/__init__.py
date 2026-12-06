"""业务路由汇总：批量续查工作流路由优先注册，通用资源路由兜底。"""
from __future__ import annotations

from app.routers import recheck, resource

# recheck 提供 /api/recheck/... 与 /api/ocsp|alert 的扩展动作，
# 必须先于 resource 的 /api/{module}/{entry_id} 动态路由注册。
ROUTERS = [recheck.router, resource.router]
