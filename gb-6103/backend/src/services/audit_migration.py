r"""操作记录按月分表的在线迁移。

阶段机（audit_migration_state 单行台账）：

    not_started -> running -> backfilled -> switched
                     \----------> failed （可随时重跑，从 last_id 断点续传）

关键保证：
* 迁移期间业务照常写入：迁移期旧表的新行由触发器/应用层实时镜像进分表，后台
  回填只搬运历史行，两者都按 id 幂等（ON CONFLICT DO NOTHING），互不覆盖。
* 可恢复：每搬运一批就提交一次并推进 last_id；中断后重跑从 last_id 之后继续。
* 对账才切换：按归属月逐桶比对旧表与分表的行数和 SHA-256 内容摘要，任何一桶
  缺失或不一致都不会切换，阶段置 failed 并写明差异。
* 切换不影响翻到一半的查阅：切换只改“新写入的落点”和“新查阅的来源”，已发出
  的游标里带着来源（legacy），旧查阅继续读冻结的旧表翻完。
"""
import hashlib
import logging
import os
from time import time

from sqlalchemy import text

from src.services import audit_store
from src.services.audit_months import bucket_bounds, month_bucket, portable_table_name

logger = logging.getLogger("audit-migration")

BATCH_SIZE = int(os.environ.get("AUDIT_MIGRATE_BATCH", "500"))
STATE_ID = 1

# 允许测试在每个回填批次后注入故障（中断），验证断点续传。
FAULT_AFTER_BATCH = None


class ReconcileError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# 台账读写
# --------------------------------------------------------------------------- #
def get_state(db):
    row = db.execute(text(
        "SELECT id, phase, last_id, legacy_count, part_count, reconcile_note, switched_at, updated_at "
        "FROM audit_migration_state WHERE id = :i"
    ), {"i": STATE_ID}).mappings().first()
    return dict(row) if row else None


def _save_state(db, **changes):
    changes["updated_at"] = int(time())
    assignments = ", ".join(f"{k} = :{k}" for k in changes)
    db.execute(text(f"UPDATE audit_migration_state SET {assignments} WHERE id = :i"),
               {**changes, "i": STATE_ID})
    audit_store.reset_phase_cache()


def _acquire_lock(db):
    """尽量轻量地保证同一时刻只有一个迁移器在跑。"""
    if db.dialect.name == "postgresql":
        # 会话级咨询锁：连接关闭（含进程被 kill）自动释放，崩溃后下轮可重新获得。
        return db.execute(text("SELECT pg_try_advisory_lock(61031127)")).scalar_one()
    # 便携方言没有咨询锁；回填与对账都按 id 幂等，这里允许重入，确保硬崩溃留下
    # 的 running 台账不会把后续重跑永久挡住（并发互斥以 PostgreSQL 咨询锁为准）。
    return True


def _release_lock(db, held):
    if held and db.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_unlock(61031127)"))


# --------------------------------------------------------------------------- #
# 回填
# --------------------------------------------------------------------------- #
def _backfill_postgres(db, last_id):
    ensured = set()
    while True:
        rows = db.execute(text("""
            SELECT id, action, actor, entity, entity_id, created_at
            FROM audit_events
            WHERE id > :last
            ORDER BY id
            LIMIT :n
        """), {"last": last_id, "n": BATCH_SIZE}).mappings().all()
        if not rows:
            break
        for row in rows:
            bucket = month_bucket(row["created_at"])
            if bucket not in ensured:
                db.execute(text("SELECT audit_ensure_partition(:b)"), {"b": bucket})
                ensured.add(bucket)
            db.execute(text("""
                INSERT INTO audit_events_part (id, action, actor, entity, entity_id, created_at, bucket)
                VALUES (:id, :action, :actor, :entity, :entity_id, :created_at, :bucket)
                ON CONFLICT DO NOTHING
            """), {**dict(row), "bucket": bucket})
        last_id = rows[-1]["id"]
        _save_state(db, phase="running", last_id=last_id)
        db.commit()
        if FAULT_AFTER_BATCH is not None:
            FAULT_AFTER_BATCH()  # 测试钩子：模拟进程中断
    return last_id


