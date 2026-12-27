"""Operator gate for the API's mutating and expensive routes.

The routes that write state (feedback, dismissals, the saved watchlist, the
ratings CSV) or start heavy work (dataset downloads, pipeline runs, retrains)
depend on ``require_operator``. ``access.open_to_everyone`` in config.yaml
decides what that means: when it is true, everyone may use them and no token is
needed. When it is false or missing, they belong to the operator alone, as follows.

The gate fails closed. ``IMDB_OPERATOR_TOKEN`` is read from the environment on
every request rather than through the cached ``Settings``. When it is unset,
blank or shorter than ``MIN_OPERATOR_TOKEN_LENGTH`` characters, operator
actions are disabled for everyone and gated routes answer 403, whatever token
the request carries. Otherwise a request must present the token, either as
``X-Operator-Token: <token>`` or as ``Authorization: Bearer <token>``, or it
gets 401.

The token is never logged, echoed or reported; ``operator_enabled()`` only
says whether one is configured.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import get_settings

OPERATOR_TOKEN_ENV = "IMDB_OPERATOR_TOKEN"
OPERATOR_TOKEN_HEADER = "X-Operator-Token"
MIN_OPERATOR_TOKEN_LENGTH = 24

OPERATOR_DISABLED_DETAIL = "operator actions are disabled on this deployment"
OPERATOR_UNAUTHORIZED_DETAIL = "a valid operator token is required"

# auto_error=False: a missing credential must reach require_operator, which
# decides between 403 (gate disabled) and 401 (gate enabled, no valid token).
# The two schemes are alternatives; either one carrying the token is enough.
_bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="OperatorBearer",
    description="Operator token as `Authorization: Bearer <token>`.",
)
_token_header_scheme = APIKeyHeader(
    name=OPERATOR_TOKEN_HEADER,
    auto_error=False,
    scheme_name="OperatorToken",
    description="Operator token in the `X-Operator-Token` header.",
)


def _configured_token() -> str | None:
    """The operator token, or None when operator actions are disabled."""
    token = os.environ.get(OPERATOR_TOKEN_ENV, "").strip()
    return token if len(token) >= MIN_OPERATOR_TOKEN_LENGTH else None


def open_to_everyone() -> bool:
    """Whether this deployment lets everyone start runs and change things, without a token."""
    return get_settings().access.open_to_everyone


def operator_enabled() -> bool:
    """Whether a usable operator token is configured. Says nothing about the token."""
    return _configured_token() is not None


def operator_gate_state() -> str:
    """One line for the startup log explaining whether the gate is open."""
    if open_to_everyone():
        return "open to everyone, no operator token needed (access.open_to_everyone in config.yaml)"
    raw = os.environ.get(OPERATOR_TOKEN_ENV, "").strip()
    if not raw:
        return f"operator actions disabled: {OPERATOR_TOKEN_ENV} is not set"
    if len(raw) < MIN_OPERATOR_TOKEN_LENGTH:
        return (
            f"operator actions disabled: {OPERATOR_TOKEN_ENV} is shorter than "
            f"{MIN_OPERATOR_TOKEN_LENGTH} characters"
        )
    return "operator actions enabled"


def _digest(value: str) -> bytes:
    # Comparing fixed-length digests keeps the comparison constant-time even
    # when the lengths differ, and never raises on non-ASCII input the way
    # hmac.compare_digest does for str arguments.
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def require_operator(
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
    header_token: Annotated[str | None, Depends(_token_header_scheme)],
) -> None:
    """FastAPI dependency: let the request through only with the operator token.

    Lets everyone through where the deployment is open to everyone. Otherwise 403
    when operator actions are disabled on this deployment, even if a token is sent;
    401 (with ``WWW-Authenticate: Bearer``) when they are enabled and neither header
    carries the configured token.
    """
    if open_to_everyone():
        return
    expected = _configured_token()
    if expected is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=OPERATOR_DISABLED_DETAIL,
        )

    presented = [
        value.strip()
        for value in (header_token, bearer.credentials if bearer else None)
        if value and value.strip()
    ]
    want = _digest(expected)
    matched = False
    for candidate in presented:
        # No short-circuit: every presented value is compared.
        matched |= hmac.compare_digest(_digest(candidate), want)
    if not matched:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=OPERATOR_UNAUTHORIZED_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )
