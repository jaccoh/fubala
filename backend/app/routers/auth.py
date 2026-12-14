"""API token management endpoints (generate / rotate / clear / session cookie).

The full token is returned by `POST /auth/token` **exactly once** — it is never
echoed by `GET /settings`, which only carries a 4-character hint. Rotation
invalidates every Bearer-configured client (MCP included) until their env is
updated; the session cookie rotates automatically because it is an HMAC of the
token.
"""

from __future__ import annotations

import json
import secrets as _secrets
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlmodel import Session, select

from ..auth import (
    SESSION_COOKIE,
    caller_role,
    generate_token,
    human_session_value,
    is_loopback,
    require_human,
    require_human_token,
    session_value,
    token_hash,
    verify,
)
from ..models import AppSetting, HumanToken, utcnow
from ..settings_store import (
    get_api_token,
    get_builds_token_hash,
    set_api_token,
    set_builds_token_hash,
    unrevoked_human_hashes,
)

OWNER_BOOTSTRAP_USED_KEY = "owner_bootstrap_used"

router = APIRouter(prefix="/auth", tags=["auth"])


class TokenOut(BaseModel):
    token: str
    hint: str | None
    rotated: bool


class TokenStatus(BaseModel):
    hint: str | None


def _hint(token: str | None) -> str | None:
    return token[-4:] if token else None


@router.post("/token", response_model=TokenOut)
def rotate_token(request: Request) -> TokenOut:
    """Generate a new token, replacing any existing one (rotate)."""
    previous = get_api_token(request.app.state.engine)
    token = generate_token()
    set_api_token(request.app.state.engine, token)
    return TokenOut(token=token, hint=_hint(token), rotated=previous is not None)


@router.post(
    "/builds-token",
    response_model=TokenOut,
    dependencies=[
        Depends(
            require_human(
                "rotate builds token",
                "ask a human to rotate the builds token in Settings",
            )
        )
    ],
)
def rotate_builds_token(request: Request) -> TokenOut:
    """Generate the builds-only token (accepted by POST /builds alone). Only
    its hash is stored; the clear value is returned this once."""
    engine = request.app.state.engine
    previous = get_builds_token_hash(engine)
    token = generate_token()
    set_builds_token_hash(engine, token_hash(token))
    return TokenOut(token=token, hint=_hint(token), rotated=previous is not None)


@router.delete("/token", response_model=TokenStatus)
def delete_token(request: Request) -> TokenStatus:
    """Clear the stored token: every Bearer client stops working until a new
    token is generated. Loopback/session clients are unaffected."""
    set_api_token(request.app.state.engine, None)
    return TokenStatus(hint=None)


@router.get("/token", response_model=TokenStatus)
def token_status(request: Request) -> TokenStatus:
    """Token hint (last 4 chars) — never the token itself."""
    return TokenStatus(hint=_hint(get_api_token(request.app.state.engine)))


@router.post("/session")
def create_session(request: Request, response: Response) -> dict:
    """Mint the HttpOnly session cookie for *this* browser.

    Two ways in:

    * a loopback client (the local UI just works; needs a configured token,
      else 409), or
    * a remote client presenting a valid ``Authorization: Bearer`` token —
      this is the browser sign-in path: paste the token once, get the
      cookie, let the Bearer header go away.

    Anything else is 401. The cookie value is an HMAC of the API token, so it
    stays valid exactly as long as the token does. `Secure` is set only when
    the request arrived over HTTPS (``X-Forwarded-Proto: https`` behind the
    reverse proxy): LAN HTTP is a supported deployment; treat the LAN as the
    trust boundary. A forged ``X-Forwarded-Proto`` can at worst add `Secure`
    to the cookie — it never bypasses authentication.
    """
    secure = request.headers.get("x-forwarded-proto", "").lower() == "https"
    client = request.client
    authorization = request.headers.get("authorization", "")
    scheme, _, credential = authorization.partition(" ")
    bearer = credential.strip() if scheme.strip().lower() == "bearer" else ""
    if bearer:
        digest = token_hash(bearer)
        if digest in unrevoked_human_hashes(request.app.state.engine):
            response.set_cookie(
                SESSION_COOKIE,
                human_session_value(digest),
                httponly=True,
                samesite="lax",
                secure=secure,
            )
            return {"ok": True, "cookie": SESSION_COOKIE}
    if is_loopback(client.host if client else None):
        token = get_api_token(request.app.state.engine)
        if not token:
            raise HTTPException(status_code=409, detail="no API token configured")
        _set_session_cookie(response, token, secure)
        return {"ok": True, "cookie": SESSION_COOKIE}

    # Non-loopback: prove knowledge of the API token, get the cookie in return.
    stored = get_api_token(request.app.state.engine)
    # missing / malformed / invalid / unconfigured all look identical on
    # purpose — no oracle about which part was wrong (and the header value is
    # never logged: a submitted Bearer is itself a secret)
    if not verify(bearer, stored):
        raise HTTPException(status_code=401, detail="authentication required")
    _set_session_cookie(response, stored, secure)
    return {"ok": True, "cookie": SESSION_COOKIE}


