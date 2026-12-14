"""Repo CRUD and write-only credentials.

Responses expose has_credentials and cred_kind only. The credentials routes
read the raw JSON and validate by hand: a Pydantic body model would echo the
submitted values in its 422, leaking the token or SSH key.
"""

from __future__ import annotations

import json
import re

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, field_validator
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from .. import secretbox
from ..db import session_scope
from ..models import Project, Repo, RepoCredKind, Story, StoryStatus, utcnow

router = APIRouter(prefix="/repos", tags=["repos"])

_SCP_URL = re.compile(r"^git@[^\s:/]+:\S+$")


def _check_clone_url(value: str) -> str:
    ok = (
        (value.startswith("https://") and len(value) > len("https://"))
        or (value.startswith("ssh://") and len(value) > len("ssh://"))
        or bool(_SCP_URL.match(value))
    )
    if not ok or any(c.isspace() for c in value):
        raise ValueError("clone_url must be https://..., ssh://... or git@host:path")
    return value


class RepoCreate(BaseModel):
    name: str
    clone_url: str
    default_branch: str = "main"
    write_allowed: bool = False
    path_filter: list[str] = []

    @field_validator("clone_url")
    @classmethod
    def _url(cls, v: str) -> str:
        return _check_clone_url(v)


class RepoUpdate(BaseModel):
    name: str | None = None
    clone_url: str | None = None
    default_branch: str | None = None
    write_allowed: bool | None = None
    path_filter: list[str] | None = None

    @field_validator("clone_url")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        return None if v is None else _check_clone_url(v)


def _repo_out(repo: Repo) -> dict:
    return {
        "id": repo.id,
        "name": repo.name,
        "clone_url": repo.clone_url,
        "default_branch": repo.default_branch,
        "write_allowed": repo.write_allowed,
        "path_filter": json.loads(repo.path_filter or "[]"),
        "has_credentials": repo.cred_blob is not None,
        "cred_kind": repo.cred_kind,
        "status": repo.status,
        "created_at": repo.created_at,
        "updated_at": repo.updated_at,
    }


def _get_repo(db: Session, repo_id: str) -> Repo:
    repo = db.get(Repo, repo_id)
    if repo is None:
        raise HTTPException(status_code=404, detail="repo not found")
    return repo


def _name_taken(db: Session, name: str, except_id: str | None = None) -> bool:
    other = db.exec(select(Repo).where(Repo.name == name)).first()
    return other is not None and other.id != except_id


@router.post("", status_code=status.HTTP_201_CREATED)
def create_repo(payload: RepoCreate, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        if _name_taken(db, payload.name):
            raise HTTPException(status_code=409, detail=f"repo name already exists: {payload.name}")
        repo = Repo(
            name=payload.name,
            clone_url=payload.clone_url,
            default_branch=payload.default_branch,
            write_allowed=payload.write_allowed,
            path_filter=json.dumps(payload.path_filter),
        )
        db.add(repo)
        try:
            db.flush()
        except IntegrityError:
            raise HTTPException(
                status_code=409, detail=f"repo name already exists: {payload.name}"
            ) from None
        return _repo_out(repo)


@router.get("")
def list_repos(request: Request) -> list[dict]:
    with session_scope(request.app.state.engine) as db:
        return [_repo_out(r) for r in db.exec(select(Repo).order_by(Repo.name)).all()]


@router.get("/{repo_id}")
def get_repo(repo_id: str, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        return _repo_out(_get_repo(db, repo_id))


@router.patch("/{repo_id}")
def update_repo(repo_id: str, payload: RepoUpdate, request: Request) -> dict:
    with session_scope(request.app.state.engine) as db:
        repo = _get_repo(db, repo_id)
        if payload.name is not None:
            if _name_taken(db, payload.name, repo.id):
                raise HTTPException(
                    status_code=409, detail=f"repo name already exists: {payload.name}"
                )
            repo.name = payload.name
        for field in ("clone_url", "default_branch", "write_allowed"):
            value = getattr(payload, field)
            if value is not None:
                setattr(repo, field, value)
        if payload.path_filter is not None:
            repo.path_filter = json.dumps(payload.path_filter)
        repo.updated_at = utcnow()
        db.add(repo)
        db.flush()
        return _repo_out(repo)


@router.delete("/{repo_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_repo(repo_id: str, request: Request) -> Response:
    with session_scope(request.app.state.engine) as db:
        repo = _get_repo(db, repo_id)
        prefix = f"repo:{repo.name}"
        finished = (StoryStatus.DONE, StoryStatus.SUPERSEDED)
        blocking = [
            s.id
            for s in db.exec(select(Story).where(Story.status.not_in(finished))).all()
            if repo.name in json.loads(s.repo_pins or "{}")
            or any(r.strip() == prefix or r.strip().startswith(prefix + "@")
                   for r in json.loads(s.refs or "[]"))
        ]
        if blocking:
            ids = ", ".join(blocking)
            raise HTTPException(
                status_code=409,
                detail=f"repo {repo.name} is referenced by unfinished stories: {ids}",
            )
        primary = [p.id for p in db.exec(select(Project)).all() if p.primary_repo_id == repo.id]
        if primary:
            raise HTTPException(
                status_code=409,
                detail=f"repo {repo.name} is the primary repo of projects: {', '.join(primary)}",
            )
        listing = [
            p.id
            for p in db.exec(select(Project)).all()
            if repo.id in json.loads(p.extra_repo_ids or "[]")
        ]
        if listing:
            raise HTTPException(
                status_code=409,
                detail=f"repo {repo.name} is listed by projects: {', '.join(listing)}",
            )
        db.delete(repo)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _nonempty(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=422, detail=f"{key} must be a non-empty string")
    return value


@router.post("/{repo_id}/credentials")
async def set_credentials(repo_id: str, request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=422, detail="body must be a JSON object") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    keys = set(body)
    if keys == {"token"}:
        blob = secretbox.encrypt(_nonempty(body, "token"))
        kind = RepoCredKind.TOKEN
    elif keys == {"ssh_private_key", "known_hosts"}:
        blob = secretbox.seal_ssh(
            _nonempty(body, "ssh_private_key"), _nonempty(body, "known_hosts")
        )
        kind = RepoCredKind.SSH
    else:
        raise HTTPException(
            status_code=422,
            detail="body must be exactly {token} or {ssh_private_key, known_hosts}",
        )
    with session_scope(request.app.state.engine) as db:
        repo = _get_repo(db, repo_id)
        repo.cred_blob = blob
        repo.cred_kind = kind
        repo.updated_at = utcnow()
        db.add(repo)
        db.flush()
        return _repo_out(repo)


@router.delete("/{repo_id}/credentials", status_code=status.HTTP_204_NO_CONTENT)
def clear_credentials(repo_id: str, request: Request) -> Response:
    with session_scope(request.app.state.engine) as db:
        repo = _get_repo(db, repo_id)
        repo.cred_blob = None
        repo.cred_kind = RepoCredKind.NONE
        repo.updated_at = utcnow()
        db.add(repo)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
