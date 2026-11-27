"""v002：操作记录按月分表 + 在线迁移台账。

PostgreSQL 使用声明式 RANGE 分区：
- ``audit_events_part`` 为分区父表，``bucket``（归属月，YYYY-MM）是分区键的一部分；
- ``audit_mirror_audit()`` 在迁移期把旧表新增行镜像到分表，``ON CONFLICT DO NOTHING``
  让后台回填与在线补写幂等共存；
- ``audit_redirect_audit()`` 在切换后把新写入直接路由进分表，旧表随之冻结；
- ``audit_ensure_partition(bucket)`` 负责按需建当月（及下月）分区，避免没有
  DEFAULT 分区时插入报错，函数自身幂等。

其他方言（SQLite/MySQL）没有声明式分区，便携路径建每月实体表和并集视图，
镜像/改路由由应用层（src/services/audit_store.py）完成，迁移逻辑共用同一套
对账与阶段机。
"""
from sqlalchemy import text

from src.services.audit_months import month_bucket, portable_table_name
from time import time

_PG_PRELUDE = [
    # 按月分区父表。主键必须带上分区键 bucket；id 仍与旧表一一对应、全局唯一。
    """
    CREATE TABLE IF NOT EXISTS audit_events_part (
        id INTEGER NOT NULL,
        action VARCHAR(32) NOT NULL,
        actor VARCHAR(48) NOT NULL,
        entity VARCHAR(24) NOT NULL,
        entity_id INTEGER NOT NULL,
        created_at BIGINT NOT NULL,
        bucket VARCHAR(7) NOT NULL,
        CONSTRAINT pk_audit_events_part PRIMARY KEY (bucket, id)
    ) PARTITION BY RANGE (bucket)
    """,
    "CREATE INDEX IF NOT EXISTS ix_audit_events_part_id ON audit_events_part (id)",
    # 迁移台账，单行（id 固定为 1）。
    """
    CREATE TABLE IF NOT EXISTS audit_migration_state (
        id INTEGER PRIMARY KEY,
        phase VARCHAR(16) NOT NULL,
        last_id BIGINT NOT NULL DEFAULT 0,
        legacy_count BIGINT NOT NULL DEFAULT 0,
        part_count BIGINT NOT NULL DEFAULT 0,
        reconcile_note VARCHAR(1000) NOT NULL DEFAULT '',
        switched_at BIGINT,
        updated_at BIGINT NOT NULL DEFAULT 0
    )
    """,
    # 按需建月分区（含下月），幂等。
    """
    CREATE OR REPLACE FUNCTION audit_ensure_partition(p_bucket VARCHAR)
    RETURNS VOID LANGUAGE plpgsql AS $$
    DECLARE
        v_start VARCHAR := p_bucket || '-01';
        v_next  DATE := (p_bucket || '-01')::DATE + INTERVAL '1 month';
        v_nextb VARCHAR := to_char(v_next, 'YYYY-MM');
    BEGIN
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS %I PARTITION OF audit_events_part
             FOR VALUES FROM (%L) TO (%L)',
            'audit_events_part_' || replace(p_bucket, '-', '_'), p_bucket, v_nextb
        );
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS %I PARTITION OF audit_events_part
             FOR VALUES FROM (%L) TO (%L)',
            'audit_events_part_' || replace(v_nextb, '-', '_'), v_nextb,
            to_char(v_next + INTERVAL '1 month', 'YYYY-MM')
        );
    END $$
    """,
    # 迁移期补写：旧表 -> 分表，已被后台回填的行直接跳过。
    """
    CREATE OR REPLACE FUNCTION audit_mirror_audit()
    RETURNS TRIGGER LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM audit_ensure_partition(to_char(to_timestamp(NEW.created_at) AT TIME ZONE 'UTC', 'YYYY-MM'));
        INSERT INTO audit_events_part (id, action, actor, entity, entity_id, created_at, bucket)
        VALUES (
            NEW.id, NEW.action, NEW.actor, NEW.entity, NEW.entity_id, NEW.created_at,
            to_char(to_timestamp(NEW.created_at) AT TIME ZONE 'UTC', 'YYYY-MM')
        ) ON CONFLICT DO NOTHING;
        RETURN NEW;
    END $$
    """,
    # 切换后改路由：新写进入分表，旧表不再产生行。
    """
    CREATE OR REPLACE FUNCTION audit_redirect_audit()
    RETURNS TRIGGER LANGUAGE plpgsql AS $$
    DECLARE
        v_bucket VARCHAR := to_char(to_timestamp(NEW.created_at) AT TIME ZONE 'UTC', 'YYYY-MM');
    BEGIN
        PERFORM audit_ensure_partition(v_bucket);
        INSERT INTO audit_events_part (id, action, actor, entity, entity_id, created_at, bucket)
        VALUES (NEW.id, NEW.action, NEW.actor, NEW.entity, NEW.entity_id, NEW.created_at, v_bucket);
        RETURN NULL;
    END $$
    """,
]

