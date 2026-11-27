"""操作记录按月分表 + 在线迁移的端到端测试（便携 SQLite 方言）。

覆盖需求点：
1. 按原编号 id 倒序游标翻页到最早一笔，不漏不重；
2. 一次查阅以打开时已入库记录为准，并发新写入不混入；
3. 迁移期间照常写入（应用层镜像），中断可从断点恢复；
4. 逐月对账（行数 + 摘要）齐全才切换，差异时拒绝切换；
5. 切换后新写入只进分表，旧表冻结；
6. 切换前翻到一半的查阅（legacy 游标）切换后仍可接着翻完；
7. 跨月分表翻页不漏不重。
"""
import os
import tempfile
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, insert, text

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("DEMO_PASSWORD", "x")
os.environ.setdefault("SEED_DEMO", "false")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

from migrations import v001_workbench, v002_audit_partition  # noqa: E402
from src.models.audit import audit  # noqa: E402
from src.services import audit_migration, audit_store  # noqa: E402
from src.services.audit_months import month_bucket  # noqa: E402


def ts(year, month, day=15, hour=10):
    return int(datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp())


@pytest.fixture()
def engine():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    eng = create_engine(f"sqlite:///{path}")
    with eng.begin() as db:
        v001_workbench.upgrade(db)
        v002_audit_partition.upgrade(db)
    audit_store.reset_phase_cache()
    yield eng
    eng.dispose()
    os.unlink(path)


@pytest.fixture(autouse=True)
def _reset_migration_globals():
    # 防止 BATCH_SIZE / 故障钩子在用例间串扰。
    saved_batch, saved_fault = audit_migration.BATCH_SIZE, audit_migration.FAULT_AFTER_BATCH
    audit_migration.BATCH_SIZE = 500
    audit_migration.FAULT_AFTER_BATCH = None
    yield
    audit_migration.BATCH_SIZE, audit_migration.FAULT_AFTER_BATCH = saved_batch, saved_fault


def seed_legacy(engine, months=(2026, 2026, 2026), month_nums=(9, 10, 11), per_month=13):
    """直接往旧表灌历史数据，模拟迁移前已存在的记录（跨三个月）。"""
    created = []
    with engine.begin() as db:
        for year, month in zip(months, month_nums):
            for i in range(per_month):
                db.execute(insert(audit).values(
                    action="create_case", actor="legacy", entity="case",
                    entity_id=i + 1, created_at=ts(year, month, 1 + (i % 27)),
                ))
                created.append(db.execute(text("SELECT MAX(id) FROM audit_events")).scalar_one())
    return created


def walk_all(engine, page_size):
    """从首次查阅开始沿游标翻到最早，返回 (ids, sources_seen)。"""
    with engine.connect() as db:
        rows, cursor = audit_store.open_page(db, page_size)
        first_source = audit_store.decode_cursor(cursor)[0] if cursor else (
            "part" if audit_store.current_phase(db) == "switched" else "legacy")
        ids = [r["id"] for r in rows]
        sources = {first_source}
        while cursor:
            rows, cursor = audit_store.page_after(db, cursor, page_size)
            ids.extend(r["id"] for r in rows)
            if cursor:
                sources.add(audit_store.decode_cursor(cursor)[0])
    return ids, sources


def test_setup_is_idempotent(engine):
    with engine.begin() as db:
        v002_audit_partition.upgrade(db)
        v002_audit_partition.upgrade(db)
    with engine.connect() as db:
        state = audit_migration.get_state(db)
    assert state["phase"] == "not_started"
    assert state["last_id"] == 0


def test_cursor_pagination_desc_no_gap_no_dup(engine):
    legacy_ids = seed_legacy(engine)
    ids, sources = walk_all(engine, page_size=7)
    assert ids == sorted(legacy_ids, reverse=True)
    assert len(ids) == len(set(ids)) == len(legacy_ids)
    assert sources == {"legacy"}


