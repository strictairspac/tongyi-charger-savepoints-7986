from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import text

from src.config.resources import cache, engine
from src.controllers.access import identity
from src.domain.scenario import CONFIG
from src.services import audit_migration, audit_store

router = APIRouter(tags=["System"])


@router.get("/health")
def health():
    with engine.connect() as db:
        db.execute(text("SELECT 1"))
    cache.ping()
    return {"status": "healthy", "engine": engine.dialect.name}


@router.get("/workbench")
def workbench():
    return {**CONFIG, "engine": "PostgreSQL 16" if engine.dialect.name == "postgresql" else "MySQL 8.0"}


def _serve(db, cursor, limit):
    if cursor:
        try:
            rows, next_cursor = audit_store.page_after(db, cursor, limit)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        rows, next_cursor = audit_store.open_page(db, limit)
    return rows, next_cursor


@router.get("/audit", dependencies=[Depends(identity)])
def recent_events(response: Response, limit: int = Query(default=25, ge=1, le=100),
                  cursor: str | None = Query(default=None)):
    """操作记录倒序分页。

    - 不带 cursor：开启一次新查阅，按打开瞬间已入库的最大 id 冻结快照，后续并发
      写入不进入本次查阅；还有更早记录时通过 ``X-Next-Cursor`` 给出下一页游标。
    - 带 cursor：在同一次查阅里继续向前翻，跨月分表也按原编号衔接，不漏不重。
    """
    with engine.connect() as db:
        rows, next_cursor = _serve(db, cursor, limit)
    if next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
    return rows


@router.get("/audit/migration", dependencies=[Depends(identity)])
def migration_status():
    """迁移台账：阶段、断点、对账摘要，供运维确认是否已切换。"""
    with engine.connect() as db:
        return audit_migration.get_state(db)
