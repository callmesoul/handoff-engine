"""DshAgentRunner：把 DSH 宿主里的 Agent 当成 handoff 的实现执行器。

## 为什么是「插件 + HTTP」两跳

DSH 没有 `codex exec` 那样的无头 CLI：能真正跑一次编码任务的只有宿主进程里的
Agent，而 Agent 只能由宿主进程自己创建（`agentLoop.createAgent`）并投喂 prompt
（`sessionController.prompt`）。所以链路是：

    handoff Worker（Python，跑在独立进程）
        │  POST /handoff-studio/agent/run   (Bearer <token>)
        ▼
    dsh-handoff-studio 插件（DSH 宿主内）
        │  createAgent + prompt + wait
        ▼
    DSH Agent（provider/model/effort 由面板选）

与 `handoff.dsh_bridge` 是同一套「本机插件路由 + 共享令牌」做法，方向相反：
桥接是把完成事件推回会话，这里是把实现任务派给 Agent。

## 与 CodexRunner 的契约

`worker.py` 只要求执行器对象有 `name` / `version()` / `run(...) -> CodexOutcome`。
本类严格满足这三样，且 **run() 返回的 CodexOutcome 与 codex 的语义一致**，因此
worker 的 gate / 提交 / PR / 验收整条链路一行都不用改。

## 为什么不自己解析结果

Agent 的最终回复是一段自然语言 + JSON。这里复用 `codex_runner._extract_json`
和 `schema.errors_for("codex-result", ...)`，与 ZcodeRunner 完全同构——结构化
契约只在 schema 一处定义，不在第二个地方漂移。

## 候选模型链（额度用完自动往下走）

面板的全自动配置可以填一串候选模型。`run()` 按「主模型 → 候选 1 → 候选 2 …」
依次尝试；只有当失败原因**换个模型就可能好转**时才换（额度/限流/鉴权/模型
不可用/服务端故障，见 `can_fall_back`）。依据是宿主回传的结构化失败码
（`turn/end.reason.error.code`，取值来自 `@deepseek-ai/dsh-llm` 的
`LLM_FAILURE_CODES`），不是猜文案。

换模型时**接续同一个 DSH 会话**：先用 host 侧的 `model.select` 把会话切到候选
模型，再在这条会话里继续派同一轮 prompt。上下文、工具调用历史与工作区都留在
原会话里，人点开「打开会话」看到的是从头到尾的一条线；整条链的日志也落成
同一 attempt 的日志文件。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from secrets import token_hex
from typing import Callable

from handoff import ids, schema
from handoff.acceptance_report import _has_body
from handoff.codex_runner import (  # noqa: F401
    REPORT_MAX_LENGTH,
    CodexOutcome,
    _extract_json,
    sanitized_env,
)
from handoff.errors import ConfigError, ExecutionError, HandoffError
from handoff.http_client import HttpClient
from handoff.sanitize import clean

from . import session_index

PROMPT_VERSION = "handoff-dsh-v1"

#: 插件注册的前缀路由，与 dsh-plugin 的约定一致。
DEFAULT_ROUTE = "/handoff-studio"

#: 轮询间隔：面板要实时日志，但也不能把宿主打满。
_POLL_INTERVAL = 0.6

#: 连续多少次轮询拿不到响应，才认定这条通路真的断了。
#:
#: 单次轮询超时**不是** run 失败：agent 正在跑长命令时宿主的事件循环会被占住，
#: 一个 `GET .../agent/run?after=N` 卡住十几秒很常见。旧实现把这个瞬时超时当成
#: 致命错误，直接结束整轮并写成「DSH 执行器通信失败」——而此时 agent 明明还在
#: 干活，工作区正在被改，候选模型链还会被这个假失败白白消耗掉一格。
#: 只有连续这么多次都拿不到响应，才按「通路断了」处理。
_POLL_TRANSIENT_FAILURES = 5

#: 单次轮询请求的超时（秒）。它比整轮预算小得多：一次卡住只是重试一次，
#: 不会把这一轮的时间用光。
_POLL_REQUEST_TIMEOUT = 30

#: 单个候选模型最多保留的日志长度（与 zcode 执行器一致）。
_EVENT_TEXT_LIMIT = 400

#: 结果契约修复：最终消息里的 JSON 形状不对时，向同一会话续聊**一次**，
#: 要求把已完成的成果按契约重发。续聊是秒级到分钟级的短回合，但也不能
#: 在整轮预算只剩几十秒时硬挤一次——至少要留这么多秒的余量才启动。
_RESULT_REPAIR_MIN_REMAINING_SECONDS = 180

#: 单轮 Agent 的默认时间预算：12 小时。
#:
#: 为什么不是一小时：这些任务是「读一个真实仓库 + 改代码 + 跑完整测试套件」
#: （本仓常见的是 Go 全量 `go test`、前端构建与迁移验证），一小时对它们只是
#: 刚热完身。旧默认 3600 秒在真机上把一单做到一半的任务判成了
#: 「DSH 执行超时（3600s）」——agent 还在改工作区，Python 侧却已经放弃等待，
#: 那一轮的产物全部作废。
#:
#: 12 小时是两头的折中：长到不会误杀正常的长任务，又短到一单真的挂死时不会
#: 永久占着并发额度。超时后仍然会 `_cancel()` 掉 Agent，不会无限跑。
DEFAULT_RUN_TIMEOUT_SECONDS = 12 * 3600

#: 这些失败码表示「这个模型/provider 当前用不了」，换下一个候选模型有意义。
#:
#: 取值与 `@deepseek-ai/dsh-llm` 的 `LLM_FAILURE_CODES` 逐字一致（那一层是把
#: provider 的错误规范化成稳定机器码的地方）。分三类：
#:   额度/限流  QUOTA / ACCOUNT_QUOTA / RATE_LIMIT
#:   鉴权/凭据  AUTH / ACCOUNT_SIGN_IN_REQUIRED / ACCOUNT_TOKEN_INVALID /
#:              INVALID_CREDENTIAL / MISSING_CREDENTIAL / NO_CREDENTIAL_STORE
#:   模型/路由  UNKNOWN_MODEL / MODEL_UNSUPPORTED / NO_ADAPTER / INVALID_ADAPTER /
#:              INVALID_CATALOG / INVALID_MODEL_INFO / DISCOVERY_FAILED /
#:              DISCOVERY_UNSUPPORTED / UNSUPPORTED_REASONING_EFFORT /
#:              CONTEXT_WINDOW_EXCEEDED
#: 外加 provider 侧 5xx / 超时 / 断流：换一条路由往往就通了。
#:
#: 刻意**不包括** CONTENT_REFUSED / INVALID_REQUEST / ABORTED 这类：任务本身
#: 有问题时换模型只是把一个明确的失败拖长成好几次。
FALLBACK_FAILURE_CODES = frozenset(
    {
        "QUOTA",
        "ACCOUNT_QUOTA",
        "RATE_LIMIT",
        "AUTH",
        "ACCOUNT_SIGN_IN_REQUIRED",
        "ACCOUNT_TOKEN_INVALID",
        "INVALID_CREDENTIAL",
        "MISSING_CREDENTIAL",
        "NO_CREDENTIAL_STORE",
        "UNKNOWN_MODEL",
        "MODEL_UNSUPPORTED",
        "NO_ADAPTER",
        "INVALID_ADAPTER",
        "INVALID_CATALOG",
        "INVALID_MODEL_INFO",
        "DISCOVERY_FAILED",
        "DISCOVERY_UNSUPPORTED",
        "UNSUPPORTED_REASONING_EFFORT",
        "CONTEXT_WINDOW_EXCEEDED",
        "SERVER",
        "TIMEOUT",
        "TRANSPORT",
        "STREAM_CLOSED",
    }
)

#: 失败码是 UNKNOWN 时的兜底判据：宿主把 provider 的原始报错塞进 message，
#: 而「额度用尽」最常见的措辞就是这几个词。只在拿不到稳定码时才用它。
_FALLBACK_MESSAGE_MARKERS = (
    "quota",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "insufficient",
    "out of credit",
    "no credit",
    "credits",
    "billing",
    "额度",
    "余额",
    "限流",
    "频繁",
)

#: 这几个 HTTP 状态码说明「这条路当前不通」，换候选模型比原地重试更有意义。
_FALLBACK_STATUSES = frozenset({401, 402, 403, 429})

#: 追加到每一轮 prompt 末尾的 git/gh 网络类失败重试策略。引擎不执行 gh/git，
#: 这些命令都是执行会话里的 agent 在跑，唯一的机制化落点就是把策略写进
#: 每一轮的指令里——模型自己判断「确定性失败」是不可靠的，必须白纸黑字。
GIT_RETRY_POLICY = """