def test_snapshot_excludes_concurrent_writes_after_open(engine):
    legacy_ids = set(seed_legacy(engine, per_month=10))
    with engine.connect() as db:
        first, cursor = audit_store.open_page(db, 5)
        high_water = audit_store.decode_cursor(cursor)[1]
        snapshot_max = max(r["id"] for r in first)
        assert snapshot_max == high_water
    # 查阅进行中，业务照常写入一条新记录（迁移期：旧表 + 镜像）。
    with engine.begin() as db:
        audit_store.record(db, "review", "operator", "run", 99)
        new_id = db.execute(text("SELECT MAX(id) FROM audit_events")).scalar_one()
    assert new_id > high_water
    # 沿旧游标翻完，新记录不得出现，也不影响编号连续。
    with engine.connect() as db:
        seen = [r["id"] for r in first]
        while cursor:
            rows, cursor = audit_store.page_after(db, cursor, 5)
            seen.extend(r["id"] for r in rows)
    assert new_id not in seen
    assert set(seen) == legacy_ids
    # 新一次查阅能看到新记录。
    with engine.connect() as db:
        fresh, _ = audit_store.open_page(db, 50)
    assert new_id in {r["id"] for r in fresh}


def test_invalid_cursor_rejected(engine):
    seed_legacy(engine, per_month=3)
    with engine.connect() as db:
        with pytest.raises(ValueError):
            audit_store.page_after(db, "not-a-cursor", 10)


def test_migration_runs_and_switches(engine):
    legacy_ids = seed_legacy(engine, per_month=11)
    result = audit_migration.run_once(engine.connect)
    assert result["phase"] == "switched"
    assert result["legacy_count"] == result["part_count"] == len(legacy_ids)
    with engine.connect() as db:
        state = audit_migration.get_state(db)
        assert state["phase"] == "switched"
        # 分表确实按月分开，且覆盖三个归属月。
        buckets = {r[0] for r in db.execute(text(
            "SELECT DISTINCT bucket FROM audit_events_part")).fetchall()}
        assert buckets == {"2026-09", "2026-10", "2026-11"}
        assert db.execute(text("SELECT COUNT(*) FROM audit_events_part")).scalar_one() == len(legacy_ids)
    # 切换后翻页走分表，仍按原编号倒序、不漏不重。
    ids, sources = walk_all(engine, page_size=6)
    assert ids == sorted(legacy_ids, reverse=True)
    assert sources == {"part"}


def test_migration_resumable_after_interruption(engine):
    legacy_ids = seed_legacy(engine, per_month=20)  # 60 行
    audit_migration.BATCH_SIZE = 7
    calls = {"n": 0}

    def fault():
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("simulated crash")

    audit_migration.FAULT_AFTER_BATCH = fault
    first = audit_migration.run_once(engine.connect)
    audit_migration.FAULT_AFTER_BATCH = None
    assert first["phase"] == "failed"
    with engine.connect() as db:
        checkpoint = audit_migration.get_state(db)["last_id"]
    assert 0 < checkpoint < max(legacy_ids)

    # 重跑：从断点续传并完成切换。
    second = audit_migration.run_once(engine.connect)
    assert second["phase"] == "switched"
    ids, _ = walk_all(engine, page_size=9)
    assert ids == sorted(legacy_ids, reverse=True)
    with engine.connect() as db:
        assert audit_migration.get_state(db)["last_id"] == max(legacy_ids)


def test_writes_continue_during_migration(engine):
    legacy_ids = set(seed_legacy(engine, per_month=8))
    # 迁移进行到一半时，业务继续写入。
    audit_migration.BATCH_SIZE = 5
    calls = {"n": 0}

    def write_midway():
        calls["n"] += 1
        if calls["n"] == 2:
            with engine.begin() as db:
                audit_store.record(db, "enqueue", "operator", "run", 7)
                audit_store.record(db, "done", "worker", "run", 7)

    audit_migration.FAULT_AFTER_BATCH = write_midway
    result = audit_migration.run_once(engine.connect)
    audit_migration.FAULT_AFTER_BATCH = None
    assert result["phase"] == "switched"
    with engine.connect() as db:
        # 迁移期的新写入同时存在于旧表和分表，id 一致。
        assert db.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one() == len(legacy_ids) + 2
        assert db.execute(text("SELECT COUNT(*) FROM audit_events_part")).scalar_one() == len(legacy_ids) + 2
        ids_legacy = {r[0] for r in db.execute(text("SELECT id FROM audit_events")).fetchall()}
        ids_part = {r[0] for r in db.execute(text("SELECT id FROM audit_events_part")).fetchall()}
        assert ids_legacy == ids_part


