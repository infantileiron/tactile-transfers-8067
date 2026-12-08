"""Roster 子系统的异常类型。"""


class RosterError(ValueError):
    """值守清单业务错误基类。"""


class RosterValidationError(RosterError):
    """回执/段/策略输入不满足契约（对应 HTTP 400 一类错误）。"""


class DraftConflict(RosterError):
    """草稿切换状态冲突，例如对同一新稿重复切换（对应 409）。"""
