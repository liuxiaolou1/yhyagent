"""Web 适配层领域路由集合（按业务边界拆分为独立 APIRouter）。"""

from .auth import build_auth_router
from .execution import build_execution_router
from .files import build_files_router
from .gateway import build_gateway_router
from .sessions import build_sessions_router

__all__ = [
    "build_auth_router",
    "build_gateway_router",
    "build_sessions_router",
    "build_files_router",
    "build_execution_router",
]