def _backfill_portable(db, last_id):
    from migrations.v002_audit_partition import ensure_portable_partition

    ensured = set()
    while True:
        result = db.execute(text("""
            SELECT id, action, actor, entity, entity_id, created_at
            FROM audit_events
            WHERE id > :last
            ORDER BY id
            LIMIT :n
        """), {"last": last_id, "n": BATCH_SIZE}).mappings().all()
        rows = [dict(r) for r in result]
        if not rows:
            break
        ignore = "INSERT OR IGNORE" if db.dialect.name == "sqlite" else "INSERT IGNORE"
        for row in rows:
            bucket = month_bucket(row["created_at"])
            if bucket not in ensured:
                table = ensure_portable_partition(db, bucket)
                ensured.add(bucket)
            db.execute(text(f"""
                {ignore} INTO {table} (id, action, actor, entity, entity_id, created_at, bucket)
                VALUES (:id, :action, :actor, :entity, :entity_id, :created_at, :bucket)
            """), {**row, "bucket": bucket})
        last_id = rows[-1]["id"]
        _save_state(db, phase="running", last_id=last_id)
        db.commit()
        if FAULT_AFTER_BATCH is not None:
            FAULT_AFTER_BATCH()
    return last_id


# --------------------------------------------------------------------------- #
# 对账：逐归属月比对行数与内容摘要
# --------------------------------------------------------------------------- #
def _legacy_buckets(db):
    rows = db.execute(text("SELECT DISTINCT created_at FROM audit_events")).scalars()
    return sorted({month_bucket(ts) for ts in rows})


def _bucket_rows(db, source, bucket):
    lo, hi = bucket_bounds(bucket)
    if source == "legacy":
        if db.dialect.name == "postgresql":
            rows = db.execute(text("""
                SELECT id, action, actor, entity, entity_id, created_at
                FROM audit_events
                WHERE to_char(to_timestamp(created_at) AT TIME ZONE 'UTC', 'YYYY-MM') = :b
                ORDER BY id
            """), {"b": bucket}).mappings()
        else:
            # 便携方言用时间戳范围过滤，避免逐月全表扫描。
            rows = db.execute(text("""
                SELECT id, action, actor, entity, entity_id, created_at
                FROM audit_events
                WHERE created_at >= :lo AND created_at < :hi
                ORDER BY id
            """), {"lo": lo, "hi": hi}).mappings()
    else:
        if db.dialect.name == "postgresql":
            rows = db.execute(text("""
                SELECT id, action, actor, entity, entity_id, created_at
                FROM audit_events_part WHERE bucket = :b ORDER BY id
            """), {"b": bucket}).mappings()
        else:
            table = portable_table_name(bucket)
            rows = db.execute(text(f"""
                SELECT id, action, actor, entity, entity_id, created_at
                FROM {table} ORDER BY id
            """)).mappings()
    return [dict(r) for r in rows]


def _digest(rows):
    parts = [f"{r['id']}|{r['action']}|{r['actor']}|{r['entity']}|{r['entity_id']}|{r['created_at']}" for r in rows]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def reconcile(db):
    """返回逐桶对账明细；有差异时抛 ReconcileError。"""
    legacy_total = db.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one()
    part_total = db.execute(text("SELECT COUNT(*) FROM audit_events_part")).scalar_one()
    notes = [f"legacy={legacy_total}, part={part_total}"]
    details = []
    if legacy_total != part_total:
        note = "行数不一致：" + "，".join(notes)
        _save_state(db, phase="failed", legacy_count=legacy_total,
                    part_count=part_total, reconcile_note=note)
        db.commit()
        raise ReconcileError(note)

    buckets = _legacy_buckets(db)
    for bucket in buckets:
        left = _bucket_rows(db, "legacy", bucket)
        right = _bucket_rows(db, "part", bucket)
        left_digest, right_digest = _digest(left), _digest(right)
        detail = {"bucket": bucket, "count": len(left), "digest": left_digest}
        details.append(detail)
        if len(left) != len(right) or left_digest != right_digest:
            note = f"归属月 {bucket} 对账不符：legacy {len(left)}/{left_digest[:12]} vs part {len(right)}/{right_digest[:12]}"
            _save_state(db, phase="failed", legacy_count=legacy_total,
                        part_count=part_total, reconcile_note=note)
            db.commit()
            raise ReconcileError(note)

    note = f"逐月对账通过（{len(buckets)} 个归属月，共 {legacy_total} 笔）：" + \
           "；".join(f"{d['bucket']}={d['count']}" for d in details)
    _save_state(db, phase="backfilled", last_id=db.execute(
        text("SELECT COALESCE(MAX(id),0) FROM audit_events")).scalar_one(),
        legacy_count=legacy_total, part_count=part_total, reconcile_note=note)
    db.commit()
    return note, details, legacy_total, part_total