def _set_session_cookie(response: Response, token: str, secure: bool) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session_value(token),
        httponly=True,
        samesite="lax",
        secure=secure,
    )


class BootstrapIn(BaseModel):
    label: str
    secret: str = ""


@router.post("/bootstrap")
def bootstrap(body: BootstrapIn, request: Request) -> dict:
    """Issue the first human token with the single-use owner secret. The Bearer
    is never treated as authority here."""
    engine = request.app.state.engine
    if unrevoked_human_hashes(engine):
        raise HTTPException(status_code=409, detail="a human token already exists")
    configured = getattr(request.app.state, "owner_bootstrap_hash", None)
    submitted = token_hash(body.secret) if body.secret else None
    if (
        not configured
        or not submitted
        or not _secrets.compare_digest(submitted, configured)
    ):
        raise HTTPException(status_code=403, detail="bootstrap refused")
    token = generate_token()
    with Session(engine) as db:
        row = db.get(AppSetting, OWNER_BOOTSTRAP_USED_KEY)
        used = json.loads(row.value) if row else []
        if configured in used:
            raise HTTPException(status_code=403, detail="bootstrap refused")
        used.append(configured)
        if row:
            row.value = json.dumps(used)
            db.add(row)
        else:
            db.add(AppSetting(key=OWNER_BOOTSTRAP_USED_KEY, value=json.dumps(used)))
        db.add(
            HumanToken(
                label=body.label, token_hash=token_hash(token), hint=_hint(token) or ""
            )
        )
        db.commit()
    return {"token": token, "hint": _hint(token)}


_HUMAN_ONLY = require_human_token(
    "manage human tokens", "sign in with a human token"
)


class HumanTokenItem(BaseModel):
    id: int
    label: str
    hint: str
    created_at: datetime
    revoked_at: datetime | None


class HumanTokenIssued(BaseModel):
    id: int
    label: str
    hint: str
    created_at: datetime
    token: str


class HumanTokenIn(BaseModel):
    label: str


def _item(row: HumanToken) -> HumanTokenItem:
    return HumanTokenItem(
        id=row.id,
        label=row.label,
        hint=row.hint,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
    )


@router.post(
    "/human-tokens",
    response_model=HumanTokenIssued,
    dependencies=[Depends(_HUMAN_ONLY)],
)
def issue_human_token(body: HumanTokenIn, request: Request) -> HumanTokenIssued:
    """Issue a human token. The only response that carries a token value."""
    label = body.label.strip()
    if not label:
        raise HTTPException(status_code=422, detail="label must not be empty")
    token = generate_token()
    with Session(request.app.state.engine) as db:
        row = HumanToken(
            label=label, token_hash=token_hash(token), hint=_hint(token) or ""
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return HumanTokenIssued(
            id=row.id,
            label=row.label,
            hint=row.hint,
            created_at=row.created_at,
            token=token,
        )


@router.get(
    "/human-tokens",
    response_model=list[HumanTokenItem],
    dependencies=[Depends(_HUMAN_ONLY)],
)
def list_human_tokens(request: Request) -> list[HumanTokenItem]:
    with Session(request.app.state.engine) as db:
        rows = db.exec(select(HumanToken).order_by(HumanToken.id)).all()
        return [_item(r) for r in rows]


@router.delete(
    "/human-tokens/{token_id}",
    response_model=HumanTokenItem,
    dependencies=[Depends(_HUMAN_ONLY)],
)
def revoke_human_token(token_id: int, request: Request) -> HumanTokenItem:
    """Revoke a human token (idempotent). The last unrevoked one is refused:
    the install would fall back to bootstrap with its secret already used."""
    with Session(request.app.state.engine) as db:
        row = db.get(HumanToken, token_id)
        if row is None:
            raise HTTPException(status_code=404, detail="human token not found")
        if row.revoked_at is None:
            alive = db.exec(
                select(HumanToken).where(HumanToken.revoked_at.is_(None))
            ).all()
            if len(alive) <= 1:
                raise HTTPException(
                    status_code=409, detail="cannot revoke the last human token"
                )
            row.revoked_at = utcnow()
            db.add(row)
            db.commit()
            db.refresh(row)
        return _item(row)


@router.get("/whoami")
def whoami(request: Request) -> dict:
    return {
        "role": caller_role(request),
        "bootstrap": bool(getattr(request.state, "bootstrap", False)),
    }
