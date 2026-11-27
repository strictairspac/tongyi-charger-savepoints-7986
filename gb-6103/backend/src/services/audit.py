"""兼容层：历史调用方仍从 ``src.services.audit`` 取 record/history。

实现已迁到 ``audit_store``，本模块只做转发，避免改动登记、送验、签核各服务。
"""
from src.services.audit_store import history, record

__all__ = ["record", "history"]
