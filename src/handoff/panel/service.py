"""PanelService：桌面面板的后端核心。

职责：
    - 查询任务 / 事件 / 日志 / 会话；
    - 手动执行：指定任务 + 执行器（zcode/codex）+ 可选接续会话；
    - 全自动模式：局域网唤醒 + 兜底轮询，按默认执行器端到端跑新任务；
    - 辅助操作：重试、释放租约、触发验收。

默认单并发：同一时刻只跑一个任务（与原 worker 一致）。并发能力由子类通过
`_max_concurrent_runs()` / `_running_runs()` 两个钩子打开（Handoff Studio 在
隔离 worktree 模式下会打开它）；基类只提供槽位与容量判定，默认容量恒为 1，
所以原面板的时序与语义一行没变。

面板状态持久化在 .handoff-run/panel-state.json，不进 Git。
"""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from .. import acceptance_report, draft_preflight, frontend_session, ids, notification, secrets as secret_files
from ..codex_runner import (
    CODEX_SANDBOX_MODES,
    CodexRunner,
    humanize_event_stream,
    validate_sandbox,
)
from ..config import Config
from ..agent_questions import AgentQuestionsStore
from ..conversation import ConversationStore, public_message
from ..deployment_evidence import check_deployment_evidence, refresh_deployment_evidence
from ..errors import ConfigError, ConflictError, ExecutionError, HandoffError, SchemaError
from ..frontend_session import FrontendSessions
from ..gitcmd import git, git_out
from ..sanitize import clean
from ..scope import profile_options, resolve_scope
from ..store import Actor, TaskStore
from ..timeutil import iso, now, parse
from ..worker import Worker, WorkerOptions
from ..zcode_runner import ZcodeRunner, session_uuid
from . import frontend_check, sessions

EXECUTORS = ("zcode", "codex")
_HEALTH_TTL_SECONDS = 30.0
# 前端会话登记表的查询缓存：任务表格 4 秒一刷，别每次都重开 SQLite
_FRONTEND_CACHE_TTL_SECONDS = 3.0
# 自动模式的串行闸：这些状态表示「有任务正在被处理」，一个没处理完不接下一单。
# 心跳超过 2 小时没动过的视为僵尸租约，不再阻塞自动队列。
_AUTO_BUSY_STATUSES = ("claimed", "in_progress", "verifying")
_AUTO_BUSY_MAX_AGE_SECONDS = 7200.0
# 面板更新的业务密钥既会进入 JSON 请求，也会经认证加密发给后端；限制单值和整批
# 大小，避免异常输入撑爆本机面板或通知 listener 的 16 KiB 请求上限。
_PANEL_SECRET_MAX_BYTES = 2048
_PANEL_SECRET_BATCH_MAX_BYTES = 8 * 1024
# 「恢复推进」只接手交付链路中途断掉的任务；其余状态各有自己的入口
_ADVANCE_STATES = frozenset(
    {"delivered", "awaiting_merge", "merged", "deployed", "verifying"}
)


def _stamp() -> str:
    """面板日志时间戳用本地时间：UTC 会让人对不上手表。"""
    return time.strftime("%H:%M:%S")


def _read_codex_defaults() -> dict:
    """读 codex 全局配置里的默认模型/思考程度，给面板做「跟随配置」的展示。"""
    try:
        import tomllib
    except ImportError:  # pragma: no cover - Python < 3.11
        return {}
    path = Path.home() / ".codex" / "config.toml"
    if not path.is_file():
        return {}
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError):
        return {}
    return {
        "model": data.get("model"),
        "effort": data.get("model_reasoning_effort"),
    }


_INVISIBLE_CHARS = "\ufeff\u200b\u200c\u200d\u2060\u00a0"


def _clean_path(value) -> str:
    """去掉复制来的路径里夹带的 BOM / 零宽字符。

    例如复制来的 `D:\\project\\api` 开头可能藏着 \\ufeff，
    肉眼完全看不出来，但 agent 拿它去 Read 永远 "File does not exist"。
    """
    return str(value or "").strip().strip(_INVISIBLE_CHARS).strip()


