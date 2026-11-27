"""操作记录按月分表的归属月工具。

归属月统一按 UTC 计算（``YYYY-MM``），避免本地时区跨月让同一条记录在不同
会话里落到不同月份。旧表没有 bucket 列，迁移和便携方言的补写都用这里的规则
现场推导，保证两边口径完全一致。
"""
from datetime import datetime, timedelta, timezone


def month_bucket(created_at: int) -> str:
    return datetime.fromtimestamp(int(created_at), tz=timezone.utc).strftime("%Y-%m")


def bucket_bounds(bucket: str):
    """归属月的 UTC 时间戳范围：[月初, 下月初)。"""
    start = datetime.strptime(bucket, "%Y-%m").replace(tzinfo=timezone.utc)
    end = start + timedelta(days=31)
    end = end.replace(day=1)
    return int(start.timestamp()), int(end.timestamp())


def portable_table_name(bucket: str) -> str:
    return "audit_events_part_" + bucket.replace("-", "_")


def portable_buckets(created_at_min: int, created_at_max: int):
    """闭区间内可能出现的月份，供便携方言逐月建表。"""
    start = datetime.fromtimestamp(int(created_at_min), tz=timezone.utc).replace(day=1)
    end = datetime.fromtimestamp(int(created_at_max), tz=timezone.utc)
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        yield f"{year:04d}-{month:02d}"
        month += 1
        if month == 13:
            month, year = 1, year + 1
