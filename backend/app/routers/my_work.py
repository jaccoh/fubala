from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from ..db import session_scope
from ..models import utcnow
from ..my_work import UnknownNameError, build_my_work

router = APIRouter(tags=["my_work"])


@router.get("/my_work")
def my_work(request: Request, as_: str = Query(alias="as")) -> dict:
    """What waits on a coordinator or the owner, ordered by kind rank and
    oldest first. 404 lists the known names."""
    with session_scope(request.app.state.engine) as db:
        try:
            return build_my_work(db, as_.strip(), utcnow())
        except UnknownNameError as e:
            raise HTTPException(
                status_code=404,
                detail=f"unknown name {e.name!r}; known names: {', '.join(e.known)}",
            ) from None