def _path_list(value) -> list[str]:
    """把表单里的「换行 / 逗号分隔字符串」或数组统一成路径列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        items = re.split(r"[\n,]", value)
    elif isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        return []
    out = []
    for item in items:
        cleaned = _clean_path(item)
        if cleaned:
            out.append(cleaned)
    return out


# 面板全文搜索:检索词按空白切分、词间 AND、大小写不敏感。
# 词内不做分词 —— 任务单是中文短文本,整词子串匹配比任何近似切分都稳:
# 「结算超时」搜得到「结算超时自动重试」,输入「结算 超时」也能命中同一张单。
_SEARCH_MAX_TERMS = 8
_SEARCH_MAX_TERM_CHARS = 64


def search_terms(query: str | None) -> list[str]:
    """把搜索框原文整理成去重后的检索词;空查询 = 不过滤。

    限词数(8)与单词语长度(64)是为了让病态输入(整段粘贴、几千字符)依然
    是常数级开销,而不是把每个任务单都拿去做一次超长子串比对。
    """
    if not isinstance(query, str):
        return []
    terms: list[str] = []
    for raw in query.casefold().split():
        term = raw[:_SEARCH_MAX_TERM_CHARS]
        if term and term not in terms:
            terms.append(term)
        if len(terms) >= _SEARCH_MAX_TERMS:
            break
    return terms


def _search_values(value) -> list[str]:
    """递归收集任务单里的可搜索文本值(含嵌套对象与数组)。"""
    if isinstance(value, dict):
        out: list[str] = []
        for item in value.values():
            out.extend(_search_values(item))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(_search_values(item))
        return out
    # None / 布尔值没有检索价值,跳过可以避免搜 "false" 把全部任务都捞出来
    if value is None or isinstance(value, bool):
        return []
    return [str(value)]


def task_matches(task: dict, terms: list[str]) -> bool:
    """任务单的全部文本值里是否包含每一个检索词(AND)。"""
    if not terms:
        return True
    haystack = "\n".join(_search_values(task)).casefold()
    return all(term in haystack for term in terms)


def _atomic_write_secret(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """在目标目录内原子替换密钥文件，避免读到半截值。"""
    parent_existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    temporary = path.with_name(f".{path.name}.tmp-{ids.ulid()}")
    descriptor = None
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _restore_secret_files(snapshots: dict[Path, tuple[bool, bytes, int]]) -> None:
    """尽力把前端本机密钥恢复到更新前的完整字节和权限。"""
    errors: list[str] = []
    for path, (existed, data, mode) in snapshots.items():
        try:
            if existed:
                _atomic_write_secret(path, data, mode=mode)
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            errors.append(type(exc).__name__)
    if errors:
        raise ExecutionError("前端密钥回滚失败: " + ", ".join(errors))


@dataclass
class ActiveRun:
    task_id: str
    executor: str
    trigger: str  # manual | auto | steer
    started_at: str
    cancel_event: threading.Event
    permission_mode: str | None = None
    # codex 安全模式（--sandbox 档位）；None = 跟随 config.codex.sandbox
    codex_sandbox: str | None = None
    sandbox_restart_pending: bool = False
    resume_session_id: str | None = None
    phase: str = "running"  # running | finished
    finished_at: str | None = None
    error: str | None = None
    logs: deque = field(default_factory=lambda: deque(maxlen=1200))
    thread: threading.Thread | None = None
    # 面板干预：用户打断时留的话，跑完后自动带话续跑
    steer_text: str | None = None
    steer_pending: bool = False
    session_id: str | None = None
    # 续跑时沿用本轮的执行选项，别退回配置默认值
    auto_merge: bool | None = None
    wait_deployment: bool | None = None
    auto_commit: bool | None = None
    model: str | None = None
    effort: str | None = None
    # 访问权限隔离（dsh 专用，走 session 的 sandbox/mode）；None = 跟随部署默认
    sandbox: str | None = None
    # 干预续跑要沿用同一个工作目录，否则会默默跑回隔离 worktree
    work_dir: str | None = None
    # 后台跟进（等部署 + 验收）是否已收尾；执行线程不等它，队列也不等
    followup_done: bool = False

    def snapshot(self, log_lines: int = 80) -> dict:
        return {
            "task_id": self.task_id,
            "executor": self.executor,
            "trigger": self.trigger,
            "permission_mode": self.permission_mode,
            "codex_sandbox": self.codex_sandbox,
            "sandbox_restart_pending": self.sandbox_restart_pending,
            "resume_session_id": self.resume_session_id,
            "session_id": self.session_id,
            "phase": self.phase,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "steer_pending": self.steer_pending,
            "steer_text": self.steer_text,
            "auto_commit": self.auto_commit,
            "logs": list(self.logs)[-log_lines:],
            "log_total": len(self.logs),
        }


class PanelService:
    #: 等验收锁的最长时间。并发执行时几单几乎同时交付，后交付的那单要能等到前一单
    #: 的验收（含部署对齐）结束，而不是被直接跳过、永远停在 deployed。
    _VERIFY_WAIT_SECONDS = 1800.0

    def __init__(
        self,
        root: str | Path,
        config: Config,
        *,
        runner_overrides: dict | None = None,
        host=None,
        role: str = "backend",
    ):
        if role not in ("backend", "frontend"):
            raise ConfigError(f"未知面板角色: {role!r}")
        self.root = Path(root)
        self.config = config
        self.role = role
        # PR 平台注入点：None 时 worker 按仓库配置现场构造（github/local）；测试传 FakeHost
        self._host = host
        self.state_path = self.root / ".handoff-run" / "panel-state.json"
        self._lock = threading.RLock()
        # cmd_deliver 会经历 delivered→deployed→verifying→verified 多步状态跳转，
        # 两个入口（验收/恢复推进）并发跑时，后写者拿旧 revision 直接写 verified，
        # 会撞「deployed→verified」非法跳转。面板内所有验收入口共用这把非阻塞互斥锁。
        #
        # threading.Lock 无法查询是谁占着，过去的失败路径（advance/reverify 抢到锁
        # 后线程异常退出、_auto_deliver 的 spin 漏放）会留下一把永远不会释放的锁，
        # 面板从此一直报「已有部署/验收在进行（含恢复推进）」，任务哪怕已经 failed
        # 也无法强制验收，只能重启插件。这里自己记下持有者线程 _verify_owner；拿不到
        # 锁时看它是否还活着：活着就照常挡，死了就安全 release 收回（Lock.release()
        # 允许任意线程调用，不会误伤真在跑的验收）。_verify_owner 只在 _lock 内读写。
        self._verify_mutex = threading.Lock()
        self._verify_owner: threading.Thread | None = None
        # 最近一次执行（面板横幅、打断/续话都按它来）。并发执行时这里只是
        # 「最近开始的那一单」，全部在跑的 run 另见 _runs。
        self._active: ActiveRun | None = None
        # 本轮进程内所有执行记录（含已结束的，供面板列「谁在跑」）。容量判定见
        # _max_concurrent_runs()：基类恒为 1，子类可以放宽。
        self._runs: list[ActiveRun] = []
        self._deliver: dict | None = None
        self._advance: dict | None = None
        self._auto_stop = threading.Event()
        self._auto_thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._wake_server: notification.WakeServer | None = None
        self._wake_status: dict = {"ok": False, "reason": "未启动（手动模式）"}
        self._health_cache: dict[str, tuple[float, dict]] = {}
        # 前端会话登记表快照：表格 4 秒轮询一次，别每次都开 SQLite
        self._frontend_cache: tuple[float, dict[str, dict]] | None = None
        # 测试注入假执行器：{executor_name: runner}
        self._runner_overrides = runner_overrides or {}
        # 全服务共用一个 TaskStore：它自带实例级事务锁，避免多个线程在同一个
        # checkout 上并发 sync（reset --hard）互相冲突。执行器 claim 等默认
        # actor 用 worker 身份；面板自己的操作显式传 PANEL_ACTOR。
        # sync 带远端不可达等待预算（store_sync_wait_seconds）：执行到一半的
        # 任务可以跨过交接仓远端闪断继续交付。面板只读视图走 peek（不 sync
        # 不加锁），等待只拖慢「必须碰远端」的操作，不会拖死界面。
        self._shared_store = TaskStore(
            self.root,
            config,
            actor=Actor("worker", config.panel.worker_id),
            sync_wait_seconds=getattr(config.panel, "store_sync_wait_seconds", 7200.0),
        )
        self._panel_state = self._load_state()
        # codex 全局配置里的默认模型/思考程度，启动时读一次用于「跟随配置」展示
        self._codex_defaults = _read_codex_defaults()
        # 上次面板进程被杀时执行线程一并没了，任务会卡在 in_progress；
        # 启动时先把自己留下的僵尸租约放回 open，否则人只能干瞪眼。
        self._reclaimed: list[dict] = []
        # 交付链自动推进：自动模式下周期清扫卡在 delivered/merged/deployed/verifying
        # 的任务——历史上这些全靠人点「恢复推进/验收」。_sweep_history 供 /api/state
        # 展示最近动作；_sweep_cooldown 保证同一任务不被连续接管轰炸。
        self._sweep_history: list[dict] = []
        self._sweep_cooldown: dict[str, object] = {}
        if self.role == "backend":
            self._reclaim_stale_leases()

    def _require_backend(self, operation: str) -> None:
        """纵深防御：前端角色的服务即使被直接调用，也拒绝一切后端执行操作。

        HTTP 层已有按角色的 allow-list，但服务层是公共 API，任何调用方（测试、
        未来的入口、误接的路由）都不应能借 frontend 服务触发后端执行器、
        改运行模式或释放/重试任务租约。
        """
        if self.role != "backend":
            raise HandoffError(f"前端面板不支持后端操作: {operation}")

    # -- 并发槽位（子类可放宽） ----------------------------------------------
    def _max_concurrent_runs(self) -> int:
        """同一时刻允许跑几个任务。基类恒为 1（与原 worker 一致）。

        只有「每个任务都有自己的工作区」时放宽才是安全的：两个执行器写同一个
        目录会用后写者的 `git add -A` 把对方的改动一起提交，gate 也就查不出谁改的
        什么。所以这个判断留给子类（Studio 在隔离 worktree 模式下给 >1，目录模式
        仍然是 1）。
        """
        return 1

    def _running_runs(self) -> list[ActiveRun]:
        """当前真的在跑的 run（phase == running），按开始顺序。

        `_active` 也算在内：它是「最近一单」，可能由外部直接赋值（测试、旧调用
        路径），不进 `_runs` 表。漏掉它就会在它还在跑的时候放行第二单。
        """
        with self._lock:
            seen = set()
            out: list[ActiveRun] = []
            for run in [*self._runs, self._active]:
                if run is None or run.phase != "running":
                    continue
                key = id(run)
                if key in seen:
                    continue
                seen.add(key)
                out.append(run)
            return out

    def _require_frontend(self, operation: str) -> None:
        """仅允许前端本机面板执行的操作。"""
        if self.role != "frontend":
            raise HandoffError(f"后端面板不支持前端操作: {operation}")

    # -- 状态持久化 ----------------------------------------------------------
    def _default_state(self) -> dict:
        panel = self.config.panel
        return {
            "mode": "manual",
            "auto": {
                "executor": panel.default_executor,
                "permission_mode": None,
                "codex_sandbox": None,
                # 自动模式用的模型/思考程度；None = 跟随执行器配置（config 或 ~/.codex）
                "model": None,
                "effort": None,
                # 访问权限隔离（dsh 专用）：三档沙箱；None = 跟随部署默认
                "sandbox": None,
                "auto_merge": panel.auto_merge,
                "wait_deployment": panel.wait_deployment,
                "session_strategy": panel.session_strategy,
                # 填了就用这个目录直接跑，不再为每个任务建隔离 worktree
                "work_dir": _clean_path(panel.default_work_dir) or None,
                # 共享目录串行执行时，可选每单结束自动提交，避免改动堆到下一单
                "auto_commit": bool(panel.auto_commit),
            },
        }

    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("mode") in ("manual", "auto"):
                merged = self._default_state()
                merged["mode"] = data["mode"]
                if isinstance(data.get("auto"), dict):
                    merged["auto"].update({k: v for k, v in data["auto"].items() if k in merged["auto"]})
                # 旧状态文件里若留了非法档位，直接退回「跟随配置」，别把后续执行带崩
                try:
                    merged["auto"]["codex_sandbox"] = validate_sandbox(
                        merged["auto"].get("codex_sandbox")
                    )
                except ConfigError:
                    merged["auto"]["codex_sandbox"] = None
                # 旧状态文件没有这两个键时由 _default_state 补齐；有值时统一清洗
                merged["auto"]["work_dir"] = _clean_path(merged["auto"].get("work_dir")) or None
                merged["auto"]["auto_commit"] = bool(merged["auto"].get("auto_commit"))
                # 与 set_mode 一致：model/effort 只保留非空字符串，手改坏的值退回「跟随配置」
                for key in ("model", "effort"):
                    raw = merged["auto"].get(key)
                    merged["auto"][key] = raw.strip() if isinstance(raw, str) and raw.strip() else None
                # 访问权限隔离只认已知的三档；其它值一律当作「跟随默认」，免得把
                # 一个不存在的档位一路发到执行器才开始报错
                sandbox = merged["auto"].get("sandbox")
                merged["auto"]["sandbox"] = (
                    sandbox.strip() if isinstance(sandbox, str) and sandbox.strip() in CODEX_SANDBOX_MODES else None
                )
                return merged
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return self._default_state()

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self._panel_state, ensure_ascii=False, indent=2), encoding="utf-8")

    # -- 查询 ----------------------------------------------------------------
    def _store(self, *, push: bool = True) -> TaskStore:
        return self._shared_store

    def state(self) -> dict:
        with self._lock:
            mode = self._panel_state["mode"]
            auto_cfg = dict(self._panel_state["auto"])
            active = self._active.snapshot() if self._active else None
            running = [run.snapshot() for run in self._running_runs()]
            active_task_id = self._active.task_id if self._active is not None else None
        if active is not None:
            active["codex_sandbox_effective"] = (
                active.get("codex_sandbox") or self.config.codex.sandbox
            )
        for row in running:
            row["codex_sandbox_effective"] = row.get("codex_sandbox") or self.config.codex.sandbox
        return {
            "mode": mode,
            "auto": auto_cfg,
            "codex_sandbox_options": list(CODEX_SANDBOX_MODES),
            "codex_sandbox_default": self.config.codex.sandbox,
            "worker_id": self.config.panel.worker_id,
            "active": active,
            # 并发执行时的全部在跑记录。单并发下它只有一项（与 active 同一单），
            # 面板可以只读这一项，不必再判断有没有并发。
            "runs": running,
            "active_task_id": active_task_id,
            "max_concurrent_runs": max(1, int(self._max_concurrent_runs())),
            "deliver": self._deliver,
            "advance": dict(self._advance) if self._advance else None,
            "executors": {name: self._executor_health(name) for name in EXECUTORS},
            "wake_listener": dict(self._wake_status),
            "reclaimed": list(getattr(self, "_reclaimed", [])[-5:]),
            "auto_advance": list(getattr(self, "_sweep_history", [])[-5:]),
            "projects": self._projects(),
            "environments": list(self.config.environments.keys()),
            "executor_options": self._executor_options(),
            "store_root": str(self.root),
            "now": iso(),
        }

    def frontend_state(self) -> dict:
        """Return only the state needed by the frontend workstation panel.

        In particular this does not probe executors or expose worker controls.  The
        frontend panel can create and inspect tasks, sync the store, run acceptance,
        and mark verified work accepted; execution remains a backend responsibility.
        """
        with self._lock:
            deliver = dict(self._deliver) if self._deliver else None
        return {
            "deliver": deliver,
            "projects": self._projects(),
            "environments": list(self.config.environments.keys()),
            "store_root": str(self.root),
            "now": iso(),
        }

    def frontend_check(self) -> dict:
        self._require_frontend("测试前端服务")
        return frontend_check.check_frontend(self.config.notifications)

    def _executor_options(self) -> dict:
        """面板执行对话框用：每个执行器可选的模型/思考程度。"""
        codex_def = getattr(self, "_codex_defaults", None) or {}
        return {
            "codex": {
                "default_model": self.config.codex.model or codex_def.get("model"),
                "default_effort": self.config.codex.effort or codex_def.get("effort"),
                "models": list(self.config.codex.models),
                "efforts": list(self.config.codex.efforts)
                # gpt-6.1 系列只认 low/medium/high/xhigh/max，minimal 会 400
                or ["low", "medium", "high", "xhigh", "max"],
            },
            "zcode": {
                "default_model": self.config.zcode.model,
                "default_effort": self.config.zcode.effort,
                "models": list(self.config.zcode.models),
                "efforts": list(self.config.zcode.efforts)
                or ["low", "medium", "high", "xhigh", "max"],
            },
        }

    def frontend_sessions(self) -> dict[str, dict]:
        """任务 → 登记的前端会话（谁创建的单、用哪个前端 Agent 收完成事件）。

        表格 4 秒轮询一次，这里照旧做 3 秒内存缓存：SQLite 每次开连接虽然快，
        但几十条任务轮着开也不值得。查不到就返回空表，不能因为前端会话库
        损坏/不存在把整个任务列表打挂。
        """
        cached = self._frontend_cache
        mono = time.monotonic()
        if cached is not None and mono - cached[0] < _FRONTEND_CACHE_TTL_SECONDS:
            return cached[1]
        out: dict[str, dict] = {}
        try:
            rows = FrontendSessions(
                self.config.notifications.session_path(self.root)
            ).registered()
        except (sqlite3.Error, OSError, HandoffError):
            rows = []
        for row in rows:
            try:
                task_id = str(row["task_id"])
                out[task_id] = {
                    "executor": frontend_session.session_executor(row),
                    "thread_id": row["thread_id"],
                    "workspace": row["workspace"],
                    "updated_at": row["updated_at"],
                }
            except (IndexError, KeyError, TypeError):
                continue
        self._frontend_cache = (mono, out)
        return out

    def _projects(self) -> list[dict]:
        """给面板下拉用：已注册项目 + 它在本地对应的目录（若配置了 repo_paths）。"""
        paths = {}
        try:
            paths = dict(self.config.checks.verifier.repo_paths or {})
        except AttributeError:
            paths = {}
        out: list[dict] = []
        for repo_id, repo in self.config.repositories.items():
            local = paths.get(repo_id)
            out.append(
                {
                    "id": repo_id,
                    "role": repo.role,
                    "host": repo.host,
                    "base_refs": list(repo.allowed_base_refs or ()),
                    "default_branch": repo.default_branch,
                    "local_path": str(local) if local else None,
                    "scope_profiles": profile_options(repo),
                }
            )
        return out

    def _executor_health(self, name: str) -> dict:
        cached = self._health_cache.get(name)
        now = time.monotonic()
        if cached and now - cached[0] < _HEALTH_TTL_SECONDS:
            return cached[1]
        try:
            runner = self._make_runner(name)
            version = runner.version()
            info = {"ok": version is not None, "version": version}
        except (HandoffError, AttributeError) as exc:
            info = {"ok": False, "version": None, "error": getattr(exc, "message", str(exc))}
        self._health_cache[name] = (now, info)
        return info

    def _make_runner(
        self,
        executor: str,
        *,
        resume_session_id: str | None = None,
        permission_mode: str | None = None,
        codex_sandbox: str | None = None,
        on_event=None,
        model: str | None = None,
        effort: str | None = None,
        sandbox: str | None = None,
    ):
        """测试可注入执行器实例或工厂；工厂能拿到 resume/权限档/安全模式参数。"""
        override = self._runner_overrides.get(executor)
        if callable(override):
            kwargs = {
                "resume_session_id": resume_session_id,
                "permission_mode": permission_mode,
            }
            # 老测试工厂只收两个参数：只在它明确接受 codex_sandbox 时传，保持兼容
            try:
                params = inspect.signature(override).parameters
                if "codex_sandbox" in params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    kwargs["codex_sandbox"] = codex_sandbox
            except (TypeError, ValueError):
                pass
            return override(**kwargs)
        if override is not None:
            return override
        return self._build_runner(
            executor,
            resume_session_id=resume_session_id,
            permission_mode=permission_mode,
            codex_sandbox=codex_sandbox,
            on_event=on_event,
            model=model,
            effort=effort,
            sandbox=sandbox,
        )

    def _conflict_resolver_for(self, runner):
        """Only specialized panels may supply a tool-free conflict resolver."""
        return None

    def _conflict_runner_for_advance(self, task):
        return None

    def list_tasks(
        self, *, status: str | list[str] | None = None, query: str | None = None
    ) -> list[dict]:
        # 只读快照：轮询不走 git sync（一次 fetch 6 秒，会把面板拖成"点不动"）
        # 面板表格按创建时间倒序：最新任务排最上面；同一时刻用任务 id 兜底，
        # 避免顺序在两次轮询之间跳动。这里只影响展示，自动认领顺序不受影响
        # （_pick_open_task 走 store.list_tasks，仍按 created_at 正序，老单优先）。
        # query 非空时做全文过滤:状态筛选走 peek_tasks 的快筛,搜索则拿完整
        # 任务单正文再比 —— 需求正文、范围外说明、结果备注、PR 链接这些不在
        # 表格列里的字段同样搜得到。
        tasks = self._store().peek_tasks(status=status)
        terms = search_terms(query)
        if terms:
            tasks = [task for task in tasks if task_matches(task, terms)]
        return sorted(
            tasks,
            key=lambda t: (str(t.get("created_at") or ""), str(t.get("id") or "")),
            reverse=True,
        )

    def _last_session_for(self, task_id: str, executor: str) -> tuple[str, int] | None:
        """本任务最近一次执行的 (会话 id, attempt 号)，含失败的那轮。"""
        try:
            data = self.get_task(task_id)
        except HandoffError:
            return None
        rows = sessions.task_sessions(
            data["task"], data.get("events") or [], root=self.root
        )
        for row in rows:
            if row.executor == executor:
                return (row.id, int(row.attempt or 0))
        return None

    def sync(self) -> dict:
        """从交接仓远端拉最新任务单。

        面板轮询走 peek（只读本地、毫秒级），所以新单不会自己冒出来，
        需要这个显式动作。
        """
        store = self._shared_store
        branch = getattr(self.config.store, "branch", "main") or "main"
        ahead = git_out(store.root, "rev-list", "--count", f"origin/{branch}..HEAD")
        if ahead and ahead.strip().isdigit() and int(ahead) > 0:
            raise ConflictError(
                f"本地有 {ahead.strip()} 个未推送提交，先推上去再拉取（否则会被 reset 掉）"
            )
        before = {t["id"] for t in store.peek_tasks()}
        store.sync()
        after = store.peek_tasks()
        added = [t for t in after if t["id"] not in before]
        return {
            "added": len(added),
            "total": len(after),
            "ids": [t["id"] for t in added[:20]],
        }

    def get_task(self, task_id: str) -> dict:
        store = self._store()
        task = store.peek(task_id)
        events = self._read_events(task_id)
        detail = {
            "task": task,
            "events": events,
            "frontend": self.frontend_sessions().get(task_id),
        }
        if self.role == "frontend":
            detail["frontend_accepted_at"] = self.frontend_accepted_at(task, events=events)
        return detail

    def task_conversation(self, task_id: str) -> dict:
        # The drawer can fetch replies even when no original session was registered.
        store = self._store()
        rows = ConversationStore(store).list(task_id, sync=self.role == "frontend")
        return {
            "messages": [public_message(row) for row in rows],
            "agent_questions": AgentQuestionsStore(store).list(task_id, sync=False),
            "capabilities": {"change": self.config.panel.conversation_changes},
        }

    def submit_agent_answer(self, task_id: str, question_id: str, payload: dict) -> dict:
        self._require_frontend("回答后端问题")
        if not isinstance(payload, dict) or set(payload) != {"request_id", "answers"}:
            raise SchemaError("回答必须包含 request_id 和 answers，不接受其他字段")
        question = AgentQuestionsStore(self._store()).answer(
            task_id, question_id, payload["request_id"], payload["answers"]
        )
        return {"question": question}

    def submit_conversation(self, task_id: str, payload: dict) -> dict:
        self._require_frontend("发送协作消息")
        if not isinstance(payload, dict) or set(payload) != {"request_id", "kind", "text"}:
            raise SchemaError("协作消息必须包含 request_id、kind 和 text，不接受其他字段")
        from ..cli import submit_frontend_conversation

        message = submit_frontend_conversation(self._store(), task_id, **payload)
        return {"message": public_message(message)}

    def update_task_secrets(self, task_id: str, payload: dict) -> dict:
        """更新任务声明的前端本机密钥，并同步写入后端后做同值确认。

        明文只存在于 loopback 请求和内存中；任务、事件、Git、日志及响应均不保存或
        回显。只有本机写入、后端签名 provision 响应和最终 preflight 全部成功才返回
        ``updated``。
        """
        self._require_frontend("更新任务密钥")
        if not self.config.secrets.provision_push:
            raise ConfigError(
                "前端密钥推送未启用；请先在 config/local.yaml 设置 secrets.provision_push: true"
            )
        if not isinstance(payload, dict) or set(payload) != {"secrets"}:
            raise SchemaError("密钥更新正文只允许 secrets 字段")
        rows = payload.get("secrets")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
            raise SchemaError("secrets 必须包含 1..50 项")
        # 通知 listener 把单个请求体限制为 16 KiB；密文含 nonce/tag/base64 开销，
        # 这里预留一半给协议信封，明确拒绝过大的批量而不是让后端 413。
        if sum(
            len(str(item.get("value") or "").encode("utf-8"))
            for item in rows
            if isinstance(item, dict)
        ) > _PANEL_SECRET_BATCH_MAX_BYTES:
            raise SchemaError(f"一次更新的密钥总字节数不能超过 {_PANEL_SECRET_BATCH_MAX_BYTES}")

        task = self._store().peek(task_id)
        declared_raw = task.get("required_secrets") or []
        if not declared_raw:
            raise SchemaError("该任务没有声明需要更新的密钥")
        declared: dict[tuple[str, str], dict] = {}
        for index, raw in enumerate(declared_raw):
            item = secret_files.normalize_requirement_for_config(
                raw, self.config, where=f"任务 required_secrets[{index}]"
            )
            declared[(item["ref"], item["env"])] = item

        updates: list[dict] = []
        values: dict[tuple[str, str], str] = {}
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or set(row) != {"ref", "env", "value"}:
                raise SchemaError(f"secrets[{index}] 必须且只能包含 ref/env/value")
            requirement = secret_files.normalize_requirement_for_config(
                {"ref": row.get("ref"), "env": row.get("env"), "same_value": True},
                self.config,
                where=f"secrets[{index}]",
            )
            key = (requirement["ref"], requirement["env"])
            if key not in declared:
                raise SchemaError(
                    f"secrets[{index}] 的 {requirement['ref']} → {requirement['env']} "
                    "不是该任务声明的密钥"
                )
            if key in values:
                raise SchemaError(f"secrets[{index}] 重复")
            value = row.get("value")
            if not isinstance(value, str) or not value:
                raise SchemaError(f"secrets[{index}].value 必须是非空字符串")
            if value.endswith(("\r", "\n")):
                raise SchemaError(f"secrets[{index}].value 末尾不能包含换行")
            if len(value.encode("utf-8")) > _PANEL_SECRET_MAX_BYTES:
                raise SchemaError(
                    f"secrets[{index}].value 不能超过 {_PANEL_SECRET_MAX_BYTES} 字节"
                )
            updates.append(requirement)
            values[key] = value

        targets: dict[Path, str] = {}
        for requirement in updates:
            path = secret_files.task_secret_path(
                self.config, task_id, requirement["ref"]
            )
            if path.is_symlink():
                raise ConfigError(f"密钥 {requirement['ref']} 的本机文件不能是符号链接")
            path = path.resolve(strict=False)
            if path.exists() and not path.is_file():
                raise ConfigError(f"密钥 {requirement['ref']} 的本机路径不是文件")
            value = values[(requirement["ref"], requirement["env"])]
            previous = targets.get(path)
            if previous is not None and previous != value:
                raise SchemaError("多个任务密钥指向同一个本机文件但提交了不同值")
            targets[path] = value

        with self._lock:
            snapshots: dict[Path, tuple[bool, bytes, int]] = {}
            for path in targets:
                existed = path.exists()
                try:
                    data = path.read_bytes() if existed else b""
                    mode = (path.stat().st_mode & 0o777) if existed else 0o600
                except OSError as exc:
                    raise ExecutionError("无法读取前端本机密钥文件") from exc
                snapshots[path] = (existed, data, mode)

            try:
                for path, value in targets.items():
                    _atomic_write_secret(path, value.encode("utf-8"))
                effective = secret_files.secret_env(
                    self.config, updates, task_id=task_id
                )
                if any(
                    effective.get(item["env"])
                    != values[(item["ref"], item["env"])]
                    for item in updates
                ):
                    raise ExecutionError(
                        "前端本机任务密钥读回的值与提交值不一致"
                    )
            except Exception as exc:
                try:
                    _restore_secret_files(snapshots)
                except HandoffError as rollback_exc:
                    raise ExecutionError(
                        f"前端密钥更新失败且回滚失败: {type(rollback_exc).__name__}"
                    ) from exc
                if isinstance(exc, HandoffError):
                    raise
                raise ExecutionError(
                    f"前端密钥更新失败: {type(exc).__name__}"
                ) from exc

            try:
                provisioned = notification.provision_secrets(
                    self.root,
                    self.config.notifications,
                    updates,
                    task_id=task_id,
                )
            except Exception as exc:
                try:
                    _restore_secret_files(snapshots)
                except HandoffError as rollback_exc:
                    raise ExecutionError(
                        f"后端密钥同步失败且前端回滚失败: {type(rollback_exc).__name__}"
                    ) from exc
                if isinstance(exc, HandoffError):
                    raise
                # 非 HandoffError 可能来自底层 HTTP/加密库，消息里可能夹带配置或
                # 响应片段；只暴露异常类型，避免把敏感信息带回面板。
                raise ExecutionError(
                    f"后端密钥同步失败: {type(exc).__name__}"
                ) from exc

            # provision 的签名响应确认后端写入；再强制 same_value 预检，避免仅凭 ACK
            # 就向 UI 报成功。预检失败时保留新值，便于用户重试确认且避免把已确认写入
            # 的后端与前端主动改成不同版本。
            confirmed = notification.preflight_secrets(
                self.root,
                self.config.notifications,
                updates,
                task_id=task_id,
            )

        return {
            "status": "updated",
            "task_id": task_id,
            "updated": [
                {"ref": item["ref"], "env": item["env"]}
                for item in updates
            ],
            "frontend": {"status": "written"},
            "backend": {
                "status": "confirmed",
                "provision_request_id": provisioned.get("request_id"),
                "preflight_request_id": confirmed.get("request_id"),
            },
        }

    def update_task_frontend_session(self, task_id: str, payload: dict) -> dict:
        """修改任务当前绑定的前端会话 ID。

        只有已登记了前端会话的前端角色任务可以修改。工作区、执行器以及
        Codex 队列的路由配置保持原样；已发送的消息不会重放。
        """
        self._require_frontend("修改任务会话")
        self._store().peek(task_id)
        if not isinstance(payload, dict) or set(payload) != {"thread_id"}:
            raise SchemaError("会话更新正文只允许 thread_id 字段")
        if not isinstance(payload.get("thread_id"), str):
            raise SchemaError("thread_id 必须是字符串")
        sessions = FrontendSessions(self.config.notifications.session_path(self.root))
        with self._lock:
            if not sessions.update_thread(task_id, payload["thread_id"]):
                raise ConflictError("该任务尚未绑定前端会话，无法修改")
            self._frontend_cache = None
            row = sessions.session(task_id)
            if row is None:
                raise ConflictError("该任务绑定的前端会话已不存在")
            frontend = {
                "executor": frontend_session.session_executor(row),
                "thread_id": row["thread_id"],
                "workspace": row["workspace"],
                "updated_at": row["updated_at"],
            }
        return {"task_id": task_id, "frontend": frontend}

    def _read_events(self, task_id: str) -> list[dict]:
        return list(self._iter_events(task_id))

    def _iter_events(self, task_id: str, *, newest_first: bool = False) -> Iterator[dict]:
        directory = self.root / self.config.store.events_dir / task_id
        if directory.is_dir():
            for path in sorted(directory.glob("*.json"), reverse=newest_first):
                # 与 store._scan 同理：跳过 _atomic_write 被硬杀时残留的 .tmp-*.json，
                # 否则同一事件会重复读出。
                if path.name.startswith("."):
                    continue
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        event = json.load(fh)
                except (OSError, ValueError):
                    continue
                if isinstance(event, dict):
                    yield event

    def frontend_accepted_at(self, task: dict, *, events: list[dict] | None = None) -> str | None:
        """Use the acceptance transition, not updated_at (which can change later)."""
        if task["status"] != "frontend_accepted":
            return None
        # 列表只检查当前页的已验收任务，找到对应事件就停；详情复用已读事件。
        history = self._iter_events(task["id"], newest_first=True) if events is None else reversed(events)
        for event in history:
            timestamp = event.get("occurred_at")
            revision = event.get("task_revision")
            if (
                event.get("task_id") == task["id"]
                and event.get("to_status") == "frontend_accepted"
                and event.get("attempt") == task["attempt"]
                and type(revision) is int
                and 1 <= revision <= task["revision"]
                and isinstance(timestamp, str)
                and timestamp
            ):
                return timestamp
        return None

    def sessions(self, executor: str, *, task_id: str | None = None, limit: int = 50) -> list[dict]:
        if executor not in EXECUTORS:
            raise ConfigError(f"未知执行器: {executor!r}（可选: {', '.join(EXECUTORS)}）")
        result: list[sessions.SessionInfo] = []
        if task_id:
            try:
                data = self.get_task(task_id)
                result.extend(sessions.task_sessions(data["task"], data["events"], root=self.root))
            except HandoffError:
                pass
            result = [s for s in result if s.executor == executor]
        if executor == "codex":
            result.extend(sessions.codex_sessions(limit=limit))
        else:
            result.extend(sessions.zcode_sessions(limit=limit))
        seen: set[str] = set()
        unique: list[sessions.SessionInfo] = []
        for info in result:
            if info.id in seen:
                continue
            seen.add(info.id)
            if info.cwd is None and info.executor == "codex":
                info.cwd = sessions.codex_session_cwd(info.id)
            unique.append(info)
        return [s.as_dict() for s in unique[:limit]]

    def logs(self, task_id: str, attempt: int | None = None, tail: int = 200) -> dict:
        base = self.root / ".handoff-run" / "logs" / task_id
        if not base.is_dir():
            return {"task_id": task_id, "attempts": [], "files": []}
        attempts = sorted((p.name for p in base.iterdir() if p.is_dir()), reverse=True)
        chosen = f"attempt-{attempt}" if attempt is not None else (attempts[0] if attempts else None)
        files: list[dict] = []
        if chosen:
            for path in sorted((base / chosen).glob("*"), reverse=True):
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                # jsonl 事件流翻成人话再给面板；原始行留在 raw 里备查。
                shown = humanize_event_stream(text, tail=tail) if path.suffix == ".jsonl" else "\n".join(
                    text.splitlines()[-tail:]
                )
                files.append(
                    {
                        "name": path.name,
                        "attempt": chosen,
                        "size": path.stat().st_size,
                        "content": shown,
                        "raw": "\n".join(text.splitlines()[-tail:]) if path.suffix == ".jsonl" else None,
                    }
                )
        return {"task_id": task_id, "attempts": attempts, "files": files}

    # -- 执行 ----------------------------------------------------------------
    def _build_runner(
        self,
        executor: str,
        *,
        resume_session_id: str | None = None,
        permission_mode: str | None = None,
        codex_sandbox: str | None = None,
        on_event=None,
        model: str | None = None,
        effort: str | None = None,
        sandbox: str | None = None,
    ):
        log_dir = self.root / ".handoff-run" / "logs"
        # 密钥值从配置的文件读入，注入子进程 env；agent 拿不到面板的系统环境。
        secret_env = secret_files.agent_env(self.config)
        if executor == "codex":
            cfg = self.config.codex
            env_extra = dict(cfg.env or {})
            env_extra.update(secret_env)
            return CodexRunner(
                binary=cfg.binary,
                timeout_seconds=cfg.timeout_seconds,
                log_dir=log_dir,
                model=model or cfg.model,
                effort=effort or cfg.effort,
                persist=cfg.persist_thread,
                # 面板选的档位优先；留空才回落到 config/codex.yaml
                sandbox=codex_sandbox or cfg.sandbox,
                resume_thread=resume_session_id,
                # 代理等环境变量走配置，别指望从哪个终端起的面板都有
                env_extra=env_extra,
                # codex exec 本来就吐 --json 事件流，挂上就能实时看
                on_event=on_event,
            )
        if executor == "zcode":
            cfg = self.config.zcode
            env_extra = dict(cfg.env or {})
            env_extra.update(secret_env)
            return ZcodeRunner(
                binary=cfg.binary,
                timeout_seconds=cfg.timeout_seconds,
                log_dir=log_dir,
                model=model or cfg.model,
                effort=effort or cfg.effort,
                permission_mode=permission_mode or cfg.permission_mode,
                resume_session=resume_session_id,
                # 面板执行一律用 stream-json，执行过程能实时看到
                stream=on_event is not None,
                on_event=on_event,
                env_extra=env_extra,
            )
        raise ConfigError(f"未知执行器: {executor!r}（可选: {', '.join(EXECUTORS)}）")

    def run_task(
        self,
        task_id: str,
        *,
        executor: str,
        resume_session_id: str | None = None,
        permission_mode: str | None = None,
        codex_sandbox: str | None = None,
        auto_merge: bool | None = None,
        wait_deployment: bool | None = None,
        auto_commit: bool | None = None,
        trigger: str = "manual",
        extra_instruction: str | None = None,
        work_dir: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        sandbox: str | None = None,
        carry_logs: list[str] | None = None,
        reuse_worktree: str | None = None,
    ) -> dict:
        self._require_backend("run_task")
        if executor not in EXECUTORS:
            raise ConfigError(f"未知执行器: {executor!r}（可选: {', '.join(EXECUTORS)}）")
        codex_sandbox = validate_sandbox(codex_sandbox)
        work_dir = _clean_path(work_dir) or None
        reuse_worktree = (reuse_worktree or "").strip() or None
        if resume_session_id == "last":
            info = self._last_session_for(task_id, executor)
            if not info:
                raise SchemaError("这个任务还没有可续跑的会话（历史里找不到执行记录）")
            resume_session_id, last_attempt = info
            if not work_dir and not reuse_worktree and last_attempt:
                # 续跑必须落在上一轮那个工作区里：新开一份的话 agent 以为改过、
                # 文件却是原始状态，接着跑等于白跑。
                candidate = (
                    self.root / ".handoff-run" / "worktrees" / task_id / f"attempt-{last_attempt}"
                )
                if candidate.is_dir():
                    reuse_worktree = str(candidate)
        if resume_session_id and not reuse_worktree and not work_dir:
            # 上下文说"我改过"，磁盘上是干净的，不点破它会直接跳到下一步
            note = (
                "注意：本轮跑在全新的工作区，你上一轮对文件的修改不在里面。"
                "动手前先用 git status 核对这些改动是否还在，缺了要重做。"
            )
            extra_instruction = f"{extra_instruction}\n\n{note}" if extra_instruction else note
        with self._lock:
            capacity = max(1, int(self._max_concurrent_runs()))
            running = self._running_runs()
            # 同一个任务不在两份工作区里同时跑：那等于有两个 agent 各改一份，
            # 后交付的那份会把前一份的结论覆盖掉。
            for busy in running:
                if busy.task_id == task_id:
                    raise ConflictError(
                        f"已有任务在执行: {task_id}（{busy.executor}），"
                        "同一任务不会同时跑两份；等它结束或先取消"
                    )
            if len(running) >= capacity:
                first = running[0]
                raise ConflictError(
                    f"已有任务在执行: {first.task_id}（{first.executor}），等它结束或先取消"
                    if capacity == 1
                    else (
                        f"已达并发上限 {capacity}：正在执行 "
                        + "、".join(run.task_id for run in running)
                        + "，等其中一单结束或先取消"
                    )
                )
            cancel = threading.Event()
            # failed 的任务通常还挂着上次的 claim，不清掉一 claim 就撞 lease_lost
            self._release_stale_claim(task_id)
            run = ActiveRun(
                task_id=task_id,
                executor=executor,
                trigger=trigger,
                started_at=iso(),
                cancel_event=cancel,
                permission_mode=permission_mode,
                codex_sandbox=codex_sandbox,
                resume_session_id=resume_session_id,
                model=model,
                effort=effort,
                sandbox=sandbox,
                work_dir=work_dir,
            )
            # 干预续跑时把上一轮的尾巴带过来，否则界面突然只剩一行，像被清空了
            for line in carry_logs or []:
                run.logs.append(line)

            def log_fn(message: str) -> None:
                stamp = _stamp()
                for line in str(message).splitlines() or [""]:
                    run.logs.append(f"[{stamp}] {line}")

            if extra_instruction:
                log_fn(f"带上干预指令执行：{extra_instruction}")
            if executor == "codex":
                log_fn(
                    f"Codex 安全模式：{codex_sandbox or self.config.codex.sandbox}"
                    "（--sandbox；执行中可在顶部横幅随时改）"
                )
            auto_commit = self.config.panel.auto_commit if auto_commit is None else auto_commit
            wait_deployment_arg = (
                self.config.panel.wait_deployment if wait_deployment is None else wait_deployment
            )
            if work_dir:
                # 目录模式没有 PR，自动合并无从谈起；但「等部署 + 自动验收」仍然适用：
                # 11-16 起目录模式会提交并推送当前分支，CI 部署后 /version 对齐 head_sha，
                # 这时必须等部署并把任务推进到 verified，否则永远卡在 delivered。
                # wait_deployment 沿用配置/调用方传值，不再强制关闭。
                auto_merge = False
                if auto_commit:
                    log_fn(
                        f"工作目录模式：{work_dir}（不建隔离 worktree，执行完自动提交并推送当前分支，提交信息由 AI 写）"
                    )
                else:
                    log_fn(f"工作目录模式：{work_dir}（不建隔离 worktree，不提交不推送）")
            else:
                # 隔离 worktree 走分支 + PR 链路，本来就会提交推送，此选项只对项目目录模式有意义
                auto_commit = False
            if reuse_worktree:
                log_fn(f"复用上一轮 worktree：{reuse_worktree}（带上未提交的改动继续）")
            runner = self._make_runner(
                executor,
                resume_session_id=resume_session_id,
                permission_mode=permission_mode,
                codex_sandbox=codex_sandbox,
                on_event=log_fn,
                model=model,
                effort=effort,
                sandbox=sandbox,
            )
            options = WorkerOptions(
                worker_id=self.config.panel.worker_id,
                lease_seconds=3600,
                codex_timeout_seconds=getattr(runner, "timeout_seconds", 3600),
                auto_merge=self.config.panel.auto_merge if auto_merge is None else auto_merge,
                # 目录模式不等部署：轮询最长 900 秒，占着执行线程会把队列一起堵住。
                # 「等部署 + 验收」改由后台跟进线程做（cmd_deliver 自己会对齐部署），
                # 执行线程交付完就能放行下一单。PR 模式仍在 worker 里等合并。
                wait_deployment=False if work_dir else wait_deployment_arg,
                auto_commit=auto_commit,
                target_role="backend",
                keep_worktree=True,
                workdir=work_dir,
                reuse_worktree=reuse_worktree,
                # 额度用尽/限流/服务端故障：在任务单上排好重试时刻，由自动循环
                # 到点放回 open。关掉就退回「停在 failed 等人点按钮」。
                auto_retry=self.config.panel.auto_retry,
                max_auto_retries=self.config.panel.max_auto_retries,
                retry_base_seconds=self.config.panel.retry_base_seconds,
                notify_session_on_conflict=self.config.panel.conflict_delegate,
            )
            run.auto_merge = options.auto_merge
            # run 上保留调用方的「要不要跟进」意图：执行线程不等部署，
            # 后台跟进线程据此决定是否接上验收。
            run.wait_deployment = wait_deployment_arg
            run.auto_commit = options.auto_commit
            worker = Worker(
                self.root,
                self.config,
                options,
                store=self._shared_store,
                codex=runner,
                host=self._host,
                logger=log_fn,
                cancel_event=cancel,
                prompt_note=extra_instruction,
                conflict_sandbox_runner=self._conflict_resolver_for(runner),
            )
            self._active = run
            # 表里只留在跑的：结束的记录长期堆着没有意义，_active 保留最后一单给横幅用。
            self._runs[:] = [item for item in self._runs if item.phase == "running"]
            self._runs.append(run)
            run.thread = threading.Thread(
                target=self._execute, args=(worker, run), name=f"panel-run-{task_id}", daemon=True
            )
            run.thread.start()
        return run.snapshot(log_lines=0)

    def _release_stale_claim(self, task_id: str) -> None:
        """执行前把失败任务遗留的 claim 清掉。

        失败时 worker 只写 status=failed，claim 仍留着（租约还没到期）。
        这时直接 claim 会撞 `lease_lost: 已被 … 持有，租约未过期`，
        表现为"点了执行没反应/立刻出错"。
        """
        try:
            task = self._shared_store.peek(task_id)
        except HandoffError:
            return
        if not task.get("claim"):
            return
        if task.get("status") not in ("failed", "cancelled", "open"):
            return
        try:
            self._shared_store.release_lease(
                task_id,
                actor=self.PANEL_ACTOR,
                reason="面板执行前释放残留租约",
                sync=False,
            )
        except HandoffError:
            return

    def _execute(self, worker: Worker, run: ActiveRun) -> None:
        try:
            worker.claim_and_process(run.task_id)
        except HandoffError as exc:
            run.error = f"{exc.code}: {exc.message}"
            run.logs.append(f"[{_stamp()}] 执行出错：{run.error}")
        except Exception as exc:  # noqa: BLE001 - 面板线程不能崩
            run.error = f"{type(exc).__name__}: {exc}"
            run.logs.append(f"[{_stamp()}] 未预期错误：{run.error}")
        finally:
            run.phase = "finished"
            run.finished_at = iso()
            run.session_id = self._run_session_id(run)
            if run.cancel_event.is_set() and run.error is None:
                run.logs.append(f"[{_stamp()}] 已中断")
            # 收尾（下一步验收）不占执行线程：队列可以先跑下一单
            self._schedule_followup(run)

    def _schedule_followup(self, run: ActiveRun) -> None:
        """把「等部署 + 验收」挪到独立线程，执行线程交付完就放行队列。

        以前这两段是在 `_execute` 里同步跑的：部署轮询最长 900 秒、验收再花几十秒
        到几分钟，期间 auto 循环看到 active 还在 running 就一直 join，下一单只能
        干等——面板上表现为「必须人点一下才继续」。改成后台跟进后，队列在本单
        交付（delivered/deployed）后即可认领下一单；跟进线程只在验收阶段用
        `_verify_mutex` 与手动验收互斥。
        """
        if run.error is not None or run.cancel_event.is_set() or not run.wait_deployment:
            return
        threading.Thread(
            target=self._followup_run,
            args=(run,),
            name=f"panel-followup-{run.task_id}",
            daemon=True,
        ).start()

    def _followup_run(self, run: ActiveRun) -> None:
        try:
            self._auto_deliver(run)
        except Exception as exc:  # noqa: BLE001 - 跟进线程不能把进程带崩
            run.logs.append(f"[{_stamp()}] 后台跟进异常：{type(exc).__name__}: {exc}")
        finally:
            # 队列据此判断「这单彻底结束」；phase 已是 finished，只标记跟进收尾
            run.followup_done = True

    def _auto_deliver(self, run: ActiveRun) -> None:
        """交付成功后自动验收，把任务从 delivered/deployed 推进到 verified。

        worker 的交付流程只做到「提交/推送 + 等部署对齐」，状态停在 deployed；
        真正跑 acceptance checks 的 cmd_deliver 原先只能靠面板按钮手动触发，
        没人点就一直卡着。这里在 run 正常结束后、且本轮开了 wait_deployment 时
        自动接上，失败不影响交付本身（只记日志/notes）。
        """
        if run.error is not None or run.cancel_event.is_set() or not run.wait_deployment:
            return
        task_id = run.task_id
        try:
            task = self._store().get(task_id)
        except HandoffError as exc:
            run.logs.append(f"[{_stamp()}] 自动验收前置读任务失败，跳过：{exc.message}")
            return
        status = task.get("status")
        # 只有进入交付链路的状态才验收；in_progress/open/failed 一律不碰。
        # delivered 且带未合并 PR 时 cmd_deliver 自己会返回 not_ready，这里不重复判断。
        if status not in ("delivered", "awaiting_merge", "merged", "deployed", "verifying"):
            run.logs.append(f"[{_stamp()}] 状态 {status} 无需自动验收")
            return
        # 目录模式的手动执行默认不开自动提交（auto_commit 默认 False），此时的
        # delivered 任务没有 head_sha / merge_sha，也就没有可对齐的部署目标。
        # 以前这里照样往下调 cmd_deliver，它只能抛
        # 「任务缺少 merge_sha/head_sha，无法对齐部署」，在面板上显示成一次
        # **验收失败**——其实什么都没做错，只是没有可验证的东西。
        #
        # 所以先看有没有目标：没有就明确跳过，并把人该做什么写进 deliver 状态。
        # 这不是把失败藏起来：状态仍是 delivered，日志与面板都说明「未提交」。
        target = (
            (task.get("deployment") or {}).get("target_sha")
            or (task.get("result") or {}).get("merge_sha")
            or (task.get("result") or {}).get("head_sha")
        )
        if not target:
            message = (
                "改动尚未提交/推送（目录模式未开自动提交），没有可对齐的部署目标；"
                "先在工作目录提交并推送，再「恢复推进」重新验收"
            )
            run.logs.append(f"[{_stamp()}] 跳过自动验收：{message}")
            with self._lock:
                self._deliver = {
                    "task_id": task_id,
                    "done": True,
                    "started_at": iso(),
                    "finished_at": iso(),
                    "result": {"id": task_id, "result": "no_target", "message": message},
                    "error": None,
                    "auto": True,
                }
            return
        from ..cli import cmd_deliver

        # 与手动验收/恢复推进共用互斥锁：拿不到说明已有验收在跑。单并发时本轮
        # 直接放弃就够（下一轮自动验收会重来）；多单并发时放弃等于让这一单永远
        # 停在 deployed，所以改成排队等一下——验收锁释放后立刻接手。
        if not self._acquire_verify_mutex():
            run.logs.append(f"[{_stamp()}] 已有验收在进行，排队等它结束…")
            if not self._verify_mutex.acquire(timeout=self._VERIFY_WAIT_SECONDS):
                run.logs.append(f"[{_stamp()}] 等验收锁超时，跳过自动验收（避免状态并发跳转）")
                return
            self._verify_owner = threading.current_thread()
        run.logs.append(f"[{_stamp()}] 交付完成（{status}），自动验收中…")
        args = SimpleNamespace(task_id=task_id, no_push=False)
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stderr(buffer):
                result = cmd_deliver(args, self.config)
            outcome = result.get("result")
            if outcome == "verified":
                run.logs.append(f"[{_stamp()}] ✓ 自动验收通过，任务已 verified")
            elif outcome == acceptance_report.AWAITING_BUSINESS_EVIDENCE:
                run.logs.append(f"[{_stamp()}] {acceptance_report.AWAITING_MESSAGE}")
            else:
                run.logs.append(
                    f"[{_stamp()}] 自动验收未通过（{outcome}）：{result.get('message') or result.get('summary') or ''}"
                )
            # 同步到面板 deliver 面板块，方便 UI 直接显示本次自动验收结果
            with self._lock:
                self._deliver = {
                    "task_id": task_id,
                    "done": True,
                    "started_at": iso(),
                    "finished_at": iso(),
                    "result": result,
                    "error": None,
                    "auto": True,
                }
        except HandoffError as exc:
            run.logs.append(f"[{_stamp()}] 自动验收失败：{exc.code}: {exc.message}")
            with self._lock:
                self._deliver = {
                    "task_id": task_id,
                    "done": True,
                    "error": f"{exc.code}: {exc.message}",
                    "auto": True,
                }
        except Exception as exc:  # noqa: BLE001 - 验收失败不能让整个 run 线程崩
            run.logs.append(f"[{_stamp()}] 自动验收异常：{type(exc).__name__}: {exc}")
            with self._lock:
                self._deliver = {
                    "task_id": task_id,
                    "done": True,
                    "error": f"{type(exc).__name__}: {exc}",
                    "auto": True,
                }
        finally:
            self._release_verify_mutex()

    def _run_session_id(self, run: ActiveRun) -> str | None:
        """本轮执行用的会话 id，供打断后续跑接上下文。"""
        if run.resume_session_id:
            return run.resume_session_id
        try:
            task = self._store().peek(run.task_id)
        except HandoffError:
            task = None
        if isinstance(task, dict):
            result = task.get("result") or {}
            stored = result.get("executor_session_id") or result.get("codex_thread_id")
            if stored:
                return str(stored)
            if run.executor == "zcode" and task.get("attempt"):
                # zcode 新会话 id 是按 (任务, 次数) 确定性预生成的
                try:
                    return session_uuid(run.task_id, int(task["attempt"]))
                except (TypeError, ValueError):
                    return None
        return None

    def cancel(self, task_id: str | None = None) -> dict:
        """取消执行。给了 task_id 就只取消那一单，否则取消最近的一单。

        并发执行时「停止」必须能指到具体的某一单：一律取消 _active 会把同批里
        别人那单也一起打断。
        """
        self._require_backend("cancel")
        with self._lock:
            run = self._pick_run(task_id)
        if run is None or run.phase != "running":
            raise ConflictError("没有正在执行的任务")
        run.cancel_event.set()
        run.logs.append(f"[{_stamp()}] 已请求取消，正在终止执行器进程树…")
        return {"cancelling": run.task_id}

    def _pick_run(self, task_id: str | None) -> ActiveRun | None:
        """按 task_id 找 run；没给就返回最近一单（与旧行为一致）。"""
        wanted = (task_id or "").strip()
        if wanted:
            for run in reversed(self._runs):
                if run.task_id == wanted:
                    return run
            return None
        return self._active

    def steer(self, text: str, task_id: str | None = None) -> dict:
        """会话里说话驱动执行：执行中=打断并带话续跑；已结束=直接带话续跑同一会话。"""
        self._require_backend("steer")
        text = (text or "").strip()
        if not text:
            raise SchemaError("干预指令不能为空")
        with self._lock:
            run = self._pick_run(task_id)
            if run is None:
                raise ConflictError("没有可续跑的会话（先跑一单）")
            if run.phase == "running":
                run.steer_text = text
                run.steer_pending = True
                run.cancel_event.set()
                run.logs.append(f"[{_stamp()}] ⏸ 收到干预：{text}")
                run.logs.append(f"[{_stamp()}] 正在中断当前执行，随后带这句话续跑同一会话…")
                target = self._resume_after_steer
                name = f"panel-steer-{run.task_id}"
            else:
                # 任务已结束：不开新对话，接着同一会话/工作区继续派活
                run.logs.append(f"[{_stamp()}] ▶ 上一轮已结束，续话：{text}")
                run.logs.append(f"[{_stamp()}] 正在带这句话续跑同一会话（上下文不丢）…")
                target = self._continue_after_finish
                name = f"panel-continue-{run.task_id}"
        threading.Thread(
            target=target,
            args=(run, text),
            name=name,
            daemon=True,
        ).start()
        return {
            "task_id": run.task_id,
            "text": text,
            "steering": run.phase == "running",
            "continuing": run.phase != "running",
        }

    def _resume_after_steer(self, run: ActiveRun, text: str) -> None:
        """等被中断的 run 收尾 → 任务置回 open → 用同一会话继续跑。"""
        carry = [
            f"[{_stamp()}] —— 上一轮被干预打断（invalid_output 是打断产物，不是故障）",
            f"[{_stamp()}] 干预指令：{text}",
        ]
        try:
            self._restart_run(
                run,
                extra_instruction=text,
                carry_logs=carry,
                trigger="steer",
                failure_note="这条指令没生效，需要时请手动再执行。",
                label="干预",
                requeue_finished=True,
            )
        finally:
            run.steer_pending = False

    def _continue_after_finish(self, run: ActiveRun, text: str) -> None:
        """任务自然结束后用户续话：重新入队，用同一会话/工作区接着执行。"""
        carry = [
            f"[{_stamp()}] —— 上一轮已自然结束，用户续话执行（attempt 接着累加）",
            f"[{_stamp()}] 续话指令：{text}",
        ]
        self._restart_run(
            run,
            extra_instruction=text,
            carry_logs=carry,
            trigger="continue",
            failure_note="这条指令没生效，需要时请手动再执行。",
            label="续话",
            requeue_finished=True,
        )

    def _restart_run(
        self,
        run: ActiveRun,
        *,
        extra_instruction: str | None,
        carry_logs: list[str],
        trigger: str,
        failure_note: str,
        label: str,
        requeue_finished: bool = False,
    ) -> bool:
        """打断/续话后的公共续跑：沿用本轮全部执行选项接同一会话。"""
        if run.thread is not None:
            run.thread.join(timeout=180)
        task_id = run.task_id
        try:
            task = self._store().get(task_id)
        except HandoffError as exc:
            run.logs.append(f"[{_stamp()}] {label}失败：读任务出错 {exc.message}")
            return False
        status = task.get("status")
        session_id = run.session_id or self._run_session_id(run)
        try:
            if status == "failed":
                self.retry(task_id)
            elif requeue_finished and status in ("delivered", "verified"):
                self._requeue_finished(task_id)
            else:
                run.logs.append(
                    f"[{_stamp()}] 当前执行已自然结束（{status}），未自动续跑；"
                    f"{failure_note}"
                )
                return False
        except HandoffError as exc:
            run.logs.append(f"[{_stamp()}] {label}失败：重新入队出错 {exc.message}")
            return False
        prev_attempt = int(task.get("attempt") or 0)
        prev_worktree = None
        if prev_attempt:
            candidate = self.root / ".handoff-run" / "worktrees" / task_id / f"attempt-{prev_attempt}"
            if candidate.is_dir():
                prev_worktree = str(candidate)
        try:
            self.run_task(
                task_id,
                executor=run.executor,
                resume_session_id=session_id,
                permission_mode=run.permission_mode,
                codex_sandbox=run.codex_sandbox,
                auto_merge=run.auto_merge,
                wait_deployment=run.wait_deployment,
                auto_commit=run.auto_commit,
                model=run.model,
                effort=run.effort,
                work_dir=run.work_dir,
                trigger=trigger,
                extra_instruction=extra_instruction,
                carry_logs=carry_logs,
                # 打断续跑也复用刚结束那轮的工作区，否则刚改的东西同样会丢
                reuse_worktree=prev_worktree,
            )
        except HandoffError as exc:
            run.logs.append(f"[{_stamp()}] {label}续跑失败：{exc.message}")
            return False
        return True

    def _requeue_finished(self, task_id: str) -> None:
        """delivered/verified 重新入队（会话续跑）：先清残留租约，再回到 open。"""
        store = self._store(push=True)
        task = store.get(task_id)
        if task.get("claim"):
            # release_lease 会把状态一并置回 open（delivered/verified → open）
            store.release_lease(
                task_id,
                actor=self.PANEL_ACTOR,
                reason="面板：会话续跑释放残留租约",
                sync=False,
            )
            return
        task = store.get(task_id, sync=False)
        if task["status"] in ("delivered", "verified"):
            store.transition(
                task_id,
                "open",
                expected_revision=task["revision"],
                summary="面板：会话续跑重新入队",
                actor=self.PANEL_ACTOR,
            )

    # -- 安全模式（执行中随时可改） ------------------------------------------
    def set_security_mode(self, codex_sandbox, *, apply_now: bool = False) -> dict:
        """改 codex 的 --sandbox 档位，并写成面板默认（持久化）。

        `codex exec` 的 --sandbox 是进程启动参数，正在跑的进程无法热改：
        apply_now=False → 存为默认，从下一轮执行/干预续跑开始生效；
        apply_now=True  → 打断当前 codex，用新档位续跑同一会话，当场生效。
        """
        self._require_backend("set_security_mode")
        try:
            mode = validate_sandbox(codex_sandbox)
        except ConfigError as exc:
            raise SchemaError(exc.message) from exc
        effective = mode or self.config.codex.sandbox
        notice = ""
        restarted = False
        with self._lock:
            self._panel_state["auto"]["codex_sandbox"] = mode
            self._save_state()
            run = self._active
            if run is not None:
                run.codex_sandbox = mode
            if run is not None and run.phase == "running":
                run.logs.append(
                    f"[{_stamp()}] 安全模式已设为 {effective}（已存为默认；"
                    "正在跑的 codex 进程参数是启动时固定的，改动从下一轮生效）"
                )
                if apply_now and run.executor != "codex":
                    notice = "当前跑的是 zcode，安全模式只对 codex 有效；已存为默认，下个 codex 任务生效。"
                elif apply_now and run.sandbox_restart_pending:
                    notice = "上一次切换正在中断续跑，无需重复点击。"
                elif apply_now:
                    run.sandbox_restart_pending = True
                    restarted = True
        if restarted and run is not None:
            run.cancel_event.set()
            run.logs.append(f"[{_stamp()}] ⏸ 正在中断当前 codex，改用 {effective} 续跑同一会话…")
            threading.Thread(
                target=self._restart_after_security,
                args=(run,),
                name=f"panel-security-{run.task_id}",
                daemon=True,
            ).start()
        result = self.state()
        result["security"] = {
            "codex_sandbox": mode,
            "effective": effective,
            "apply_now": restarted,
            "notice": notice or ("已中断并按新档位续跑" if restarted else "已存为默认，下一轮执行生效"),
        }
        return result

    def _restart_after_security(self, run: ActiveRun) -> None:
        carry = [
            f"[{_stamp()}] —— 上一轮为切换安全模式被打断（invalid_output 是打断产物，不是故障）",
            f"[{_stamp()}] 新安全模式：{run.codex_sandbox or self.config.codex.sandbox}",
        ]
        try:
            self._restart_run(
                run,
                extra_instruction=None,
                carry_logs=carry,
                trigger="security",
                failure_note="新模式已存为默认，下一轮执行会自动用它。",
                label="安全模式切换",
            )
        finally:
            run.sandbox_restart_pending = False

    # -- 模式 ----------------------------------------------------------------
    def set_mode(self, payload: dict) -> dict:
        self._require_backend("set_mode")
        mode = payload.get("mode")
        if mode not in ("manual", "auto"):
            raise SchemaError("mode 只能是 manual / auto")
        auto_patch = payload.get("auto")
        if auto_patch is not None and not isinstance(auto_patch, dict):
            raise SchemaError("auto 必须是对象")
        # 先校验补丁再落状态：校验失败不能留下半套配置
        if isinstance(auto_patch, dict):
            merged = dict(self._panel_state["auto"])
            merged.update({k: v for k, v in auto_patch.items() if k in merged})
            if merged.get("executor") not in EXECUTORS:
                raise SchemaError(f"auto.executor 只能是 {'/'.join(EXECUTORS)}")
            if merged.get("session_strategy") not in ("new", "continue"):
                raise SchemaError("auto.session_strategy 只能是 new / continue")
            if "codex_sandbox" in auto_patch:
                try:
                    merged["codex_sandbox"] = validate_sandbox(auto_patch["codex_sandbox"])
                except ConfigError as exc:
                    raise SchemaError(exc.message) from exc
            if "work_dir" in auto_patch:
                merged["work_dir"] = _clean_path(auto_patch["work_dir"]) or None
            if "auto_commit" in auto_patch:
                merged["auto_commit"] = bool(auto_patch["auto_commit"])
            for key in ("model", "effort"):
                if key in auto_patch:
                    value = auto_patch[key]
                    if value is not None and not isinstance(value, str):
                        raise SchemaError(f"auto.{key} 只能是字符串或 null")
                    value = str(value).strip() if isinstance(value, str) else ""
                    merged[key] = value or None
            if "sandbox" in auto_patch:
                value = auto_patch["sandbox"]
                if value is None or (isinstance(value, str) and not value.strip()):
                    merged["sandbox"] = None
                elif not isinstance(value, str) or value.strip() not in CODEX_SANDBOX_MODES:
                    # 只允许宿主真正认识的档位，拼错就明确报错而不是静默变成「默认」
                    raise SchemaError(
                        f"auto.sandbox 只能是 {'/'.join(CODEX_SANDBOX_MODES)} 或 null"
                    )
                else:
                    merged["sandbox"] = value.strip()
        with self._lock:
            self._panel_state["mode"] = mode
            if isinstance(auto_patch, dict):
                self._panel_state["auto"].update(merged)
            self._save_state()
        if mode == "auto":
            self._ensure_auto_loop()
        else:
            self._stop_wake_server()
        return self.state()

    def _ensure_auto_loop(self) -> None:
        need_wake = False
        with self._lock:
            if self._auto_thread is not None and self._auto_thread.is_alive():
                # manual → auto 切回来：auto 线程还活着，不会重跑启动逻辑，
                # 切手动时被停掉的唤醒监听要在这里补起来，否则 8788 一直是黑的
                need_wake = self._wake_server is None
            else:
                self._auto_stop.clear()
                self._auto_thread = threading.Thread(target=self._auto_loop, name="panel-auto", daemon=True)
                self._auto_thread.start()
        if need_wake:
            self._start_wake_server()

    def _auto_work_dir(self, task_id: str, auto_cfg: dict) -> str | None:
        """自动模式的工作目录：配置优先，其次按任务仓库查 repo_paths。"""
        configured = _clean_path(auto_cfg.get("work_dir")) or None
        if configured:
            return configured
        try:
            task = self._store().peek(task_id)
        except HandoffError:
            return None
        repo_id = (task.get("target") or {}).get("repo")
        verifier = getattr(self.config.checks, "verifier", None)
        paths = dict(getattr(verifier, "repo_paths", None) or {})
        return _clean_path(paths.get(repo_id)) or None

    def _auto_busy_task(self) -> str | None:
        """串行闸：仓库里还有正在处理的任务就返回它的 id，自动队列不接新单。

        只认带新鲜心跳的 claim，避免别的 worker 挂掉后留下的僵尸 in_progress
        把自动队列永久卡死。peek_tasks 不触发 sync，不会和正在写的 worker 抢 checkout。
        """
        try:
            tasks = self._store().peek_tasks(status=list(_AUTO_BUSY_STATUSES))
        except HandoffError:
            return None
        for task in tasks:
            heartbeat_at = (task.get("claim") or {}).get("heartbeat_at")
            if not heartbeat_at:
                continue
            try:
                age = (now() - parse(heartbeat_at)).total_seconds()
            except (ValueError, TypeError):
                continue
            if 0 <= age < _AUTO_BUSY_MAX_AGE_SECONDS:
                return task["id"]
        return None

    def _requeue_due_retries(self) -> list[str]:
        """把到点的可重试失败放回 open，返回本轮放回的任务 id。

        额度用尽、限流、服务端故障这类失败不是「做不成」，只是「现在不行」。
        worker 失败时已经在 `failure.retry_at` 记下了该重试的时刻，这里到点就把它
        转回 open——自动循环下一轮自然会捡起来，并按 session_strategy 续跑原会话。

        为什么用 `failed → open` 而不是新状态：状态机本来就有这条合法转换
        （「重新入队，attempt+1」），语义完全一致，没必要为它多开一个状态去扩散
        影响面。为什么不用 `claimed`：那是 worker 认领时的转移，面板不该抢。
        """
        reopened: list[str] = []
        try:
            candidates = self._store().peek_tasks(status="failed")
        except HandoffError:
            return reopened
        current = now()
        for task in candidates:
            if task.get("conversation_origin"):
                continue
            failure = task.get("failure") or {}
            if not failure.get("retryable"):
                continue
            retry_at = failure.get("retry_at")
            if not retry_at:
                continue
            try:
                due = parse(retry_at) <= current
            except (ValueError, TypeError):
                continue
            if not due:
                continue
            task_id = task.get("id")
            try:
                # 先把 claim 清掉：失败时 claim 还留着，直接 transition 会在
                # claim 校验处被挡（租约未过期）。release_lease 本身就会把状态
                # 一并置回 open。
                if task.get("claim"):
                    self._store(push=False).release_lease(
                        task_id,
                        actor=self.PANEL_ACTOR,
                        reason="额度/服务恢复，自动重试",
                        sync=False,
                    )
                else:
                    self._store(push=False).transition(
                        task_id,
                        "open",
                        expected_revision=task["revision"],
                        summary="额度/服务恢复，自动重试重新入队",
                        actor=self.PANEL_ACTOR,
                    )
                reopened.append(task_id)
            except HandoffError:
                # 单个任务重排失败（revision 变了、别人抢先了）不该拖垮整轮
                continue
        return reopened

    def _auto_loop(self) -> None:
        self._start_wake_server()
        panel = self.config.panel
        poll = max(panel.poll_interval_seconds, 1.0)
        evidence_interval = max(self.config.deploy_poll.interval_seconds, 1.0)
        next_evidence_sweep = 0.0
        while not self._auto_stop.is_set():
            self._wake.clear()
            with self._lock:
                mode = self._panel_state["mode"]
                auto_cfg = dict(self._panel_state["auto"])
            # 两种模式都要跑：任务可能是人在手动模式下点执行时撞上额度耗尽的，
            # 那时不该因为「没切到自动模式」就把重试一起丢掉。这一步只做状态
            # 回收（failed → open），真正执行仍然受下面 auto 分支的串行闸约束。
            for retried in self._requeue_due_retries():
                # 面板服务没有自己的 logger；这行只作诊断，写到 stderr 免得
                # 依赖一个不存在的属性把整个自动循环打挂。
                print(f"[panel] 额度/服务已恢复，重新入队：{retried}", flush=True)
            # 过期租约回收：崩溃的执行器/面板留下的租约曾让任务一停就是几个小时
            try:
                expired = self.expire_stale_leases_sweep()
                if expired:
                    print(f"[panel] 回收过期租约，重新入队：{expired}", flush=True)
            except Exception:  # noqa: BLE001 - 清扫绝不能把自动循环带崩
                pass
            if (
                self.role == "backend" and mode == "auto" and time.monotonic() >= next_evidence_sweep
                and self._acquire_verify_mutex()
            ):
                try:
                    store = self._store()
                    store.sync()
                    refresh_deployment_evidence(
                        store, self.config, actor=Actor("worker", panel.worker_id),
                        log=lambda message: print(f"[panel] {message}", flush=True),
                    )
                except HandoffError as exc:
                    print(f"[panel] 本轮部署证据检查跳过：{clean(exc.message, 500)}", flush=True)
                finally:
                    self._release_verify_mutex()
                    next_evidence_sweep = time.monotonic() + evidence_interval
            # 交付链自动推进：任务最容易停在 delivered/merged/deployed/verifying
            # 等人点「恢复推进/验收」；自动模式下每轮扫一遍能推的就推。
            if mode == "auto":
                try:
                    advanced = self.auto_advance_sweep()
                    for record in advanced:
                        print(f"[panel] 自动推进交付链：{record['task_id']}", flush=True)
                except Exception:  # noqa: BLE001 - 清扫绝不能把自动循环带崩
                    pass
            if mode == "auto":
                # 串行闸 1：本面板在跑的单子已经占满容量时等一单收尾，本轮绝不超发
                running = self._running_runs()
                capacity = max(1, int(self._max_concurrent_runs()))
                if len(running) >= capacity:
                    if capacity == 1 and running[0].thread is not None:
                        running[0].thread.join()
                    else:
                        self._wake.wait(timeout=poll)
                    continue
                # 串行闸 2：仓库里还有别的任务在处理（含常驻 worker 的活），不抢下一单
                if self._auto_busy_task() is not None:
                    self._wake.wait(timeout=poll)
                    continue
                task_id = self._pick_open_task()
                if task_id is not None:
                    resume = self._auto_resume_session(task_id, auto_cfg)
                    try:
                        self.run_task(
                            task_id,
                            executor=auto_cfg["executor"],
                            resume_session_id=resume,
                            permission_mode=auto_cfg.get("permission_mode"),
                            codex_sandbox=auto_cfg.get("codex_sandbox"),
                            auto_merge=auto_cfg.get("auto_merge"),
                            wait_deployment=auto_cfg.get("wait_deployment"),
                            auto_commit=auto_cfg.get("auto_commit"),
                            work_dir=self._auto_work_dir(task_id, auto_cfg),
                            model=auto_cfg.get("model"),
                            effort=auto_cfg.get("effort"),
                            sandbox=auto_cfg.get("sandbox"),
                            trigger="auto",
                        )
                        if capacity == 1:
                            # 单并发：等这一单彻底跑完再取下一单（旧行为）
                            with self._lock:
                                active = self._active
                            if active is not None and active.thread is not None:
                                active.thread.join()
                        # 有多余容量时直接回到循环顶部再挑一单：交付线程不等收尾，
                        # 下一单可以立刻开工。
                        continue
                    except HandoffError:
                        time.sleep(max(panel.poll_interval_seconds, 2))
                        continue
            self._wake.wait(timeout=poll)
        self._stop_wake_server()

    def _pick_open_task(self) -> str | None:
        try:
            store = self._store()
            tasks = store.list_tasks(status="open")
        except HandoffError:
            return None
        candidates = []
        for task in tasks:
            if task.get("conversation_origin"):
                continue
            repo = self.config.repositories.get(task.get("target", {}).get("repo"))
            if repo is not None and repo.role == "backend":
                candidates.append(task)
        if not candidates:
            return None
        candidates.sort(key=lambda t: t["created_at"])
        return candidates[0]["id"]

    def _auto_resume_session(self, task_id: str, auto_cfg: dict) -> str | None:
        if auto_cfg.get("session_strategy") != "continue":
            return None
        try:
            task = self._store().get(task_id)
        except HandoffError:
            return None
        result = task.get("result") or {}
        # 只有同执行器才能接续；跨执行器换新会话
        if result.get("executor") == auto_cfg["executor"] and result.get("executor_session_id"):
            return result["executor_session_id"]
        if auto_cfg["executor"] == "codex" and result.get("codex_thread_id"):
            return result["codex_thread_id"]
        return None

    def _start_wake_server(self) -> None:
        cfg = self.config.notifications
        event = threading.Event()
        try:
            server = notification.WakeServer(
                self.root, cfg, event,
                on_deployment_check=self._handle_deployment_check if self.role == "backend" else None,
            )
            host, port = server.start(cfg.listen_host, cfg.listen_port)
        except (OSError, HandoffError) as exc:
            self._wake_status = {
                "ok": False,
                "reason": f"唤醒监听未启动（{exc}）；旧 worker 还占着 {cfg.listen_port} 端口？自动模式退回轮询",
            }
            return
        self._wake_server = server
        # WakeServer 置位的是它自己的 event，桥接到面板 _wake
        threading.Thread(target=self._bridge_wake, args=(event,), name="panel-wake-bridge", daemon=True).start()
        self._wake_status = {"ok": True, "url": f"http://{host}:{port}{notification.WAKE_PATH}"}

    def _handle_deployment_check(self, request: dict) -> dict:
        if self.role != "backend":
            return {"status": "not_applicable", "reason": "当前面板不是后端角色"}
        return check_deployment_evidence(
            self._store(), self.config, request,
            actor=Actor("worker", self.config.panel.worker_id),
            log=lambda message: print(f"[panel] [部署按需检查] {message}", flush=True),
        )

    def _bridge_wake(self, event: threading.Event) -> None:
        while not self._auto_stop.is_set():
            if event.wait(timeout=1.0):
                self._wake.set()
                event.clear()

    def _stop_wake_server(self) -> None:
        server = self._wake_server
        self._wake_server = None
        if server is not None:
            server.stop()
        if self._panel_state.get("mode") != "auto":
            self._wake_status = {"ok": False, "reason": "未启动（手动模式）"}

    # -- 任务辅助 ------------------------------------------------------------
    PANEL_ACTOR = Actor("user", "handoff-panel")

    def create_task(self, payload: dict) -> dict:
        """面板手工发单：选项目 + 写需求 → 一张 open 任务单。"""
        title = str(payload.get("title") or "").strip()
        if not title:
            raise SchemaError("标题不能为空")
        requirement = str(payload.get("requirement") or "").strip()
        if not requirement:
            raise SchemaError("需求正文不能为空")

        repo_id = str(payload.get("repo") or "").strip()
        repo = self.config.repositories.get(repo_id)
        if repo is None:
            raise SchemaError(f"目标项目未注册: {repo_id!r}")
        if repo.role != "backend":
            raise SchemaError(f"面板只能给 backend 项目发单（{repo_id} 的角色是 {repo.role}）")

        allowed_refs = list(repo.allowed_base_refs or ())
        base_ref = str(payload.get("base_ref") or (allowed_refs[0] if allowed_refs else repo.default_branch))
        if allowed_refs and base_ref not in allowed_refs:
            raise SchemaError(f"基线分支 {base_ref!r} 不在 {repo_id} 允许的分支 {allowed_refs} 内")

        environments = list(self.config.environments.keys())
        environment = str(payload.get("environment") or "").strip()
        if not environment:
            environment = "dev" if "dev" in environments else (environments[0] if environments else "dev")
        if environment not in environments:
            raise SchemaError(f"未知环境: {environment!r}（可选: {', '.join(environments) or '无'}）")

        # 来源必须是一个真实的前端项目 + 本机可读的真实 HEAD。
        # 绝不允许用全零 SHA 或拿目标仓库冒充来源（那会让任务看起来来自后端）。
        source_repo_id = str(payload.get("source_repo") or "").strip()
        source_sha = str(payload.get("source_sha") or "").strip()
        if source_sha and not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", source_sha):
            raise SchemaError("来源提交必须是 40 位十六进制 sha")

        if source_repo_id:
            source_repo = self.config.repositories.get(source_repo_id)
            if source_repo is None:
                raise SchemaError(f"来源项目未注册: {source_repo_id!r}")
            if source_repo.role != "frontend":
                raise SchemaError(
                    f"来源项目必须是 frontend 项目（{source_repo_id} 的角色是 {source_repo.role}）"
                )
        elif source_sha:
            raise SchemaError("指定了来源提交但未指定来源项目")
        else:
            # 未显式选择时，只有在恰好注册了一个前端项目时才能自动推断。
            frontends = [r for r in self.config.repositories.values() if r.role == "frontend"]
            if len(frontends) != 1:
                raise SchemaError(
                    "无法自动确定来源项目：请在面板中选择来源项目（已注册的前端项目不是恰好一个）"
                )
            source_repo = frontends[0]
            source_repo_id = source_repo.id

        if source_repo_id == repo_id:
            raise SchemaError("来源项目不能与目标项目相同（不能用后端仓库冒充前端来源）")

        try:
            paths = dict(self.config.checks.verifier.repo_paths or {})
        except AttributeError:
            paths = {}
        local_path = paths.get(source_repo_id)
        if not local_path:
            raise SchemaError(
                f"来源项目 {source_repo_id} 未配置本地路径（config/local.yaml 的 repo_paths），"
                "无法读取真实提交；请先在面板中选好来源项目并配置其本地路径"
            )
        try:
            actual_sha = git_out(local_path, "rev-parse", "HEAD")
        except Exception as exc:
            raise SchemaError(f"无法读取来源项目 {source_repo_id} 的本地 HEAD: {exc}") from exc
        if not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", actual_sha):
            raise SchemaError(f"来源项目 {source_repo_id} 的 HEAD 不是合法 sha: {actual_sha!r}")
        if source_sha and source_sha != actual_sha:
            raise SchemaError(
                f"来源提交与本地 HEAD 不一致（提交 {source_sha[:12]}…，本地 HEAD {actual_sha[:12]}…）"
            )
        source = {"role": source_repo.role, "repo": source_repo_id, "commit_sha": actual_sha}

        if _path_list(payload.get("allowed_paths")) or _path_list(payload.get("forbidden_paths")):
            raise SchemaError("路径范围由后端仓库的 scope 模板管理；请提交 scope_profile 和语义边界")
        scope_profile = str(payload.get("scope_profile") or "").strip() or None
        resolved_scope = resolve_scope(
            repo,
            profile_name=scope_profile,
            out_of_scope=_path_list(payload.get("out_of_scope")),
        )

        target = {"role": "backend", "repo": repo_id, "base_ref": base_ref}
        acceptance = {"environment": environment, "checks": []}
        if "report" in payload:
            acceptance["report"] = payload["report"]

        task = {
            "schema_version": 1,
            "id": self._shared_store.new_task_id(),
            "revision": 1,
            "attempt": 0,
            "title": title[:200],
            "source": source,
            "target": target,
            "requirement": requirement,
            "contract": None,
            "repro": None,
            "scope": resolved_scope,
            "acceptance": acceptance_report.for_new_task(acceptance, source, target),
            "migration": {
                "required": False,
                "backward_compatible": True,
                "plan": "",
                "rollback": "",
                "manual_approval_required": False,
            },
            "status": "open",
            "claim": None,
            "result": {
                "branch": None,
                "head_sha": None,
                "pr_url": None,
                "pr_number": None,
                "merge_sha": None,
                "codex_run_id": None,
                "codex_cli_version": None,
                "prompt_version": None,
                "diff_summary": None,
                "changed_paths": [],
                "worktree": None,
                "codex_thread_id": None,
                "checks": [],
                "notes": None,
            },
            "deployment": {
                "status": "pending",
                "target_sha": None,
                "observed_sha": None,
                "environment": environment,
                "url": None,
                "updated_at": None,
                "error": None,
            },
            "failure": None,
        }
        if "require_business_evidence" in payload:
            task["require_business_evidence"] = payload["require_business_evidence"]
        split_exception = draft_preflight.validate_create(
            {**task, "split_exception": payload.get("split_exception")},
            split_exception_confirmed=payload.get("confirm_split_exception") is True,
        )
        return self._shared_store.create(
            task,
            summary=f"面板创建任务：{title[:60]}",
            actor=self.PANEL_ACTOR,
            regenerate_id=self._shared_store.new_task_id,
            split_exception=split_exception,
        )

    def _reclaim_stale_leases(self) -> None:
        """回收「本面板持有、但没有线程在跑」的租约。

        面板进程被关掉/杀掉时，`_execute` 线程随之消失，任务永远停在
        in_progress；而「重新入队」只认 failed，人就卡死了。启动时清一遍。
        """
        panel_worker = self.config.panel.worker_id
        try:
            tasks = self._shared_store.peek_tasks(status=["claimed", "in_progress"])
        except HandoffError:
            return
        for task in tasks:
            claim = task.get("claim") or {}
            if claim.get("worker_id") != panel_worker:
                continue
            active = self._active
            if active is not None and active.task_id == task["id"] and active.phase == "running":
                continue
            try:
                self._shared_store.release_lease(
                    task["id"],
                    actor=self.PANEL_ACTOR,
                    reason="面板启动：回收上次进程残留的租约",
                    sync=False,  # 启动时逐个 fetch 会把面板拖到二三十秒才可用
                )
            except HandoffError:
                continue
            self._reclaimed.append({"task_id": task["id"], "at": iso()})

    # -- 交付链自动推进 --------------------------------------------------------
    # delivered/merged/deployed 在状态里停多久才接管：给运行收尾的自动验收让路
    # （那条路径自己会跑 cmd_deliver，抢早了就是又一次「状态没有变化」竞态）。
    _SWEEP_AGE_SECONDS = 90
    # verifying 但 checks 迟迟不落盘：验收线程死了的表现。给足余量覆盖慢网络下
    # 的大 OpenAPI 拉取（实测有 8 分钟的），超过这个时间基本可以断定没人管了。
    _SWEEP_VERIFY_STUCK_SECONDS = 600
    # 同一任务两次接管的最小间隔：advance blocked/失败时不要每轮都打
    _SWEEP_COOLDOWN_SECONDS = 180

    def _auto_advance_candidates(self, tasks: list[dict], current) -> list[str]:
        """从任务列表里挑出「交付链停着、且能自动推进」的任务 id。

        只做流程推进，不做需要人判断的事：PR 合并只在 auto_merge 开启时接管
        （gate 没过 advance 自己会返回 blocked，靠冷却避免反复打）；目录模式
        没提交的（没有 head_sha）没有可对齐的部署目标，等人提交。
        """
        panel_auto_merge = bool(self._panel_state["auto"].get("auto_merge"))
        cooldown = self._sweep_cooldown
        picked: list[str] = []
        for task in tasks:
            if task.get("conversation_origin"):
                continue
            tid = task.get("id")
            status = task.get("status")
            if status not in ("delivered", "awaiting_merge", "merged", "deployed", "verifying"):
                continue
            if (
                status == "deployed"
                and (task.get("result") or {}).get("verification_outcome") == acceptance_report.AWAITING_BUSINESS_EVIDENCE
            ):
                continue  # 等待交付方补证据，不重复调度自动检查。
            last = cooldown.get(tid)
            if last is not None:
                try:
                    if (current - last).total_seconds() < self._SWEEP_COOLDOWN_SECONDS:
                        continue
                except TypeError:
                    pass
            updated = task.get("updated_at")
            try:
                age = (current - parse(updated)).total_seconds()
            except (ValueError, TypeError):
                continue
            result = task.get("result") or {}
            if status == "verifying":
                # 验收线程活着的表现是 checks 迟早落盘；停很久还没落盘就是没人管了
                if age < self._SWEEP_VERIFY_STUCK_SECONDS or result.get("checks"):
                    continue
            elif age < self._SWEEP_AGE_SECONDS:
                continue
            if status in ("delivered", "awaiting_merge"):
                pr = result.get("pr_number")
                if pr and not panel_auto_merge:
                    continue
                if not pr and status == "awaiting_merge":
                    # 目录模式不该有 awaiting_merge；卡在这里说明状态本身有疑问
                    continue
                if not result.get("head_sha") and not result.get("merge_sha"):
                    continue
            picked.append(tid)
        return picked

    def auto_advance_sweep(self) -> list[dict]:
        """扫一遍交付链，把能自动推进的任务交给 advance()（后台线程跑）。

        安全阀：**验收**类推进在执行器运行中不碰（运行收尾自己会验收；并发时任意
        一单在跑都算，否则同一批次里本单收尾的验收会和别的单抢状态）；纯合并的
        任务不受这条限制——合并只改 PR 平台和任务状态，不跑执行器、不碰验收结果，
        却曾被「有人正在跑任务」整轮跳过，于是 PR 明明可合也永远等不到推进。
        _verify_mutex 被手动验收占用时本轮放弃（advance() 内部会抛 Conflict，
        这里顺势停扫，不跟人抢）；每个任务带冷却，失败不会变成重试轰炸。
        """
        with self._lock:
            busy = bool(self._running_runs())
        try:
            tasks = self._shared_store.peek_tasks(
                status=["delivered", "awaiting_merge", "merged", "deployed", "verifying"]
            )
        except HandoffError:
            return []
        current = now()
        picked = self._auto_advance_candidates(tasks, current)
        if busy:
            # 执行器在跑：只留「纯合并」这一类，而且必须已经过完退避等待。
            # auto_merge 关掉的仓库 `_auto_advance_candidates` 已经把那类滤掉了；
            # 交付线程中的单子自己会合并，不需要这里插手。
            by_id = {t.get("id"): t for t in tasks}
            picked = [
                tid for tid in picked
                if self._advance_is_merge_first(by_id.get(tid)) and self._merge_retry_due(tid)
            ]
            if not picked:
                return []
        fired: list[dict] = []
        for tid in picked:
            record: dict = {"task_id": tid, "at": iso(), "action": "advance", "result": None, "error": None}
            try:
                self.advance(tid)
            except ConflictError as exc:
                # 锁被占用：本轮到此为止，后续任务下轮再说
                record["error"] = exc.message
                self._sweep_history.append(record)
                del self._sweep_history[:-10]
                break
            except HandoffError as exc:
                record["error"] = f"{exc.code}: {exc.message}"
            else:
                record["result"] = "started"
                fired.append(record)
            self._sweep_history.append(record)
            del self._sweep_history[:-10]
            self._sweep_cooldown[tid] = current
        return fired

    def _merge_retry_due(self, task_id: str) -> bool:
        """合并推迟记录里写的下次重试时刻到了没有（没有记录就视为可以试）。"""
        from ..merge_serial import read_deferrals

        try:
            record = read_deferrals(self.root).get(task_id) or {}
        except RuntimeError:
            return False
        next_at = record.get("next_at")
        if not next_at:
            return True
        try:
            return parse(next_at) <= now()
        except (ValueError, TypeError):
            return True

    def expire_stale_leases_sweep(self) -> list[str]:
        """把租约已过期的 claimed/in_progress 任务放回 open。

        崩溃的执行器/面板留下的过期租约曾让任务一停就是几个小时；store 层的
        expire_stale 只动真正过期的租约，正在心跳的运行不受影响。
        """
        try:
            return self._shared_store.expire_stale(actor=self.PANEL_ACTOR)
        except HandoffError:
            return []

    def retry(self, task_id: str) -> dict:
        self._require_backend("retry")
        store = self._store(push=True)
        task = store.get(task_id)
        if task["status"] != "failed":
            raise ConflictError(f"只有 failed 状态才能重试（当前 {task['status']}）")
        if task.get("claim"):
            # 失败时 claim 还留着，不清掉下次 claim 会撞"租约未过期"
            return store.release_lease(
                task_id, actor=self.PANEL_ACTOR, reason="面板：重新入队"
            )
        return store.transition(
            task_id,
            "open",
            expected_revision=task["revision"],
            summary="面板：重新入队",
            actor=self.PANEL_ACTOR,
        )

    def release(self, task_id: str, reason: str = "面板释放租约") -> dict:
        self._require_backend("release")
        store = self._store(push=True)
        return store.release_lease(task_id, actor=self.PANEL_ACTOR, reason=reason)

    def cancel_task(self, task_id: str, reason: str = "前端面板：取消失败任务") -> dict:
        """取消失败任务：failed → cancelled，并清除失败时可能残留的租约。"""
        store = self._store(push=True)
        task = store.get(task_id)
        if task["status"] != "failed":
            raise ConflictError(f"只有 failed 状态才能取消任务（当前 {task['status']}）")

        def clear_claim(current: dict) -> None:
            current["claim"] = None

        return store.transition(
            task_id,
            "cancelled",
            expected_revision=task["revision"],
            summary=reason,
            actor=self.PANEL_ACTOR,
            mutate=clear_claim,
            event_type="task.cancelled",
        )

    def accept(self, task_id: str, reason: str = "面板：前端验收通过") -> dict:
        """前端验收通过：verified → frontend_accepted（终态记录，不重发完成通知）。"""
        store = self._store(push=True)
        task = store.get(task_id)
        if task["status"] != "verified":
            raise ConflictError(f"只有 verified 状态才能标记前端已验收（当前 {task['status']}）")
        return store.transition(
            task_id,
            "frontend_accepted",
            expected_revision=task["revision"],
            summary=reason,
            actor=self.PANEL_ACTOR,
            event_type="frontend.accepted",
        )

    def resend_completed(self, task_id: str) -> dict:
        """手动补发一次完成通知到创建任务的前端监听端口。"""
        self._require_backend("resend_completed")
        from .. import notification

        store = self._store(push=False)
        task = store.get(task_id)
        return notification.replay_task_completed(
            self.root,
            self.config.notifications,
            task,
            store_commit=store.task_commit(task_id),
        )

    @staticmethod
    def _advance_is_active(info: dict | None) -> bool:
        """这条恢复推进/重新验收记录是否真的还有后台线程在跑。

        `_advance` 是单个复用槽位：advance / reverify_task 都在入口把 `done=False`
        写进去，正常情况下由后台线程收尾时改成 `done=True`。但入口在**抢验收锁
        之前**就先检查它——而抢锁失败时直接抛 ConflictError，不会写 done；父线程
        更可能在 spawn 的一瞬间就失败（`thread.start()` 抛错、进程被回收）。于是
        那条 `done=False` 的记录会永远留在状态里，之后每次 advance / reverify /
        deliver 都被它挡成「已有部署/验收在进行（含恢复推进），请等它结束」，
        任务哪怕已经 failed 也再无法进入验收，只能重启插件。

        单靠 `done` 不足以区分「真在跑」和「残留记录」：`_advance_task` /
        `_reverify_task` 会在 spin 起来之前先把 `steps` 等字段补上，而真正的后台
        线程名字是 `panel-advance-*` / `panel-reverify-*`。这里用线程存活作为唯一
        权威——比 `done` 更可靠，也不需要重启进程。
        """
        if not isinstance(info, dict) or info.get("done"):
            return False
        # 1) 后台线程还活着 → 确实在跑，继续挡。
        for thread in threading.enumerate():
            if thread.name.startswith(("panel-advance-", "panel-reverify-")) and thread.is_alive():
                return True
        # 2) 没有活线程 → 这是上一次失败/崩溃留下的陈旧记录，不该再挡路。
        return False

    @staticmethod
    def _deliver_is_active(info: dict | None) -> bool:
        """验收槽位是否真有后台线程在跑（同 _advance_is_active 的理由）。"""
        if not isinstance(info, dict) or info.get("done"):
            return False
        # 手动/自动验收线程名是 panel-deliver-*；自动跟进在 _auto_deliver 里跑。
        for thread in threading.enumerate():
            if thread.name.startswith("panel-deliver-") and thread.is_alive():
                return True
            if thread.name.startswith("panel-followup-") and thread.is_alive():
                return True
        return False

    def _acquire_verify_mutex(self) -> bool:
        """拿验收锁；若锁被一个已死的线程占着（历史失败留下的泄漏），安全收回。

        必须在 ``self._lock`` 里调用。``_verify_owner`` 是最后一次成功 acquire 的
        线程；只有它活着才算真的在验收。持有者已退出时，Lock.release() 可由任意
        线程调用，因此能安全收回泄漏的锁。
        """
        if self._verify_mutex.acquire(blocking=False):
            self._verify_owner = threading.current_thread()
            return True
        owner = getattr(self, "_verify_owner", None)
        if owner is not None and owner.is_alive():
            return False
        # 持有者已经退出（或从未被记录）：这是泄漏的锁。清空槽位再拿一次。
        while self._verify_mutex.locked():
            try:
                self._verify_mutex.release()
            except RuntimeError:
                break
        if self._verify_mutex.acquire(blocking=False):
            self._verify_owner = threading.current_thread()
            return True
        return False

    def _release_verify_mutex(self) -> None:
        """释放验收锁并清掉持有者记录。只在确认自己持有过锁时调用。"""
        if getattr(self, "_verify_owner", None) is threading.current_thread():
            self._verify_owner = None
        try:
            self._verify_mutex.release()
        except RuntimeError:
            pass

    def deliver(self, task_id: str, force: bool = False) -> dict:
        with self._lock:
            if self._deliver_is_active(self._deliver):
                raise ConflictError(f"已有验收在进行: {self._deliver.get('task_id')}")
            if not self._acquire_verify_mutex():
                raise ConflictError("已有部署/验收在进行（含恢复推进），请等它结束")
            self._deliver = {"task_id": task_id, "done": False, "started_at": iso(), "result": None, "error": None}
            slot = self._deliver
        thread = threading.Thread(
            target=self._deliver_task, args=(task_id, force), name=f"panel-deliver-{task_id}", daemon=True
        )
        try:
            thread.start()
        except Exception:
            slot["done"] = True
            slot["error"] = "后台线程启动失败"
            self._release_verify_mutex()
            raise
        return dict(self._deliver)

    def _deliver_task(self, task_id: str, force: bool = False) -> None:
        from ..cli import cmd_deliver

        args = SimpleNamespace(task_id=task_id, no_push=False, force=force)
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stderr(buffer):
                result = cmd_deliver(args, self.config)
            self._deliver.update(done=True, finished_at=iso(), result=result)
        except HandoffError as exc:
            self._deliver.update(done=True, finished_at=iso(), error=f"{exc.code}: {exc.message}")
        except Exception as exc:  # noqa: BLE001
            self._deliver.update(done=True, finished_at=iso(), error=f"{type(exc).__name__}: {exc}")
        finally:
            self._release_verify_mutex()

    # -- 恢复推进 ------------------------------------------------------------
    def advance(self, task_id: str) -> dict:
        """把中断在交付链路上的任务重新接上后续流程（后台执行，进度进 state）。"""
        self._require_backend("advance")
        # 同步挡掉明显不合法的状态，别让按钮点了只回一句"已启动"再默默失败
        try:
            current = self._store(push=True).peek(task_id)
        except (HandoffError, AttributeError):
            current = None
        if isinstance(current, dict) and current.get("conversation_origin"):
            raise ConflictError("续聊交付只创建待审 PR，请在代码平台人工审核，不自动合并或部署")
        if isinstance(current, dict) and current.get("status") not in _ADVANCE_STATES:
            raise ConflictError(
                f"当前状态 {current.get('status')} 不需要恢复推进"
                f"（仅 {', '.join(sorted(_ADVANCE_STATES))} 可用）"
            )
        # 只做合并的任务不碰验收锁：合并不跑 cmd_deliver，也不改验收状态，
        # 却因为抢同一把锁被别的任务的长验收挡在外面——那正是「PR 明明可合，
        # 恢复推进却一直报『已有部署/验收在进行』」的来源。真正需要互斥的是
        # 验收本身，所以锁改成在进入 cmd_deliver 之前才拿。
        merge_first = self._advance_is_merge_first(current)
        with self._lock:
            if self._advance_is_active(self._advance):
                raise ConflictError(f"已有恢复推进在进行: {self._advance.get('task_id')}")
            if not merge_first:
                if not self._acquire_verify_mutex():
                    raise ConflictError("已有部署/验收在进行（含自动验收），请等它结束")
            self._advance = {
                "task_id": task_id,
                "done": False,
                "started_at": iso(),
                "steps": [],
                "result": None,
                "message": None,
                "error": None,
            }
            slot = self._advance
        thread = threading.Thread(
            target=self._advance_task,
            args=(task_id, not merge_first),
            name=f"panel-advance-{task_id}",
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            slot["done"] = True
            slot["error"] = "后台线程启动失败"
            if not merge_first:
                self._release_verify_mutex()
            raise
        return dict(self._advance)

    @staticmethod
    def _advance_is_merge_first(task) -> bool:
        """这一步是否只是「把 PR 合掉」，不需要验收锁。

        判据与 `_advance_task` 的分支完全一致：只有 delivered/awaiting_merge 且
        带 PR 号的任务才先走合并；其余路径（目录模式、merged/deployed/verifying）
        都会直接进 cmd_deliver。
        """
        if not isinstance(task, dict):
            return False
        if task.get("status") not in ("delivered", "awaiting_merge"):
            return False
        return bool((task.get("result") or {}).get("pr_number"))

    def _advance_task(self, task_id: str, caller_holds_mutex: bool = False) -> None:
        from ..cli import cmd_deliver

        store = self._store(push=True)
        steps: list[str] = self._advance["steps"] if self._advance else []
        # 锁的归属必须由调用方显式交代：advance() 只在「不需要合并」时预先持锁。
        # 这里不能靠状态重新推断——状态一读失败，那把已经拿到的锁就再也没人释放，
        # 之后所有验收都会报「已有部署/验收在进行」，直到进程重启。
        mutex_held = caller_holds_mutex
        try:
            task = store.get(task_id)
            status = task["status"]
            if status not in _ADVANCE_STATES:
                raise ConflictError(
                    f"当前状态 {status} 不需要恢复推进（仅 {', '.join(sorted(_ADVANCE_STATES))} 可用）"
                )

            def deliver_now() -> dict:
                """进入 cmd_deliver 前拿到验收互斥锁；拿不到就明确报冲突。"""
                nonlocal mutex_held
                if not mutex_held:
                    mutex_held = self._acquire_verify_mutex()
                    if not mutex_held:
                        raise ConflictError("已有部署/验收在进行（含自动验收），请等它结束")
                args = SimpleNamespace(task_id=task_id, no_push=False)
                with contextlib.redirect_stderr(io.StringIO()):
                    return cmd_deliver(args, self.config)

            # 1) 断在合并前：有 PR 走自动合并；目录模式（无 PR）没有合并环节，直接部署验收
            if status in ("delivered", "awaiting_merge"):
                result = task.get("result") or {}
                pr_number = result.get("pr_number")
                # 「有分支、有已推送提交、却没有 pr_number」不是目录模式，而是交付事实
                # 缺了一块（典型：执行器中途失败，人补了提交推送和 PR，但回填时只写了
                # head_sha/branch）。此时按目录模式走会去要 result.worktree 并报
                # 「任务没有可用的工作目录，无法重新推送」——把一个已经有 PR 的任务
                # 卡死在 delivered。这里直接说明缺的是什么，人能一步补上。
                if not pr_number and result.get("branch") and result.get("head_sha") and not result.get("worktree"):
                    raise ExecutionError(
                        "任务有已推送分支却没有 PR 记录（result.pr_number 为空），"
                        "恢复推进无法判断该合并还是直接部署。请先回填 PR："
                        f"handoffctl record-result {task_id} --pr <PR 链接>"
                    )
                if pr_number:
                    if not self._advance_merge(task_id, pr_number, steps):
                        self._advance.update(
                            done=True,
                            result="blocked",
                            message="PR 尚未合并（gate 未通过或还在等待），状态未改；处理后可再点一次",
                        )
                        return
                    status = "merged"
                else:
                    # 目录模式：改动已直接提交在目标分支（没有 PR / 合并环节）。
                    # 无改动交付（只读验证类任务）没有自己的提交，交付目标就是基线，
                    # 已经写在 deployment.target_sha 里；它没有东西可推，也不能因为
                    # head_sha 为空就判死，否则这类任务永远推进不下去。
                    no_change_target = (task.get("deployment") or {}).get("target_sha")
                    if not result.get("head_sha"):
                        if not no_change_target:
                            worktree_hint = (result.get("worktree") or "").strip()
                            raise ExecutionError(
                                "任务缺少 head_sha（改动尚未提交），无法部署验收；"
                                "不要重跑执行器，请在交付 worktree"
                                + (f"（{worktree_hint}）" if worktree_hint else "")
                                + "提交本次改动后补录："
                                f"handoffctl record-result {task_id} --head-sha <提交 SHA> --branch <分支>"
                            )
                        steps.append(
                            f"无改动交付：无 head_sha，跳过推送，按基线 {no_change_target[:12]} 对齐部署"
                        )
                    # delivered 时先补推未推上去的提交；已推送则是 no-op。
                    elif status == "delivered":
                        self._advance_push(task, steps)
                    outcome = deliver_now()
                    steps.append(f"目录模式跳过合并，直接部署验收：{outcome.get('result', 'unknown')}")
                    self._advance.update(
                        done=True,
                        result=outcome.get("result"),
                        message=outcome.get("message"),
                        deliver=outcome,
                    )
                    return

            # 2) 合并之后断掉：复用现有验收命令（部署对齐 + checks → verified）
            if status in ("merged", "deployed", "verifying"):
                outcome = deliver_now()
                steps.append(f"验收：{outcome.get('result', 'unknown')}")
                self._advance.update(
                    done=True,
                    result=outcome.get("result"),
                    message=outcome.get("message"),
                    deliver=outcome,
                )
                return

            self._advance.update(done=True, result="noop", message=f"状态 {status} 无需进一步动作")
        except HandoffError as exc:
            self._advance.update(done=True, error=f"{exc.code}: {exc.message}")
        except Exception as exc:  # noqa: BLE001 - 后台线程不能崩
            self._advance.update(done=True, error=f"{type(exc).__name__}: {exc}")
        finally:
            if mutex_held:
                self._release_verify_mutex()

    def _advance_merge(self, task_id: str, pr_number, steps: list[str]) -> bool:
        """复用 worker 的自动合并子流程；返回是否真的推进到 merged。"""
        from ..worker import Worker, WorkerOptions

        task = self._store(push=True).get(task_id)
        repo = self.config.repo(task["target"]["repo"])
        options = WorkerOptions(
            worker_id=self.config.panel.worker_id,
            auto_merge=True,
            wait_deployment=False,  # 部署对齐 + 验收统一交给 cmd_deliver
            merge_timeout_seconds=300,
            notify_session_on_conflict=self.config.panel.conflict_delegate,
        )
        repair_runner = self._conflict_runner_for_advance(task)
        worker = Worker(
            self.root,
            self.config,
            options,
            store=self._shared_store,
            codex=repair_runner,
            host=self._host,
            logger=lambda msg: steps.append(str(msg)[:200]),
            conflict_sandbox_runner=self._conflict_resolver_for(repair_runner),
        )
        worker._try_auto_merge(task_id, repo)
        return self._store(push=True).get(task_id)["status"] == "merged"

    def _advance_push(self, task: dict, steps: list[str]) -> tuple[str, str]:
        """目录模式：把工作目录里已提交但没推上去的改动补推到当前分支。"""
        worktree = _clean_path((task.get("result") or {}).get("worktree"))
        path = Path(worktree) if worktree else None
        if path is None or not path.is_dir() or not git(path, "rev-parse", "--git-dir").ok:
            raise ExecutionError("任务没有可用的工作目录（result.worktree），无法重新推送")
        branch = git_out(path, "rev-parse", "--abbrev-ref", "HEAD")
        if not branch or branch == "HEAD":
            raise ExecutionError("工作目录处于 detached HEAD，无法确定推送目标分支")
        sha = git_out(path, "rev-parse", "HEAD")
        pushed = git(path, "push", "origin", f"HEAD:{branch}", timeout=120)
        if not pushed.ok:
            raise ExecutionError(f"重新推送失败：{str(pushed.stderr or '')[:300]}")
        steps.append(f"git push origin HEAD:{branch} 成功（{sha[:12]}）")
        return branch, sha or ""

    # -- 重新验收 ------------------------------------------------------------
    def reverify_task(self, task_id: str, reason: str = "面板：重新验收") -> dict:
        """重新验收：清除上一次验收结果回到 deployed，随即重跑部署对齐 + checks。

        与恢复推进共用 `_advance` 槽位和 `_verify_mutex`（所以进度也走同一个
        state.advance 读数）；差别只在入口先过 `store.request_reverify`，让
        deployed/verified/failed(verification)/failed(交付已部署) 都能在**不重跑
        执行器、不加 attempt** 的情况下重新验收。
        """
        from ..state import assert_reverify_transition

        try:
            current = self._store(push=True).peek(task_id)
        except (HandoffError, AttributeError):
            current = None
        if isinstance(current, dict):
            # 同步挡掉明显不合法的状态，别让按钮点了只回一句"已启动"再默默失败
            assert_reverify_transition(current, task_id)
        with self._lock:
            if self._advance_is_active(self._advance):
                raise ConflictError(f"已有恢复推进在进行: {self._advance.get('task_id')}")
            if not self._acquire_verify_mutex():
                raise ConflictError("已有部署/验收在进行（含自动验收），请等它结束")
            self._advance = {
                "task_id": task_id,
                "done": False,
                "started_at": iso(),
                "steps": [],
                "result": None,
                "message": None,
                "error": None,
            }
            slot = self._advance
        thread = threading.Thread(
            target=self._reverify_task, args=(task_id, reason), name=f"panel-reverify-{task_id}", daemon=True
        )
        try:
            thread.start()
        except Exception:
            slot["done"] = True
            slot["error"] = "后台线程启动失败"
            self._release_verify_mutex()
            raise
        return dict(self._advance)

    def _reverify_task(self, task_id: str, reason: str) -> None:
        from ..cli import cmd_deliver

        store = self._store(push=True)
        steps: list[str] = self._advance["steps"] if self._advance else []
        try:
            task = store.get(task_id)
            updated = store.request_reverify(
                task_id,
                expected_revision=task["revision"],
                reason=reason,
                actor=self.PANEL_ACTOR,
            )
            steps.append(f"重新验收：已清除验收结果回到 deployed（r{updated['revision']}）")
            args = SimpleNamespace(task_id=task_id, no_push=False)
            with contextlib.redirect_stderr(io.StringIO()):
                outcome = cmd_deliver(args, self.config)
            steps.append(f"验收：{outcome.get('result', 'unknown')}")
            self._advance.update(
                done=True,
                result=outcome.get("result"),
                message=outcome.get("message"),
                deliver=outcome,
            )
        except HandoffError as exc:
            self._advance.update(done=True, error=f"{exc.code}: {exc.message}")
        except Exception as exc:  # noqa: BLE001 - 后台线程不能崩
            self._advance.update(done=True, error=f"{type(exc).__name__}: {exc}")
        finally:
            self._release_verify_mutex()

    # -- 生命周期 ------------------------------------------------------------
    def shutdown(self) -> None:
        self._auto_stop.set()
        self._wake.set()
        with self._lock:
            active = self._active
        if active is not None and active.phase == "running":
            active.cancel_event.set()
            if active.thread is not None:
                active.thread.join(timeout=15)
        self._stop_wake_server()
