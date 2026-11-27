"""按月分表的操作记录与迁移台账。

- ``audit_events_part``：操作记录的按月分表（PostgreSQL 声明式分区，其他方言用
  每月一张实体表加并集视图模拟）。``id`` 与旧表 ``audit_events.id`` 保持一致，
  是全局单调的原编号，分页只认它。
- ``audit_migration_state``：单例行迁移台账，记录阶段、断点（最后处理的 id）、
  对账摘要和切换时间，迁移中断后凭它续跑。

这两张表由 v002 迁移直接建在 PostgreSQL 上，因此放在独立的 MetaData 里，避免
v001 的 ``metadata.create_all`` 在分区表上重复执行。
"""
from sqlalchemy import BigInteger, Column, Index, Integer, MetaData, String, Table

archive_metadata = MetaData()


audit_events_part = Table(
    "audit_events_part", archive_metadata,
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("action", String(32), nullable=False),
    Column("actor", String(48), nullable=False),
    Column("entity", String(24), nullable=False),
    Column("entity_id", Integer, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    # 业务归属月，UTC，形如 2026-11；同时作为分区键。
    Column("bucket", String(7), primary_key=True, nullable=False),
)

# 分区表的主键带分区键 (bucket, id)，另补一个 id 索引让按原编号排序/过滤走索引。
Index("ix_audit_events_part_id", audit_events_part.c.id)


audit_migration_state = Table(
    "audit_migration_state", archive_metadata,
    Column("id", Integer, primary_key=True, default=1),
    # not_started / running / backfilled / switched / failed
    Column("phase", String(16), nullable=False),
    Column("last_id", Integer, nullable=False, server_default="0"),
    Column("legacy_count", BigInteger, nullable=False, server_default="0"),
    Column("part_count", BigInteger, nullable=False, server_default="0"),
    Column("reconcile_note", String(1000), nullable=False, server_default=""),
    Column("switched_at", BigInteger, nullable=True),
    Column("updated_at", BigInteger, nullable=False, server_default="0"),
)
