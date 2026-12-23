"""Authentication: bcrypt password hashing and JWT (HS256) bearer tokens.

* Passwords are hashed with bcrypt (cost 12); plaintext is never stored or logged.
* Access tokens are signed with ``JWT_SECRET`` (env) and expire after
  ``JWT_EXPIRE_MINUTES`` (default 60 minutes).
* Protected routes resolve the user from the token ONLY — a user id supplied by a
  client is never trusted.
* Logout is stateless: the client discards the token and the endpoint acknowledges it.
  (Sessions cannot be revoked server-side without a denylist; documented limitation.)
"""
import datetime as dt
import logging
import os
import re
import uuid
from typing import Any, Optional

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select

from .db import User, utcnow

logger = logging.getLogger("subtrap.auth")

_BEARER = HTTPBearer(auto_error=False)
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,79}$")
MAX_PASSWORD_BYTES = 72  # bcrypt input limit


class SignupRequest(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)

    @field_validator("username")
    @classmethod
    def _username_shape(cls, v: str) -> str:
        v = v.strip()
        if not USERNAME_RE.fullmatch(v):
            raise ValueError("username: 3-80 chars, letters/digits/._- ; must not start with a symbol")
        return v

    @field_validator("password")
    @classmethod
    def _password_bytes(cls, v: str) -> str:
        if len(v.encode("utf-8", "ignore")) > MAX_PASSWORD_BYTES:
            raise ValueError("password must be at most 72 bytes")
        return v


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=320)  # username or email
    password: str = Field(min_length=1, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: str  # ISO-8601 UTC


class UserOut(BaseModel):
    id: str
    username: str
    email: EmailStr
    created_at: str
    updated_at: str


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except ValueError:
        return False


class JwtConfig:
    def __init__(self, secret: str, expire_minutes: int, issuer: str = "subtrap-auditor") -> None:
        if not secret or len(secret) < 16:
            raise ValueError("JWT_SECRET must be set to at least 16 characters.")
        self.secret = secret
        self.expire_minutes = expire_minutes
        self.issuer = issuer

    @classmethod
    def from_env(cls) -> "JwtConfig":
        return cls(
            secret=os.getenv("JWT_SECRET", ""),
            expire_minutes=int(os.getenv("JWT_EXPIRE_MINUTES", "60")),
        )

    def issue(self, user: User) -> TokenResponse:
        now = dt.datetime.now(dt.timezone.utc)
        exp = now + dt.timedelta(minutes=self.expire_minutes)
        token = jwt.encode(
            {"sub": str(user.id), "iat": int(now.timestamp()), "exp": int(exp.timestamp()), "iss": self.issuer},
            self.secret,
            algorithm="HS256",
        )
        return TokenResponse(access_token=token, expires_at=exp.isoformat())

    def decode(self, token: str) -> dict[str, Any]:
        return jwt.decode(token, self.secret, algorithms=["HS256"], issuer=self.issuer)


def get_jwt_config(request: Request) -> JwtConfig:
    cfg: JwtConfig = request.app.state.jwt
    return cfg


def get_session_factory(request: Request):
    return request.app.state.session_factory


def public_user(user: User) -> UserOut:
    return UserOut(
        id=str(user.id),
        username=user.username,
        email=user.email,
        created_at=user.created_at.isoformat(),
        updated_at=user.updated_at.isoformat(),
    )


def find_user_by_login(session_factory, login: str) -> Optional[User]:
    login = login.strip()
    with session_factory() as session:
        row = session.execute(
            select(User).where((User.username == login) | (User.email == login.lower()))
        ).scalar_one_or_none()
        if row is not None:
            session.expunge(row)
        return row


def get_user_by_id(session_factory, user_id: uuid.UUID) -> Optional[User]:
    with session_factory() as session:
        row = session.get(User, user_id)
        if row is not None:
            session.expunge(row)
        return row


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_BEARER),
) -> User:
    """Resolve the authenticated user from the verified JWT (signature + expiry)."""
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    cfg = get_jwt_config(request)
    try:
        payload = cfg.decode(credentials.credentials)
        user_id = uuid.UUID(str(payload.get("sub", "")))
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token.")
    user = get_user_by_id(request.app.state.session_factory, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account not found.")
    return user
