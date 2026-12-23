"""Administrative safe diagnostics, no file-path input, business mutations or export."""
from uuid import UUID
from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from app.auth.auth import require_admin
from app.core.config import settings
from app.core.database import get_db
from app.generation.timeline_models import TimelineResponse
from app.generation.timeline_service import read_timeline

router = APIRouter(prefix=f"{settings.api_prefix}/admin", tags=["admin"], dependencies=[Depends(require_admin)])


@router.get("/generation-runs/{run_id}/timeline", response_model=TimelineResponse)
def get_generation_timeline(run_id: UUID, page_size: int = Query(50, alias="pageSize", ge=1, le=100),
                           cursor: str | None = Query(None, max_length=1024), db: Session = Depends(get_db)):
    # FastAPI's existing synchronous worker path keeps both SQL and bounded file IO off the event loop.
    return JSONResponse(read_timeline(db, str(run_id), page_size=page_size, cursor=cursor),
                        headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
