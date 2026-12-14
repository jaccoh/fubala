"""Build reports: one row per pushed image (repo, tag) -> commit.

Build workflows POST here with the global token or the builds-only token
(accepted on this one route, see ApiAuthMiddleware). Tags are immutable.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from ..db import session_scope
from ..models import Build, Project, Repo

router = APIRouter(prefix="/builds", tags=["builds"])


class BuildReport(BaseModel):
    repo: str
    commit_sha: str
    image: str
    tag: str
    built_at: datetime


class BuildOut(BuildReport):
    id: int
    project_id: str
    received_at: datetime


def _out(row: Build) -> BuildOut:
    # built inside the session: its commit on exit would expire the row
    return BuildOut.model_validate(row, from_attributes=True)


def resolve_build(db: Session, repo: str, tag: str) -> Build | None:
    """The build recorded for (repo, tag), or None."""
    return db.exec(select(Build).where(Build.repo == repo, Build.tag == tag)).first()


@router.post("", response_model=BuildOut)
def record_build(body: BuildReport, request: Request, response: Response) -> BuildOut:
    with session_scope(request.app.state.engine) as db:
        project = db.exec(
            select(Project).join(Repo, Repo.id == Project.primary_repo_id).where(
                Repo.name == body.repo
            )
        ).first()
        if project is None:
            raise HTTPException(status_code=404, detail="repo not found")
        existing = resolve_build(db, body.repo, body.tag)
        if existing is not None:
            if existing.commit_sha != body.commit_sha:
                raise HTTPException(
                    status_code=409,
                    detail="tag already recorded for another commit",
                )
            return _out(existing)
        row = Build(project_id=project.id, **body.model_dump())
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail="tag already recorded") from None
        db.refresh(row)
        response.status_code = 201
        return _out(row)


@router.get("", response_model=list[BuildOut])
def list_builds(
    request: Request,
    repo: str | None = None,
    limit: int = Query(50, ge=1, le=500),
) -> list[BuildOut]:
    with session_scope(request.app.state.engine) as db:
        stmt = select(Build)
        if repo:
            stmt = stmt.where(Build.repo == repo)
        stmt = stmt.order_by(Build.built_at.desc(), Build.id.desc()).limit(limit)
        return [_out(b) for b in db.exec(stmt).all()]