【引擎级硬性要求：gh / git push 网络类失败必须重试】
执行 `gh`（pr create/merge/view 等）或 `git push` 遇到下列网络类失败时，必须指数退避重试
（间隔约 5s → 15s → 45s，至少 3 次，gh 的二次限流响应头 Retry-After 优先）：
- 网络超时 / connection reset / EOF / TLS 错误
- GitHub API 5xx、502/503、"secondary rate limit"、403 且带 retry-after
- push 因远端偶发拒绝（RPC failed、HTTP 500）失败
重试全部失败才允许把该步骤标记为失败并回报。以下属于确定性失败，不要重试，
直接如实上报：鉴权/权限拒绝（401、permission denied）、分支保护拦截、
非 fast-forward 冲突、PR 冲突、凭据不存在。
"""

#: 各失败码翻成中文短句，用于日志与最终失败原因（不用 provider 的英文原文
#: 当主语，否则面板上只看到一行看不懂的英文）。
_FAILURE_LABELS = {
    "QUOTA": "额度用尽",
    "ACCOUNT_QUOTA": "账号额度用尽",
    "RATE_LIMIT": "被限流",
    "AUTH": "鉴权失败",
    "ACCOUNT_SIGN_IN_REQUIRED": "需要重新登录",
    "ACCOUNT_TOKEN_INVALID": "账号令牌失效",
    "INVALID_CREDENTIAL": "凭据无效",
    "MISSING_CREDENTIAL": "缺少凭据",
    "NO_CREDENTIAL_STORE": "没有可用的凭据存储",
    "UNKNOWN_MODEL": "模型不可用",
    "MODEL_UNSUPPORTED": "模型不支持",
    "NO_ADAPTER": "没有对应的 provider 适配器",
    "INVALID_ADAPTER": "provider 适配器配置无效",
    "INVALID_CATALOG": "模型目录无效",
    "INVALID_MODEL_INFO": "模型信息无效",
    "DISCOVERY_FAILED": "无法发现 provider",
    "DISCOVERY_UNSUPPORTED": "provider 不支持发现",
    "UNSUPPORTED_REASONING_EFFORT": "该模型不支持所选思考档位",
    "CONTEXT_WINDOW_EXCEEDED": "超出上下文窗口",
    "SERVER": "provider 服务端错误",
    "TIMEOUT": "请求超时",
    "TRANSPORT": "网络传输失败",
    "STREAM_CLOSED": "流被提前关闭",
}


def describe_failure(failure: dict | None) -> str:
    """把宿主回传的结构化失败翻成一句人能看懂的短句。"""
    if not failure:
        return ""
    code = str(failure.get("code") or "").strip()
    message = str(failure.get("message") or "").strip()
    label = _FAILURE_LABELS.get(code) or code or "未知错误"
    status = failure.get("status")
    if isinstance(status, int):
        label = f"{label}（HTTP {status}）"
    return f"{label}：{message}" if message else label


def can_fall_back(failure: dict | None) -> bool:
    """这个模型级失败值得换下一个候选模型吗？

    只有「换个模型/换个 provider 就可能好转」的失败才算：额度、限流、鉴权、
    模型不可用、服务端故障。任务本身的问题（内容被拒、请求非法、被取消）
    换模型只是把一次明确的失败拖长成好几次。
    """
    if not failure:
        return False
    code = str(failure.get("code") or "").strip()
    if code in FALLBACK_FAILURE_CODES:
        return True
    status = failure.get("status")
    if isinstance(status, int) and status in _FALLBACK_STATUSES:
        return True
    # 只有拿不到稳定码时才看措辞：稳定码永远优先，避免把「工具报错里恰好
    # 提到 rate limit」误判成模型不可用。
    if code and code != "UNKNOWN":
        return False
    message = str(failure.get("message") or "").lower()
    return any(marker in message for marker in _FALLBACK_MESSAGE_MARKERS)


@dataclass
class _ResultRepair:
    used: bool = False


_REPORT_REQUIRED_MARKER = "本任务必须提供共享报告"


def _prompt_requires_report(prompt: str) -> bool:
    """Whether the task prompt explicitly requires a shared acceptance report."""
    text = prompt or ""
    # Original-conversation code supplements prepend an explicit "报告填 null";
    # worker discards their report, so never spend a repair turn collecting one.
    return "报告填 null" not in text and _REPORT_REQUIRED_MARKER in text


def _report_requirement_from_prompt(prompt: str) -> str:
    """Return the task-specific report requirement line, without copying the prompt."""
    for line in (prompt or "").splitlines():
        if _REPORT_REQUIRED_MARKER in line:
            return line.strip()[:1200]
    return ""


def _usable_report_text(value) -> str | None:
    """Keep an already completed report only when it can still pass the contract."""
    if isinstance(value, str) and len(value) <= REPORT_MAX_LENGTH and _has_body(value):
        return value
    return None


class DshAgentRunner:
    """在 DSH 宿主里用指定模型跑一次实现任务。"""

    name = "dsh"

    def __init__(
        self,
        *,
        bridge_url: str,
        token: str,
        timeout_seconds: float = DEFAULT_RUN_TIMEOUT_SECONDS,
        log_dir: str | Path | None = None,
        model: str | None = None,
        provider: str | None = None,
        effort: str | None = None,
        sandbox: str | None = None,
        permission_mode: str | None = None,
        env_extra: dict[str, str] | None = None,
        resume_session: str | None = None,
        on_event: Callable[[str], None] | None = None,
        fallbacks: list[dict] | None = None,
        session_index: str | Path | None = None,
        strict_resume: bool = False,
    ):
        self.bridge_url = bridge_url.rstrip("/")
        self.token = token
        self.timeout_seconds = timeout_seconds
        self.log_dir = Path(log_dir) if log_dir else None
        self.model = model
        self.provider = provider
        self.effort = effort
        # 候选模型链：主模型额度用尽/不可用时，按顺序换下一个再跑同一轮。
        # 每个元素是 {provider, model, effort}；空 = 不换。
        self.fallbacks = [dict(item) for item in (fallbacks or []) if item.get("model")]
        # 访问权限隔离：DSH 侧的沙箱档位（read-only / workspace-write /
        # danger-full-access）。它走插件宿主 session 的 sandbox/mode 事件，
        # 不是命令行参数——所以和 codex 的 --sandbox 是两条不同的通路。
        self.sandbox = sandbox
        self.permission_mode = permission_mode
        self.env_extra = env_extra or {}
        # 续跑：接续上一轮的 DSH 会话（sessionController 自己会 resume）
        self.resume_session = resume_session
        # 会话索引：开跑那一刻就把 session id 落盘。父类的「继续上次会话」只认
        # codex 的 thread.started / codex.completed，dsh 两样都没有，见 session_index.py。
        self.session_index = session_index
        self.on_event = on_event
        self._version: str | None = None
        self.strict_resume = strict_resume
        # Set by StudioService.  It is optional so the standalone/conflict runner
        # and older callers keep their exact behaviour (no native question relay).
        self.question_bridge = None
        self._client = HttpClient(timeout=30, allow_private=True, retries=0, use_proxy=False) if strict_resume else HttpClient(timeout=30, allow_private=True, retries=1)
        # Only the poll loop may retry a native answer, after checking run state
        # and looking for a receipt from a potentially accepted earlier POST.
        self._answer_client = HttpClient(timeout=30, allow_private=True, retries=0, use_proxy=False)

    # -- 候选模型链 ----------------------------------------------------------
    def model_chain(self) -> list[dict]:
        """按顺序要尝试的模型：主模型在前，候选模型在后，同 (provider, model) 去重。

        去重是因为自动配置里主模型和候选列表很容易出现同一条（用户先在主下拉
        选 A，又把 A 加进候选），重复尝试只会在额度用尽时白等两轮。
        """
        chain: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for item in [{"provider": self.provider, "model": self.model, "effort": self.effort}, *self.fallbacks]:
            model = str(item.get("model") or "").strip()
            provider = str(item.get("provider") or "").strip()
            effort = str(item.get("effort") or "").strip()
            if not model:
                continue
            key = (provider, model)
            if key in seen:
                continue
            seen.add(key)
            chain.append({"provider": provider or None, "model": model, "effort": effort or None})
        return chain

    @staticmethod
    def _label(item: dict) -> str:
        model = item.get("model") or "?"
        provider = item.get("provider")
        effort = item.get("effort")
        text = f"{provider}/{model}" if provider else str(model)
        return f"{text}（{effort}）" if effort else text

    # -- 与其它执行器同形的接口 ---------------------------------------------
    @property
    def binary(self) -> str:
        return self.bridge_url

    def version(self) -> str | None:
        """执行器健康检查：插件在线且能报出宿主版本才算可用。"""
        if self._version is not None:
            return self._version
        try:
            response = self._client.request(
                "GET",
                f"{self.bridge_url}/health",
                headers={"Accept": "application/json"},
            )
            if response.status != 200:
                self._version = None
                return None
            payload = json.loads(response.body or "{}")
            self._version = clean(str(payload.get("version") or "dsh"), 100) or "dsh"
        except (HandoffError, ValueError):
            self._version = None
        return self._version

    # -- 主流程 --------------------------------------------------------------
    def run(
        self,
        worktree: str | Path,
        prompt: str,
        *,
        task_id: str,
        attempt: int,
        cancel_event=None,
    ) -> CodexOutcome:
        """跑这一轮：主模型不行就按候选链换下一个，直到跑出来或全部失败。

        为什么换模型而不是直接失败：DSH 的模型是按 provider 路由的，一个
        provider 的额度/凭据/限流出问题，同机上往往还有另一条能用的路（另一个
        provider 的同名模型、或另一家的等价模型）。自动模式下没人守着，直接
        失败等于把一单任务扔回到队列里等人发现。

        只在「换模型有意义」的失败上换：额度、限流、鉴权、模型不可用、服务端
        故障（见 {@link can_fall_back}）。任务本身的问题（内容被拒、请求非法、
        被取消、超时）不换——那只会把一次明确的失败拖成好几次。
        """
        worktree = Path(worktree)
        started = time.monotonic()
        deadline = started + float(self.timeout_seconds)
        if self.strict_resume:
            # Strict approvals authorize exactly one dispatch, with no fallback,
            # no model change, and no permission-mode override.
            sid = str(self.resume_session or "")
            if not session_index.is_dsh_session_id(sid) or self.sandbox != "workspace-write":
                raise ExecutionError("续聊追加缺少原会话或工作区隔离")
            outcome, _, logs = self._run_once(
                worktree, prompt, task_id=task_id, attempt=attempt, cancel_event=cancel_event,
                target={}, deadline=deadline, allow_resume=True, resume_session=sid,
            )
            return self._finish(outcome, task_id=task_id, attempt=attempt, logs=logs)
        # 每一轮（含候选模型接续）都带同一份 gh/git 重试策略：追加在 prompt 末尾，
        # 不改任务正文，避免污染面板展示的任务描述。
        prompt = prompt.rstrip() + GIT_RETRY_POLICY
        if self.question_bridge is not None:
            prompt += (
                "\n# 与原前端会话协作（原生 ask_user_question）\n"
                "你可以用原生 ask_user_question 向创建本任务的原前端会话提问，问题会直接回推到原会话。"
                "执行中遇到任何会让你中断、报错、返回 blocked/failed 或无法继续的问题时，"
                "都先向原前端会话提问确认后再继续，而不是直接中断报错：包括但不限于流程/步骤问题、"
                "权限或审批受阻、宿主中断或工具/环境限制、凭据与 dev 数据、需求/接口字段/验收口径/"
                "证据归属歧义。一次 1–3 个问题，给出可选项，按答复继续实现或交付；"
                "不要靠臆测推进，也不要把「这不是需求歧义」当成不提问、直接报错的理由。"
                "这不会改变任务的最终输出契约。\n"
                "原生 ask_user_question 的答复可能来自前端 Agent，也可能来自人工。"
                "它只用于澄清已有需求，不是操作者身份或审批的证明。"
                "不要用这个工具请求或推断额外权限；需要真实授权时，必须走独立的授权流程。"
                "120 秒 Agent 优先期内没有答复时，按现有约束继续，并在报告的未验证项注明待确认点。\n"
            )
        chain = self.model_chain() or [{"provider": None, "model": None, "effort": None}]
        repair = _ResultRepair()
        history: list[str] = []
        reasons: list[str] = []
        outcome: CodexOutcome | None = None
        # 最后一次模型级失败。整条候选链走完仍失败时，这个必须随 outcome 一起交给
        # worker——worker 靠它判断「等额度恢复后自动重试」还是「判死等人处理」。
        last_failure: dict | None = None
        # 续跑 id 必须是宿主签发的会话 id（session-…）。旧索引/旧历史列表曾把
        # `run-…` 执行句柄当成会话 id 传进来：宿主只会回 `session "run-…" not found`，
        # 而且桥接会把它原样回显成 sessionId，再记进索引就会把后续续跑一起带坏。
        # 遇到这种脏 id 不要发给宿主，也不要落索引；退回同一工作区开新会话继续。
        if self.resume_session and not session_index.is_dsh_session_id(self.resume_session):
            bad_session = self.resume_session
            self.resume_session = None
            line = (
                f"⚠ 忽略无效的续跑会话 id {bad_session}：DSH 会话 id 应形如 session-<uuid>，"
                "run-… 只是单次执行句柄，不是会话。改为在同一个工作区开新会话继续。"
            )
            history.append(line)
            self._emit(line)
        # 第一条记录：让「继续上次会话」在这一轮还没产出任何东西时就有据可查。
        # 父类只在开跑前解析一次会话 id，接不上索引就会直接报「没有可续跑的会话」。
        self._remember_session(
            task_id=task_id,
            attempt=attempt,
            session_id=self.resume_session,
            run_id=None,
            worktree=worktree,
        )
        if self.resume_session:
            line = f"▶ 接着上一轮 DSH 会话 {self.resume_session} 继续"
            history.append(line)
            self._emit(line)

        # 整条候选链共用同一个 DSH 会话：主模型额度用尽/不可用时，候选模型
        # 接续 `chain_session` 并在原会话里换模型，不另起炉灶。
        chain_session = self.resume_session
        for index, target in enumerate(chain, start=1):
            if index > 1:
                where = f"（接着同一会话 {chain_session}）" if chain_session else ""
                line = f"▶ 换候选模型 {index}/{len(chain)}：{self._label(target)}{where}"
                history.append(line)
                self._emit(line)
            outcome, failure, logs = self._attempt_target(
                worktree,
                prompt,
                task_id=task_id,
                attempt=attempt,
                cancel_event=cancel_event,
                target=target,
                deadline=deadline,
                # 候选模型也在同一会话里继续（host 用 model.select 切换模型）
                allow_resume=True,
                resume_session=chain_session,
                repair=repair,
            )
            if session_index.is_dsh_session_id(str(outcome.thread_id or "")):
                chain_session = outcome.thread_id
            if failure:
                last_failure = failure
            history.extend(logs)
            if repair.used or outcome.ok or outcome.status in ("completed", "blocked"):
                break
            # 取消 / 超时是外部决定，换模型没有意义，而且会突破这一轮的时间预算
            if outcome.status == "timed_out" or (cancel_event is not None and cancel_event.is_set()):
                break
            if not can_fall_back(failure):
                # 宿主没有报告任何模型级失败、但最终消息里连 JSON 都没有：
                # 通常是 provider 通路问题（切模型后立刻空回复），换下一个
                # 候选模型同样有意义，不让候选链在这里断掉。
                if (
                    failure is None
                    and outcome.status == "invalid_output"
                    and "没有结构化 JSON 结果" in (outcome.message or "")
                ):
                    failure = {"code": "UNKNOWN", "message": "模型最终消息为空或非 JSON，宿主未报告失败原因"}
                else:
                    break
            reasons.append(f"{self._label(target)} → {describe_failure(failure)}")
            if index < len(chain):
                line = f"⚠ {self._label(target)} 不可用（{describe_failure(failure)}），继续试下一个"
                history.append(line)
                self._emit(line)

        assert outcome is not None
        # 续跑被「会话写锁」挡住时降级重开一次。
        #
        # 为什么必须降级而不是直接失败：DSH 的会话写所有权是内核命名信号量，
        # 只有持有者进程退出才释放。宿主异常退出（崩溃、被强杀、装更新）会留下一个
        # 仍被占用但已经没人干活的会话，此后每次 resume 都拿 `SessionAlreadyOwnedError`，
        # 任务就永久不可续跑——而上一轮的改动好端端躺在工作区里。这种情况下
        # 「开新会话接着干」远好过「什么都不做」，工作区才是事实来源。
        if (
            self.resume_session
            and not repair.used
            and not outcome.ok
            and _is_session_write_locked(outcome.message)
        ):
            line = (
                "⚠ 上一轮会话仍被 DSH 宿主占用（写入锁未释放），"
                "改为在同一个工作目录开新会话继续：工作区里已有的改动就是上一轮的成果。"
            )
            history.append(line)
            self._emit(line)
            for index, target in enumerate(chain, start=1):
                outcome, failure, logs = self._run_once(
                    worktree,
                    prompt,
                    task_id=task_id,
                    attempt=attempt,
                    cancel_event=cancel_event,
                    target=target,
                    deadline=deadline,
                    # 不再接续：这一轮就是要绕开那把锁
                    allow_resume=False,
                    resume_session=None,
                    repair=repair,
                )
                if session_index.is_dsh_session_id(str(outcome.thread_id or "")):
                    chain_session = outcome.thread_id
                if failure:
                    last_failure = failure
                history.extend(logs)
                if repair.used or outcome.ok or outcome.status in ("completed", "blocked"):
                    break
                if outcome.status == "timed_out" or (cancel_event is not None and cancel_event.is_set()):
                    break
                if not can_fall_back(failure):
                    break
                reasons.append(f"{self._label(target)} → {describe_failure(failure)}")

        # 收尾也记一条：面板据此显示「这一轮是完成、失败还是被中断」，
        # 而父类派下一轮时会按 attempt 取最新的那条来决定续哪个会话。
        session_index.record(
            self.session_index,
            task_id=task_id,
            attempt=attempt,
            session_id=outcome.thread_id or chain_session or "",
            run_id=outcome.run_id,
            cwd=str(worktree),
            status=outcome.status,
        )
        if reasons and not repair.used and not outcome.ok and outcome.status != "blocked":
            # 全部候选都试过了：把每个模型为什么不行写清楚，否则面板上只剩
            # 最后一行的「没有结构化结果」，看不出是额度问题。
            summary = "候选模型全部不可用：" + "；".join(reasons)
            outcome.message = f"{outcome.message}；{summary}" if outcome.message else summary

        # 把结构化的模型级失败交给 worker：它据此决定「等额度恢复自动重试」
        # 还是「判死等人处理」。成功时保持 None。若实现已结束并转入结果补发，
        # 不能用早先候选或补发本身的模型故障把本轮实现重新跑一遍。
        if last_failure and not repair.used and not outcome.ok:
            outcome.failure = last_failure
        return self._finish(outcome, task_id=task_id, attempt=attempt, logs=history)

    def _attempt_target(
        self,
        worktree: Path,
        prompt: str,
        *,
        task_id: str,
        attempt: int,
        cancel_event,
        target: dict,
        deadline: float,
        allow_resume: bool,
        resume_session: str | None = None,
        repair: _ResultRepair,
    ) -> tuple[CodexOutcome, dict | None, list[str]]:
        """用同一个模型跑一轮;档位不被 provider 接受时丢掉档位再试一次。

        宿主对不支持的思考档位是**整轮拒绝**(UNSUPPORTED_REASONING_EFFORT),
        不会退回模型默认档位。可这多半不是「模型不可用」,而是「目录里写的档位
        provider 不认」——目录只是一份快照,provider 的接受范围才是事实。换模型
        是最后手段,不该为一次档位错配白白消耗一格候选(自动模式下那一格就是
        另一个 provider 的额度)。

        重试必须开新会话:档位是会话的持久选择,接续旧会话会把它带回来,重试就
        变成把同一个失败再跑一遍。反正失败的那一轮连一条 assistant 消息都没产出,
        换新会话不丢任何成果。
        """
        outcome, failure, logs = self._run_once(
            worktree,
            prompt,
            task_id=task_id,
            attempt=attempt,
            cancel_event=cancel_event,
            target=target,
            deadline=deadline,
            allow_resume=allow_resume,
            resume_session=resume_session,
            repair=repair,
        )
        if not (
            not repair.used
            and failure
            and str(failure.get("code") or "") == "UNSUPPORTED_REASONING_EFFORT"
            and target.get("effort")
        ):
            return outcome, failure, logs
        line = (
            f"⚠ {self._label(target)} 不接受档位 {target.get('effort')},"
            "改用模型默认档位重试同一模型"
        )
        logs.append(line)
        self._emit(line)
        retry_outcome, retry_failure, retry_logs = self._run_once(
            worktree,
            prompt,
            task_id=task_id,
            attempt=attempt,
            cancel_event=cancel_event,
            target={**target, "effort": None},
            deadline=deadline,
            allow_resume=False,
            resume_session=None,
            repair=repair,
        )
        return retry_outcome, retry_failure, logs + retry_logs

    def _run_once(
        self,
        worktree: Path,
        prompt: str,
        *,
        task_id: str,
        attempt: int,
        cancel_event,
        target: dict,
        deadline: float,
        allow_resume: bool,
        resume_session: str | None = None,
        request_id_suffix: str = "",
        repair: _ResultRepair | None = None,
    ) -> tuple[CodexOutcome, dict | None, list[str]]:
        """用**一个**指定模型跑一轮，返回 (结果, 模型级失败原因, 本段日志)。"""
        if repair is None:
            repair = _ResultRepair()
        run_id = ids.ulid()
        # 会话 id 预先生成：失败的那一轮也能在面板里被认出来并续跑
        request_id = f"handoff-{task_id}-{attempt}{request_id_suffix}"
        started = time.monotonic()

        # 这条候选要接续哪个会话：`resume_session` 是整条链共用的当前会话，
        # 省略时退回上一轮续跑 id。`_start` 读的是 self.resume_session，所以
        # 临时替换、派完即还原，避免改变 runner 自身的续跑语义。
        target_resume = (
            resume_session if resume_session is not None
            else (self.resume_session if allow_resume else None)
        )
        if not session_index.is_dsh_session_id(str(target_resume or "")):
            target_resume = None
        if cancel_event is not None and cancel_event.is_set():
            return (
                CodexOutcome(
                    status="failed", result=None, message="DSH 执行已取消", run_id=run_id,
                    cli_version=self.version(), duration_seconds=time.monotonic() - started,
                    thread_id=target_resume,
                ),
                None,
                [],
            )
        saved_resume = self.resume_session
        self.resume_session = target_resume
        try:
            handle = self._start(
                worktree,
                prompt,
                task_id=task_id,
                attempt=attempt,
                request_id=request_id,
                target=target,
                reuse_session=allow_resume,
            )
        except HandoffError as exc:
            return (
                CodexOutcome(
                    status="failed",
                    result=None,
                    message=exc.message,
                    run_id=run_id,
                    cli_version=self.version(),
                    duration_seconds=time.monotonic() - started,
                ),
                None,
                [],
            )
        finally:
            self.resume_session = saved_resume

        agent_run = str(handle.get("runId") or "")
        if self.strict_resume and not (
            handle.get("strictResume") is True and handle.get("sessionId") == target_resume
            and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", agent_run)
        ):
            raise ExecutionError("宿主未能证明使用原会话执行，停止交付")
        reported_session = str(handle.get("sessionId") or "").strip()
        session_id = reported_session if session_index.is_dsh_session_id(reported_session) else ""
        if not session_id and allow_resume and target_resume:
            session_id = str(target_resume)
        if not agent_run:
            return (
                CodexOutcome(
                    status="failed",
                    result=None,
                    message="DSH 插件没有返回 runId",
                    run_id=run_id,
                    cli_version=self.version(),
                    duration_seconds=time.monotonic() - started,
                ),
                None,
                [],
            )

        logs: list[str] = []
        cursor = 0
        timed_out = False
        cancelled = False
        payload: dict = {}
        # 会话 id 一拿到就记进索引：这一轮后面无论成功、失败还是被宿主打断，
        # 「继续上次会话」都能找到它。插件在 resume 时会回填真正的 id，
        # 所以第一次看到 payload 里的 sessionId 也要再记一次（覆盖同一 run_id）。
        self._remember_session(
            task_id=task_id, attempt=attempt, session_id=session_id, run_id=agent_run, worktree=worktree
        )
        # 连续拿不到响应的次数。单次轮询超时只当作「这一拍没读到」，继续轮询：
        # agent 跑长命令时宿主事件循环被占住，卡十几秒很常见，而 run 还在推进。
        # 见 `_POLL_TRANSIENT_FAILURES`。
        missed_polls = 0
        question_wait_started: float | None = None
        bridge = self.question_bridge
        unconfirmed: dict[str, tuple[str, dict]] = {}

        def should_stop(*, finished: bool = False) -> bool:
            nonlocal cancelled, timed_out
            already_stopping = cancelled or timed_out
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
            # Human think time does not consume the Agent's timeout budget.
            if not finished and question_wait_started is None and time.monotonic() > deadline:
                timed_out = True
            if (cancelled or timed_out) and not (already_stopping or finished):
                self._cancel(agent_run)
            return finished or cancelled or timed_out

        try:
            if bridge is not None:
                bridge.begin(task_id, agent_run, attempt)
            while True:
                stopping_at_poll = should_stop()
                try:
                    if unconfirmed:
                        payload = self._poll(
                            agent_run, after=cursor, answer_receipts=tuple(token for token, _ in unconfirmed.values()),
                        )
                    else:
                        payload = self._poll(agent_run, after=cursor)
                except HandoffError as exc:
                    # 一次轮询失败不等于这一轮失败。只有连续失败到阈值，才认定
                    # 插件那条通路真的断了（宿主重启、端口换了、进程没了）。
                    missed_polls += 1
                    if missed_polls >= _POLL_TRANSIENT_FAILURES:
                        raise
                    if missed_polls == 1:
                        line = f"⚠ 读取执行进度失败（{exc.message}），继续重试"
                        logs.append(line)
                        self._emit(line)
                    if timed_out or cancelled:
                        break
                    time.sleep(_POLL_INTERVAL)
                    continue
                missed_polls = 0
                if self.strict_resume and not (
                    payload.get("strictResume") is True and payload.get("sessionId") == target_resume
                ):
                    raise ExecutionError("执行回执无法验证原会话或隔离模式，停止交付")
                reported = str(payload.get("sessionId") or "").strip()
                if session_index.is_dsh_session_id(reported) and reported != session_id:
                    session_id = reported
                    self._remember_session(
                        task_id=task_id,
                        attempt=attempt,
                        session_id=session_id,
                        run_id=agent_run,
                        worktree=worktree,
                    )
                for line in payload.get("logs") or []:
                    entry = str(line)
                    logs.append(entry)
                    self._emit(entry)
                cursor = int(payload.get("cursor") or cursor)
                host_timed_out = payload.get("timedOut") is True
                if host_timed_out:
                    timed_out = True
                finished = payload.get("phase") == "finished" or host_timed_out
                pending = payload.get("questions")
                pending = pending if isinstance(pending, list) else []
                if bridge is not None and not finished:
                    # A poll that discovers a native wait pauses the clock before
                    # the deadline check, even if the poll itself ran long.
                    if pending and question_wait_started is None:
                        question_wait_started = time.monotonic()
                    elif not pending and question_wait_started is not None:
                        deadline += time.monotonic() - question_wait_started
                        question_wait_started = None
                should_stop(finished=finished)
                if bridge is not None and unconfirmed:
                    # A lost POST response may become visible only on the final poll.
                    # Confirm those deliveries without posting any new answers.
                    receipts = payload.get("answerReceipts")
                    confirmed = (
                        {value for value in receipts if isinstance(value, str)} if isinstance(receipts, list) else set()
                    )
                    for row_id, (token, row) in list(unconfirmed.items()):
                        if token in confirmed:
                            bridge.ack(task_id, row)
                            del unconfirmed[row_id]
                stopped = should_stop(finished=finished)
                if finished or stopping_at_poll:
                    break
                if stopped:
                    # One last poll after local cancellation/timeout can still
                    # confirm delivery of a POST whose response we lost.
                    continue
                if bridge is not None:
                    answers = bridge.observe(
                        task_id=task_id, run_id=agent_run, session_id=session_id,
                        attempt=attempt, pending=pending,
                    )
                    if not should_stop():
                        for row in answers.values():
                            previous = unconfirmed.get(row["id"])
                            token = previous[0] if previous is not None else token_hex(16)
                            if should_stop():
                                break
                            unconfirmed[row["id"]] = (token, row)
                            outcome = self._answer_question(agent_run, row, receipt=token)
                            if outcome == "delivered":
                                bridge.ack(task_id, row)
                                del unconfirmed[row["id"]]
                            elif outcome == "stale":
                                bridge.discard(row)
                                del unconfirmed[row["id"]]
                if not should_stop():
                    time.sleep(_POLL_INTERVAL)
        except HandoffError as exc:
            return (
                CodexOutcome(
                    status="failed",
                    result=None,
                    message=f"DSH 执行器通信失败: {exc.message}",
                    run_id=agent_run or run_id,
                    thread_id=session_id,
                    cli_version=self.version(),
                    duration_seconds=time.monotonic() - started,
                ),
                None,
                logs,
            )
        finally:
            if bridge is not None:
                bridge.finish(task_id, agent_run)

        failure = payload.get("failure") if isinstance(payload.get("failure"), dict) else None
        common = {
            "run_id": agent_run or run_id,
            "thread_id": session_id,
            "cli_version": self.version(),
            "duration_seconds": time.monotonic() - started,
        }

        if cancelled:
            return (CodexOutcome(status="failed", result=None, message="DSH 执行已取消", **common), failure, logs)
        if timed_out:
            return (
                CodexOutcome(
                    status="timed_out",
                    result=None,
                    message=f"DSH 执行超时（{int(self.timeout_seconds)}s）",
                    **common,
                ),
                failure,
                logs,
            )
        if payload.get("error"):
            return (
                CodexOutcome(
                    status="failed",
                    result=None,
                    message=f"DSH 执行失败: {clean(str(payload['error']), 800)}",
                    **common,
                ),
                failure,
                logs,
            )

        # 插件回传 Agent 的最终文本；结构化契约与 codex/zcode 共用同一个 schema
        final_text = str(payload.get("text") or "")
        parsed = _extract_json(final_text)
        if parsed is not None and isinstance(parsed, dict):
            # 模型偶尔把测试状态写成近义词（pass/fail/skip/skiped/success...），
            # 其余字段完全合规。在进 schema 校验前把这些近义词归一到枚举值，
            # 避免整轮成果因一个单词被误判为 invalid_output。
            _TEST_STATUS_ALIASES = {
                "pass": "passed",
                "passed": "passed",
                "ok": "passed",
                "success": "passed",
                "succeeded": "passed",
                "fail": "failed",
                "failed": "failed",
                "failure": "failed",
                "error": "failed",
                "skip": "skipped",
                "skipped": "skipped",
                "skiped": "skipped",
            }
            tests = parsed.get("tests")
            if isinstance(tests, list):
                for item in tests:
                    if isinstance(item, dict):
                        raw = str(item.get("status") or "").strip().lower()
                        if raw in _TEST_STATUS_ALIASES:
                            item["status"] = _TEST_STATUS_ALIASES[raw]
        errs = schema.errors_for("codex-result", parsed) if parsed is not None else []
        report_required = _prompt_requires_report(prompt)
        report_problem = None
        if parsed is not None and report_required and _usable_report_text(parsed.get("report")) is None:
            report_problem = "report: 本任务必须提供共享验收报告，report 不能为空或 null"
        if parsed is None or errs or report_problem:
            # 输出契约坏了不代表实现没做。只在同一会话补发一次结果；一旦派发补救，
            # 外层模型回退、档位重试和写锁降级都不应再次派发原任务。
            if (
                not repair.used
                and not self.strict_resume
                and not failure
                and bool(session_id)
                and time.monotonic() + _RESULT_REPAIR_MIN_REMAINING_SECONDS < deadline
            ):
                repair.used = True
                if parsed is None:
                    reason = "没有 JSON"
                elif errs:
                    reason = "不符合结构化契约"
                else:
                    reason = "缺少必需的共享验收报告"
                line = f"⚠ 最终消息{reason}：向同一会话续聊一次，要求按契约重发结果（不重做工作）"
                logs.append(line)
                self._emit(line)
                repair_errs = list(errs)
                if report_problem:
                    repair_errs.append(report_problem)
                repair_outcome, repair_failure, repair_logs = self._run_once(
                    worktree,
                    self._result_missing_prompt(prompt)
                    if parsed is None
                    else self._result_repair_prompt(repair_errs, prompt=prompt, original=parsed),
                    task_id=task_id,
                    attempt=attempt,
                    cancel_event=cancel_event,
                    target=target,
                    deadline=deadline,
                    allow_resume=True,
                    resume_session=session_id,
                    request_id_suffix="-repair",
                    repair=repair,
                )
                if not repair_outcome.ok and repair_outcome.status != "blocked":
                    # 进程/流程问题可能让模型连「重发结果」这一拍都没机会提问。
                    # 有前端提问桥且不是模型级故障时，再给同一会话一次机会：
                    # 先原生 ask_user_question 向原前端确认，再按答复继续，而不是直接报错。
                    if (
                        self.question_bridge is not None
                        and not failure
                        and not repair_failure
                        and repair_outcome.status != "timed_out"
                        and not (cancel_event is not None and cancel_event.is_set())
                        and time.monotonic() + _RESULT_REPAIR_MIN_REMAINING_SECONDS < deadline
                    ):
                        line = "⚠ 结果补发未通过：向同一会话再续聊一次，先向原前端提问确认流程问题再继续"
                        logs.append(line)
                        self._emit(line)
                        clarify_outcome, clarify_failure, clarify_logs = self._run_once(
                            worktree,
                            self._clarify_and_continue_prompt(),
                            task_id=task_id,
                            attempt=attempt,
                            cancel_event=cancel_event,
                            target=target,
                            deadline=deadline,
                            allow_resume=True,
                            resume_session=session_id,
                            request_id_suffix="-clarify",
                            repair=repair,
                        )
                        if not clarify_outcome.ok and clarify_outcome.status != "blocked":
                            clarify_outcome.message = (
                                "提问确认后续聊未通过（不重新执行原任务）："
                                f"{clarify_outcome.message or ''}"
                            )
                        return clarify_outcome, clarify_failure, logs + repair_logs + clarify_logs
                    repair_outcome.message = f"结果补发未通过（不重新执行原任务）：{repair_outcome.message or ''}"
                # 修复续聊只应把已有成果重新映射进契约，不能把上一条里已经写好
                # 的共享验收报告弄丢。模型若仍按旧习惯回了 null/空串，这里把原
                # 报告原样放回；报告长度不合格时不会误当作有效报告保留。
                original_report = _usable_report_text(parsed.get("report")) if isinstance(parsed, dict) else None
                if original_report is not None and isinstance(repair_outcome.result, dict):
                    if _usable_report_text(repair_outcome.result.get("report")) is None:
                        repair_outcome.result = {**repair_outcome.result, "report": original_report}
                return repair_outcome, repair_failure, logs + repair_logs

            if parsed is None or errs:
                if parsed is None:
                    message = "DSH Agent 最终消息里没有结构化 JSON 结果"
                    if failure:
                        message = f"{message}（模型失败：{describe_failure(failure)}）"
                else:
                    message = "DSH 结果不符合 schema: " + "; ".join(errs[:5])
                return (CodexOutcome(status="invalid_output", result=parsed, message=message, **common), failure, logs)
            # 缺少必需报告但没有补救机会时，仍按已完成的实现结果交给 worker；
            # 由 gate 以「缺少有效的本轮共享验收报告」给出可操作的失败原因。
        return (
            CodexOutcome(
                status=str(parsed.get("status") or "completed"),
                result=parsed,
                message=clean(parsed.get("summary", ""), 500),
                **common,
            ),
            failure,
            logs,
        )

    def _report_repair_rule(self, prompt: str, original: dict | None) -> tuple[str, str]:
        """Build the report placeholder and instruction for a result-repair turn."""
        required = _prompt_requires_report(prompt)
        prior = _usable_report_text(original.get("report")) if isinstance(original, dict) else None
        if not required and prior is None:
            return "null", "没有报告时 report 写 null；"
        placeholder = '"<保留或补全的脱敏共享验收报告正文，不能为 null 或空>"'
        parts: list[str] = []
        if required:
            parts.append("本任务必须提供共享验收报告，report 必填，不得写 null、空串或只留链接/路径；")
        if prior is not None:
            parts.append("你上一条结果里已写好的 report 正文必须原样保留到新结果的 report 字段，不得删减、改写或丢弃；")
        else:
            parts.append("请根据刚刚完成的工作，把脱敏结论、证据与限制写成报告正文填入 report，不要重做工作，也不要把报告留在目标仓库；")
        excerpt = _report_requirement_from_prompt(prompt) if required else ""
        if excerpt:
            parts.append("原任务报告要求：" + excerpt + "；")
        return placeholder, "".join(parts)

    def _result_repair_prompt(self, errs: list[str], *, prompt: str = "", original: dict | None = None) -> str:
        """契约修复续聊的 prompt：把已完成成果映射进固定 JSON 形状重发。"""
        report_placeholder, report_rule = self._report_repair_rule(prompt, original)
        shape = (
            '{"status": "completed|blocked|failed", "summary": "...", '
            '"changed_paths": [...], "tests": [{"name": "...", '
            '"status": "passed|failed|skipped", "output": "..."}], '
            '"migration_required": false, "risks": [...], "notes": "...", '
            '"commit_message": "...", "report": ' + report_placeholder + '}'
        )
        return (
            "你上一条最终消息不符合结果契约，整轮成果将被作废。"
            "不要重做任何工作、不要改动任何文件，"
            "直接把刚刚完成的成果按下面的字段重新映射后输出。\n\n"
            "契约问题：" + "; ".join(errs[:8]) + "\n\n"
            "唯一要求：只回复一条消息，内容是一个 JSON 代码块，对象字段固定为：\n"
            + shape + "\n\n"
            "status/summary/changed_paths/tests/migration_required/risks/notes/"
            "commit_message/report 全部必填，不得增加任何其他顶层字段；"
            + report_rule +
            "status 按真实完成情况取 completed/blocked/failed。"
            "若本轮是因流程、权限、审批、工具或中断等问题未能继续，不得只写说明就结束："
            "先用原生 ask_user_question 向原前端会话提问确认（1–3 个问题、给可选项），"
            "按答复继续完成，再按契约输出 JSON；不要把它当成「不是需求歧义」而直接报错。"
            "除此之外不要输出任何别的文字。"
        )

    def _result_missing_prompt(self, prompt: str = "") -> str:
        """最终消息里没有任何 JSON 时的契约修复续聊 prompt。"""
        report_placeholder, report_rule = self._report_repair_rule(prompt, None)
        shape = (
            '{"status": "completed|blocked|failed", "summary": "...", '
            '"changed_paths": [...], "tests": [{"name": "...", '
            '"status": "passed|failed|skipped", "output": "..."}], '
            '"migration_required": false, "risks": [...], "notes": "...", '
            '"commit_message": "...", "report": ' + report_placeholder + '}'
        )
        return (
            "你刚刚结束了一轮工作，但最终消息里没有任何结构化 JSON，"
            "整轮成果将被作废。不要重做任何工作、不要改动任何文件，"
            "根据你刚刚完成的工作按下面的字段输出结果 JSON。\n\n"
            "唯一要求：只回复一条消息，内容是一个 JSON 代码块，对象字段固定为：\n"
            + shape + "\n\n"
            "status/summary/changed_paths/tests/migration_required/risks/notes/"
            "commit_message/report 全部必填，不得增加任何其他顶层字段；"
            + report_rule +
            "status 按真实完成情况取 completed/blocked/failed；"
            "测试没跑过就如实写 skipped 并在 notes 说明。"
            "若本轮是因流程、权限、审批、工具或中断等问题未能继续，不得只写说明就结束："
            "先用原生 ask_user_question 向原前端会话提问确认（1–3 个问题、给可选项），"
            "按答复继续完成，再按契约输出 JSON；不要把它当成「不是需求歧义」而直接报错。"
            "除此之外不要输出任何别的文字。"
        )

    def _clarify_and_continue_prompt(self) -> str:
        """结果补发也因流程中断失败时的最后一次同会话续聊：先问前端，再继续。"""
        shape = (
            '{"status": "completed|blocked|failed", "summary": "...", '
            '"changed_paths": [...], "tests": [{"name": "...", '
            '"status": "passed|failed|skipped", "output": "..."}], '
            '"migration_required": false, "risks": [...], "notes": "...", '
            '"commit_message": "...", "report": null}'
        )
        return (
            "你上一轮因流程、权限、审批、宿主中断或工具/环境限制等问题停了下来，"
            "既没有产出结构化 JSON，也没有向原前端会话确认，任务即将报错中断。\n"
            "现在先调用原生 ask_user_question，把需要前端确认的流程问题"
            "（一次 1–3 个问题、给出可选项）发往创建本任务的原前端会话；"
            "拿到答复后按答复继续完成能做的实现与验证，最后只回复一条消息："
            "一个符合下面契约的 JSON 代码块。不要仅以「流程问题而非需求歧义」为由结束或报错；"
            "若确认后仍有无法完成的部分，按 blocked 如实输出已完成改动与卡点。\n\n"
            "对象字段固定为：\n" + shape + "\n\n"
            "status/summary/changed_paths/tests/migration_required/risks/notes/"
            "commit_message/report 全部必填，不得增加任何其他顶层字段；"
            "没有报告时 report 写 null；测试没跑过就如实写 skipped 并在 notes 说明。"
            "除此之外不要输出任何别的文字。"
        )

    def _finish(self, outcome: CodexOutcome, *, task_id: str, attempt: int, logs: list[str]) -> CodexOutcome:
        """把整条候选链的日志落成一份文件。

        为什么不在每次尝试里各写一份：一个任务的一次 attempt 有且只有一个日志
        文件，人点「执行日志」时看到的是这一轮**从头到尾**发生了什么（包括换过
        哪个模型、为什么换）。分段写会变成好几个同名文件，反而看不出因果。
        """
        log_path = self._write_log(
            task_id, attempt, outcome.run_id or ids.ulid(), logs, session_id=outcome.thread_id
        )
        if log_path:
            outcome.log_path = log_path
        return outcome

    # -- HTTP ---------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
        }

    def _start(
        self,
        worktree: Path,
        prompt: str,
        *,
        task_id: str,
        attempt: int,
        request_id: str,
        target: dict | None = None,
        reuse_session: bool = True,
    ) -> dict:
        """派一次 run。`target` 是候选链里的一个模型；缺省用实例上的主模型。"""
        chosen = target or {"provider": self.provider, "model": self.model, "effort": self.effort}
        # 候选模型沿用同一个会话：host 侧会用 model.select 把会话切到新模型，
        # 因此这里照常带 resumeSessionId，不另起新会话。
        resume = self.resume_session if reuse_session else None
        body = {
            "cwd": str(worktree),
            "prompt": prompt,
            "taskId": task_id,
            "attempt": attempt,
            "requestId": request_id,
            "provider": chosen.get("provider") or None,
            "model": chosen.get("model") or None,
            "effort": chosen.get("effort") or None,
            "sandbox": self.sandbox or None,
            "resumeSessionId": resume or None,
        }
        if self.strict_resume:
            if not self.supports_strict_resume():
                raise ExecutionError("当前 DSH 宿主未确认支持隔离续聊；未派发")
            body.update(strictResume=True, provider=None, model=None, effort=None)
        response = self._client.request(
            "POST",
            f"{self.bridge_url}/agent/run",
            headers=self._headers(),
            body=json.dumps(body, ensure_ascii=False),
            **({"max_redirects": 0} if self.strict_resume else {}),
        )
        if response.status == 202 or (self.strict_resume and response.status == 200):
            try:
                reply = json.loads(response.body or "{}")
                if not isinstance(reply, dict):
                    raise ValueError("invalid run receipt")
                return reply
            except ValueError:
                raise ExecutionError("DSH 插件返回了无法解析的 run 句柄", stderr=clean(response.body, 400)) from None
        raise ExecutionError(
            _describe_failure(response.status, response.body),
            stderr=clean(response.body, 400),
        )

    def supports_strict_resume(self) -> bool:
        try:
            response = self._client.request("GET", f"{self.bridge_url}/health", max_redirects=0)
            if response.status != 200:
                return False
            value = response.json()
            caps = value.get("capabilities") if isinstance(value, dict) else None
            return isinstance(caps, dict) and caps.get("strictResume") is True
        except (HandoffError, OSError, ValueError):
            return False

    def _poll(self, run: str, *, after: int, answer_receipts: tuple[str, ...] = ()) -> dict:
        receipt_query = "".join(f"&answerReceipt={token}" for token in answer_receipts)
        response = self._client.request(
            "GET",
            f"{self.bridge_url}/agent/run/{run}?after={after}{receipt_query}",
            headers=self._headers(),
            **({"max_redirects": 0} if self.strict_resume else {}),
        )
        if response.status != 200:
            raise ExecutionError(
                _describe_failure(response.status, response.body),
                stderr=clean(response.body, 400),
            )
        try:
            value = json.loads(response.body or "{}")
            if not isinstance(value, dict):
                raise ValueError("invalid run receipt")
            return value
        except ValueError:
            raise ExecutionError("DSH 插件返回的 run 状态不是合法 JSON") from None

    def _cancel(self, run: str) -> None:
        try:
            self._client.request(
                "POST",
                f"{self.bridge_url}/agent/run/{run}/cancel",
                headers=self._headers(),
                body="{}",
                **({"max_redirects": 0} if self.strict_resume else {}),
            )
        except HandoffError:
            # 取消是尽力而为：插件可能已经收尾，不能因此把失败原因盖掉
            pass

    def _answer_question(self, run: str, row: dict, *, receipt: str) -> str:
        """Deliver one validated frontend answer to the suspended native tool."""
        try:
            response = self._answer_client.request(
                "POST",
                f"{self.bridge_url}/agent/run/{run}/answer",
                headers=self._headers(),
                body=json.dumps(
                    {"id": row["remote_id"], "answers": row["answers"], "receipt": receipt}, ensure_ascii=False,
                ),
                max_redirects=0,
            )
            if response.status == 200:
                self._emit("已收到前端回答，后端继续执行")
                return "delivered"
            if response.status == 409:
                self._emit("问题已由后端结束，回答未再投递")
                return "stale"
            # A definitive 4xx cannot become valid by replaying it. 5xx and
            # transport failures retain the persisted answer for a safe retry.
            if 400 <= response.status < 500:
                self._emit(f"回答未被后端接受（HTTP {response.status}），已停止重试")
                return "stale"
            self._emit(f"投递前端回答失败（HTTP {response.status}），稍后重试")
            return "retry"
        except (HandoffError, OSError, HTTPException):
            self._emit("投递前端回答时通信暂时失败，稍后重试")
        return "retry"

    # -- 辅助 ---------------------------------------------------------------
    def _remember_session(
        self,
        *,
        task_id: str,
        attempt: int,
        session_id: str | None,
        run_id: str | None,
        worktree: Path,
    ) -> None:
        """把这一轮的会话 id 记进索引；写不进去不影响执行（见 session_index.record）。"""
        sid = str(session_id or "").strip()
        if not session_index.is_dsh_session_id(sid):
            return
        session_index.record(
            self.session_index,
            task_id=task_id,
            attempt=attempt,
            session_id=sid,
            run_id=run_id,
            cwd=str(worktree),
        )

    def _emit(self, text: str) -> None:
        if self.on_event is None or not text:
            return
        try:
            self.on_event(text)
        except Exception:  # noqa: BLE001 - 面板回调异常不能中断执行
            pass

    def _write_log(
        self,
        task_id: str,
        attempt: int,
        run_id: str,
        logs: list[str],
        *,
        session_id: str | None = None,
    ) -> str | None:
        if self.log_dir is None:
            return None
        directory = self.log_dir / task_id / f"attempt-{attempt}"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"dsh-{run_id}.jsonl"
        with open(path, "w", encoding="utf-8") as fh:
            # 首行必须是会话元数据：父类的 `_log_sessions` 就是靠它把失败的 attempt
            # 也认出来（那条路径原本只服务 codex 的 thread.started）。写成同形
            # 结构，dsh 的会话才能出现在「历史会话」里，而不只在索引里。
            if session_id and session_index.is_dsh_session_id(session_id):
                fh.write(
                    json.dumps(
                        {"type": "thread.started", "thread_id": session_id, "executor": "dsh"},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            for line in logs:
                fh.write(json.dumps({"type": "log", "text": clean(line, _EVENT_TEXT_LIMIT)}, ensure_ascii=False) + "\n")
        return str(path)


def _is_session_write_locked(message: str | None) -> bool:
    """DSH 宿主拒绝 resume 是因为会话的写锁还被别的句柄持有吗？

    只认宿主自己那两处措辞（`SessionAlreadyOwnedError` 的文本、网关的
    `session/writer-held` 码）。别的 resume 失败（会话不存在、格式不支持）
    重开一次也不会好转，反而把一次明确的错误拖成两次。
    """
    text = str(message or "")
    return "is already owned by an active write handle" in text or "session/writer-held" in text


def _describe_failure(status: int, body: str) -> str:
    """把插件的 HTTP 错误翻成用户能照做的句子。"""
    detail = clean(body, 300)
    if status == 401:
        return "DSH 插件拒绝令牌：检查 studio 与 dsh-handoff-studio 是否用同一个令牌文件"
    if status == 403:
        return "DSH 插件只接受本机连接"
    if status == 404:
        return "DSH 插件的 studio 路由不存在：确认 dsh-handoff-studio 已在该 profile 启用并重启 DSH"
    if status == 409:
        return f"DSH 侧已有任务在执行（同一时刻只跑一个 Agent）：{detail}"
    if status == 413:
        return "任务 prompt 超出插件允许的请求体上限"
    return f"DSH 插件返回 HTTP {status}: {detail}"


__all__ = [
    "DshAgentRunner",
    "DEFAULT_ROUTE",
    "FALLBACK_FAILURE_CODES",
    "PROMPT_VERSION",
    "can_fall_back",
    "describe_failure",
]
