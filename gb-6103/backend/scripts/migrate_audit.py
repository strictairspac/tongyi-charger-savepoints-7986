"""操作记录按月分表的在线迁移入口。

用法（容器内）：

    # 迁移一个批次后退出，交给定时任务反复调用；全部完成会幂等切换
    python -m scripts.migrate_audit

    # 仅查看当前迁移台账，不做改动
    python -m scripts.migrate_audit --status

设计为可被 cron/循环反复调用：未切换就从 last_id 断点续跑并在对账通过后切换；
已切换则直接返回。迁移期间业务写入不中断（触发器/应用层实时镜像）。
"""
import argparse
import json

from src.config.resources import engine
from src.services import audit_migration
from src.services.audit_store import reset_phase_cache


def main():
    parser = argparse.ArgumentParser(description="操作记录按月分表在线迁移")
    parser.add_argument("--status", action="store_true", help="只查看迁移台账")
    args = parser.parse_args()

    if args.status:
        with engine.connect() as db:
            print(json.dumps(audit_migration.get_state(db), ensure_ascii=False, sort_keys=True))
        return

    reset_phase_cache()
    result = audit_migration.run_once(engine.connect)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
