"""API quản trị và dữ liệu cho dashboard ``/admin``.

Hỗ trợ đăng nhập bằng tài khoản/mật khẩu (``POST /api/admin/login`` -> Bearer JWT)
và giữ tương thích ngược với header ``X-Admin-Token`` cho tự động hoá & kiểm thử.
"""

import base64
import hashlib
import hmac
import json
import logging
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.dependencies import heavy_rate_limit
from app.firebase_database import firebase_service
from app.services.admin_service import (
    build_overview,
    build_stats,
    queue_stats,
    recent_jobs,
)

logger = logging.getLogger("uvicorn")
router = APIRouter(prefix="/api/admin", tags=["admin"])

_ADMIN_SESSION_TTL_SECONDS = 8 * 3600


class AdminLoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)


def _admin_signing_key() -> bytes:
    secret = (settings.JWT_SECRET or settings.ADMIN_TOKEN or settings.ADMIN_PASSWORD or "lecture-ai-admin-secret").strip()
    return hashlib.sha256(f"admin-session:{secret}".encode("utf-8")).digest()


def _create_admin_session_token(username: str) -> str:
    payload = {
        "sub": username,
        "role": "admin",
        "exp": int(time.time()) + _ADMIN_SESSION_TTL_SECONDS,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_admin_signing_key(), body.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{body}.{sig_b64}"


def _verify_admin_session_token(token: str) -> bool:
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return False
        body, sig_b64 = parts
        expected = hmac.new(_admin_signing_key(), body.encode("ascii"), hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig_b64.encode("ascii"), expected_b64.encode("ascii")):
            return False
        pad = "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(body + pad).decode("utf-8"))
        if payload.get("role") != "admin":
            return False
        if int(payload.get("exp", 0)) < int(time.time()):
            return False
        return True
    except Exception:
        return False


def require_admin_token(
    x_admin_token: str = Header(default=""),
    authorization: str = Header(default=""),
) -> None:
    """Xác thực quản trị viên qua Bearer JWT (đăng nhập user/pass) hoặc X-Admin-Token."""
    auth = authorization.strip() if isinstance(authorization, str) else ""
    if auth.lower().startswith("bearer "):
        bearer_token = auth[7:].strip()
        if bearer_token and _verify_admin_session_token(bearer_token):
            return
        raise HTTPException(status_code=401, detail="Phiên đăng nhập quản trị không hợp lệ hoặc đã hết hạn.")

    configured = (settings.ADMIN_TOKEN or "").strip()
    if not configured:
        # Ẩn endpoint khi chưa cấu hình ADMIN_TOKEN và không dùng Bearer session.
        raise HTTPException(status_code=404, detail="Not Found")
    provided = x_admin_token.strip() if isinstance(x_admin_token, str) else ""
    if not hmac.compare_digest(provided.encode("utf-8"), configured.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Admin token không hợp lệ.")


@router.post("/login")
def admin_login(
    body: AdminLoginRequest,
    _limit=Depends(heavy_rate_limit),
):
    """Đăng nhập trang quản trị bằng tài khoản & mật khẩu."""
    expected_user = (settings.ADMIN_USERNAME or "admin").strip()
    expected_pass = (settings.ADMIN_PASSWORD or "admin123").strip()
    u_ok = hmac.compare_digest(body.username.strip().encode("utf-8"), expected_user.encode("utf-8"))
    p_ok = hmac.compare_digest(body.password.strip().encode("utf-8"), expected_pass.encode("utf-8"))
    if not (u_ok and p_ok):
        raise HTTPException(status_code=401, detail="Tài khoản hoặc mật khẩu quản trị không chính xác.")

    token = _create_admin_session_token(expected_user)
    return {
        "access_token": token,
        "token_type": "bearer",
        "username": expected_user,
        "expires_in": _ADMIN_SESSION_TTL_SECONDS,
    }


@router.get("/users")
def list_deleted_users(
    limit: int = Query(50, ge=1, le=200),
    _admin=Depends(require_admin_token),
    _limit=Depends(heavy_rate_limit),
):
    """Liệt kê tài khoản đang bị vô hiệu hoá (xoá mềm)."""
    users = firebase_service.list_deleted_users(limit=limit)
    return {"items": users, "total": len(users)}


@router.post("/users/{user_id}/restore")
def restore_deleted_user(
    user_id: str = Path(..., min_length=1, max_length=128),
    _admin=Depends(require_admin_token),
    _limit=Depends(heavy_rate_limit),
):
    """Khôi phục tài khoản đã xoá mềm; dữ liệu bài giảng/media giữ nguyên."""
    result = firebase_service.restore_user_account(user_id)
    if result.get("reason") == "not_found":
        raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản.")
    if result.get("reason") == "not_deleted":
        raise HTTPException(status_code=409, detail="Tài khoản hiện không bị vô hiệu hoá.")
    if not result.get("restored"):
        raise HTTPException(status_code=500, detail="Không thể khôi phục tài khoản.")

    logger.warning("Quản trị viên đã khôi phục tài khoản %s", user_id)
    return {
        "restored": True,
        "message": "Đã khôi phục tài khoản. Người dùng có thể đăng nhập lại.",
        "user": result.get("user"),
    }


@router.get("/overview")
def admin_overview(
    _admin=Depends(require_admin_token),
    _limit=Depends(heavy_rate_limit),
):
    """Dữ liệu tổng hợp cho dashboard: thống kê, tài khoản xoá mềm, job gần đây."""
    return build_overview()


@router.get("/stats")
def admin_stats(
    _admin=Depends(require_admin_token),
    _limit=Depends(heavy_rate_limit),
):
    """Thống kê tổng quan cho vận hành và kiểm tra sức khoẻ hệ thống."""
    return build_stats()


@router.get("/queue")
def admin_queue(
    _admin=Depends(require_admin_token),
    _limit=Depends(heavy_rate_limit),
):
    """Trạng thái hàng đợi job (Redis hoặc in-memory) và worker heartbeat."""
    return queue_stats()


@router.get("/jobs")
def admin_jobs(
    limit: int = Query(20, ge=1, le=100),
    _admin=Depends(require_admin_token),
    _limit=Depends(heavy_rate_limit),
):
    """Danh sách job gần đây để theo dõi tiến độ xử lý video."""
    items = recent_jobs(limit)
    return {"items": items, "total": len(items)}
