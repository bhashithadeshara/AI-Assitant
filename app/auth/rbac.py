"""Authentication (Option A: hard-coded users) and role-based access control.

Two independent axes are controlled per role:

* **Permissions** - which capabilities (tools / endpoints) the role may use.
* **Clearance**   - which document `access_level`s the role may read.

Both are enforced in code at the point of execution (tool registry and
retriever). The LLM never sees a switch it could flip: even if a prompt
injection convinced the model to "call the admin tool", the registry would
refuse because the *caller's* role, not the model's request, is checked.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from enum import StrEnum

from app.config import get_settings
from app.errors import AuthenticationError, AuthorizationError


class Role(StrEnum):
    VIEWER = "viewer"
    ANALYST = "analyst"
    ADMIN = "admin"


class Permission(StrEnum):
    CHAT = "chat"
    SEARCH = "search"
    ANALYTICS = "analytics"
    MCP = "mcp"
    ADMIN = "admin"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.VIEWER: frozenset({Permission.CHAT, Permission.SEARCH}),
    Role.ANALYST: frozenset({Permission.CHAT, Permission.SEARCH, Permission.ANALYTICS, Permission.MCP}),
    Role.ADMIN: frozenset(Permission),
}

# Document access levels, lowest to highest.
ACCESS_LEVELS = ["public", "internal", "confidential", "restricted"]

ROLE_CLEARANCE: dict[Role, list[str]] = {
    Role.VIEWER: ["public", "internal"],
    Role.ANALYST: ["public", "internal", "confidential"],
    Role.ADMIN: ACCESS_LEVELS,
}


@dataclass(frozen=True)
class User:
    user_id: str
    name: str
    role: Role
    department: str
    permissions: frozenset[Permission] = field(default_factory=frozenset)

    @property
    def clearance(self) -> list[str]:
        return ROLE_CLEARANCE[self.role]

    def can(self, permission: Permission) -> bool:
        return permission in self.permissions

    def require(self, permission: Permission) -> None:
        if not self.can(permission):
            raise AuthorizationError(
                f"Role '{self.role}' is not allowed to use '{permission}'.",
                detail={"role": self.role, "permission": permission},
            )

    def public_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "name": self.name,
            "role": self.role.value,
            "department": self.department,
            "permissions": sorted(p.value for p in self.permissions),
            "clearance": self.clearance,
        }


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000).hex()


# Demo users. Passwords are stored hashed even though they are demo values,
# so that the code path is the same one a real user store would use.
_USERS: dict[str, tuple[str, User]] = {}


def _add_user(user_id: str, password: str, name: str, role: Role, department: str) -> None:
    user = User(user_id, name, role, department, ROLE_PERMISSIONS[role])
    _USERS[user_id] = (_hash(password, user_id), user)


_add_user("viewer", "viewer123", "Vera Viewer", Role.VIEWER, "customer-support")
_add_user("analyst", "analyst123", "Arun Analyst", Role.ANALYST, "payments")
_add_user("admin", "admin123", "Ada Admin", Role.ADMIN, "platform")


def get_user(user_id: str) -> User:
    if user_id not in _USERS:
        raise AuthenticationError("Unknown user.")
    return _USERS[user_id][1]


def authenticate(user_id: str, password: str) -> User:
    record = _USERS.get(user_id)
    # compare_digest on a dummy value even for unknown users to avoid user-enumeration timing.
    expected = record[0] if record else _hash("dummy", "dummy")
    if not hmac.compare_digest(expected, _hash(password, user_id)) or record is None:
        raise AuthenticationError("Invalid credentials.")
    return record[1]


# --- Tokens -------------------------------------------------------------------
# A minimal signed token (HMAC-SHA256 over a JSON payload). Same idea as a JWT,
# without pulling in a dependency for the POC.

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def issue_token(user: User) -> str:
    settings = get_settings()
    payload = _b64(json.dumps({"sub": user.user_id, "exp": int(time.time()) + settings.token_ttl_s}).encode())
    signature = _b64(hmac.new(settings.auth_secret.encode(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{signature}"


def verify_token(token: str) -> User:
    settings = get_settings()
    try:
        payload, signature = token.split(".")
    except ValueError as exc:
        raise AuthenticationError("Malformed token.") from exc
    expected = _b64(hmac.new(settings.auth_secret.encode(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, signature):
        raise AuthenticationError("Invalid token signature.")
    claims = json.loads(_unb64(payload))
    if claims["exp"] < time.time():
        raise AuthenticationError("Token expired.")
    return get_user(claims["sub"])