def test_reconcile_blocks_switch_on_tampered_partition(engine):
    legacy_ids = seed_legacy(engine, per_month=6)
    # 先跑一遍回填到分表，再篡改某个月分表内容（总数不变、内容变了）。
    audit_migration.BATCH_SIZE = 1000
    audit_migration.run_once(engine.connect)
    # 上一轮已 switched，先把台账拨回并制造差异。
    with engine.begin() as db:
        db.execute(text("UPDATE audit_migration_state SET phase='backfilled', switched_at=NULL WHERE id=1"))
        db.execute(text(
            "UPDATE audit_events_part_2026_10 SET action='tampered' WHERE id = "
            "(SELECT MIN(id) FROM audit_events_part_2026_10)"))
    audit_store.reset_phase_cache()

    result = audit_migration.run_once(engine.connect)
    assert result["phase"] == "failed"
    assert "2026-10" in result["note"]
    with engine.connect() as db:
        assert audit_migration.get_state(db)["phase"] == "failed"

    # 修复差异后重跑，对账通过并切换。
    with engine.begin() as db:
        db.execute(text(
            "UPDATE audit_events_part_2026_10 SET action='create_case' WHERE action='tampered'"))
    again = audit_migration.run_once(engine.connect)
    assert again["phase"] == "switched"


def test_switch_freezes_legacy_and_routes_new_writes(engine):
    legacy_ids = set(seed_legacy(engine, per_month=5))
    audit_migration.run_once(engine.connect)
    with engine.begin() as db:
        audit_store.record(db, "review", "reviewer", "run", 3)
    with engine.connect() as db:
        legacy_count = db.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one()
        part_count = db.execute(text("SELECT COUNT(*) FROM audit_events_part")).scalar_one()
        assert legacy_count == len(legacy_ids)          # 旧表冻结
        assert part_count == len(legacy_ids) + 1        # 新写入只进分表
        new_rows = db.execute(text(
            "SELECT id FROM audit_events_part WHERE id NOT IN (SELECT id FROM audit_events)")).fetchall()
        assert len(new_rows) == 1


def test_half_open_reader_finishes_after_cutover(engine):
    legacy_ids = seed_legacy(engine, per_month=12)
    # 切换前开启一次查阅，只翻第一页。
    with engine.connect() as db:
        first, cursor = audit_store.open_page(db, 5)
        assert audit_store.decode_cursor(cursor)[0] == "legacy"
    # 完成迁移切换。
    audit_migration.run_once(engine.connect)
    # 切换后新写入只进分表，绝不能混进旧查阅。
    with engine.begin() as db:
        audit_store.record(db, "review", "reviewer", "run", 1)
    # 拿着旧游标继续翻完。
    with engine.connect() as db:
        seen = [r["id"] for r in first]
        while cursor:
            rows, cursor = audit_store.page_after(db, cursor, 5)
            seen.extend(r["id"] for r in rows)
    assert seen == sorted(legacy_ids, reverse=True)
    # 新查阅走分表，能看到切换后的新记录。
    ids, sources = walk_all(engine, page_size=8)
    assert sources == {"part"}
    assert len(ids) == len(legacy_ids) + 1


def test_cross_month_ordering_uses_global_id(engine):
    # 构造跨月且时间戳与 id 同序的数据，验证只按 id 倒序、与月份无关。
    seed_legacy(engine, per_month=4)
    audit_migration.run_once(engine.connect)
    ids, _ = walk_all(engine, page_size=3)
    assert ids == sorted(ids, reverse=True)
    assert len(ids) == 12
    # 每一步相邻 id 严格递减，无重复。
    assert all(a > b for a, b in zip(ids, ids[1:]))


def test_history_compat_returns_recent(engine):
    legacy_ids = seed_legacy(engine, per_month=9)
    with engine.connect() as db:
        rows = audit_store.history(db, 4)
    assert [r["id"] for r in rows] == sorted(legacy_ids, reverse=True)[:4]
    assert all("bucket" not in r for r in rows)


def test_bucket_helper_utc_boundaries():
    # UTC 口径，月初/月末归属正确。
    assert month_bucket(ts(2026, 11, 1)) == "2026-11"
    assert month_bucket(ts(2026, 10, 31, 23)) == "2026-10"
