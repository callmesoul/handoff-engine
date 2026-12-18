"""错误类型。所有对外错误都带一个稳定的 code，CLI 用它决定退出码。"""


class HandoffError(Exception):
    code = "handoff_error"
    exit_code = 1

    def __init__(self, message: str, **context):
        super().__init__(message)
        self.message = message
        self.context = context

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, **self.context}


class ConfigError(HandoffError):
    code = "config_error"
    exit_code = 2


class SchemaError(HandoffError):
    code = "schema_error"
    exit_code = 3

    def __init__(self, message: str, errors: list[str] | None = None, **context):
        super().__init__(message, **context)
        self.errors = errors or []

    def as_dict(self) -> dict:
        # 字段级错误也要到 JSON/HTTP 调用方手里：只回一句「校验失败」会让人
        # 回去逐个猜是哪一项。
        return {**super().as_dict(), "errors": list(self.errors)}


class TaskNotFound(HandoffError):
    code = "task_not_found"
    exit_code = 4


class TransitionError(HandoffError):
    code = "invalid_transition"
    exit_code = 5


class ConflictError(HandoffError):
    """revision 不匹配或 push 非快进。"""

    code = "revision_conflict"
    exit_code = 6


class GateError(HandoffError):
    code = "gate_failed"
    exit_code = 7

    def __init__(self, message: str, reasons: list[str] | None = None, **context):
        super().__init__(message, **context)
        self.reasons = reasons or []


class GitError(HandoffError):
    code = "git_error"
    exit_code = 8

    def __init__(self, message: str, args=None, stderr="", returncode=None, **context):
        super().__init__(message, **context)
        self.args_ = args
        self.stderr = stderr
        self.returncode = returncode


class StoreSyncError(GitError):
    """交接仓远端暂时不可达（sync 的 fetch / push 失败）。

    与普通 GitError 的区别：这类失败通常过几分钟会自己好——局域网存储服务
    重启、网络闪断、VPN 掉线。调用方应当在预算内等待重试，而不是立刻把
    正在执行的任务判死：一次 fetch 失败曾让跑了 2.5 小时的 attempt 在交付
    阶段整单作废重做（2026-12-17 晚间 box-server-local 闪断的真实事故）。
    """

    code = "store_sync"


class LeaseError(HandoffError):
    code = "lease_lost"
    exit_code = 9


class ExecutionError(HandoffError):
    code = "execution_error"
    exit_code = 10


class TransportError(ExecutionError):
    """DNS、连接、超时等瞬态传输异常；调用方可安全安排稍后重试。"""

    code = "transport_error"
