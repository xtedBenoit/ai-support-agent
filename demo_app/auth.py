"""
auth.py
=======
JWT Identity & RBAC Security Layer for Support Agent Enterprise AI Platform.

Supports:
  - Local HS256 signed JWT tokens (`AUTH_MODE=local_jwt`, default for live demos & tests)
  - AWS Cognito JWKS token verification hook (`AUTH_MODE=cognito`)

Security Invariant:
  `customer_id` is ALWAYS derived from verified `jwt_payload["sub"]` — never from
  an untrusted request JSON body or an LLM-chosen tool parameter.
"""

import hmac
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

import jwt
from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

JWT_SECRET = os.getenv(
    "JWT_SECRET",
    "support-agent-enterprise-jwt-secret-key-2026-prod-grade-hmac256",
)
JWT_ALGORITHM = "HS256"
JWT_EXP_MINUTES = int(os.getenv("JWT_EXP_MINUTES", "480"))
AUTH_MODE = os.getenv("AUTH_MODE", "local_jwt")  # "local_jwt" | "cognito"

COGNITO_JWKS_URL = os.getenv("COGNITO_JWKS_URL", "")
COGNITO_AUDIENCE = os.getenv("COGNITO_AUDIENCE", "")
COGNITO_ISSUER = os.getenv("COGNITO_ISSUER", "")

_DEMO_PASSWORD = os.getenv("SUPPORT_AGENT_DEMO_PASSWORD", "demo123")
_jwks_client: Optional[jwt.PyJWKClient] = None
_bearer_scheme = HTTPBearer(auto_error=False)

DEMO_ACCOUNTS: List[Dict[str, Any]] = [
    {
        "identifier": "CUST-001",
        "sub": "CUST-001",
        "email": "alice@example.com",
        "name": "Alice Johnson",
        "role": "customer",
        "tier": "Premium",
    },
    {
        "identifier": "CUST-002",
        "sub": "CUST-002",
        "email": "bob@example.com",
        "name": "Bob Smith",
        "role": "customer",
        "tier": "Standard",
    },
    {
        "identifier": "CUST-003",
        "sub": "CUST-003",
        "email": "carol@example.com",
        "name": "Carol Davis",
        "role": "customer",
        "tier": "Premium",
    },
    {
        "identifier": "CUST-004",
        "sub": "CUST-004",
        "email": "david@example.com",
        "name": "David Lee",
        "role": "customer",
        "tier": "Standard",
    },
    {
        "identifier": "agent@support-agent.demo",
        "sub": "STAFF-AGENT-01",
        "email": "agent@support-agent.demo",
        "name": "Marc Support Agent",
        "role": "agent",
        "tier": "Staff",
    },
    {
        "identifier": "supervisor@support-agent.demo",
        "sub": "STAFF-SUP-01",
        "email": "supervisor@support-agent.demo",
        "name": "Claire Supervisor",
        "role": "supervisor",
        "tier": "Staff",
    },
    {
        "identifier": "admin@support-agent.demo",
        "sub": "STAFF-ADMIN-01",
        "email": "admin@support-agent.demo",
        "name": "Teddy Admin",
        "role": "admin",
        "tier": "Staff",
    },
]


def list_public_demo_accounts() -> List[Dict[str, Any]]:
    """Return synthetic account directory without secrets or passwords."""
    return [dict(acc) for acc in DEMO_ACCOUNTS]


def authenticate_demo_user(identifier: str, password: str) -> Optional[Dict[str, Any]]:
    """Verify synthetic user credentials using constant-time password comparison."""
    ident_norm = (identifier or "").strip().lower()
    if not ident_norm or not hmac.compare_digest(password or "", _DEMO_PASSWORD):
        return None
    for acc in DEMO_ACCOUNTS:
        if (
            acc["identifier"].lower() == ident_norm
            or acc["sub"].lower() == ident_norm
            or acc["email"].lower() == ident_norm
        ):
            return dict(acc)
    return None


def create_access_token(
    user_dict: Dict[str, Any],
    expires_minutes: Optional[int] = None,
) -> str:
    """Issue a signed HS256 JWT carrying immutable `sub` and `role` claims."""
    now = datetime.now(timezone.utc)
    ttl = expires_minutes if expires_minutes is not None else JWT_EXP_MINUTES
    payload = {
        "sub": user_dict["sub"],
        "role": user_dict["role"],
        "email": user_dict.get("email", ""),
        "name": user_dict.get("name", ""),
        "tier": user_dict.get("tier", "Standard"),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl)).timestamp()),
        "iss": "support-agent-auth",
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def verify_cognito_jwt(token: str) -> Dict[str, Any]:
    """
    Production AWS Cognito JWKS token verification hook (activated when AUTH_MODE=cognito).
    Extracts Cognito `sub` and `cognito:groups` / `custom:role`.
    """
    global _jwks_client
    if not COGNITO_JWKS_URL:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="COGNITO_JWKS_URL is not configured for AUTH_MODE=cognito.",
        )
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(COGNITO_JWKS_URL)

    signing_key = _jwks_client.get_signing_key_from_jwt(token)
    decode_kwargs: Dict[str, Any] = {
        "algorithms": ["RS256"],
    }
    if COGNITO_AUDIENCE:
        decode_kwargs["audience"] = COGNITO_AUDIENCE
    if COGNITO_ISSUER:
        decode_kwargs["issuer"] = COGNITO_ISSUER

    payload = jwt.decode(token, signing_key.key, **decode_kwargs)
    groups = payload.get("cognito:groups", [])
    role = payload.get("custom:role") or (groups[0] if groups else "customer")
    return {
        "sub": payload["sub"],
        "role": role,
        "email": payload.get("email", ""),
        "name": payload.get("name", payload["sub"]),
        "tier": payload.get("custom:tier", "Standard"),
        "auth_provider": "cognito",
    }


def decode_token(token: str) -> Dict[str, Any]:
    """Decode and validate a Bearer JWT according to active `AUTH_MODE`."""
    if not token or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        if os.getenv("AUTH_MODE", AUTH_MODE) == "cognito":
            user = verify_cognito_jwt(token)
        else:
            payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            sub = payload.get("sub")
            if not sub:
                raise jwt.InvalidTokenError("Token missing 'sub' claim")
            user = {
                "sub": str(sub),
                "role": str(payload.get("role", "customer")),
                "email": str(payload.get("email", "")),
                "name": str(payload.get("name", sub)),
                "tier": str(payload.get("tier", "Standard")),
                "auth_provider": "local_jwt",
            }
        return user
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has expired.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid authentication token: {exc}",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(_bearer_scheme),
) -> Dict[str, Any]:
    """FastAPI dependency returning verified JWT user claims or raising HTTP 401."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required (Authorization: Bearer <token>).",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return decode_token(credentials.credentials)


def require_roles(*allowed_roles: str) -> Callable[..., Dict[str, Any]]:
    """FastAPI RBAC dependency enforcing that current user holds one of `allowed_roles`."""
    allowed = set(allowed_roles)

    def _check_role(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        user_role = user.get("role", "")
        if user_role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Access denied for role '{user_role}'. "
                    f"Required role(s): {', '.join(sorted(allowed))}."
                ),
            )
        return user

    return _check_role
