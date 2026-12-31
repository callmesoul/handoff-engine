"""StudioService：执行器换成 DSH Agent 的面板服务。

## 做法：继承 + 一处模块级常量替换

`PanelService` 把所有执行器合法性判断都写成对模块级常量 `EXECUTORS` 的比较
（`run_task` / `sessions` / `set_mode` / `state` / `_auto_resume_session` …）。
要新增一个执行器而又不改一行父类代码，最可靠的办法就是**在本进程内**把那个常量
换成含 `dsh` 的版本（见 `_install_executor_table`）。

这不是 monkey patch 别人的行为，只是拓宽一张白名单：

    handoff.panel.service.EXECUTORS   ("zcode", "codex")
        →                              ("dsh", "codex", "zcode")

原面板 `handoffctl panel` 跑在**另一个进程**里，它 import 到的仍是原来的常量，
所以这个改动对老面板零影响。两者用同一个交接仓，但执行器表互不干扰。

除此之外只覆盖两件事：

    _build_runner()   dsh 分支返回 DshAgentRunner；codex/zcode 原样交回父类
    _executor_options()  给面板提供 DSH 的可选模型（宿主实时上报）

任务列表、详情、事件、日志、执行横幅、干预续话、自动模式、验收推进……全部沿用
父类实现，所以原面板的每一条行为在 studio 里照旧存在。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from handoff.codex_runner import CODEX_SANDBOX_MODES
from handoff.config import Config
from handoff.agent_questions import AgentQuestionBridge
from handoff.conversation import public_message
from handoff.deploy import CommitAncestry, is_full_sha
from handoff.deployment_evidence import deployment_target, refresh_deployment_evidence, require_snapshot
from handoff.notification import emit_frontend_agent_question
from handoff.worker import Worker, WorkerOptions
from handoff.errors import ConfigError, ConflictError, HandoffError, SchemaError
from handoff.timeutil import iso, now, parse
from handoff.panel import service as panel_service
from handoff.panel.service import PanelService, _clean_path
from handoff.sanitize import clean
from handoff.store import Actor
from handoff.zcode_runner import PERMISSION_MODES as ZCODE_PERMISSION_MODES

from . import evidence_draft as _evidence
from . import evidence_interview as _interview
from . import dev_probe as _dev_probe
from . import auto_evidence as _auto_evidence
from .conversation import ConversationPump
from .notifier import NotificationPump
from . import session_index
from .runner import DEFAULT_ROUTE, DEFAULT_RUN_TIMEOUT_SECONDS, DshAgentRunner
from .secrets_bridge import SecretStatus, discover_docs_key, discover_notify_secret

#: studio 的执行器表。dsh 排第一：默认执行器就是它。
EXECUTORS = ("dsh", "codex", "zcode")


def session_display_title(task_id: str | None, attempt: object) -> str:
    """任务会话的显示名：任务号后 8 位 + 第几次 attempt。

    与宿主侧新建会话时写进 `session/title` 的名字保持一致，方便在会话列表、
    面板和 DSH 侧边栏里一眼对上「这是哪一单的第几次」。
    """
    tail = str(task_id or "").strip()[-8:]
    number = str(attempt or "?")
    if not tail:
        return f"attempt-{number}"
    return f"{tail}-attempt-{number}"


def _is_shared_directory(work_dir: str | None, root: str | Path) -> bool:
    """这条 `work_dir` 是「多单共用的目录」，还是「这一单自己的隔离 worktree」？

    并行是否安全，取决于「两单会不会写同一个目录」。Studio 里有两种 work_dir：

    * **共享目录**——`auto.work_dir`，或手动执行时人显式填的路径。所有任务都往
      这里写，两单并行会互相提交对方的改动，必须串行；
    * **这一单自己的隔离 worktree**——`…/.handoff-run/worktrees/<task>/attempt-<n>`。
      每单一份、互不相干，并行完全安全。

    第二类会被 `run_task` 在**续跑**时自动回填进 `work_dir`（为了让 DSH 回到
    同一个目录 resume）。早先并发判据只看「有没有值」，于是任意一单续跑就把整台
    机器压回串行，新单还会被拒。这个函数就是用来把两者分开的。

    @param work_dir - 运行记录上的目录；空表示没指定（走隔离 worktree）。
    @param root - 交接仓根，隔离 worktree 都在它下面。
    @returns 是共享目录时为 True（此时必须串行）。
    """
    text = str(work_dir or "").strip()
    if not text:
        return False
    try:
        candidate = Path(text).resolve()
        worktrees = (Path(root) / ".handoff-run" / "worktrees").resolve()
    except (OSError, RuntimeError, ValueError):
        # 路径解析失败（盘符不存在、权限）时保守当成共享目录：宁可串行，
        # 也不要让两单真去写同一个地方。
        return True
    return not candidate.is_relative_to(worktrees)


#: 两个 studio 私有自动开关的默认值。
#:
#: 单独提出来是因为它有两个用处，而且**必须是同一份**：
#:   1. `_default_state()` 写进新状态；
#:   2. `_remember_studio()` 在磁盘上的 auto 缺这些键时补回来。
#: 若第 2 处改调 `_default_state()`，它又会去读 `self.config.panel`——一个纯粹
#: 「补个缺省键」的动作被绑上了整个配置加载，测试和边界都跟着变复杂。
AUTO_EVIDENCE_DEFAULTS = {
    # 自动补证据：这一档就是「不用每次手动点」的那一段，默认开。
    "auto_evidence": True,
    # 自动前端验收：「前端已验收」是负责人签字的意思，机器不替人签，默认关。
    "auto_accept": False,
}

#: 访问权限隔离的三档，与宿主 `@deepseek-ai/dsh-sandbox` 的 SandboxMode 逐字一致。
#: dsh 走 session 的 sandbox/mode 事件；codex 走 `--sandbox`。同一组取值，两条通路。
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")

TOKEN_FILENAME = "handoff-studio.token"
ENDPOINT_FILENAME = "handoff-studio.json"
ENDPOINT_VERSION = 1
TOKEN_ENV = "HANDOFF_STUDIO_TOKEN"
URL_ENV = "HANDOFF_STUDIO_URL"


def _install_executor_table() -> None:
    """把父类模块的白名单拓宽到含 dsh（只影响本进程）。"""
    if tuple(panel_service.EXECUTORS) != EXECUTORS:
        panel_service.EXECUTORS = EXECUTORS


_install_executor_table()


def _candidate_homes() -> list[Path]:
    """DSH 配置根候选。

    handoff 常跑在 WSL、DSH 跑在 Windows 桌面；两边 `$HOME` 不是同一个目录，
    所以 WSL 下要多列一个 Windows 侧的 home。显式 DSH_HOME 永远优先。
    """
    override = (os.environ.get("DSH_HOME") or "").strip()
    if override:
        return [Path(override).expanduser()]
    homes = [Path.home() / ".dsh"]
    if Path("/proc/version").exists():
        try:
            version = Path("/proc/version").read_text(encoding="utf-8", errors="replace")
        except OSError:
            version = ""
        if "microsoft" in version.lower():
            userprofile = (os.environ.get("USERPROFILE") or "").strip()
            if userprofile:
                homes.append(Path(userprofile) / ".dsh")
            name = (os.environ.get("USERNAME") or "").strip() or Path.home().name
            if name:
                homes.append(Path("/mnt/c/Users") / name / ".dsh")
    return homes


def dsh_home() -> Path:
    return _candidate_homes()[0]


def _locate(filename: str) -> Path:
    homes = _candidate_homes()
    for home in homes:
        candidate = home / filename
        if candidate.exists():
            return candidate
    return homes[0] / filename


def discover_route() -> tuple[str, dict | None]:
    """按可靠性顺序找插件地址：显式环境变量 → 插件自公布 → DSH_WEB_URL。"""
    explicit = (os.environ.get(URL_ENV) or "").strip()
    if explicit:
        return _normalize_route(explicit), None

    endpoint_file = _locate(ENDPOINT_FILENAME)
    try:
        parsed = json.loads(endpoint_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        parsed = None
    if isinstance(parsed, dict) and parsed.get("version") == ENDPOINT_VERSION:
        url = parsed.get("url")
        if isinstance(url, str) and url.strip():
            return _normalize_route(url), parsed

    web = (os.environ.get("DSH_WEB_URL") or "").strip()
    if web:
        return _normalize_route(web.rstrip("/") + DEFAULT_ROUTE), None

    raise ConfigError(
        "找不到 DSH Studio 地址：请在 DSH 里启用 dsh-handoff-studio 插件"
        f"（它会写入 {endpoint_file}），或设 {URL_ENV}"
    )


def _normalize_route(url: str) -> str:
    """把地址规整成 `http://127.0.0.1:<port>/handoff-studio`。"""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ConfigError(f"DSH Studio 地址必须是 http(s): {url}")
    host = parts.hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1") and not host.startswith("127."):
        raise ConfigError(f"DSH Studio 地址必须指向本机 loopback: {url}")
    base = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    if not path.endswith(DEFAULT_ROUTE):
        path = DEFAULT_ROUTE
    return base + path


def studio_token() -> str:
    """共享令牌：先环境变量，再令牌文件（插件首次启动时生成）。"""
    value = (os.environ.get(TOKEN_ENV) or "").strip()
    if value:
        return value
    path = _locate(TOKEN_FILENAME)
    try:
        saved = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(
            f"读取 DSH Studio 令牌失败: {path}（先在 DSH 里启用 dsh-handoff-studio 插件生成令牌，"
            f"或设置环境变量 {TOKEN_ENV}）"
        ) from exc
    if not saved:
        raise ConfigError(f"DSH Studio 令牌文件为空: {path}")
    return saved


class StudioService(PanelService):
    """面板服务：默认执行器是 DSH Agent，可选的模型来自 DSH 宿主。"""

    def __init__(self, root, config: Config, **kwargs):
        # 通知密钥要先补进环境再交给父类：父类 __init__ 里可能起唤醒监听，
        # 那条路径第一件事就是读密钥。引擎是插件 spawn 的，不继承
        # run-panel.ps1 注入的 HANDOFF_NOTIFY_SECRET，少这一步就会报
        # 「HANDOFF_NOTIFY_SECRET 或 HANDOFF_NOTIFY_SECRET_FILE 指定的密钥缺失或少于 32 字节」
        # ——而密钥其实好好躺在 secrets/notify-secret.txt 里。
        self._secret_status: SecretStatus = discover_notify_secret(root, config)
        # 验收用的 DOCS_API_KEY 是同一个问题，顺手补上（没有也不算错）
        self._docs_status: SecretStatus = discover_docs_key(root)
        # 地址解析失败不阻止面板启动：插件没装/没启用时，人仍然要能看任务列表和
        # 日志、查状态。真正的阻塞点放在执行那一刻（_build_runner），那里报错
        # 才说得清「为什么点了执行没动」。
        self._route: str | None = None
        self._route_error: str | None = None
        self._endpoint: dict | None = None
        try:
            self._route, self._endpoint = discover_route()
        except ConfigError as exc:
            self._route_error = exc.message
        # provider 不是 run_task 的参数（父类签名固定），用线程局部状态带着它走一次。
        # 必须是 thread-local 而不是实例属性：并行执行时 run_task 与 _build_runner
        # 在同一线程里连续调用，但几个任务各自在自己的线程里跑；用实例属性后一个
        # 任务的 provider 会被另一个覆盖，于是模型被派到错的 provider（UNKNOWN_MODEL）。
        self._pending = threading.local()
        self._conversation_tasks: set[str] = set()
        self._conversation_pump: ConversationPump | None = None
        self._catalog_synced_at = 0.0
        self._catalog_error: str | None = None
        # 自动补证据的冷却表与最近动作（供 /api/state 展示「刚才做了什么 / 为什么没动」）。
        # 与父类的 _sweep_cooldown 分开：那个管交付链推进，这个管证据采集。
        self._auto_evidence_cooldown: dict[str, float] = {}
        self._auto_evidence_history: list[dict] = []
        self._studio_state_path = Path(root) / ".handoff-run" / "studio-state.json"
        super().__init__(root, config, **kwargs)
        # 父类的 __init__ 会用 panel-state.json 建 self.state_path 并读一次旧状态；
        # 这里改指 studio 自己的文件，再用它的校验逻辑重读一遍。放在 super() 之后
        # 是因为 state_path 由父类赋值，之后的操作（所有 _save_state/_reclaim）都走它。
        self.state_path = self._studio_state_path
        self._panel_state = self._load_state()
        # 完成通知的「第二段」：store 只把 task.completed 写进本机 outbox，真正
        # 签名投递是另一个常驻进程做的事（原面板由 run-backend.ps1 拉起
        # handoffctl notifier）。studio 引擎是插件 spawn 的单个进程，没人起它，
        # 于是「恢复推进」把任务推进到 verified 之后，通知永远停在 pending。
        # 这里把这半段搬进引擎自己。
        self._notifications = NotificationPump(
            self.root,
            config.notifications,
            logger=lambda message: self._pump_log(message),
        )
        self._notifications.start()
        # 唤醒监听现在与模式无关(半自动也要常开 8788),这句初值在任何模式下都适用,
        # 构造完到真正 bind 之间只是一瞬,`resume_saved_mode()` 起来后会覆盖成真实地址。
        self._wake_status = {"ok": False, "reason": "重启后尚未启动，等待恢复唤醒监听"}
        # 自动补证据线程。**刻意不挂在父类的 auto 循环上**：
        #   * 父类的循环只在 `mode == auto` 时跑「交付链推进」，而任务卡在
        #     `deployed/awaiting_business_evidence` 是验收阶段的事，与「是否自动
        #     认领新单」无关；手动模式下它照样应该把已经交付的单收尾。
        #   * 这一段的动作是只读取数 + 可选的模型调用，不占用执行器槽位，
        #     不需要跟 delivery 抢并行令牌。
        # 开关是 `auto.auto_evidence`，默认开。
        self._auto_evidence_stop = threading.Event()
        self._auto_evidence_thread: threading.Thread | None = None
        self._ensure_auto_evidence_loop()
        # 部署联动：部署控制台报告工作流成功后的推进记录。最多保留最近 10 条，
        # 由 /api/state 暴露给工作台（状态文件只写最近 5 条，方便重启后查看）。
        self._deploy_link_lock = threading.Lock()
        self._deploy_link_thread: threading.Thread | None = None
        self._deploy_link_history: list[dict] = []

    def start_conversations(self) -> None:
        if self._conversation_pump is None:
            self._conversation_pump = ConversationPump(self, studio_token)
        self._conversation_pump.start()

    def task_conversation(self, task_id: str) -> dict:
        pump = self._conversation_pump or ConversationPump(self, studio_token)
        return pump.history(task_id)

    def act_on_conversation(self, task_id: str, payload: dict, *, approve: bool) -> dict:
        self._require_backend("审批协作消息")
        if set(payload) != {"message_id"} or not isinstance(payload["message_id"], str):
            raise SchemaError("审批请求只允许 message_id")
        if self._conversation_pump is None:
            raise ConfigError("Studio 协作服务未启动")
        row = self._conversation_pump.act(task_id, payload["message_id"], approve=approve)
        return {"message": public_message(row)}

    def _strict_conversation_runner(self, session_id: str) -> DshAgentRunner:
        return DshAgentRunner(
            bridge_url=self._require_route(), token=studio_token(),
            log_dir=self.root / ".handoff-run" / "logs", timeout_seconds=3600,
            sandbox="workspace-write", resume_session=session_id, strict_resume=True,
        )

    def _execute_conversation_change(self, row: dict, runner: DshAgentRunner, cancel: threading.Event) -> None:
        if self.config.panel.conversation_changes is not True or cancel.is_set():
            return
        options = WorkerOptions(
            worker_id=self.config.panel.worker_id, target_role="backend",
            lease_seconds=180, store_sync_wait_seconds=0,
            auto_merge=False, wait_deployment=False, auto_commit=False, keep_worktree=True,
            auto_retry=False, notify_session_on_conflict=False,
        )
        worker = Worker(
            self.root, self.config, options, store=self._store(), codex=runner, host=self._host,
            logger=self._pump_log, cancel_event=cancel,
        )
        worker.claim_and_process(row["delivery"]["task_id"], conversation_claim_id=row["claim_id"])

    def _reserve_conversation(self, task_id: str) -> bool:
        with self._lock:
            if task_id in self._conversation_tasks or any(
                run.task_id == task_id for run in self._running_runs()
            ):
                return False
            self._conversation_tasks.add(task_id)
            return True

    def _release_conversation(self, task_id: str) -> None:
        with self._lock:
            self._conversation_tasks.discard(task_id)

    def _pump_log(self, message: str) -> None:
        """通知线程的日志：有执行中的 run 就并进它的实况，否则只留在泵的状态里。"""
        active = self._active
        if active is not None:
            try:
                active.logs.append(f"[{time.strftime('%H:%M:%S')}] {message}")
            except Exception:  # noqa: BLE001 - 记日志失败不能影响投递
                pass

    # -- 状态文件：studio 独占 ------------------------------------------------
    def _require_route(self) -> str:
        if self._route is None:
            # 每次现查一次：插件可能是面板启动之后才装好的
            try:
                self._route, self._endpoint = discover_route()
                self._route_error = None
            except ConfigError as exc:
                self._route_error = exc.message
            if self._route is None:
                raise ConfigError(self._route_error or "DSH Studio 地址未知")
        return self._route

    def sync_catalog(self, *, force: bool = False, min_interval: float = 20.0) -> dict:
        """从 DSH 拉一次实时模型目录。

        `/api/state` 会被面板每 3 秒打一次，不能每次都去问宿主；默认 20 秒一次，
        并且失败只记一段原因、不抛错——面板要能显示「读不到模型」而不是整页报错。
        """
        now = time.monotonic()
        if not force and now - self._catalog_synced_at < min_interval:
            return self.studio_models()
        try:
            route = self._require_route()
            from handoff.http_client import HttpClient

            client = HttpClient(timeout=10, allow_private=True, retries=0)
            response = client.request(
                "GET",
                f"{route}/models",
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {studio_token()}",
                },
            )
            if response.status != 200:
                raise ConfigError(
                    f"DSH 模型目录不可用（HTTP {response.status}）：{response.body[:200]}"
                )
            payload = json.loads(response.body or "{}")
            self.remember_catalog(payload.get("catalog") or {})
            self._catalog_error = None
        except (ConfigError, HandoffError, ValueError, OSError) as exc:
            self._catalog_error = getattr(exc, "message", None) or str(exc)
        finally:
            self._catalog_synced_at = now
        return self.studio_models()

    # -- 默认执行器 ----------------------------------------------------------
    def _default_executor(self) -> str:
        """studio 的默认执行器恒为 dsh。

        刻意不跟随 `config/panel.yaml` 的 `default_executor`：那个值属于原面板的
        语义（zcode/codex 子进程），studio 的定位就是「用 DSH 的模型干活」。共用一份
        panel.yaml 时读它，会让人以为配了 codex 却实际在跑 DSH。
        """
        return "dsh"

    def _ensure_executor(self, executor: str | None) -> str:
        name = (executor or "").strip() or self._default_executor()
        if name not in EXECUTORS:
            raise ConfigError(f"未知执行器: {name!r}（可选: {', '.join(EXECUTORS)}）")
        return name

    def _default_state(self) -> dict:
        state = super()._default_state()
        auto = state.setdefault("auto", {})
        auto["executor"] = self._default_executor()
        # 候选模型链：主模型额度用完/不可用时按顺序换下一个（空 = 不换）。
        # 放在默认状态里，父类 set_mode 的「只合并已知键」白名单才会收下它。
        auto["fallback_models"] = []
        # 不继承 config/panel.yaml 的 default_work_dir：那意味着「不建隔离 worktree，
        # 直接改真实项目目录并自动提交」。原面板这么配是它的使用者决定的；
        # studio 默认走隔离 worktree + 分支 + PR，要目录模式必须在 studio 自己的
        # 状态里显式选一次。
        auto["work_dir"] = None
        # 目录模式默认自动提交并推送（只提交任务改动清单里的文件，提交信息由 AI 写）。
        # 2026-12-23 之前默认 False，曾把整单改动留在工作区不提交：交付缺 head_sha，
        # 「恢复推进」报「任务缺少 head_sha（改动尚未提交）」，只能人工提交后
        # record-result 补录。隔离 worktree 模式下自动提交是安全的（只碰本任务
        # 自己的 worktree），所以默认改回 True；真要人先 review 再提交，在
        # 执行配置里显式取消勾选即可。
        auto["auto_commit"] = True
        # 并行任务数：只在隔离 worktree 模式下生效（见 _max_concurrent_runs）。
        # 默认 1，与旧行为一致——并行要人显式打开，因为它会同时占用多份模型额度。
        auto["max_parallel"] = 1
        # 自动模式那个模型属于哪个 provider。父类的 auto 白名单里没有它，所以
        # 必须先声明在这里，set_mode 的「只合并已知键」才会收下——否则自动派单
        # 只拿得到 model，同名多路由时必报「不属于 provider」。
        auto["provider"] = None
        # 自动补证据 / 自动前端验收：见 AUTO_EVIDENCE_DEFAULTS 的说明。
        auto.update(AUTO_EVIDENCE_DEFAULTS)
        state.setdefault("studio", {})
        return state

    def _load_state(self) -> dict:
        """父类只认 `mode` / `auto`，其它键一律丢掉。

        studio 自己的模型选择额外存在同一个文件的 `studio` 键里，所以这里读一遍
        原始 JSON 再合并回来——不覆盖父类的校验逻辑（非法档位仍然被清掉）。
        """
        state = super()._load_state()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return state
        studio = raw.get("studio") if isinstance(raw, dict) else None
        if isinstance(studio, dict):
            state["studio"] = studio
        # fallback_models / max_parallel 是 studio 的字段，但它们跟着「自动配置」
        # 存在 auto 里；父类只合并它自己认识的 auto 键，不补这一步就会在重启后
        # 把候选链与并行数一起清空。
        auto = raw.get("auto") if isinstance(raw, dict) else None
        if isinstance(auto, dict):
            if "fallback_models" in auto:
                state["auto"]["fallback_models"] = self._clean_fallback_list(auto["fallback_models"])
            if "max_parallel" in auto:
                try:
                    value = int(auto["max_parallel"])
                except (TypeError, ValueError):
                    value = 1
                state["auto"]["max_parallel"] = max(1, min(value, self.MAX_PARALLEL_LIMIT))
            # auto.provider 同理：父类不认识它，不自己合并回来，重启后自动模式
            # 就只剩 model、没有 provider，同名多路由时又派不出去。
            if "provider" in auto:
                raw_provider = auto["provider"]
                state["auto"]["provider"] = (
                    raw_provider.strip()
                    if isinstance(raw_provider, str) and raw_provider.strip()
                    else None
                )
            # 两个自动开关也只有 studio 认识：不合并回来，重启后就悄悄变回默认，
            # 人明明关掉过「自动补证据」却又被它改了交接仓。
            for key in ("auto_evidence", "auto_accept"):
                if key in auto:
                    state["auto"][key] = auto[key] is True
        return state

    @staticmethod
    def _clean_fallback_list(value) -> list[dict]:
        """把状态文件里的候选链清洗成 [{provider, model, effort}]。

        手改坏的条目（少 model、类型不对）不该让整个服务起不来：丢掉它，其余
        照常。目录层面的校验在 `_fallback_chain()` 里做，那一步需要实时目录。
        """
        if not isinstance(value, list):
            return []
        out = []
        for item in value:
            if not isinstance(item, dict):
                continue
            model = str(item.get("model") or "").strip()
            if not model:
                continue
            out.append(
                {
                    "provider": str(item.get("provider") or "").strip() or None,
                    "model": model,
                    "effort": str(item.get("effort") or "").strip() or None,
                }
            )
        return out

    # -- 模式 ----------------------------------------------------------------
    def set_mode(self, payload: dict) -> dict:
        """切模式 / 存自动配置。多接两个字段：`auto.fallback_models` 与 `auto.max_parallel`。

        父类只认识它自己那几个 auto 键，这两个会被它的白名单过滤掉
        （合并时 `if k in merged` 才收）。所以这里先校验并塞进 auto 补丁，
        再交给父类——父类照旧做 mode / executor / session_strategy / sandbox 的
        校验与落盘，我们这两个键只是「已经清洗过的额外键」。

        校验失败必须**先于**落盘报错：半套配置比没有配置更难排查。
        """
        if isinstance(payload, dict):
            auto_patch = payload.get("auto")
            if isinstance(auto_patch, dict):
                patch = dict(auto_patch)
                if "fallback_models" in patch:
                    raw = patch["fallback_models"]
                    if raw is not None and not isinstance(raw, list):
                        raise SchemaError("auto.fallback_models 只能是数组或 null")
                    cleaned = self._clean_fallback_list(raw or [])
                    # 显式给了内容却一条都留不下（比如全是空 model），说明写错了；
                    # 空数组是有意义的（用户清空了候选链），不能当成错误。
                    if raw and not cleaned:
                        raise SchemaError("auto.fallback_models 里的每一条都需要一个非空的 model")
                    patch["fallback_models"] = cleaned
                if "max_parallel" in patch:
                    raw = patch["max_parallel"]
                    if raw is None:
                        patch["max_parallel"] = 1
                    else:
                        try:
                            value = int(raw)
                        except (TypeError, ValueError):
                            raise SchemaError("auto.max_parallel 必须是整数") from None
                        if value < 1:
                            raise SchemaError(
                                f"auto.max_parallel 至少是 1（当前 {value}）"
                            )
                        # 超过硬顶不报错，夹到上限：这是「想要更多并发」而不是写错，
                        # 拒绝保存只会让人以为配置没生效。
                        patch["max_parallel"] = min(value, self.MAX_PARALLEL_LIMIT)
                payload = {**payload, "auto": patch}
        result = super().set_mode(payload)
        # 父类的 set_mode 用白名单合并 auto：`if k in merged` 才收。一旦运行进程
        # 加载的父类版本比这里旧（_default_state 里没有 max_parallel / provider），
        # clean 过的值会被静默丢掉，界面上就表现为「保存了却还是 1」。studio 自己
        # 的字段自己兜底写入并落盘，不依赖父类是否认识它。
        if isinstance(payload, dict):
            patch = payload.get("auto")
            if isinstance(patch, dict):
                own: dict = {}
                if "max_parallel" in patch:
                    own["max_parallel"] = patch["max_parallel"]
                if "provider" in patch:
                    raw = patch["provider"]
                    own["provider"] = (
                        raw.strip() if isinstance(raw, str) and raw.strip() else None
                    )
                for key in ("auto_evidence", "auto_accept"):
                    if key in patch:
                        own[key] = patch[key] is True
                if own:
                    with self._lock:
                        self._panel_state["auto"].update(own)
                        self._save_state()
                    result["auto"].update(own)
        # 开关改了要立刻生效：关掉就让线程停下来，重新打开就把它拉起来。
        # 只改文件不启停的话，人关掉开关后线程照旧每 60 秒写一次交接仓——
        # 那是最容易被当成「开关坏了」的行为。
        if "auto_evidence" in result.get("auto", {}):
            if self._auto_evidence_enabled():
                self._ensure_auto_evidence_loop()
            else:
                self._auto_evidence_stop.set()
        # 半自动:父类切到手动会顺手停掉唤醒监听,但那停掉的是「自动认领」而不是
        # 「收单」。前端推来的 task.created 由 WakeServer 自己落 inbox,只要 8788
        # 在听就收得到,所以这里立刻把它补回来,别让端口跟着模式一起黑掉。
        if self._panel_state.get("mode") != "auto":
            self._ensure_wake_listener()
            result["wake_listener"] = dict(self._wake_status)
        return result

    def resume_saved_mode(self) -> dict:
        """按落盘的 `mode` 把自动模式的运行时部件补起来。

        ## 为什么需要这一步

        父类只在 `set_mode()` 里调 `_ensure_auto_loop()`（`PanelService` 内唯一调用点），
        而 studio 引擎是插件按需 spawn 的，命令行没有 `--mode`，构造时也不会调
        `set_mode`。于是重启后状态文件里明明是 `mode: auto`，自动线程和 8788
        唤醒监听却都不存在——面板上「全自动」亮着，端口是黑的。人只能手动切走
        再切回，用一次 `set_mode` 把它拽起来，这就是「每次重启都要来回切一下」的原因。

        原面板没这个问题是因为它的启动脚本固定带 `--mode auto`，`cmd_panel` 里
        显式 `set_mode` 了一次。这里把同一个动作补在引擎自己身上：存的是 auto，
        起来就恢复 auto，不需要人工再点一次。

        手动模式也把唤醒监听拉起来（半自动：只收单，不认领），只是不建自动线程。
        """
        if self._panel_state.get("mode") != "auto":
            # 半自动(手动)也要把 8788 拉起来:重启后前端照样能推单,只是任务停在
            # open 等人点执行,不会自动认领。收单与认领从此解耦。
            self._ensure_wake_listener()
            return self.state()
        if self._auto_thread is not None and self._auto_thread.is_alive():
            return self.state()
        self._ensure_auto_loop()
        return self.state()

    def _ensure_wake_listener(self) -> None:
        """把 8788 唤醒监听拉起来(幂等)。

        「半自动」= 收单与认领解耦:前端推来的 `task.created` 由 WakeServer 自己
        落 inbox,只要端口在听就收得到;认不认领才由 `mode` 决定。手动模式下任务
        停在 open 等人点「执行」,不会自动跑——这正是半自动与全自动的区别。

        所以唤醒监听不再挂在自动线程上:切模式、重启恢复都会走到这里。
        """
        if self._wake_server is None:
            self._start_wake_server()

    def _start_wake_server(self) -> None:
        """幂等版:已经起过就直接返回。

        父类的 `_start_wake_server` 不判重,而半自动下手动模式已经绑过 8788,
        切回全自动时自动线程会再调一次——第二次 bind 必然失败,反而把
        `wake_listener` 写成失败原因,端口明明好好的。判重放在最前面,
        真实失败(端口被旧 worker 占着)仍由父类照常记原因。
        """
        if self._wake_server is not None:
            return
        super()._start_wake_server()

    # -- 并发 ----------------------------------------------------------------
    #: 并行上限的硬顶。再多也没意义：每个并行任务都要独占一份模型会话、
    #: 一份 worktree、一次 git push，本机资源先撑不住，而面板也看不过来。
    MAX_PARALLEL_LIMIT = 8

    #: 同一单两次「自动补证据」之间的最小间隔。一次动作包含只读探测 + 可能的
    #: 模型调用 + 写交接仓 Git + 一轮 deliver（含部署等待），远不止几秒；
    #: 90 秒足够走完一轮，又不至于失败后长时间不重试。
    AUTO_EVIDENCE_COOLDOWN_SECONDS = 90.0

    def _parallel_requested(self) -> int:
        """自动配置里要求的并行数（已夹到 1..MAX_PARALLEL_LIMIT）。"""
        raw = (self._panel_state.get("auto") or {}).get("max_parallel")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return 1
        return max(1, min(value, self.MAX_PARALLEL_LIMIT))

    def _max_concurrent_runs(self) -> int:
        """同时最多跑几个任务。

        **只有隔离 worktree 模式下才 >1。** 判据是「每个任务是否独占一份工作区」：

        - 隔离 worktree（`auto.work_dir` 为空）：每个任务一个目录 + 一条分支，
          互不相干，可以并行。共享的那份 repo cache 由 workspace 的 cache 锁串起来。
        - 指定目录（`auto.work_dir` 非空）：所有任务写**同一个**目录。两个 agent
          同时改，后交付的那个 `git add -A` 会把对方的改动一起提交，路径 gate 也
          就查不出谁改了什么。这种模式必须单并发。

        并行数来自 `auto.max_parallel`（面板「自动配置」里那一栏），默认 1。

        注意这是**自动派单**的容量：手动执行不受它约束（人一次只点一单），
        但如果某个任务被指定了**共享目录**（`auto.work_dir`，或手动执行时人
        显式填的目录），并行就必须关掉——那几单会写同一个目录。

        ## 续跑回填的 cwd 不算共享目录（真机 bug）

        续跑「继续上次会话」时，`run_task` 会把上一轮的会话 cwd 塞进 `work_dir`，
        为的是让 DSH 回到同一个目录 resume。那个 cwd 是**这一单自己的隔离
        worktree**（`…/worktrees/<task>/attempt-<n>`），不是别人共用的目录。

        早先这里只看「run.work_dir 有没有值」，于是任意一单续跑就把整个进程
        压回串行，并且只要它还跑着，新单永远被拒——表现就是配了 5 并行，
        点新任务却报「已有任务在执行: ho-…（dsh），等它结束或先取消」。
        所以判据要区分「共享目录」与「这一单自己的 worktree」。
        """
        requested = self._parallel_requested()
        if requested <= 1:
            return 1
        if (self._panel_state.get("auto") or {}).get("work_dir"):
            return 1
        # 有单正在以「指定目录」方式跑时，并行会让新单和它抢同一个目录。
        # 判据看运行记录里的 work_dir，而不是配置：手动执行可以单独指定目录。
        # 但「这一单自己的隔离 worktree」不占这条限制——那是续跑自动回填的路径，
        # 每单一份、互不相干。
        with self._lock:
            for run in self._runs:
                if run.phase == "running" and _is_shared_directory(run.work_dir, self.root):
                    return 1
        return requested

    def _auto_busy_task(self) -> str | None:
        """自动派单的串行闸：只认**别的执行器**占着的单，不认本面板自己正在跑的。

        父类的实现把所有带新鲜心跳的 claimed/in_progress/verifying 都当作「有人在
        处理」，于是并发模式下第一单刚被本面板认领（进了 `_runs`、带心跳），第二单
        就被这个闸拦下——capacity 明明是 3，实际永远只跑 1 个。这正是「配了 2 并发
        却看不到第二条」的根因。

        闸的目的是防止面板与常驻 worker 抢同一批任务，不是限制面板自己的并发。
        本面板自己跑的单已经在 `_running_runs()` / capacity 闸里正确计数（而且同一
        task_id 的重复派发在 `run_task` 里另有拦截），这里把它们排除掉即可。
        单并发行为不变：capacity=1 时闸 1 会 join 等收尾，本方法放行也派不出第二条。
        """
        try:
            tasks = self._store().peek_tasks(
                status=list(panel_service._AUTO_BUSY_STATUSES)
            )
        except HandoffError:
            return None
        with self._lock:
            own_ids = {run.task_id for run in self._running_runs()}
        for task in tasks:
            if task["id"] in own_ids:
                continue
            heartbeat_at = (task.get("claim") or {}).get("heartbeat_at")
            if not heartbeat_at:
                continue
            try:
                age = (now() - parse(heartbeat_at)).total_seconds()
            except (ValueError, TypeError):
                continue
            if 0 <= age < panel_service._AUTO_BUSY_MAX_AGE_SECONDS:
                return task["id"]
        return None

    def _dispatch_note(self) -> str:
        """给面板的一句话：现在是几并发、为什么（诊断「为什么没并行」用）。"""
        requested = self._parallel_requested()
        effective = self._max_concurrent_runs()
        if effective > 1:
            return f"隔离 worktree 模式：最多 {effective} 单并行"
        if requested > 1 and (self._panel_state.get("auto") or {}).get("work_dir"):
            return f"指定目录模式必须串行（配置里写了 {requested} 并行，已按 1 执行）"
        if requested > 1:
            return f"有单正在指定目录里跑，暂时串行（配置里写了 {requested} 并行）"
        return "单并发"

    # -- 执行器构造 ----------------------------------------------------------
    def _run_timeout_seconds(self) -> float:
        """这一轮 Agent 的时间预算（秒）。

        刻意**不**复用 `config.codex.timeout_seconds`：那个值是给 codex 子进程
        设的 1 小时上限，而 DSH 这边跑的是「读仓库 + 改代码 + 跑全量测试」，
        一单做到一半就被判超时（真机上出现过「DSH 执行超时（3600s）」）会把这
        一轮的产物整个作废。

        取值优先级：
          1. 环境变量 `HANDOFF_STUDIO_RUN_TIMEOUT`（秒）—— 插件 spawn 引擎时注入，
             也方便人在不改配置的情况下临时调；
          2. `runner.DEFAULT_RUN_TIMEOUT_SECONDS`（12 小时）。

        非法/非正数一律回退默认值：一个填错的环境变量不该让整单跑不了。
        """
        raw = (os.environ.get("HANDOFF_STUDIO_RUN_TIMEOUT") or "").strip()
        if raw:
            try:
                value = float(raw)
            except ValueError:
                value = 0.0
            if value > 0:
                return value
        return float(DEFAULT_RUN_TIMEOUT_SECONDS)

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
        if executor != "dsh":
            return super()._build_runner(
                executor,
                resume_session_id=resume_session_id,
                permission_mode=permission_mode,
                codex_sandbox=codex_sandbox,
                on_event=on_event,
                model=model,
                effort=effort,
                sandbox=sandbox,
            )
        studio = self._studio_state()
        # 派给谁必须在这里规整一次:手动执行与自动模式都从这条路走,而后者的
        # model/effort 直接来自自动配置,根本不经过 run_task 里的那几道校验。
        target_model, target_provider, target_effort = self._dispatch_target(
            model or studio.get("model"),
            getattr(self._pending, "provider", None) or studio.get("provider"),
            effort or studio.get("effort"),
        )
        # 最后一道保险：宿主 `AgentModel.current()` 要求 provider 和 model 同时
        # 非空，否则第一条 turn 就抛「has no provider/model」。_dispatch_target
        # 已经尽力补了，这里再兜一次——带着 model 派出去却漏了 provider，等于
        # 让整单在开工前就已经死了，而这完全可以在这里拦下。
        if target_model and not target_provider:
            rows = studio.get("models") or []
            candidates = self._providers_for_model(target_model, rows)
            if candidates:
                target_provider = candidates[0]
            else:
                raise ConfigError(
                    f"模型 {target_model!r} 没有可用的 provider，无法派单；"
                    "请先在面板里重新选择模型"
                )
        runner = DshAgentRunner(
            bridge_url=self._require_route(),
            token=studio_token(),
            # 这一单 Agent 的时间预算：12 小时（见 _run_timeout_seconds），
            # 不是 codex 子进程那个 1 小时。
            timeout_seconds=self._run_timeout_seconds(),
            log_dir=self.root / ".handoff-run" / "logs",
            model=target_model,
            provider=target_provider,
            effort=target_effort,
            # 候选模型链：主模型额度用尽/不可用时按顺序换下一个。只对 dsh 有意义
            # （codex/zcode 的模型来自各自的配置文件，换模型那条路在父类里）。
            fallbacks=self._fallback_chain(),
            # 访问权限隔离：面板/自动模式选的档位，留空则跟随部署默认
            sandbox=sandbox,
            permission_mode=permission_mode,
            resume_session=resume_session_id,
            on_event=on_event,
            # 会话索引：让「继续上次会话」能找到 dsh 这一轮用过的会话
            session_index=session_index.index_path(self.root),
        )
        # Native ask_user_question suspends the same Agent turn.  Persist that
        # question before waking the original frontend session; agent and panel
        # answers both return to the same suspended tool.
        runner.question_bridge = AgentQuestionBridge(
            self._store(), emit=runner._emit,
            notify=lambda task, base, question_id, *, deadline_at: emit_frontend_agent_question(
                self.root, self.config.notifications, task, base, question_id, deadline_at=deadline_at,
            ),
        )
        return runner

    def _conflict_resolver_for(self, runner):
        """Use a tool-free DSH model call even when the original runner was not DSH."""
        from .conflict_runner import conflict_sandbox_runner

        def resolve(original, *args, **kwargs):
            selected = original if isinstance(original, DshAgentRunner) else self._build_runner("dsh")
            return conflict_sandbox_runner(selected, *args, **kwargs)
        return resolve

    # -- AI 证据草稿 ----------------------------------------------------------
    def evidence_options(self) -> dict:
        """「AI 生成证据」弹窗要的选项：和跑实现用的是同一份模型目录。

        刻意**不**复用 run_options 里 codex/zcode 那两个执行器：证据草稿是纯文本
        生成，只需要能路由到模型的 provider+model+effort，多给执行器只会让人
        以为可以拿 codex 的模型来写证据。
        """
        studio = self._studio_state()
        models = list(studio.get("models") or [])
        chosen = studio.get("model")
        chosen_provider = studio.get("provider")
        return {
            "executor": "dsh",
            "models": models,
            "selected_model": chosen,
            "selected_provider": chosen_provider,
            "efforts": self._efforts_for(chosen, chosen_provider),
            "selected_effort": studio.get("effort"),
            "max_length": _evidence.MAX_LENGTH,
            "min_length": _evidence.MIN_LENGTH,
        }

    def generate_evidence(
        self,
        task_id: str,
        *,
        model: str | None = None,
        provider: str | None = None,
        effort: str | None = None,
        attempt: int | None = None,
        submit: bool = False,
        deliver_after: bool = False,
        facts: dict | None = None,
        body: str | None = None,
    ) -> dict:
        """用选定的模型+思考档位写一版业务证据草稿，可选直接提交并重跑验收。

        为什么要人显式给 model/provider：宿主的 `AgentModel.current()` 要求两者
        同时非空，空 provider 不是「跟随」而是必炸。这里沿用 `_dispatch_target`
        做同样的规整，然后**当且仅当**人明确要提交时才写进交接仓。

        `submit=False`（默认）只返回草稿给人看。证据一旦提交会进 Git 历史，
        自动提交会让人在没读过的情况下把模型编的事实写进交接仓——这正是本项目
        反复强调不能做的事。

        `body`：调用方已经有的最终文本（人改过的，或纯手工粘贴的）。给了就
        **不再调模型**——重新生成会把人改的内容冲掉。
        `attempt` 是编辑器打开时的轮次；避免把旧稿生成或提交到新轮次。
        """
        task = self._store(push=False).peek(task_id)
        if not isinstance(task, dict) or task.get("id") != task_id:
            raise HandoffError(f"任务不存在: {task_id}")
        if attempt is not None and (type(attempt) is not int or attempt != task.get("attempt")):
            raise ConflictError(f"共享报告轮次已变化（当前第 {task.get('attempt')} 轮），请重新打开报告")

        supplied = (body or "").strip()
        if supplied:
            draft = _evidence.from_report(supplied, task=task)
            out = {
                "id": task_id,
                "attempt": task.get("attempt"),
                "status": task.get("status"),
                "model": None,
                "provider": None,
                "effort": None,
                "body": draft["body"],
                "length": len(draft["body"]),
                "ok": draft["ok"],
                "error": draft["error"],
                "warnings": draft["warnings"],
                "generated": False,
                "submitted": False,
                "deliver": None,
            }
        else:
            out = self._draft_with_model(
                task, model=model, provider=provider, effort=effort, facts=facts
            )

        if not out["ok"] or not submit:
            return out
        if task.get("status") != "deployed":
            raise ConflictError(f"只有 deployed 状态才能补交证据（当前 {task.get('status')}）")
        out["submit"] = self._submit_evidence_text(task_id, out["body"], attempt=task["attempt"])
        out["submitted"] = True
        if deliver_after:
            try:
                out["deliver"] = self.deliver(task_id)
            except HandoffError as exc:
                # 报告已写入；验收无法启动不应让用户误以为保存失败。
                out["deliver_error"] = str(exc)
        return out

    def _call_model(
        self,
        prompt: str,
        *,
        model: str | None,
        provider: str | None,
        effort: str | None,
        what: str,
    ) -> tuple[str, tuple]:
        """调一次无工具模型，返回 (文本, (model, provider, effort))。

        生成证据和问答采集共用这一段：两者都只需要「给一段提示词，拿回文本」，
        差别只在提示词和拿回文本后的处理。
        """
        studio = self._studio_state()
        target_model, target_provider, target_effort = self._dispatch_target(
            model or studio.get("model"),
            provider or studio.get("provider"),
            effort or studio.get("effort"),
        )
        if not target_model or not target_provider:
            raise ConfigError(
                "请先在弹窗里选择模型（provider 与 model 必须成对），否则无法调用模型"
            )

        from handoff.http_client import HttpClient

        client = HttpClient(
            timeout=float(self.config.codex.timeout_seconds), allow_private=True, retries=0
        )
        response = client.request(
            "POST",
            f"{self._require_route()}/evidence/draft",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {studio_token()}",
            },
            body=json.dumps(
                {
                    "prompt": prompt,
                    "provider": target_provider,
                    "model": target_model,
                    **({"effort": target_effort} if target_effort else {}),
                }
            ),
        )
        if response.status != 200:
            raise HandoffError(f"{what}失败（HTTP {response.status}）：{clean(response.body, 400)}")
        payload = json.loads(response.body or "{}")
        return str(payload.get("text") or ""), (target_model, target_provider, target_effort)

    def interview_evidence(
        self,
        task_id: str,
        *,
        model: str | None = None,
        provider: str | None = None,
        effort: str | None = None,
        known: str | None = None,
        qa: list[dict] | None = None,
    ) -> dict:
        """问「还缺哪些观测数据」，让人去取。

        与 `generate_evidence` 的差别：那条路径假设数据已在手上，直接写正文；
        这条路径假设**数据不在手上**，先出问题清单。

        `qa` 是「问题 → 回答」的累积记录。传进来会并进 `known` 再问一次，这样
        第二轮只会问**还没答**的部分，不会从头重复。
        """
        task = self._store(push=False).peek(task_id)
        if not isinstance(task, dict) or task.get("id") != task_id:
            raise HandoffError(f"任务不存在: {task_id}")

        if task.get("require_business_evidence") is not True:
            raise ConflictError("这单没有要求业务证据，不需要采集问答数据")

        context = _interview.merge_answers(known, qa or [])
        facts = {"rejection": self._evidence_rejection(task)}
        prompt = _interview.build_questions_prompt(task, facts, known=context)
        text, target = self._call_model(
            prompt, model=model, provider=provider, effort=effort, what="生成问题清单"
        )
        questions = _interview.parse_questions(text)
        return {
            "id": task_id,
            "attempt": task.get("attempt"),
            "status": task.get("status"),
            "model": target[0],
            "provider": target[1],
            "effort": target[2],
            "questions": questions,
            "count": len(questions),
            "done": len(questions) == 0,
            "raw": text[:4000],
            "answered": context,
            "message": (
                "所需数据已齐备，可以生成证据了"
                if not questions
                else f"还需要 {len(questions)} 项数据"
            ),
        }

    def save_session_cookie(self, raw: str) -> dict:
        """把用户贴进来的会话写进交接仓。

        面板提供这一步是因为「让人去改文件」并不现实：路径要记、Set-Cookie 属性
        要剥、格式还容易错。让他贴进来，由这里统一收拾。
        """
        return _dev_probe.write_cookie(Path(self.config.root), raw)

    def probe_dev(
        self,
        task_id: str,
        *,
        payment_id: int | None = None,
        keyword: str | None = None,
    ) -> dict:
        """用交接仓里的会话 cookie 直接去 dev 取只读观测。

        存在的意义：原来的流程要人自己开 DevTools、找请求、复制 JSON 再贴回来。
        那一步既费事又容易贴错（比如把整串 Set-Cookie 当请求头）。会话本来就在
        本地，取数应该由服务端做。**只读**，且 cookie 不会出现在返回值里。
        """
        task = self._store(push=False).peek(task_id)
        if not isinstance(task, dict) or task.get("id") != task_id:
            raise HandoffError(f"任务不存在: {task_id}")

        deployment = task.get("deployment") or {}
        base_url = str(deployment.get("url") or "").rstrip("/")
        if not base_url:
            raise ConflictError("任务单没有记录部署地址，无法探测")

        root = Path(self.config.root)
        # paymentId 优先取需求里写明的那个；写死 86 只对某一张单成立，
        # 换一张单就会去探测别人的数据。
        pid = int(payment_id) if payment_id else _auto_evidence.payment_id_from(
            task, _dev_probe.DEFAULT_PAYMENT_ID
        )
        result = _dev_probe.probe(
            root,
            base_url,
            payment_id=pid,
            keyword=keyword,
            timeout=float(self.config.codex.timeout_seconds),
        )
        return {
            "id": task_id,
            "attempt": task.get("attempt"),
            "status": task.get("status"),
            "payment_id": pid,
            **result,
        }

    # -- 自动补证据：无人值守走完「待补证据」这一档 ---------------------------
    def auto_evidence_sweep(self) -> list[dict]:
        """扫一遍「自动检查通过、待补证据」的任务，能推的自己推完。

        这是整条链里唯一还需要人点四下（取数 / 生成 / 提交 / 验收）的地方。
        现在合成一次扫描，每一单的动作与理由都记进 `self._auto_evidence_history`
        供面板显示——**不动的也要说清为什么不动**，否则人只会看到任务一直停着。

        安全边界（与 `auto_evidence.decide` 一一对应）：

        - 只有 `deployed + awaiting_business_evidence` 且 `auto_evidence` 开着才动；
        - 探测拿不到真实观测时**什么都不写**，只记原因，等下次扫描；
        - 提交走引擎自己的 `cmd_submit_evidence`（有 attempt/状态/脱敏校验）；
        - `accept` 只在 `auto_accept` 显式打开时执行，默认不替人签字。
        """
        if not self._auto_evidence_enabled():
            return []
        try:
            tasks = self._store(push=False).peek_tasks(
                status=["deployed", "verified"]
            )
        except HandoffError:
            return []
        fired: list[dict] = []
        for task in tasks:
            task_id = task.get("id")
            if not task_id or task.get("conversation_origin"):
                continue
            if not self._auto_evidence_due(task_id):
                continue
            record = {"task_id": task_id, "at": iso(), "action": None, "reason": None, "error": None}
            try:
                outcome = self._auto_evidence_one(task)
                record.update(outcome)
                if outcome.get("action") in ("evidence", "accept", "evidence_agent"):
                    fired.append(dict(record))
            except ConflictError as exc:
                # 验收锁被占：本轮到此为止，别把后面的单也一起拖住。
                record["error"] = exc.message
                self._auto_evidence_history.append(record)
                del self._auto_evidence_history[:-10]
                break
            except (HandoffError, ConfigError) as exc:
                record["error"] = getattr(exc, "message", None) or str(exc)
            except Exception as exc:  # noqa: BLE001 - 单轮扫描失败不能带崩自动线程
                record["error"] = f"{type(exc).__name__}: {exc}"
            self._auto_evidence_history.append(record)
            del self._auto_evidence_history[:-10]
            self._auto_evidence_cooldown[task_id] = time.monotonic()
        return fired

    def _auto_evidence_enabled(self) -> bool:
        return self._panel_state["auto"].get("auto_evidence") is True

    def _auto_accept_enabled(self) -> bool:
        return self._panel_state["auto"].get("auto_accept") is True

    def _auto_evidence_due(self, task_id: str) -> bool:
        """同一单的冷却：探测要打网络、提交要写 Git，不能每轮都来一遍。"""
        last = self._auto_evidence_cooldown.get(task_id)
        if last is None:
            return True
        return (time.monotonic() - last) >= self.AUTO_EVIDENCE_COOLDOWN_SECONDS

    def _auto_evidence_one(self, task: dict) -> dict:
        """对一单执行一次决策；返回 `{action, reason, ...}`。"""
        task_id = task["id"]
        probe = None
        # 只有确实需要证据时才去探测（避免对 verified 的单白打网络请求）。
        if (task.get("status") == "deployed"
                and task.get("require_business_evidence") is True
                and not (task.get("acceptance") or {}).get("evidence_scenarios")
                and (task.get("result") or {}).get("verification_outcome")
                == _auto_evidence.AWAITING):
            probe = self._auto_probe(task)
        decision = _auto_evidence.decide(
            task, probe, auto_accept=self._auto_accept_enabled()
        )
        action = decision["action"]
        if action == "idle":
            # 声明了 evidence_scenarios 的任务不能用通用只读探测补齐（decide 仍必须
            # 返回 idle）。改为派「自动补证据执行器」：一个 DSH Agent 在 dev 上逐场景
            # 实测、写脱敏报告、submit-evidence、deliver。运行/次数由本类管理，防止
            # 无限派单；是否真的测到由执行器如实决定，不伪造。
            if _auto_evidence.scenario_evidence_needed(task):
                agent = self._auto_start_evidence_agent(task)
                if agent is not None:
                    return agent
            return {"action": "idle", "reason": decision["reason"]}

        if action == "accept":
            # 到这里说明 auto_accept 是开的、状态也确实是 verified。
            self.accept(task_id, reason="自动验收：自动检查与业务证据均已通过")
            return {"action": "accept", "reason": decision["reason"]}

        # action == "evidence"：真正写正文、提交、重跑验收。
        # 决策时已经确认过观测，这里用同一套取数顺序拿到它，保证 decide 与
        # compose 用的是同一份事实（不能一个用专用探测、一个用检查输出）。
        obs = _auto_evidence.observation(probe or {})
        if obs is None:
            obs = _auto_evidence.observation_from_endpoints(probe)
        if obs is None:
            obs = _auto_evidence.observation_from_checks(task)
        prose = self._auto_evidence_prose(task, obs)
        body = _auto_evidence.compose(task, obs or {}, prose)
        draft = _evidence.from_report(body, task=task)
        if not draft["ok"]:
            # 生成出来的正文没通过自己的脱敏/长度校验：不提交，把原因带出去。
            return {
                "action": "idle",
                "reason": f"自动生成的证据未通过校验：{draft['error']}",
                "warnings": draft.get("warnings") or [],
            }
        from handoff.acceptance_report import report_evidence_gap

        if gap := report_evidence_gap(task, draft["body"]):
            return {"action": "idle", "reason": gap, "warnings": draft.get("warnings") or []}
        submitted = self._submit_evidence_text(task_id, draft["body"], attempt=task["attempt"])
        delivered = self.deliver(task_id)
        return {
            "action": "evidence",
            "reason": decision["reason"],
            "revision": (submitted or {}).get("revision"),
            "deliver": (delivered or {}).get("result"),
            "warnings": draft.get("warnings") or [],
        }

    # -- 自动补证据执行器（场景型 evidence_scenarios） --------------------------
    #: 每个 (task_id, attempt) 最多启动几次补证据 Agent。次数达上限仍 awaiting 时
    #: 退回 idle 并写明原因，交人工处理，避免无限派单烧模型额度。
    EVIDENCE_AGENT_MAX_RUNS = 2

    def _evidence_agent_slots(self):
        """取（惰性初始化）补证据执行器的运行表/计数/锁。

        不放在 `__init__` 里：测试里的 FakeService 绕过 __init__，这里惰性建。
        """
        runs = getattr(self, "_evidence_agent_runs", None)
        if runs is None:
            runs = {}
            self._evidence_agent_runs = runs
        counts = getattr(self, "_evidence_agent_counts", None)
        if counts is None:
            counts = {}
            self._evidence_agent_counts = counts
        lock = getattr(self, "_evidence_agent_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._evidence_agent_lock = lock
        return runs, counts, lock

    def _handoffctl_hint(self) -> str:
        """给补证据执行器的 handoffctl 路径提示（找不到就回退命令名）。"""
        import shutil

        found = shutil.which("handoffctl")
        if found:
            return found
        try:
            candidate = Path(self.root).resolve().parent / "engine" / ".venv-win" / "Scripts" / "handoffctl.exe"
            if candidate.is_file():
                return str(candidate)
        except Exception:  # noqa: BLE001
            pass
        return "handoffctl"

    def _evidence_agent_summary(self) -> list[dict]:
        """给面板看的补证据执行器状态（去掉 thread 等不可序列化字段）。"""
        runs = getattr(self, "_evidence_agent_runs", None) or {}
        out: list[dict] = []
        for record in runs.values():
            item = {k: v for k, v in record.items() if k != "thread"}
            thread = record.get("thread")
            if thread is not None and hasattr(thread, "is_alive"):
                item["alive"] = bool(thread.is_alive())
            out.append(item)
        return out

    def _auto_start_evidence_agent(self, task: dict) -> dict | None:
        """为待补证的场景型任务启动一次自动补证据执行器（DSH Agent）。

        返回要写进 `_auto_evidence_history` 的记录；无法启动时返回 idle 记录。
        """
        task_id = str(task.get("id") or "")
        if not task_id:
            return None
        attempt = int(task.get("attempt") or 0)
        runs, counts, lock = self._evidence_agent_slots()
        with lock:
            current = runs.get(task_id) or {}
            if current.get("attempt") == attempt and current.get("status") == "running":
                return {"action": "idle", "reason": "自动补证据执行器运行中，等待其完成"}
            key = f"{task_id}:{attempt}"
            used = int(counts.get(key, 0))
            limit = max(1, int(getattr(self, "EVIDENCE_AGENT_MAX_RUNS", _auto_evidence.AGENT_MAX_RUNS_PER_ATTEMPT)))
            if used >= limit:
                return {
                    "action": "idle",
                    "reason": f"自动补证据执行器已运行 {used} 次仍未通过，需人工补证（evidence_gap 见任务）",
                }
            workdir = Path(self.root) / ".handoff-run" / "evidence-runs" / task_id / f"attempt-{attempt}"
            try:
                workdir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return {"action": "idle", "reason": f"创建补证据工作目录失败：{exc}"}
            prompt = _auto_evidence.build_agent_prompt(
                task, root=str(self.root), workdir=str(workdir), handoffctl=self._handoffctl_hint()
            )
            try:
                (workdir / "prompt.md").write_text(prompt, encoding="utf-8")
            except OSError as exc:
                return {"action": "idle", "reason": f"写入补证据提示词失败：{exc}"}
            record = {
                "task_id": task_id,
                "attempt": attempt,
                "run": used + 1,
                "status": "running",
                "started_at": iso(),
                "finished_at": None,
                "workdir": str(workdir),
                "result": None,
                "error": None,
            }
            thread = threading.Thread(
                target=self._evidence_agent_main,
                args=(task_id, attempt, str(workdir), prompt),
                name=f"studio-evidence-agent-{task_id}",
                daemon=True,
            )
            record["thread"] = thread
            runs[task_id] = record
            try:
                thread.start()
            except Exception as exc:  # noqa: BLE001
                record["status"] = "failed"
                record["finished_at"] = iso()
                record["error"] = f"线程启动失败：{exc}"
                return {"action": "idle", "reason": record["error"]}
            counts[key] = used + 1
        return {
            "action": "evidence_agent",
            "reason": "已启动自动补证据执行器（DSH Agent）：逐场景实测、写脱敏报告、提交证据并重跑验收",
            "workdir": str(workdir),
        }

    def _evidence_agent_main(self, task_id: str, attempt: int, workdir: str, prompt: str) -> None:
        """补证据执行器线程：跑 DSH Agent，记录结果；不直接改任务状态。"""
        outcome = None
        error = None
        try:
            runner = self._build_runner("dsh")
            # 用合成 task_id 跑，避免覆盖该任务「继续上次会话」的会话索引。
            outcome = runner.run(
                workdir, prompt, task_id=f"{task_id}#evidence", attempt=attempt
            )
        except Exception as exc:  # noqa: BLE001 - 线程不能崩
            error = f"{type(exc).__name__}: {exc}"
        finally:
            ok = bool(getattr(outcome, "ok", False)) if outcome is not None else False
            runs, _counts, lock = self._evidence_agent_slots()
            with lock:
                record = runs.get(task_id)
                if record is not None and record.get("attempt") == attempt:
                    record["status"] = "completed" if ok else "failed"
                    record["finished_at"] = iso()
                    record["error"] = error or (None if ok else str(getattr(outcome, "message", "") or "执行器未成功"))
                    try:
                        record["result"] = {
                            "status": getattr(outcome, "status", None),
                            "message": str(getattr(outcome, "message", "") or "")[:600],
                        }
                    except Exception:  # noqa: BLE001
                        record["result"] = None
            self._auto_evidence_history.append(
                {
                    "task_id": task_id,
                    "at": iso(),
                    "action": "evidence_agent_done",
                    "reason": "自动补证据执行器已完成" if ok else "自动补证据执行器未成功，见 error",
                    "error": error or (None if ok else str(getattr(outcome, "message", "") or "")[:300]),
                }
            )
            del self._auto_evidence_history[:-10]

    def _auto_probe(self, task: dict) -> dict:
        """只读探测；异常一律折成带原因的结果，让上层按「拿不到」处理。"""
        deployment = task.get("deployment") or {}
        base_url = str(deployment.get("url") or "").rstrip("/")
        if not base_url:
            return {"error": "任务单没有记录部署地址，无法探测", "checks": {}}
        pid = _auto_evidence.payment_id_from(task)
        if pid is None:
            # 不是 payment/review 域：试「需求声明的只读接口」。这是覆盖
            # acceptance.checks 只有 version 那类任务的通道；找不到再返回 None，
            # 让 decide 回退到本轮验收检查观测或如实判 idle。
            result = self._probe_requirement_endpoints(task, base_url)
            return result if result is not None else None
        try:
            return _dev_probe.probe(
                Path(self.config.root),
                base_url,
                payment_id=pid,
                timeout=float(self.config.codex.timeout_seconds),
            )
        except Exception as exc:  # noqa: BLE001 - 探测失败要如实记原因，不能吞
            return {"error": f"探测失败：{str(exc)[:300]}", "checks": {}}

    def _probe_requirement_endpoints(self, task: dict, base_url: str) -> dict | None:
        """按需求里显式声明的只读接口打 dev，拿真实响应作为观测。

        安全边界（改动前逐条核对）：

        - 接口列表来自 `auto_evidence.interfaces_from_requirement`，只含
          相对路径、只含 list/detail/query 这类只读语义、最多 6 个；
        - 只发 GET/POST，body 由 `readonly_body` 生成（最小分页参数），
          绝不复制需求正文里的示例参数，避免把客户数据发出去；
        - 用本地会话 cookie（`dev_probe.read_cookie`），只加 Accept / Content-Type，
          不构造任何凭据；401/403 如实记，不重试、不换账号；
        - 响应过 `auto_evidence._safe_response` 递归脱敏后才进结果。

        没有任何接口或全部调用失败时返回 None，让上层如实判 idle，不写证据。
        """
        endpoints = _auto_evidence.interfaces_from_requirement(task)
        if not endpoints:
            return None
        cookie = _dev_probe.read_cookie(Path(self.config.root))
        if not cookie:
            return None
        from handoff.http_client import HttpClient

        client = HttpClient(
            timeout=float(self.config.codex.timeout_seconds), allow_private=True, retries=0
        )
        # 前缀候选：需求里的路径是 /api/v1/... 完整路径，直接拼到站点根即可。
        # 若某部署把接口挂在 /api/v1 下但需求只写了 /v1/...，再补一次前缀兜底。
        roots = [base_url.rstrip("/")]
        if not base_url.rstrip("/").endswith("/api"):
            roots.append(base_url.rstrip("/") + "/api")
        out: dict = {"source": "requirement_probe", "endpoints": [], "observed_sha": None}
        for spec in endpoints:
            path = spec["path"]
            body = _auto_evidence.readonly_body(path)
            headers = {"Cookie": cookie, "Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            sent: dict | None = None
            for root in roots:
                url = root + path
                try:
                    response = client.request(
                        spec["method"], url, headers=headers,
                        body=json.dumps(body) if body is not None else None,
                    )
                except Exception as exc:  # noqa: BLE001 - 网络异常如实记，不重试
                    sent = {"method": spec["method"], "path": path, "http": None,
                            "error": str(exc)[:200]}
                    continue
                parsed = None
                if response.body:
                    try:
                        parsed = json.loads(response.body)
                    except (ValueError, TypeError):
                        parsed = None
                data = (parsed or {}).get("data") if isinstance(parsed, dict) else None
                sent = {
                    "method": spec["method"], "path": path, "url": url,
                    "http": response.status,
                    "code": parsed.get("code") if isinstance(parsed, dict) else None,
                }
                if response.status == 200 and isinstance(data, dict) and data:
                    sent["data"] = _auto_evidence._safe_response(data)
                    break
            out["endpoints"].append(sent or {
                "method": spec["method"], "path": path, "http": None,
            })
        if not any(
            isinstance(e, dict) and e.get("http") == 200 and e.get("data")
            for e in out["endpoints"]
        ):
            return None
        out["observed_sha"] = (task.get("deployment") or {}).get("observed_sha")
        return out

    def _auto_evidence_prose(self, task: dict, obs: dict | None) -> str | None:
        """让模型写作为引用的补充说明；生成失败时返回 None。

        为什么允许返回 None：正文可以只由事实块组成（全是真数据）。宁可少一段
        分析，也不要为了凑字数把模型编的话写进交接仓。
        """
        if obs is None:
            return None
        facts = {
            "observed": json.dumps(
                {k: obs.get(k) for k in ("observed_sha", "detail", "checks")},
                ensure_ascii=False,
            ),
            "test_output": None,
        }
        try:
            out = self._draft_with_model(
                task, model=None, provider=None, effort=None, facts=facts
            )
        except (HandoffError, ConfigError):
            return None
        if not out.get("ok"):
            return None
        return out.get("body") or None

    def _draft_with_model(
        self,
        task: dict,
        *,
        model: str | None,
        provider: str | None,
        effort: str | None,
        facts: dict | None,
    ) -> dict:
        """真正调一次模型拿草稿。与 generate_evidence 拆开是为了让「已有正文」
        那条路径完全不碰网络（也就不会因为选错模型而失败）。"""
        merged = dict(facts or {})
        if not merged.get("rejection"):
            merged["rejection"] = self._evidence_rejection(task)
        prompt = _evidence.build_prompt(task, merged)
        text, target = self._call_model(
            prompt, model=model, provider=provider, effort=effort, what="生成证据"
        )
        target_model, target_provider, target_effort = target
        draft = _evidence.from_report(text, task=task)
        return {
            "id": task["id"],
            "attempt": task.get("attempt"),
            "status": task.get("status"),
            "model": target_model,
            "provider": target_provider,
            "effort": target_effort,
            "body": draft["body"],
            "length": len(draft["body"]),
            "ok": draft["ok"],
            "error": draft["error"],
            "warnings": draft["warnings"],
            "generated": True,
            "submitted": False,
            "deliver": None,
        }

    def _evidence_rejection(self, task: dict) -> str:
        """从事件里捞最近一次退回意见，喂给模型让它正面回应。

        「退回」在引擎里是 `task.status_changed` 且 from=verified 的那一条，
        其 summary 就是前端写的退回理由。
        """
        try:
            events = self._store(push=False).events(task["id"])
        except Exception:  # noqa: BLE001 - 取不到事件不该让生成失败
            return ""
        for event in reversed(list(events or [])):
            if event.get("type") != "task.status_changed":
                continue
            if event.get("from_status") == "verified":
                return str(event.get("summary") or "")
        return ""

    def _submit_evidence_text(self, task_id: str, body: str, *, attempt: int) -> dict:
        """把证据正文写成临时文件并走引擎自身的 submit-evidence。

        直接复用引擎 CLI 的那条路径（而不是自己 store.update），原因是那里有
        attempt 校验、状态校验和引擎自己的脱敏/长度校验——绕过它等于绕过保证。
        """
        import tempfile

        from handoff import cli as engine_cli

        handle = tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", encoding="utf-8", delete=False
        )
        try:
            handle.write(body)
            handle.close()
            args = argparse.Namespace(
                task_id=task_id,
                attempt=attempt,
                from_file=handle.name,
                actor="studio-evidence",
                no_push=False,
                json=True,
            )
            return engine_cli.cmd_submit_evidence(args, self.config)
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass

    # -- 状态 ----------------------------------------------------------------
    def state(self) -> dict:
        # 先把模型目录更新一次（有节流），面板的下拉才有内容可填
        self.sync_catalog()
        state = super().state()
        # 父类的 state() 用的是它自己模块里的 EXECUTORS 常量；本进程已拓宽，
        # 但保险起见按 studio 的表重建一次，保证 dsh 一定出现在健康检查里。
        state["executors"] = {name: self._executor_health(name) for name in EXECUTORS}
        state["studio"] = self.studio_models()
        state["executors_order"] = list(EXECUTORS)
        state["default_executor"] = self._default_executor()
        # 密钥来源只暴露「有没有 / 从哪来 / 多长」，绝不暴露值本身
        state["notify_secret"] = self._secret_status.as_dict()
        state["docs_key"] = self._docs_status.as_dict()
        # studio 与原面板共用交接仓但各存各的状态；把这一点明说，免得对着
        # 原面板的 mode 找 studio 的。
        state["state_file"] = str(self._studio_state_path)
        # 完成通知的投递线程：面板据此显示「还有几条没发出去 / 为什么没发」，
        # 而不是让人对着 outbox 的 pending 数猜。
        state["notify_pump"] = self._notifications.status()
        # 并发：要求几个、实际几个、为什么（指定目录模式下即使配了并行也只能串行）。
        # 面板顶栏据此显示「2/3 并行」，人一眼看出「配了没生效」是哪种原因。
        state["concurrency"] = {
            "requested": self._parallel_requested(),
            "effective": self._max_concurrent_runs(),
            "limit": self.MAX_PARALLEL_LIMIT,
            "note": self._dispatch_note(),
        }
        # 自动补证据：开关、线程在不在、最近几轮做了什么。
        # 「没动」也要有理由，否则人只会看到任务一直停在「自动检查通过，待补证据」。
        # 开关状态取自 `self._panel_state`（父类的 state() 只回它认识的那几个 auto
        # 键，studio 自己的两个开关不在里面，直接读那个副本会永远读到默认值）。
        state["auto_evidence"] = {
            "enabled": self._auto_evidence_enabled(),
            "auto_accept": self._auto_accept_enabled(),
            "running": bool(
                self._auto_evidence_thread is not None
                and self._auto_evidence_thread.is_alive()
            ),
            "interval_seconds": self.AUTO_EVIDENCE_INTERVAL_SECONDS,
            "history": list(self._auto_evidence_history[-5:]),
            # 场景型证据的自动补录执行器运行记录（面板可据此显示「补证据执行中」）。
            "agent_runs": self._evidence_agent_summary(),
        }
        # 让面板顶栏也能读到这两个开关：它们只存在于 studio 的状态文件里，
        # 父类那份 state["auto"] 里没有。
        state["auto"] = {
            **(state.get("auto") or {}),
            "auto_evidence": self._auto_evidence_enabled(),
            "auto_accept": self._auto_accept_enabled(),
        }
        # 部署联动：部署控制台成功回调后的推进进度（最近 5 次，含每个任务的结果）。
        state["deployment_link"] = self._deploy_link_snapshot()
        return state

    def _executor_options(self) -> dict:
        """面板执行对话框的选项。dsh 的模型来自宿主实时上报。"""
        options = super()._executor_options()
        studio = self._studio_state()
        options["dsh"] = {
            "default_model": studio.get("model"),
            "default_effort": studio.get("effort"),
            "provider": studio.get("provider"),
            "models": list(studio.get("models") or []),
            "efforts": list(self._efforts_for(studio.get("model"), studio.get("provider")) or []),
            # 面板据此区分「宿主实时上报」与「当前拿不到」
            "catalog": "live" if studio.get("models") else "unavailable",
            # 访问权限隔离的可选项：三档沙箱，null = 跟随部署默认
            "sandbox_modes": list(SANDBOX_MODES),
        }
        return options

    def _provider_for_model(self, model: str | None, rows: list) -> str | None:
        """模型 id 在目录里对应的 provider；同名多 provider 时返回 None（无法判定）。"""
        if not model:
            return None
        hits = []
        for item in rows or []:
            if not isinstance(item, dict) or item.get("id") != model:
                continue
            p = item.get("provider")
            if p and p not in hits:
                hits.append(str(p))
        return hits[0] if len(hits) == 1 else None

    def _providers_for_model(self, model: str | None, rows: list) -> list[str]:
        """模型 id 在目录里能走的全部 provider（按目录顺序，去重）。"""
        if not model:
            return []
        hits: list[str] = []
        for item in rows or []:
            if not isinstance(item, dict) or item.get("id") != model:
                continue
            p = item.get("provider")
            if p and str(p) not in hits:
                hits.append(str(p))
        return hits

    def _resolve_provider(self, model: str | None, provider: str | None, rows: list) -> tuple[str | None, str | None]:
        """把 (model, provider) 落成一条真实可路由的组合。

        返回 `(provider, error)`：能定位就给出 provider，定位不了就给错误文案。

        三种情况必须分开——混成一种就是「明明选得到却跑不了」：

          1. 给的 provider 对得上这个模型：原样用；
          2. 对不上，但模型在目录里只属于**一个** provider：改成那一个（无害纠正，
             模型没选错，只是路由信息丢了）；
          3. 对不上，且模型挂在**多个** provider 下：不能猜。但这不是「模型不可
             用」——它在那些 provider 下都是可路由的，只是调用方没说清是哪条。
             此时给出候选，让调用方补一个 provider 即可，而不是逼人换模型。
        """
        if not model:
            return provider, None
        if not rows:
            # 目录没到：拿不到元数据不等于不可路由，按调用方的选择放行
            return provider, None
        hits = self._providers_for_model(model, rows)
        if not hits:
            # 目录有内容但没有这个模型：确实不可路由，但不夸大原因
            return provider, f"模型 {model!r} 不在当前可用模型目录里；请重新选择模型"
        if provider and provider in hits:
            return provider, None
        if len(hits) == 1:
            return hits[0], None
        choices = "、".join(hits)
        if provider:
            return None, (
                f"模型 {model!r} 不属于 provider {provider!r}；"
                f"它在目录里有多个可用 provider（{choices}），请指定其中一个"
            )
        return None, (
            f"模型 {model!r} 在目录里有多个可用 provider（{choices}），"
            "请指定其中一个后重试"
        )

    def _note_dispatch_route(self, model: str, provider: str, candidates: list[str]) -> None:
        """自动挑路由时留个痕：出了怪事能查「为什么走了这一条」。"""
        others = "、".join(c for c in candidates if c != provider)
        try:
            log = getattr(self, "_logger", None)
            if log is not None:
                log.info(
                    "handoff studio: 模型 %s 同时可用 %s，按目录顺序选用 %s",
                    model,
                    others,
                    provider,
                )
        except Exception:  # noqa: BLE001 - 记账失败不能影响派单
            pass

    # -- 执行 ----------------------------------------------------------------
    def run_task(self, task_id: str, *, executor: str = "dsh", **kwargs) -> dict:
        executor = self._ensure_executor(executor)
        if executor == "dsh":
            # 续跑只接受宿主签发的会话 id。界面历史里混进过 `run-…` 执行句柄，
            # 直接转发给宿主只会得到 `session "run-…" not found`，还会被当成
            # sessionId 回显并写进索引；在这里明确拒绝，别让它污染索引。
            resume = kwargs.get("resume_session_id")
            if resume:
                cleaned_resume = str(resume).strip()
                if cleaned_resume != "last" and not session_index.is_dsh_session_id(cleaned_resume):
                    raise SchemaError(
                        f"无法续跑：{cleaned_resume!r} 不是 DSH 会话 id（应形如 session-…）；"
                        "run-… 只是单次执行句柄，不是会话。请从历史会话里选择 session-…，"
                        "或留空以新会话执行。"
                    )
                kwargs["resume_session_id"] = cleaned_resume
        provider = kwargs.pop("provider", None)
        # 记住「上一次真正提交的执行选项」：执行弹窗再次打开时按这份还原，
        # 而不是每次都退回面板的模型选择 + 硬编码默认值。放在校验之前，
        # 因为人看到的就是自己填过的那些值。
        self._remember_last_run(executor, provider=provider, **kwargs)
        if executor == "dsh":
            studio = self._studio_state()
            kwargs.setdefault("model", None)
            kwargs.setdefault("effort", None)
            kwargs["model"] = kwargs["model"] or studio.get("model")
            kwargs["effort"] = kwargs["effort"] or studio.get("effort")
            model = kwargs["model"]
            # 调用方显式给了 provider = 人指定了这条路由，选错要当场报错；没给则是
            # 自动派单那条路（父类 `_auto_loop` 只传 model），此时沿用面板存着的
            # provider，但**不因为同名多路由把整单拒掉**——那会让人配好的自动模式
            # 静默停摆。真正的纠正/留空交给 `_build_runner` 里的 `_dispatch_target`。
            explicit_provider = str(provider or "").strip() or None
            provider = explicit_provider or studio.get("provider")
            # 自动派单（父类 `_auto_loop` 只传 model、不传 provider）优先用「自动配置」
            # 里存的那条路由：那是人在自动配置弹窗里为这条模型选定的 provider，
            # 比 studio 键里那个「上一次手动选择」更贴近这一单的意图。
            if not explicit_provider and kwargs.get("trigger") == "auto":
                auto_provider = str((self._panel_state.get("auto") or {}).get("provider") or "").strip()
                if auto_provider:
                    provider = auto_provider
            rows = studio.get("models") or []
            # 关键校验：模型必须属于选定的 provider。前端执行弹窗此前只传 model id、
            # 不传 provider，后端 fallback 到全局 provider，导致「gpt-6.2-sol
            # + workbuddy」这类错配被派到宿主，第一轮直接 UNKNOWN_MODEL、拿不到
            # 结构化结果，被误判为 invalid_output。这里按目录纠正：模型在目录里
            # 只对应一个 provider 时自动切过去；同名多 provider 时，人显式选了就
            # 明确拒绝并列出候选，自动派单则按目录顺序挑第一个。
            #
            # **绝不能留空**：宿主的 `AgentModel.current()` 是
            # `provider && model ? toSelection(...) : undefined`，provider 为空就抛
            # 「agent ... has no provider/model」。空 provider 不是「跟随」，是必炸。
            if model and rows:
                resolved, problem = self._resolve_provider(model, provider, rows)
                if not problem:
                    provider = resolved
                elif explicit_provider or not self._providers_for_model(model, rows):
                    # 人显式选错的，或目录里根本没有这个模型：都是真错误，报出来
                    raise ConfigError(problem)
                else:
                    # 自动派单 + 同名多路由：猜不得，但也不能留空（见上），
                    # 按目录顺序挑第一条可用路由，并在日志里说清楚选了哪条。
                    candidates = self._providers_for_model(model, rows)
                    provider = candidates[0]
                    self._note_dispatch_route(model, provider, candidates)
            # 换 provider 后旧档位可能不适用，按新 (model, provider) 重算；
            # 新组合不支持时清空，交给执行器用模型默认档位。
            known, allowed = self._declared_efforts(model, provider)
            # 模型不接受这个档位(含「一个档位都没声明」)就清空,交给执行器用
            # 模型默认档位。不能只校验「声明了非空集合」:空集合恰恰是最常见的
            # 那种——换模型时留下的旧档位,派下去就是 UNSUPPORTED_REASONING_EFFORT。
            if kwargs["effort"] and known and kwargs["effort"] not in allowed:
                kwargs["effort"] = None
            # 访问权限隔离：只接受宿主认识的三个值，别的当作「跟随部署默认」。
            #
            # 这里必须回落到自动配置里的 `auto.sandbox`：面板的「执行」按钮只发
            # executor（不带 sandbox），若只认请求参数，人在配置里选的「完全权限」
            # 就永远不生效——任务仍按部署默认的 workspace-write 跑，于是每个新建
            # worktree 都要现场给目录补 ACL，补不上就是 SANDBOX_PREPARATION_FAILED，
            # agent 的每个 shell 工具全部失败。配置里写了什么，就该按什么跑。
            sandbox = kwargs.pop("sandbox", None)
            if sandbox not in SANDBOX_MODES:
                sandbox = (self._panel_state.get("auto") or {}).get("sandbox")
            kwargs["sandbox"] = sandbox if sandbox in SANDBOX_MODES else None
            self._pending.provider = provider
            # 续跑必须回到上一轮那个目录。DSH 会话是按 cwd 组织的：换到另一个
            # 工作区去 resume，上下文里说「我改过这些文件」，磁盘上却是干净的一份，
            # agent 会直接跳到下一步，成果等于丢了。调用方显式给了 work_dir 就
            # 尊重调用方（人可能就是想换个目录重来）。
            if str(kwargs.get("resume_session_id") or "") == "last":
                # 续跑用的是同一份工作区、同一套交付语义，所以把自动配置里选的
                # 那几档补上。不补的后果很具体：面板的「继续上次会话」只发
                # executor + resume_session_id，auto_commit 到这里是 None，
                # 父类就退回 config/panel.yaml 的默认（false）——人在 studio 里
                # 明明选了「自动提交」，续跑这一轮却把改动留在工作区不提交，
                # 交付后没有 head_sha，自动验收自然无目标可对齐。
                auto = self._panel_state.get("auto") or {}
                for key in ("auto_commit", "wait_deployment", "auto_merge"):
                    if kwargs.get(key) is None:
                        kwargs[key] = auto.get(key)
                # 只有「没有显式指定复用工作区」时才回退到会话 cwd。
                # `reuse_worktree` 与 `work_dir` 是两条互斥的路：前者是隔离
                # worktree 复用（照常提交、推送、建 PR），后者是「目录模式」
                # （不建 worktree、默认不提交不推送）。把会话 cwd 塞进 work_dir
                # 会让本该走隔离链路的续跑退化成目录模式——上一轮的改动既不
                # 复用也不交付，成果静默丢失（ho-20261211-01M9HH30H6NJ7CFC9VVNAE67PX
                # 手工续跑时就是这样把 216 行成果挡在交付链路外）。
                if not kwargs.get("work_dir") and not kwargs.get("reuse_worktree"):
                    found = session_index.last_session(session_index.index_path(self.root), task_id)
                    cwd = str((found or {}).get("cwd") or "").strip()
                    if cwd and Path(cwd).is_dir():
                        kwargs["work_dir"] = cwd
        try:
            with self._lock:
                if task_id in self._conversation_tasks:
                    raise ConflictError("原后端会话正在处理追问，请待本轮记录完成后再执行任务。", task_id=task_id)
                return super().run_task(task_id, executor=executor, **kwargs)
        finally:
            self._pending.provider = None

    # -- 会话枚举 ------------------------------------------------------------
    def _last_session_for(self, task_id: str, executor: str) -> tuple[str, int] | None:
        """dsh：「继续上次会话」到底接着哪个会话。

        父类只认 codex 的痕迹（`codex.completed` 事件里的 run_id、日志首行的
        `thread.started`、`task.result.executor_session_id`）。dsh 这三处要么没有、
        要么是 `run-…` 这种 run 句柄而不是 `session-…`，于是「继续上次会话」
        直接报「还没有可续跑的会话」——上一轮明明刚跑过（哪怕是被宿主打断的那轮）。

        所以 dsh 优先读执行器自己记的会话索引；索引还没有时（比如升级前跑的老
        任务）再退回父类，让 codex 那套路径照旧生效。
        """
        if executor == "dsh":
            found = session_index.last_session(session_index.index_path(self.root), task_id)
            if found and session_index.is_dsh_session_id(found.get("session_id")):
                return str(found["session_id"]), int(found.get("attempt") or 0)
            return None
        return super()._last_session_for(task_id, executor)

    def _auto_resume_session(self, task_id: str, auto_cfg: dict) -> str | None:
        """自动续跑同样只认真正的 DSH 会话 id；旧结果里的 run 句柄当没有。"""
        session_id = super()._auto_resume_session(task_id, auto_cfg)
        if (
            auto_cfg.get("executor") == "dsh"
            and session_id
            and not session_index.is_dsh_session_id(str(session_id))
        ):
            return None
        return session_id

    def sessions(self, executor: str, *, task_id: str | None = None, limit: int = 50):
        if executor not in EXECUTORS:
            raise ConfigError(f"未知执行器: {executor!r}（可选: {', '.join(EXECUTORS)}）")
        if executor != "dsh":
            return super().sessions(executor, task_id=task_id, limit=limit)
        # DSH 会话不落 ~/.codex / ~/.zcode：只用任务历史里那一轮
        if not task_id:
            return []
        from handoff.panel import sessions as session_mod

        try:
            data = self.get_task(task_id)
        except HandoffError:
            return []
        rows = session_mod.task_sessions(data["task"], data.get("events") or [], root=self.root)
        # 父类把 `codex.completed` 的 metadata.run_id 当成会话 id 展示。对 dsh
        # 那只是单次 run 句柄：混进列表会让用户点「继续」时拿 run-… 去 resume，
        # 必然 `session "run-…" not found`。只保留真正 session-… 形状的条目；
        # DSH 自己的索引（下面合并）才有完整的会话历史。
        listed = [
            row.as_dict()
            for row in rows
            if row.executor == "dsh" and session_index.is_dsh_session_id(str(row.id or ""))
        ]
        # 索引里的记录更全（含被宿主打断、没来得及写 result 的那轮），
        # 按 id 去重后补在后面。
        seen = {str(item.get("id") or "") for item in listed}
        for row in session_index.task_sessions(session_index.index_path(self.root), task_id):
            sid = str(row.get("session_id") or "")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            listed.append(
                {
                    "executor": "dsh",
                    "id": sid,
                    "title": session_display_title(task_id, row.get("attempt")),
                    "cwd": row.get("cwd"),
                    "updated_at": row.get("started_at"),
                    "source": "index",
                    "task_id": task_id,
                    "attempt": row.get("attempt"),
                    "note": str(row.get("status") or ""),
                }
            )
        return listed[:limit]

    def remember_session(self, task_id: str, payload: dict) -> dict:
        """把「这个任务上一轮到底用的哪个 DSH 会话」登记进索引。

        两个用处：

        1. 升级前跑的老任务：那时还没有索引，会话 id 只存在于 `~/.dsh/sessions/`
           的目录名里。人想续跑，面板却找不到——这条路由让人把 id 补进去。
        2. 引擎进程被替换时（插件重启会拉起新的引擎进程），内存里的活动 run 没了，
           但会话还在磁盘上；补登记之后「继续上次会话」仍然接着那个会话，
           而不是开一个新的空白会话重头再来。

        只写运行态索引，不碰任务单，不改 Git。
        """
        session_id = str((payload or {}).get("session_id") or "").strip()
        if not session_id:
            raise SchemaError("session_id 不能为空")
        if not session_index.is_dsh_session_id(session_id):
            # DSH 的会话 id 一定是 session-<uuid>；别的形状多半是把 run 句柄
            # （run-…）当成会话 id 填进来了，那种 id resume 一定失败。
            raise SchemaError(f"看起来不是 DSH 会话 id: {session_id!r}（应形如 session-…）")
        attempt = (payload or {}).get("attempt")
        try:
            attempt = int(attempt or 1)
        except (TypeError, ValueError):
            raise SchemaError("attempt 必须是整数") from None
        cwd = str((payload or {}).get("cwd") or "").strip() or None
        index = session_index.index_path(self.root)
        session_index.record(
            index,
            task_id=task_id,
            attempt=attempt,
            session_id=session_id,
            run_id=str((payload or {}).get("run_id") or "") or "manual",
            cwd=cwd,
            status=str((payload or {}).get("status") or "registered"),
        )
        stored = session_index.last_session(index, task_id)
        if not stored:
            # 写失败（磁盘/权限）时不能假装成功：面板会拿「已登记」去点续跑。
            raise HandoffError("会话索引写入失败：检查交接仓 .handoff-run 目录是否可写")
        return {"task_id": task_id, "session": stored}

    # -- 面板执行对话框要的选项 ---------------------------------------------
    def run_options(self, model: str | None = None, provider: str | None = None) -> dict:
        """执行弹窗需要的全部选项。

        与原面板 /api/state 里的 executor_options 同形，但 dsh 分支额外给出
        「按模型可选的档位」，这样换模型时档位下拉能立刻跟着变。

        `provider` 一起参与：同一个 model id 会挂在多个 provider 下（`gpt-6.1-terra`
        同时在 openai-codex 与 workbuddy-global），档位还可能不同；只按 model 取
        会拿到另一条路由的那组档位。
        """
        studio = self._studio_state()
        chosen = (model or "").strip() or studio.get("model")
        chosen_provider = (provider or "").strip() or studio.get("provider")
        auto = self._panel_state.get("auto") or {}
        return {
            "executors": [
                {
                    "id": "dsh",
                    "label": "DSH Agent",
                    "default": self._default_executor() == "dsh",
                    "note": "用 DSH 宿主里的模型跑实现",
                    "models": list(studio.get("models") or []),
                    "selected_model": chosen,
                    # 面板用 `provider/model` 作下拉的 value，所以两段都要给：
                    # 少了这段，打开弹窗时已保存的选择对不上任何一个选项。
                    "selected_provider": chosen_provider,
                    "efforts": self._efforts_for(chosen, chosen_provider),
                    "selected_effort": studio.get("effort"),
                    # 自动配置里的候选模型链：面板据此画「额度用完接着用」那一列
                    "fallbacks": self.fallback_options(),
                },
                {
                    "id": "codex",
                    "label": "Codex CLI",
                    "default": False,
                    "note": "拉 codex exec 子进程",
                    "models": [{"id": m, "name": m, "provider": "codex"} for m in self.config.codex.models],
                    "efforts": list(self.config.codex.efforts)
                    or ["low", "medium", "high", "xhigh", "max"],
                },
                {
                    "id": "zcode",
                    "label": "Zcode CLI",
                    "default": False,
                    "note": "拉 zcode -p 子进程",
                    "models": [{"id": m, "name": m, "provider": "zcode"} for m in self.config.zcode.models],
                    "efforts": list(self.config.zcode.efforts)
                    or ["low", "medium", "high", "xhigh", "max"],
                },
            ],
            "codex_sandbox_options": list(CODEX_SANDBOX_MODES),
            "codex_sandbox_default": self.config.codex.sandbox,
            # 上次真正提交过的那组选项：执行弹窗打开时按它还原，而不是每次都
            # 退回面板模型 + 硬编码默认值。没有记录时是空 dict。
            "last_run": self.last_run_options(),
            # 自动执行配置里的默认模型：执行弹窗的默认模型以它为准，
            # 而不是面板里残留的 studio 选择或上一次 last_run 的另一条路由。
            "auto": {
                "executor": auto.get("executor"),
                "provider": auto.get("provider"),
                "model": auto.get("model"),
                "effort": auto.get("effort"),
            },
            "permission_modes": list(ZCODE_PERMISSION_MODES),
            "projects": self._projects(),
            "environments": list(self.config.environments.keys()),
            "work_dirs": self._work_dir_options(),
        }

    def _work_dir_options(self) -> list[dict]:
        """执行弹窗里「工作目录」下拉的候选：已登记仓库的本地路径。"""
        verifier = getattr(self.config.checks, "verifier", None)
        paths = dict(getattr(verifier, "repo_paths", None) or {})
        out = []
        for repo_id, path in paths.items():
            cleaned = str(path or "").strip()
            if cleaned:
                out.append({"repo": repo_id, "path": cleaned})
        return out

    # -- 任务列表（分页） ----------------------------------------------------
    def list_tasks_page(
        self,
        *,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
        query: str | None = None,
    ) -> dict:
        """与原面板 /api/tasks 同形的分页结果。

        `query` 是自由文本搜索（任务 ID、标题、任务单全文都参与匹配，语义与
        原面板 `handoffctl` 列表的 search 一致）：面板顶栏的「任务 ID 搜索框」
        就是把输入原样传到这里。原样透传给父类 `list_tasks`，不在 studio 这层
        重新发明过滤规则。
        """
        all_tasks = self.list_tasks(status=status, query=query)
        total = len(all_tasks)
        pages = max(1, math.ceil(total / page_size)) if total else 1
        page = max(1, min(int(page or 1), pages))
        start = (page - 1) * page_size
        slice_ = all_tasks[start : start + page_size]
        frontend = self.frontend_sessions()
        briefs = [self._brief(task, frontend) for task in slice_]
        return {
            "count": total,
            "total": total,
            "tasks": briefs,
            "items": briefs,
            "page": page,
            "page_size": page_size,
            "pages": pages,
        }

    def _brief(self, task: dict, frontend: dict[str, dict] | None = None) -> dict:
        """任务列表摘要，字段与原面板 _brief 一致。"""
        result = task.get("result") or {}
        claim = task.get("claim") or {}
        source = task.get("source") or {}
        session = (frontend or {}).get(task["id"]) or {}
        return {
            "id": task["id"],
            "title": task.get("title", ""),
            "status": task["status"],
            "verification_outcome": result.get("verification_outcome"),
            "attempt": task.get("attempt"),
            "revision": task.get("revision"),
            "repo": (task.get("target") or {}).get("repo"),
            "executor": result.get("executor"),
            "frontend_repo": source.get("repo"),
            "frontend_executor": session.get("executor"),
            "pr_url": result.get("pr_url"),
            "merge_sha": result.get("merge_sha"),
            "deployment": (task.get("deployment") or {}).get("status"),
            "worker": claim.get("worker_id"),
            "failure": task.get("failure"),
            "created_at": task.get("created_at"),
            "updated_at": task.get("updated_at"),
        }

    # -- studio 自己的状态 ---------------------------------------------------
    def _studio_state(self) -> dict:
        return dict(self._panel_state.get("studio") or {})

    #: 执行弹窗「上次提交」记哪些键。刻意**不**包含 resume_session_id：
    #: 那是「这一单要接哪个会话」，跟着具体任务走；记住上一次的值再默认选上，
    #: 会让人在另一个任务里静默续跑到别人的会话里。
    LAST_RUN_KEYS = (
        "provider",
        "model",
        "effort",
        "sandbox",
        "codex_sandbox",
        "auto_merge",
        "wait_deployment",
        "auto_commit",
        "work_dir",
        "permission_mode",
    )

    def _remember_last_run(self, executor: str, **kwargs) -> None:
        """把这次真正提交的选项落盘，供下次打开执行弹窗时还原。

        为什么不复用 `auto` 那份配置：`auto` 是「全自动派单」的设置，人在自动
        配置里存的是无人值守时该用的档位；而执行弹窗是**手动**跑一单，两者可以
        不一样（比如自动走 workspace-write，手动这次想全开）。混用会让手动选
        的权限档位在下一次自动派单时被悄悄继承。

        `work_dir` 只记显式给了值的那次：留空 = 隔离 worktree，是弹窗的默认
        语义；把它记成空串会和「没记过」分不开，下次就还原不出「隔离 worktree」。
        """
        record: dict = {"executor": executor}
        # dsh 的自动派单（父类 _auto_loop）只传 model、不传 provider。不补上的话
        # last_run 会落成「只有 model、没有 provider」，下次打开执行弹窗时前端
        # 就会拿面板上残留的旧 provider（例如 workbuddy）和这条 model 拼成一条
        # 目录里根本不存在的路由。自动配置里存着这条 model 选定的 provider，
        # 在记录时补进去，last_run 自身才是完整、可还原的一组选项。
        if executor == "dsh" and not str(kwargs.get("provider") or "").strip():
            auto = self._panel_state.get("auto") or {}
            auto_model = str(auto.get("model") or "").strip()
            recorded_model = str(kwargs.get("model") or "").strip()
            if auto_model and auto_model == recorded_model:
                kwargs = {**kwargs, "provider": auto.get("provider")}
        for key in self.LAST_RUN_KEYS:
            value = kwargs.get(key)
            if isinstance(value, bool):
                record[key] = value
            elif value is not None:
                text = str(value).strip()
                if text:
                    record[key] = text
        try:
            self._remember_studio({"last_run": record})
        except (OSError, ValueError):
            # 记不住不该让整单失败：这只是下次弹窗的默认值
            pass

    def last_run_options(self) -> dict:
        """执行弹窗要还原的「上次提交」，外加它自己选过的隔离模式。

        `dir_mode` 由 `work_dir` 反推而不是单独存一份：两者必须一致，存两份就会
        出现「模式说隔离、目录却填着」的自相矛盾状态。
        """
        studio = self._studio_state()
        record = studio.get("last_run")
        if not isinstance(record, dict):
            return {}
        out = dict(record)
        out["dir_mode"] = "custom" if str(out.get("work_dir") or "").strip() else "worktree"
        return out

    def _remember_studio(self, patch: dict, *, clear: tuple[str, ...] = ()) -> None:
        """合并 studio 自己的键。

        `None` 默认表示「这次不动这个键」(调用方经常只带一部分);要真的把某个键
        落成 null,把它列进 `clear`。

        为什么必须有 `clear`:换成不接受思考档位的模型时要**清空** effort,而
        `None` 被当成「不动」的话这次清理根本落不了盘——状态里还留着旧档位,
        下一个任务照样带着它派下去(这正是真机上任务被判死的那条路)。
        """
        with self._lock:
            # 落盘前先把 mode/auto 从磁盘刷新一遍。studio 的模型目录每 20 秒自动
            # 同步一次，每次都会走到这里的 _save_state()，把**整个**状态文件重写；
            # 如果内存里的 auto 是旧的（比如曾有两个引擎并存，或手改过状态文件），
            # 这次后台写入就会把刚保存的隔离设置悄悄改回旧值——表现成「选了
            # worktree 隔离，任务还是跑在指定目录」。只写 studio 自己的键，
            # auto 以磁盘为准，后台同步就不可能复活旧配置。
            try:
                disk = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                disk = {}
            if isinstance(disk, dict):
                for key in ("mode", "auto"):
                    if key in disk and isinstance(disk[key], type(self._panel_state.get(key))):
                        self._panel_state[key] = disk[key]
            # 磁盘上的 auto 可能是老版本写的，里面没有 studio 自己的键
            # （auto_evidence / auto_accept）。整份覆盖会把内存里的默认值一起抹掉，
            # 表现成「开关明明开着，重启后又变回关」——盘上没有不等于要设成关，
            # 缺的键按默认补回来。用模块常量而不是 _default_state()：后者要读
            # config.panel，没必要为了补缺省键把配置加载拖进来。
            auto = self._panel_state.get("auto")
            if isinstance(auto, dict):
                for key, default in AUTO_EVIDENCE_DEFAULTS.items():
                    if key not in auto:
                        auto[key] = default
            studio = self._studio_state()
            studio.update({k: v for k, v in patch.items() if v is not None or k in clear})
            self._panel_state["studio"] = studio
            self._save_state()

    def _auto_work_dir(self, task_id: str, auto_cfg: dict) -> str | None:
        """自动模式的工作目录：只认自动配置里显式选的目录。

        父类在配置为空时会回退到 verifier.repo_paths（按任务仓库猜一个目录），
        那是原面板的语义。studio 里「work_dir 为空」有明确含义——隔离 worktree
        （见 _default_state 的注释）；在这里偷偷塞回 repo_paths，人在自动配置里
        选的「worktree 隔离」就会被无视，任务照旧跑进原来那个指定目录。所以
        studio 必须短路：没选目录就返回 None，让 worker 正常建隔离 worktree。
        """
        return _clean_path(auto_cfg.get("work_dir")) or None

    def _executor_health(self, name: str) -> dict:
        """dsh 的健康检查要在这里短路：没配地址时别去连一个不存在的端口。"""
        if name == "dsh" and self._route is None:
            return {"ok": False, "version": None, "error": self._route_error or "DSH Studio 地址未知"}
        return super()._executor_health(name)

    def studio_models(self) -> dict:
        """面板「模型」下拉的数据源：宿主实时上报 + 上一次的选择。"""
        studio = self._studio_state()
        return {
            "route": self._route,
            "error": self._catalog_error or self._route_error,
            "endpoint": self._endpoint,
            "provider": studio.get("provider"),
            "model": studio.get("model"),
            "effort": studio.get("effort"),
            "models": studio.get("models") or [],
            "efforts": self._efforts_for(studio.get("model"), studio.get("provider")),
            "catalog_updated_at": studio.get("catalog_updated_at"),
            # 这一单 Agent 的时间预算（秒）。报出来才能从外部核对「装的是不是
            # 12 小时那份」，而不用去翻进程里加载的是哪一版代码——真机排查
            # 「DSH 执行超时（3600s）」时最想知道的就是这个数。
            "run_timeout_seconds": self._run_timeout_seconds(),
            # 自动配置的候选模型链（与 auto.fallback_models 同源，带可用性判定）
            "fallbacks": self.fallback_options(),
        }

    def remember_catalog(self, catalog: dict) -> dict:
        """把宿主上报的模型目录记进面板状态（面板刷新后仍能显示上次选择）。"""
        if not isinstance(catalog, dict):
            raise SchemaError("catalog 必须是对象")
        models = []
        for group in catalog.get("groups") or []:
            if not isinstance(group, dict):
                continue
            for model in group.get("models") or []:
                if not isinstance(model, dict) or not model.get("id"):
                    continue
                models.append(
                    {
                        "id": str(model["id"]),
                        "name": str(model.get("name") or model["id"]),
                        "provider": str(group.get("id") or ""),
                        "provider_name": str(group.get("name") or group.get("id") or ""),
                        "reasoning": model.get("reasoning") or {},
                    }
                )
        default = catalog.get("default") or {}
        current = self._studio_state()
        provider = current.get("provider") or str(default.get("provider") or "") or None
        model = current.get("model") or str(default.get("model") or "") or None
        effort = current.get("effort") or str(default.get("reasoningEffort") or "") or None
        # 宿主换了默认模型(或目录变了)之后,上一条选择里的档位可能已经不适用。
        # 不清理的后果不是「档位不好看」,而是每一轮都被 provider 整轮拒掉
        # (UNSUPPORTED_REASONING_EFFORT),任务直接判死——见 _declared_efforts。
        known, allowed = self._declared_efforts(model, provider, rows=models)
        if effort and known and effort not in allowed:
            effort = None
        self._remember_studio(
            {
                "models": models[:400],
                # 没选过就用宿主的部署默认，免得下拉一开始是空的
                "provider": provider,
                "model": model,
                "effort": effort,
                "catalog_updated_at": str(catalog.get("updatedAt") or ""),
            },
            # 目录变了之后 effort 可能已经无效:允许把它落成 null
            clear=("effort",),
        )
        return self.studio_models()

    def select_model(self, payload: dict) -> dict:
        """面板上选定的模型：只改 studio 自己的状态，下一个任务生效。"""
        patch: dict = {}
        for key in ("provider", "model", "effort"):
            if key not in payload:
                continue
            value = payload[key]
            if value is None:
                patch[key] = None
                continue
            if not isinstance(value, str):
                raise SchemaError(f"{key} 只能是字符串或 null")
            patch[key] = value.strip() or None

        model = patch.get("model") or self._studio_state().get("model")
        # provider 一起参与解析：同名模型在不同 provider 下档位不同
        provider = patch.get("provider") or self._studio_state().get("provider")
        known, allowed = self._declared_efforts(model, provider)
        effort = patch.get("effort")
        # 只有「调用方没显式给档位」时才允许静默清理：那是上次选的旧档位，换模型
        # 后不适用，直接清掉沿用新模型默认，不该让人被上一个模型的档位卡住。
        # 调用方**显式**给了档位就必须校验——静默改成别的值会让人以为设置生效了，
        # 实际跑的却是另一档。
        explicit_effort = "effort" in payload and patch.get("effort") is not None
        if not explicit_effort:
            # 没给档位时要校验的是**存着的**那个:换模型之后它属于上一个模型,
            # 可能已经不适用(最常见的就是换到不声明档位的免费模型)。
            stored = self._studio_state().get("effort")
            effort = patch["effort"] if "effort" in payload else stored
            if effort and known and effort not in allowed:
                effort = None
            # 明确写回(含 null):不写回的话旧值留在状态里,下一个任务照样带着它
            patch["effort"] = effort
        if effort and known and effort not in allowed:
            choices = ", ".join(allowed) if allowed else "该模型不接受思考档位"
            raise SchemaError(
                f"模型 {model} 不支持思考程度 {effort!r}（可选: {choices}）"
            )
        self._remember_studio(patch, clear=("effort",))
        return self.studio_models()

    def _efforts_for(self, model: str | None, provider: str | None = None) -> list[str]:
        """某个模型真正支持的思考档位。

        关键点：同一个 model id 会在多个 provider 下出现，而且档位并不相同——
        deepseek-v4.1-flash 在 trae 是 low/high/xhigh、在 workbuddy 是
        low/high/max。以前只按 id 取第一条匹配，于是「选了 workbuddy 的同名模型，
        面板却列的是 trae 的档位」，提交时被 select_model 拒掉。

        所以带 provider 时必须一起对上；没给 provider 时才退回按 id 匹配。
        """
        if not model:
            return []
        rows = self._studio_state().get("models") or []
        # 第一优先：id + provider 都对上
        if provider:
            for item in rows:
                if item.get("id") == model and item.get("provider") == provider:
                    reasoning = item.get("reasoning") or {}
                    return [str(e.get("id")) for e in (reasoning.get("efforts") or []) if e.get("id")]
        # 退一步：只按 id（调用方没给 provider，或目录里 provider 字段缺失）
        for item in rows:
            if item.get("id") != model:
                continue
            reasoning = item.get("reasoning") or {}
            return [str(e.get("id")) for e in (reasoning.get("efforts") or []) if e.get("id")]
        return []

    def _declared_efforts(
        self,
        model: str | None,
        provider: str | None = None,
        *,
        rows: list | None = None,
    ) -> tuple[bool, list[str]]:
        """(目录里认不认得这个模型, 它自己声明了哪些思考档位)。

        为什么返回两样东西而不是一个列表——下面这两件事必须分开:

            「认得这个模型,但它一个档位都没声明」= 它不接受思考档位,带着档位派
            下去会被宿主整轮拒掉(UNSUPPORTED_REASONING_EFFORT),任务直接判死,
            所以档位必须丢掉;
            「目录里根本没有这个模型」= 这会儿拿不到元数据,不等于它不支持,不能
            据此改动人的选择,只能原样放行。

        以前两件事都表现为「空列表」,于是校验一律跳过(`efforts and ...`),
        换模型 / 换默认模型时留下的旧档位就一路被下发给 provider——真机上的表现
        是任务第一条 turn 就 UNSUPPORTED_REASONING_EFFORT 失败。

        给了 provider 就要求 (id, provider) 精确命中:同 id 的模型在不同 provider
        下是**不同的模型**(档位不同),拿别人的元数据判断只会把对的判成错的。
        """
        if not model:
            return False, []
        if rows is None:
            rows = self._studio_state().get("models") or []
        for item in rows:
            if not isinstance(item, dict) or item.get("id") != model:
                continue
            if provider and item.get("provider") != provider:
                continue
            reasoning = item.get("reasoning") or {}
            efforts = [str(e.get("id")) for e in (reasoning.get("efforts") or []) if e.get("id")]
            return True, efforts
        return False, []

    def _dispatch_target(
        self,
        model: str | None,
        provider: str | None,
        effort: str | None,
    ) -> tuple[str | None, str | None, str | None]:
        """把「要派给谁」规整成一条真能跑通的 (model, provider, effort)。

        手动执行和自动模式**都**从 `_build_runner` 过,所以规整放在这里一次做完:

          1. 对齐 model 与 provider:面板存的是两个独立字段,换过模型之后很容易
             留下上一轮的 provider,那样派下去就是 UNKNOWN_MODEL;
          2. 丢掉模型不接受的思考档位(含「一个档位都没声明」):宿主对不支持的
             档位是整轮拒绝,不会退回默认档位。

        只悄悄去掉档位、不改成别的档位:去掉等于「用模型默认」,改成另一档才是撒谎。
        """
        rows = self._studio_state().get("models") or []
        provider = str(provider or "").strip() or None
        if model and rows:
            # 与 run_task 同一条规则：能唯一定位就纠正过去。
            #
            # 同名多路由时**必须**挑一条，不能把 provider 留空：宿主的
            # `AgentModel.current()` 是 `provider && model ? toSelection(...) : undefined`，
            # 只要 provider 为空就直接抛
            # 「agent ... has no provider/model: set AgentOptions.provider ...」。
            # 也就是说「留空交宿主按 model 路由」这条路根本不存在——留空等于让
            # 这一单在第一条 turn 就死。挑不出唯一答案时按下述顺序兜底：
            #   1. 调用方给的 provider 只要在候选里就留着；
            #   2. 否则用候选里第一个（目录顺序，宿主自己排的优先级）。
            resolved, _problem = self._resolve_provider(model, provider, rows)
            if resolved:
                provider = resolved
            else:
                candidates = self._providers_for_model(model, rows)
                if candidates:
                    provider = candidates[0]
        known, allowed = self._declared_efforts(model, provider, rows=rows)
        if effort and known and effort not in allowed:
            effort = None
        return model, provider, effort

    # -- 候选模型链 ----------------------------------------------------------
    def _fallback_chain(self) -> list[dict]:
        """自动配置里的候选模型链（已按目录校验、规整成 {provider, model, effort}）。

        数据源是 `auto.fallback_models`：面板上「额度用完后接着用」的那一列。
        这里做三件事：
          1. 丢掉落不到目录里的条目（模型被下架 / 手改错了名字），并在状态里
             留下原因——静默丢弃会让人以为配置没保存；
          2. 按目录把 (model, provider) 对齐：只给了 model 就按目录补 provider，
             **永远补到一条具体路由**（同名多路由时取目录顺序第一条）——宿主的
             `AgentModel.current()` 要求 provider 非空，留空等于让这条候选在轮到
             它的时候必然失败；
          3. 档位按该模型自己声明的集合校验，不支持就清空用默认（与主模型同一
             条规则：显式给了错的档位才该报错，候选链里的旧档位属于前者之外的
             历史残留）。
        """
        raw = self._panel_state.get("auto", {}).get("fallback_models") or []
        rows = self._studio_state().get("models") or []
        chain: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            model = str(item.get("model") or "").strip()
            if not model:
                continue
            provider = str(item.get("provider") or "").strip()
            if provider and not self._catalog_has(model, provider, rows):
                # provider 对不上这个模型：按目录重新定位，而不是丢掉候选
                provider = self._provider_for_model(model, rows) or ""
            elif not provider:
                provider = self._provider_for_model(model, rows) or ""
            if not provider and rows:
                # 同名多路由（_provider_for_model 判不出唯一）时不能留空：候选链
                # 里一条 provider 为空的条目，轮到它就会抛「has no provider/model」，
                # 而这恰恰发生在主模型刚失败、最需要它接上的时候。按目录顺序挑第一条。
                candidates = self._providers_for_model(model, rows)
                if candidates:
                    provider = candidates[0]
            if rows and not self._catalog_has(model, provider, rows):
                # 目录里有内容但找不到这个模型：它已经不可路由了，跳过
                continue
            effort = str(item.get("effort") or "").strip()
            known, allowed = self._declared_efforts(model, provider or None, rows=rows)
            if effort and known and effort not in allowed:
                # 「一个档位都没声明」也算不支持:带着它派下去必然被宿主整轮拒掉
                effort = ""
            key = (provider, model)
            if key in seen:
                continue
            seen.add(key)
            chain.append({"provider": provider or None, "model": model, "effort": effort or None})
        return chain

    @staticmethod
    def _catalog_has(model: str, provider: str, rows: list) -> bool:
        for item in rows:
            if not isinstance(item, dict) or item.get("id") != model:
                continue
            if not provider or item.get("provider") == provider:
                return True
        return False

    def fallback_options(self) -> list[dict]:
        """面板画候选链用的行：每条带「现在还在不在目录里」的判定。

        面板不该自己猜模型是否可用——它只负责展示，判定一律以引擎为准。
        """
        rows = self._studio_state().get("models") or []
        chain = self._fallback_chain()
        out = []
        for item in chain:
            model = item["model"]
            provider = item.get("provider") or ""
            out.append(
                {
                    "provider": item.get("provider"),
                    "model": model,
                    "effort": item.get("effort"),
                    "available": self._catalog_has(model, provider, rows) if rows else True,
                    "efforts": self._efforts_for(model, provider or None),
                }
            )
        return out

    # -- 完成通知 ------------------------------------------------------------
    def advance(self, task_id: str) -> dict:
        """恢复推进：父类的后台线程跑完（可能把任务推到 verified）后，立刻发通知。

        父类只在 `_advance_task` 里改任务状态；真正的 task.completed 投递属于
        `handoffctl notifier` 那半段，studio 引擎里没人跑它——所以以前点完
        「恢复推进」，任务变 verified 了，前端却一直收不到完成事件。这里在
        后台线程结束时喊一声，让投递线程立即发一轮，不用等下一个 tick。
        """
        result = super().advance(task_id)
        self._watch_advance(task_id)
        return result

    def reverify_task(self, task_id: str, reason: str = "studio：重新验收") -> dict:
        """重新验收：与 advance 同一个坑——验收结果（verified/failed 都是终态事件）
        只入 outbox，没有常驻 notifier 就发不出去；后台线程结束后踢一脚投递线程。

        复用 `_watch_advance`：重新验收走的也是 `_advance` 槽位。
        """
        result = super().reverify_task(task_id, reason)
        self._watch_advance(task_id)
        return result

    def _watch_advance(self, task_id: str) -> None:
        def wait_done() -> None:
            while True:
                info = self._advance
                if info is None or info.get("task_id") != task_id or info.get("done"):
                    break
                time.sleep(0.2)
            # 不论成功 / blocked / 出错都踢一脚：出错时 outbox 里也可能有
            # 失败任务刚入队的 task.completed（failed 也是终态，要通知前端）。
            self._notifications.kick()

        threading.Thread(
            target=wait_done, name=f"studio-advance-notify-{task_id}", daemon=True
        ).start()

    # -- 部署联动：部署控制台成功后自动推进工作台任务 --------------------------
    #: 单次部署联动最多等多久（秒）。包含一个或多个任务的 advise→deliver：
    #: 每个任务的 cmd_deliver 自己有部署探测 + 验收预算，这里给足余量即可。
    DEPLOY_LINK_TIMEOUT_SECONDS = 7200.0

    def _deploy_link_snapshot(self) -> dict:
        with self._deploy_link_lock:
            history = []
            for record in self._deploy_link_history[-5:]:
                item = dict(record)
                item["tasks"] = [dict(t) for t in record.get("tasks") or []]
                history.append(item)
            return {
                "running": bool(
                    self._deploy_link_thread is not None
                    and self._deploy_link_thread.is_alive()
                ),
                "history": history,
            }

    def deployment_landed(self, payload: dict) -> dict:
        """部署控制台报告工作流成功：让工作台自动推进与该次部署关联的任务。

        只做「通知」与调度：真正的状态迁移仍走现有 `advance()`（内部调用
        `cmd_deliver` 做部署对齐与验收检查）。部署工作流成功不等于每个任务
        都已被包含——payload 里的 `sha` 是工作流构建/部署的 develop 提交，
        只有其祖先链上的交付目标才会被选中。

        幂等：同一 `(repo, sha, run_id)` 已在排队/进行/完成时直接返回已接受的
        记录，不重复触发（部署控制台重试或引擎重启后补发都不会重复推进）。
        """
        if not isinstance(payload, dict):
            raise SchemaError("部署联动请求必须是对象")
        repo_id = str(payload.get("repo") or "").strip()
        sha = str(payload.get("sha") or "").strip().lower() or None
        repo = self.config.repositories.get(repo_id)
        if repo is None:
            raise SchemaError(f"未注册的部署仓库: {repo_id!r}")
        if repo.role != "backend":
            raise SchemaError(f"部署联动只支持后端仓库: {repo_id}（角色 {repo.role}）")
        if sha is not None and not is_full_sha(sha):
            raise SchemaError(f"部署联动需要完整的部署提交 SHA，收到: {sha!r}")
        run_id = payload.get("run_id")
        try:
            run_id = int(run_id) if run_id is not None and str(run_id).strip() else None
        except (TypeError, ValueError):
            run_id = None
        key = (repo_id, sha, run_id)
        with self._deploy_link_lock:
            for existing in self._deploy_link_history:
                if (existing.get("repo"), existing.get("sha"), existing.get("run_id")) == key:
                    if existing.get("state") in ("queued", "running", "done"):
                        return {
                            "accepted": True,
                            "duplicate": True,
                            "state": existing.get("state"),
                            "message": "该次部署的联动已经收到，不重复触发",
                        }
            record = {
                "repo": repo_id,
                "sha": sha,
                "run_id": run_id,
                "run_url": str(payload.get("run_url") or "").strip() or None,
                "ref": str(payload.get("ref") or "").strip() or None,
                "at": iso(),
                "state": "queued",
                "tasks": [],
                "message": None,
                "error": None,
            }
            self._deploy_link_history.append(record)
            del self._deploy_link_history[:-10]
            thread = threading.Thread(
                target=self._deployment_link_worker,
                args=(record,),
                name="studio-deploy-link",
                daemon=True,
            )
            self._deploy_link_thread = thread
            thread.start()
        return {
            "accepted": True,
            "duplicate": False,
            "state": "queued",
            "message": "已收到部署完成通知，工作台将自动推进关联任务",
        }

    def _deploy_link_update(self, record: dict, **patch) -> None:
        with self._deploy_link_lock:
            record.update(patch)

    def _deployment_link_candidates(self, repo_id: str, sha: str) -> list[dict]:
        """挑出「这次部署包含、且还停在交付链上」的任务。

        - 状态：merged / deployed / verifying（部署之后能接着向前走的）；
          `deployed + awaiting_business_evidence` 交给既有的自动补证据线程，
          不重复 advance；conversation_origin 不参与交付链。
        - 归属：target.repo 必须是本次部署的仓库，任务环境要有版本探测地址。
        - 关联：任务的交付目标（merge_sha / head_sha / target_sha）就是部署
          提交，或是它的祖先。工作流成功只说明 develop 的 HEAD 已部署，不能
          把之后才合入、尚未上线的任务也一起推进。
        """
        from handoff import acceptance_report

        repo = self.config.repositories.get(repo_id)
        if repo is None:
            return []
        store = self._store(push=False)
        try:
            tasks = store.peek_tasks(status=["merged", "deployed", "verifying"])
        except HandoffError:
            return []
        ancestry = None
        out: list[dict] = []
        for task in tasks:
            if task.get("conversation_origin"):
                continue
            if (task.get("target") or {}).get("repo") != repo_id:
                continue
            status = task.get("status")
            outcome = (task.get("result") or {}).get("verification_outcome")
            if status == "deployed" and outcome == acceptance_report.AWAITING_BUSINESS_EVIDENCE:
                continue
            env_name = (task.get("acceptance") or {}).get("environment")
            env = self.config.environments.get(env_name)
            if env is None or not env.version_url():
                continue
            target = deployment_target(task)
            if not is_full_sha(target):
                continue
            if target != sha:
                if ancestry is None:
                    ancestry = CommitAncestry(self.root, repo)
                try:
                    contained, _error = ancestry.contains(target, sha)
                except Exception as exc:  # noqa: BLE001 - 单任务判断失败不拖死其他任务
                    print(f"[studio] 部署联动：{task['id']} 提交包含关系判断失败：{exc}", flush=True)
                    contained = False
                if not contained:
                    continue
            out.append({"task_id": task["id"], "status": status, "state": "queued"})
        return out

    def _deployment_link_advance_one(self, task_id: str) -> dict:
        """在后台推进单个任务，等它这一轮结束后返回结果。

        `advance()` 一次只允许一个（另有 `_verify_mutex` 与自动补证据共享）。
        遇到并发占用时重试，不把整个联动队列卡死；调用方串行调用本方法，
        上一单结束再开下一单。结果取自 `self._advance` 与任务当前状态。
        """
        deadline = time.monotonic() + self.DEPLOY_LINK_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self._advance_is_active() or self._deliver_is_active():
                time.sleep(1.0)
                continue
            try:
                current = self._store(push=False).peek(task_id)
            except HandoffError as exc:
                return {"task_id": task_id, "state": "error", "error": getattr(exc, "message", str(exc))}
            if current.get("status") not in ("merged", "deployed", "verifying"):
                return {"task_id": task_id, "state": "skipped", "status": current.get("status")}
            try:
                self.advance(task_id)
            except ConflictError:
                time.sleep(2.0)
                continue
            except HandoffError as exc:
                return {"task_id": task_id, "state": "error", "error": getattr(exc, "message", str(exc))}
            while True:
                info = self._advance
                if info is None or info.get("task_id") != task_id or info.get("done"):
                    break
                time.sleep(0.5)
            info = self._advance or {}
            try:
                final = self._store(push=False).peek(task_id)
                final_status = final.get("status")
            except HandoffError:
                final_status = None
            return {
                "task_id": task_id,
                "state": "advanced",
                "result": info.get("result"),
                "status": final_status,
                "error": info.get("error"),
            }
        return {"task_id": task_id, "state": "timeout", "error": "等待其他验收/推进结束超时"}

    def _deployment_link_worker(self, record: dict) -> None:
        sha = record.get("sha")
        repo_id = record.get("repo")
        try:
            self._deploy_link_update(record, state="running")
            store = self._store(push=False)
            try:
                store.sync()
            except HandoffError as exc:
                print(f"[studio] 部署联动：同步交接仓跳过（{getattr(exc, 'message', exc)}）", flush=True)
            try:
                refresh_deployment_evidence(
                    store,
                    self.config,
                    actor=Actor("worker", self.config.panel.worker_id),
                    log=lambda message: print(f"[studio] 部署联动：{message}", flush=True),
                )
            except HandoffError as exc:
                print(f"[studio] 部署联动：刷新部署证据跳过（{getattr(exc, 'message', exc)}）", flush=True)
            if not sha:
                self._deploy_link_update(
                    record,
                    state="failed",
                    error="缺少部署提交 SHA，无法判断哪些任务属于这次部署",
                    finished_at=iso(),
                )
                return
            candidates = self._deployment_link_candidates(repo_id, sha)
            self._deploy_link_update(record, tasks=[dict(c) for c in candidates])
            results: list[dict] = []
            for candidate in candidates:
                outcome = self._deployment_link_advance_one(candidate["task_id"])
                results.append(outcome)
                with self._deploy_link_lock:
                    for index, item in enumerate(record.get("tasks") or []):
                        if item.get("task_id") == outcome.get("task_id"):
                            record["tasks"][index] = {**item, **outcome}
                            break
                print(
                    f"[studio] 部署联动：{outcome.get('task_id')} → "
                    f"{outcome.get('result') or outcome.get('state')}（{outcome.get('status') or '?'}）",
                    flush=True,
                )
            if self._auto_evidence_enabled():
                try:
                    self.auto_evidence_sweep()
                except Exception as exc:  # noqa: BLE001
                    print(f"[studio] 部署联动：自动补证据本轮跳过（{exc}）", flush=True)
            self._deploy_link_update(
                record,
                state="done",
                finished_at=iso(),
                message=f"已推进 {len([r for r in results if r.get('state') == 'advanced'])} 个任务"
                if results
                else "没有等待这次部署的关联任务",
            )
        except Exception as exc:  # noqa: BLE001 - 联动线程不能把引擎带崩
            self._deploy_link_update(
                record,
                state="failed",
                error=f"{type(exc).__name__}: {exc}",
                finished_at=iso(),
            )
            print(f"[studio] 部署联动失败：{type(exc).__name__}: {exc}", flush=True)

    def resend_completed(self, task_id: str) -> dict:
        """重发完成通知；发完后把投递线程的计数刷新一次。

        `replay_task_completed` 自己会同步发这一次，但它顺手往 outbox 里留了新行
        （同一任务的下一条记录），投递线程的水位要跟着推进，否则下一轮会把这条
        已送达的记录重新当成待发。所以这里既踢一脚，也顺手回报送达情况。
        """
        result = super().resend_completed(task_id)
        self._notifications.kick()
        if isinstance(result, dict):
            result["delivery_status"] = self._notifications.task_event_status(task_id)
        return result

    def notification_status(self, task_id: str) -> dict:
        """某个任务的完成通知送到哪了（面板「恢复推进」后能看到）。

        没有历史通知时返回 `{"delivered": False, "reason": "no_event"}`，
        而不是 404——面板是轮询调用，缺一条记录不是错误。
        """
        status = self._notifications.task_event_status(task_id)
        if status is None:
            return {"task_id": task_id, "delivered": False, "reason": "no_event"}
        return status

    def flush_notifications(self) -> dict:
        """手动把 outbox 里到期的完成通知发一轮（面板兜底按钮 / 排障用）。"""
        return self._notifications.flush()

    def deliver(self, task_id: str, force: bool = False) -> dict:
        """验收（deliver）：同样是后台线程，结束后立刻发通知。

        与 advance 同一个坑：cmd_deliver 把任务推到 verified 只写 outbox，
        没有常驻 notifier 就永远发不出去。

        ``force=True``（面板「直接进入验收」）：跳过「到达可验收状态」的
        状态门槛和对交付物的硬性要求，直接跑 cmd_deliver 的部署对齐 + 检查。
        没有 merge_sha/head_sha 的任务由 cmd_deliver 以环境当前版本为目标完成
        对齐，检查结论仍由真实检查决定。需要补业务证据的任务必须先有交付轮次，
        且验收结果仍由 cmd_deliver 根据本轮证据决定。
        """
        result = super().deliver(task_id, force=force)
        self._watch_deliver(task_id)
        return result

    def _prepare_deliver(self, task_id: str, force: bool) -> None:
        if force:
            self._force_to_deliverable(task_id)

    # cmd_deliver 接受的状态；目录模式没有合并环节，delivered/awaiting_merge
    # 且带 PR 的任务会被它要求先合并，这里直接归一到 merged。
    _DELIVERABLE = frozenset({"merged", "deployed", "verifying"})
    # 可强制进入验收的状态：除终态 cancelled 外的全部状态。open / claimed /
    # in_progress / failed 这类「还没交付」的任务也允许——人点强制就是明确要
    # 越过交付链路直接验；但归一到哪个状态由交付证据决定（见
    # _force_target_status），之后仍由 cmd_deliver 的部署对齐 + 检查决定成败，
    # 不会伪造通过；没有可部署的目标时由 cmd_deliver 探测环境版本，不硬写 merged。
    _FORCE_ACCEPTABLE = frozenset(
        {
            "open", "claimed", "in_progress", "failed",
            "delivered", "awaiting_merge", "merged", "deployed", "verifying",
            "verified", "frontend_accepted",
        }
    )

    def _force_to_deliverable(self, task_id: str) -> None:
        """把任务归一到 cmd_deliver 能直接验收的状态。

        归一目标由任务手里的交付证据决定，不能一律写 merged：语义校验要求
        merged 必须带 result.merge_sha（PR 模式专属），对一个还没交付的
        open/failed 任务写 merged 会被 store 原地拒绝，面板只剩一句
        「任务单校验失败（1 处）」——人既不知道缺什么，也不知道下一步点哪。

        - merged / deployed / verifying：已经可验收，不动。
        - delivered / awaiting_merge 且没有 PR：目录模式，cmd_deliver 本就接受，
          不动（与「恢复推进」的目录模式分支一致）。
        - 有 merge_sha：归一到 merged，cmd_deliver 用它对齐部署。
        - 没有 merge_sha 但有可部署的 head_sha（PR 模式要 branch+head_sha，
          目录模式要 worktree+notes，即 delivered 的证据要求）：归一到 delivered。
        - 有未合并的 PR：拒绝，提示先走「恢复推进」（合并不是验收的职责）。
        - 什么交付物都没有：不动状态——cmd_deliver 的 force 路径会以环境当前
          版本为目标完成对齐并跑检查，不需要这里伪造一个交付状态。

        为避免破坏状态机，走 store.update 的原地变更（与 request_reverify 同样
        的手法），只改 status、记录一条事件；不动代码、不动 result。写入若仍被
        校验拒绝，把校验原因原样带出来，不留给面板一句天书。
        """
        store = self._store(push=True)
        task = store.peek(task_id)
        if task.get("require_business_evidence") is True and task["attempt"] < 1:
            raise ConflictError("要求业务证据的任务必须先由交付方认领，才能开始验收")
        status = task.get("status")
        if status in self._DELIVERABLE:
            return
        if status not in self._FORCE_ACCEPTABLE:
            raise HandoffError(
                f"任务状态 {status!r} 无法直接进入验收"
                f"（允许 {', '.join(sorted(self._FORCE_ACCEPTABLE))}）"
            )
        if status in ("delivered", "awaiting_merge") and not (task.get("result") or {}).get(
            "pr_number"
        ):
            return
        target = self._force_target_status(task)
        if target is None:
            # 没有可对齐的交付物：留给 cmd_deliver 的 force-no-target 分支处理。
            return

        def normalize(current: dict) -> None:
            if current["status"] == "cancelled":
                raise ConflictError(f"{task_id}: 已取消的任务无法直接进入验收")
            require_snapshot(current, task)
            current["status"] = target

        try:
            store.update(
                task_id,
                expected_revision=task["revision"],
                mutate=normalize,
                event_type="task.status_changed",
                summary=f"面板：直接进入验收（强制归一到 {target}）",
                actor=self.PANEL_ACTOR,
                metadata={"force": True, "from_status": status, "to_status": target},
            )
        except SchemaError as exc:
            reasons = "；".join(exc.errors or [])
            raise ConflictError(
                f"任务无法归一到可验收状态（{target}）：{reasons or exc.message}"
            ) from exc

    @staticmethod
    def _force_target_status(task: dict) -> str | None:
        """按交付证据挑一个语义上合法、cmd_deliver 又接受的目标状态。

        挑不出来返回 None：没有可部署的目标时由 cmd_deliver 的 force 路径以
        环境当前版本为目标完成对齐，不能靠改状态硬造一个 merged 出来。
        """
        result = task.get("result") or {}
        if result.get("merge_sha"):
            return "merged"
        pr_number = result.get("pr_number")
        if pr_number:
            raise ConflictError(
                f"PR #{pr_number} 尚未合并，不能直接验收；请先点「恢复推进」完成合并"
            )
        if result.get("head_sha") and (
            result.get("branch") or (result.get("worktree") and result.get("notes"))
        ):
            return "delivered"
        return None

    def _watch_deliver(self, task_id: str) -> None:
        def wait_done() -> None:
            while True:
                info = self._deliver
                if info is None or info.get("task_id") != task_id or info.get("done"):
                    break
                time.sleep(0.2)
            self._notifications.kick()

        threading.Thread(
            target=wait_done, name=f"studio-deliver-notify-{task_id}", daemon=True
        ).start()

    # -- 自动补证据线程 ------------------------------------------------------
    #: 扫描周期。比面板轮询（3s）慢得多：每一步都要打网络、写 Git、跑验收，
    #: 扫得太密只会重复撞冷却。
    AUTO_EVIDENCE_INTERVAL_SECONDS = 60.0

    def _ensure_auto_evidence_loop(self) -> None:
        """把自动补证据线程拉起来（幂等）。"""
        if self._auto_evidence_thread is not None and self._auto_evidence_thread.is_alive():
            return
        self._auto_evidence_stop.clear()
        thread = threading.Thread(
            target=self._auto_evidence_loop, name="studio-auto-evidence", daemon=True
        )
        self._auto_evidence_thread = thread
        thread.start()

    def _auto_evidence_loop(self) -> None:
        interval = max(float(self.AUTO_EVIDENCE_INTERVAL_SECONDS), 5.0)
        # 启动后先等一小会儿：引擎刚起来时插件可能还没公布路由、会话文件也可能
        # 正在被写入。太早扫一轮只会把「会话缺失」写进历史，误导人。
        self._auto_evidence_stop.wait(timeout=min(interval, 15.0))
        while not self._auto_evidence_stop.is_set():
            try:
                fired = self.auto_evidence_sweep()
                for record in fired:
                    print(
                        f"[studio] 自动补证据 {record['task_id']}: "
                        f"{record.get('action')} → {record.get('deliver') or record.get('reason')}",
                        flush=True,
                    )
            except Exception as exc:  # noqa: BLE001 - 扫描绝不能把线程带崩
                print(f"[studio] 自动补证据本轮跳过：{exc}", flush=True)
            self._auto_evidence_stop.wait(timeout=interval)

    def shutdown(self) -> None:
        if self._conversation_pump is not None:
            self._conversation_pump.stop()
        # 先停投递线程：它可能在长退避里，别让进程退出时还挂着数据库连接。
        stop = getattr(self, "_auto_evidence_stop", None)
        if stop is not None:
            stop.set()
        pump = getattr(self, "_notifications", None)
        if pump is not None:
            try:
                pump.stop()
            except Exception:  # noqa: BLE001 - 关停阶段不掩蔽父类的清理
                pass
        super().shutdown()


__all__ = [
    "ENDPOINT_FILENAME",
    "ENDPOINT_VERSION",
    "EXECUTORS",
    "SANDBOX_MODES",
    "StudioService",
    "TOKEN_ENV",
    "TOKEN_FILENAME",
    "URL_ENV",
    "discover_route",
    "dsh_home",
    "studio_token",
]
