"""Session-based RBAC authentication with three seeded roles: viewer, planner, approver (S1)."""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from planner.config import Settings, get_settings

SESSION_COOKIE_NAME = "kenari_session"

ROLE_RANK = {"viewer": 1, "planner": 2, "approver": 3}


@dataclass(frozen=True)
class UserSession:
    username: str
    role: str
    display_name: str


def _hash_pw(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# Seeded demo accounts (no production secrets; documented in README)
SEEDED_USERS: dict[str, dict[str, str]] = {
    "viewer": {
        "password_hash": _hash_pw("viewer123"),
        "role": "viewer",
        "display_name": "Plant Viewer",
    },
    "planner": {
        "password_hash": _hash_pw("planner123"),
        "role": "planner",
        "display_name": "Production Planner",
    },
    "approver": {
        "password_hash": _hash_pw("approver123"),
        "role": "approver",
        "display_name": "Operations Approver",
    },
}


def authenticate_user(username: str, password: str, settings: Settings) -> UserSession | None:
    username = username.strip().lower()
    rec = SEEDED_USERS.get(username)
    if not rec:
        return None
    expected = rec["password_hash"]
    if not settings.practice_mode:
        configured = getattr(settings, f"live_{username}_password").get_secret_value()
        if not configured:
            return None
        expected = _hash_pw(configured)
    if not hmac.compare_digest(_hash_pw(password), expected):
        return None
    return UserSession(
        username=username,
        role=rec["role"],
        display_name=rec["display_name"],
    )


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret, salt="kenari-auth")


def create_session_token(user: UserSession, settings: Settings | None = None) -> str:
    cfg = settings or get_settings()
    return _serializer(cfg).dumps({"u": user.username, "r": user.role, "d": user.display_name})


def decode_session_token(token: str, settings: Settings | None = None) -> UserSession | None:
    cfg = settings or get_settings()
    try:
        data = _serializer(cfg).loads(token, max_age=86400 * 7)
        return UserSession(username=data["u"], role=data["r"], display_name=data["d"])
    except (BadSignature, SignatureExpired, KeyError, TypeError):
        return None


def get_optional_user(request: Request) -> UserSession | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    return decode_session_token(token, request.app.state.settings)


def require_role(min_role: str):
    min_rank = ROLE_RANK[min_role]

    def _dep(
        request: Request,
        user: Annotated[UserSession | None, Depends(get_optional_user)],
    ) -> UserSession:
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        if ROLE_RANK.get(user.role, 0) < min_rank:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{user.role}' lacks permission (requires '{min_role}')",
            )
        return user

    return _dep


OptionalUserDep = Annotated[UserSession | None, Depends(get_optional_user)]
ViewerDep = Annotated[UserSession, Depends(require_role("viewer"))]
PlannerDep = Annotated[UserSession, Depends(require_role("planner"))]
ApproverDep = Annotated[UserSession, Depends(require_role("approver"))]