# --------------------------------------------------------------------------- #
# 切换
# --------------------------------------------------------------------------- #
def _switch_postgres(db):
    # 单事务内加锁防新插入，再复核尾部增量，最后换触发器。
    db.execute(text("LOCK TABLE audit_events IN SHARE ROW EXCLUSIVE MODE"))
    legacy_total = db.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one()
    part_total = db.execute(text("SELECT COUNT(*) FROM audit_events_part")).scalar_one()
    if legacy_total != part_total:
        raise ReconcileError(f"切换前复核发现尾部差异：legacy={legacy_total}, part={part_total}")
    db.execute(text("DROP TRIGGER IF EXISTS trg_audit_mirror ON audit_events"))
    db.execute(text("""
        DROP TRIGGER IF EXISTS trg_audit_redirect ON audit_events;
        CREATE TRIGGER trg_audit_redirect BEFORE INSERT ON audit_events
        FOR EACH ROW EXECUTE FUNCTION audit_redirect_audit()
    """))
    _save_state(db, phase="switched", switched_at=int(time()),
                legacy_count=legacy_total, part_count=part_total)


def _switch_portable(db):
    legacy_total = db.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one()
    part_total = db.execute(text("SELECT COUNT(*) FROM audit_events_part")).scalar_one()
    if legacy_total != part_total:
        raise ReconcileError(f"切换前复核发现尾部差异：legacy={legacy_total}, part={part_total}")
    # 便携路径没有触发器，落点由应用层按 phase=switched 路由，这里只翻阶段。
    _save_state(db, phase="switched", switched_at=int(time()),
                legacy_count=legacy_total, part_count=part_total)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def run_once(connection_factory):
    """执行一轮迁移，幂等可重入。connection_factory() 返回一个新连接。"""
    db = connection_factory()
    try:
        state = get_state(db)
        if state is None:
            raise RuntimeError("迁移台账不存在，请先执行 v002 迁移")
        if state["phase"] == "switched":
            return {"phase": "switched", "note": "已切换，无需迁移"}
        if not _acquire_lock(db):
            return {"phase": state["phase"], "note": "另一个迁移正在进行，跳过本轮"}

        last_id = state["last_id"] if state["phase"] in ("running", "failed") else 0
        _save_state(db, phase="running", last_id=last_id)
        db.commit()

        try:
            if db.dialect.name == "postgresql":
                last_id = _backfill_postgres(db, last_id)
            else:
                last_id = _backfill_portable(db, last_id)

            note, _details, legacy_total, part_total = reconcile(db)
            if db.dialect.name == "postgresql":
                _switch_postgres(db)
            else:
                _switch_portable(db)
            db.commit()
            logger.info("audit migration switched: %s", note)
            return {"phase": "switched", "note": note,
                    "legacy_count": legacy_total, "part_count": part_total}
        except ReconcileError as exc:
            logger.error("audit migration reconcile failed: %s", exc)
            return {"phase": "failed", "note": str(exc)}
        except Exception:
            logger.exception("audit migration interrupted; resumable from last_id=%s", last_id)
            db.rollback()
            # 记录中断，保留 last_id 断点，下轮续跑。
            try:
                _save_state(db, phase="failed", reconcile_note="迁移中断，等待重跑续传")
                db.commit()
            except Exception:
                db.rollback()
            return {"phase": "failed", "note": "迁移中断，已保留断点，可重跑续传"}
    finally:
        try:
            _release_lock(db, True)
        except Exception:
            pass
        db.close()