_MIRROR_TRIGGER = """
    DROP TRIGGER IF EXISTS trg_audit_mirror ON audit_events;
    CREATE TRIGGER trg_audit_mirror AFTER INSERT ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_mirror_audit()
"""


def _portable_create_archive(db):
    """SQLite/MySQL：每月实体表 + 并集视图，模拟分区父表。

    分区父表在便携方言里是视图而不是实体，所以这里不走 MetaData.create_all，
    两张表都用显式 DDL 建，避免 Table 定义抢建同名实体表。
    """
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS audit_migration_state (
            id INTEGER PRIMARY KEY,
            phase VARCHAR(16) NOT NULL,
            last_id BIGINT NOT NULL DEFAULT 0,
            legacy_count BIGINT NOT NULL DEFAULT 0,
            part_count BIGINT NOT NULL DEFAULT 0,
            reconcile_note VARCHAR(1000) NOT NULL DEFAULT '',
            switched_at BIGINT,
            updated_at BIGINT NOT NULL DEFAULT 0
        )
    """))
    _portable_ensure_view(db)
    # 至少为当前月建好分表，迁移期补写即可落地。
    ensure_portable_partition(db, month_bucket(int(time())))


def _portable_partition_ddl(name):
    return text(f"""
        CREATE TABLE IF NOT EXISTS {name} (
            id INTEGER NOT NULL,
            action VARCHAR(32) NOT NULL,
            actor VARCHAR(48) NOT NULL,
            entity VARCHAR(24) NOT NULL,
            entity_id INTEGER NOT NULL,
            created_at BIGINT NOT NULL,
            bucket VARCHAR(7) NOT NULL,
            PRIMARY KEY (bucket, id)
        )
    """)


def _table_exists(db, name):
    if db.dialect.name == "sqlite":
        return db.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = :n"
        ), {"n": name}).first() is not None
    return db.execute(text(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = :n"
    ), {"n": name}).first() is not None


def ensure_portable_partition(db, bucket):
    name = portable_table_name(bucket)
    # 月表建好后会一直留在并集视图里，常见写入路径只做一次廉价的存在性检查，
    # 避免每条操作记录都重建视图。
    if _table_exists(db, name):
        return name
    db.execute(_portable_partition_ddl(name))
    db.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{name}_id ON {name} (id)"))
    _portable_ensure_view(db)
    return name


def _portable_ensure_view(db):
    prefix = "audit_events_part_"
    if db.dialect.name == "sqlite":
        rows = db.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE :p"
        ), {"p": prefix + "%"}).fetchall()
    else:
        rows = db.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name LIKE :p"
        ), {"p": prefix + "%"}).fetchall()
    names = sorted(r[0] for r in rows if r[0].startswith(prefix))
    if not names:
        return
    selects = " UNION ALL ".join(f"SELECT id, action, actor, entity, entity_id, created_at, bucket FROM {n}" for n in names)
    db.execute(text("DROP VIEW IF EXISTS audit_events_part"))
    db.execute(text(f"CREATE VIEW audit_events_part AS {selects}"))


def upgrade(connection):
    if connection.dialect.name == "postgresql":
        for statement in _PG_PRELUDE:
            connection.execute(text(statement))
        connection.execute(text(_MIRROR_TRIGGER))
        # 建台账初始行与当月/下月分区，幂等。
        connection.execute(text(
            "INSERT INTO audit_migration_state (id, phase, updated_at) "
            "VALUES (1, 'not_started', 0) ON CONFLICT (id) DO NOTHING"
        ))
        connection.execute(text("SELECT audit_ensure_partition(to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM'))"))
    else:
        _portable_create_archive(connection)
        if connection.dialect.name == "sqlite":
            connection.execute(text(
                "INSERT OR IGNORE INTO audit_migration_state (id, phase, updated_at) VALUES (1, 'not_started', 0)"
            ))
        else:
            connection.execute(text(
                "INSERT IGNORE INTO audit_migration_state (id, phase, updated_at) VALUES (1, 'not_started', 0)"
            ))
