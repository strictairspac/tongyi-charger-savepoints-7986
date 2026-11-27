"""操作记录的写入与游标分页。

设计要点（与在线按月迁移配套）：

* 原编号 ``id`` 全局单调，分页只按它倒序，不依赖时间戳。
* 一次“查阅”在首次打开时固定两件事：数据来源（迁移期读旧表，切换后读分表）
  和高水位（打开瞬间已入库的最大 id），编码进游标。后续翻页只取
  ``id <= 高水位`` 的行，因此查阅进行中并发写入的新记录不会混进来（留给下一
  次查阅），也不会让分页漏号或重号；跨月分表同样按 id 衔接，天然不漏不重。
* PostgreSQL 的镜像/改路由由 v002 的触发器完成，应用始终写旧表即可。
* SQLite/MySQL 没有触发器，这里用应用层镜像（迁移期双写）和改路由（切换后只
  写分表）模拟同一语义，迁移服务与读侧代码完全共用。
"""
import base64
import json
import time
from time import time as _now

from sqlalchemy import insert, select, text

from src.models.audit import audit
from src.models.audit_archive import audit_events_part
from src.services.audit_months import month_bucket, portable_table_name

_STATE_TTL = 2.0
_phase_cache = {"at": 0.0, "phase": None}


def reset_phase_cache():
    _phase_cache["at"] = 0.0
    _phase_cache["phase"] = None


def current_phase(db):
    """读取迁移阶段，带短 TTL 缓存，避免每条便携写入都查一次台账。"""
    now = time.monotonic()
    if _phase_cache["phase"] is None or now - _phase_cache["at"] > _STATE_TTL:
        row = db.execute(text("SELECT phase FROM audit_migration_state WHERE id = 1")).first()
        _phase_cache["phase"] = row[0] if row else "not_started"
        _phase_cache["at"] = now
    return _phase_cache["phase"]


def record(db, action, actor, entity, entity_id):
    """登记一笔操作记录。

    PostgreSQL 由 AFTER INSERT 触发器负责镜像/改路由；便携方言在此显式处理。
    两种路径都保证旧表与分表的 id 一致（迁移期双写时以旧表自增 id 为准）。
    """
    if db.dialect.name == "postgresql":
        db.execute(insert(audit).values(
            action=action, actor=actor, entity=entity,
            entity_id=entity_id, created_at=int(_now()),
        ))
        return
    _record_portable(db, action, actor, entity, entity_id)


def _record_portable(db, action, actor, entity, entity_id):
    from migrations.v002_audit_partition import ensure_portable_partition

    created_at = int(_now())
    bucket = month_bucket(created_at)
    ensure_portable_partition(db, bucket)
    table = portable_table_name(bucket)
    params = {"action": action, "actor": actor, "entity": entity,
              "entity_id": entity_id, "created_at": created_at, "bucket": bucket}
    phase = current_phase(db)

    if phase == "switched":
        # 切换后只进分表；便携路径的新 id 由分表侧接续。
        next_id = db.execute(text("SELECT COALESCE(MAX(id), 0) + 1 FROM audit_events_part")).scalar_one()
        db.execute(text(f"""
            INSERT INTO {table} (id, action, actor, entity, entity_id, created_at, bucket)
            VALUES (:id, :action, :actor, :entity, :entity_id, :created_at, :bucket)
        """), {**params, "id": next_id})
        return

    # 迁移期（未开始/回填中/已回填待切换）：先写旧表拿到自增 id，再幂等镜像。
    result = db.execute(insert(audit).values(
        action=action, actor=actor, entity=entity, entity_id=entity_id, created_at=created_at,
    ))
    new_id = result.inserted_primary_key[0]
    # ON CONFLICT DO NOTHING 口径：与后台回填并发时，先到的一方落库即可。
    if db.dialect.name == "sqlite":
        db.execute(text(f"""
            INSERT OR IGNORE INTO {table} (id, action, actor, entity, entity_id, created_at, bucket)
            VALUES (:id, :action, :actor, :entity, :entity_id, :created_at, :bucket)
        """), {**params, "id": new_id})
    else:
        db.execute(text(f"""
            INSERT IGNORE INTO {table} (id, action, actor, entity, entity_id, created_at, bucket)
            VALUES (:id, :action, :actor, :entity, :entity_id, :created_at, :bucket)
        """), {**params, "id": new_id})


# --------------------------------------------------------------------------- #
# 游标：固定“来源 + 高水位”，让一次查阅看到打开时已入库的确定性快照。
# ---------------------------------------------------------------------------
def encode_cursor(source, high_water, last_id):
    payload = {"s": source, "h": int(high_water), "l": int(last_id)}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(token):
    try:
        padded = token + "=" * (-len(token) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
        source, high_water, last_id = payload["s"], int(payload["h"]), int(payload["l"])
        if source not in ("legacy", "part") or high_water < 0 or last_id < 0:
            raise ValueError
        return source, high_water, last_id
    except (ValueError, KeyError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError("分页游标无效") from exc


def _max_id(db, table_expr):
    return db.execute(select(table_expr.c.id).order_by(table_expr.c.id.desc()).limit(1)).scalar()


def open_page(db, limit):
    """首次查阅：按当前迁移阶段选来源并冻结高水位。"""
    phase = current_phase(db)
    if phase == "switched":
        source, table_expr = "part", audit_events_part
    else:
        source, table_expr = "legacy", audit
    high_water = _max_id(db, table_expr)
    if high_water is None:
        return [], None
    # 首页含高水位本身（闭区间）。
    return _query_page(db, source, table_expr, high_water, high_water, limit, inclusive=True)


def page_after(db, cursor, limit):
    source, high_water, last_id = decode_cursor(cursor)
    table_expr = audit_events_part if source == "part" else audit
    # 续页严格小于上一页最后一笔的 id（开区间），避免重复；再叠高水位兜底。
    return _query_page(db, source, table_expr, high_water, last_id, limit, inclusive=False)


def _query_page(db, source, table_expr, high_water, last_id, limit, inclusive):
    bound = min(high_water, last_id)
    condition = table_expr.c.id <= bound if inclusive else table_expr.c.id < bound
    statement = (
        select(table_expr)
        .where(condition)
        .order_by(table_expr.c.id.desc())
        .limit(limit + 1)
    )
    rows = [dict(row) for row in db.execute(statement).mappings()]
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor(source, high_water, rows[-1]["id"])
    # 分表行多出 bucket 列，对外保持与旧表一致的字段集合。
    for row in rows:
        row.pop("bucket", None)
    return rows, next_cursor


def history(db, limit):
    """兼容旧调用：返回最近 limit 笔（无游标）。"""
    rows, _ = open_page(db, limit)
    return rows
