"""StudioServer：只提供 JSON API 的本机服务（不提供 HTML 页面）。

为什么要单独一份：原面板 `handoff.panel.server.PanelServer` 把 HTML 与路由写在
同一个 Handler 里，而 studio 的界面是 DSH 自己的 React 面板，不需要也不该再发一份
HTML。但 **API 形状必须与原来完全一致**，这样新界面就是原面板的等价重写，而不是
一套平行方言。

路由因此刻意与 `src/handoff/panel/server.py` 对齐，差别只有：
    多了 /api/studio/models、/api/studio/select —— DSH 模型选择
    少了 /             —— 没有 HTML
"""

from __future__ import annotations

import json
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from handoff.errors import ConflictError, HandoffError, SchemaError, TaskNotFound

from .service import StudioService

_TASK_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)


class _QuietServer(ThreadingHTTPServer):
    """浏览器刷新/切页会掐断在途轮询，这类断连是常态，不该刷一大片栈。"""

    daemon_threads = True

    # Windows 上 SO_REUSEADDR 允许**两个进程绑定同一个端口**，于是几个引擎
    # 同时"活着"、请求随机落到旧实例上，状态怎么看都不对（原面板踩过同一个坑）。
    # 关掉它：端口被占就直接报错，而不是静默叠一层。
    allow_reuse_address = False

    # 光 allow_reuse_address=False 在 Windows 上还不够：默认绑定语义下，另一个
    # 进程仍可能把同一个 127.0.0.1:port 再绑一次（本次就真出了双引擎：两个
    # `python -m handoff_studio --port 8791` 同时活着，旧实例内存里的 auto 配置
    # 会把新实例刚保存的 worktree 隔离覆盖回指定目录）。SO_EXCLUSIVEADDRUSE
    # 让「同一个端口只许一个进程」，第二个实例起服务时直接 WSAEADDRINUSE 退出，
    # 而不是悄悄分走一半请求。
    def server_bind(self):  # noqa: ANN001, ANN202 - 与 socketserver 签名一致
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        return super().server_bind()

    def handle_error(self, request, client_address) -> None:  # noqa: ANN001
        exc = sys.exc_info()[1]
        if isinstance(exc, _DISCONNECT_ERRORS):
            return
        super().handle_error(request, client_address)


class StudioServer:
    def __init__(self, service: StudioService, *, host: str = "127.0.0.1", port: int = 8791):
        self.service = service
        self.host = host
        self.port = port
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> tuple[str, int]:
        if self.host not in ("127.0.0.1", "localhost", "::1"):
            raise HandoffError(f"studio 只允许绑定本机回环地址，拒绝 {self.host!r}")
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "handoff-studio/0.1"

            def _send_error(self, exc: HandoffError) -> None:
                """与原面板同形：把 as_dict() 摊平到顶层（code / message / 上下文）。"""
                self._send_json({"ok": False, **exc.as_dict()}, status=_status_for(exc))

            # -- GET --------------------------------------------------------
            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                path = parts.path
                try:
                    if path == "/api/state":
                        self._send_json(owner.service.state())
                        return
                    if path == "/api/studio/models":
                        self._send_json(owner.service.studio_models())
                        return
                    if path == "/api/tasks":
                        query = parse_qs(parts.query)
                        status = (query.get("status") or [None])[-1]
                        # 自由文本搜索（任务 ID / 标题 / 任务单全文）。空串与缺席
                        # 等价：都不过滤。`q` 与 `query` 两个名字都认，谁好记用谁。
                        needle = (query.get("q") or query.get("query") or [""])[-1]
                        needle = str(needle or "").strip() or None
                        page = _positive_int(query, "page", default=1)
                        page_size = _positive_int(query, "page_size", default=20, cap=100)
                        self._send_json(
                            owner.service.list_tasks_page(
                                status=status, page=page, page_size=page_size, query=needle
                            )
                        )
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/conversation"):
                        self._require_loopback()
                        task_id = _task_id(path, suffix="/conversation")
                        self._send_json(owner.service.task_conversation(task_id))
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/sessions"):
                        task_id = _task_id(path, suffix="/sessions")
                        executor = (parse_qs(parts.query).get("executor") or ["dsh"])[-1]
                        self._send_json(
                            {"executor": executor, "sessions": owner.service.sessions(executor, task_id=task_id)}
                        )
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/notify-status"):
                        # 必须在通用的 /api/tasks/<id> 之前：否则被当成任务 id 解析
                        task_id = _task_id(path, suffix="/notify-status")
                        self._send_json({"ok": True, **owner.service.notification_status(task_id)})
                        return
                    if path.startswith("/api/sessions/"):
                        executor = _task_id(path, prefix="/api/sessions/")
                        task_id = (parse_qs(parts.query).get("task") or [None])[-1]
                        self._send_json(
                            {"executor": executor, "sessions": owner.service.sessions(executor, task_id=task_id)}
                        )
                        return
                    if path.startswith("/api/tasks/"):
                        self._send_json(owner.service.get_task(_task_id(path)))
                        return
                    if path == "/api/logs":
                        query = parse_qs(parts.query)
                        task_id = (query.get("task") or [""])[-1]
                        _validate_task_id(task_id)
                        raw = (query.get("attempt") or [None])[-1]
                        attempt = int(raw) if raw and raw.isdigit() else None
                        tail = _positive_int(query, "tail", default=400, cap=5000)
                        self._send_json(owner.service.logs(task_id, attempt=attempt, tail=tail))
                        return
                    self._send_json({"ok": False, "error": f"未找到路由: {path}"}, status=404)
                except HandoffError as exc:
                    self._send_error(exc)
                except (OSError, ValueError) as exc:
                    # 路径穿越 / 坏 JSON / 文件系统错误：客户端问题，不是 500
                    self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=400)
                except Exception as exc:  # noqa: BLE001 - 服务不能 500 崩溃
                    self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=500)

            # -- POST -------------------------------------------------------
            def do_POST(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                try:
                    self._require_loopback()
                    payload = self._read_json_body()
                    if path.startswith("/api/tasks/") and path.endswith(("/conversation/approve", "/conversation/reject")):
                        approve = path.endswith("/approve")
                        task_id = _task_id(path, suffix="/conversation/approve" if approve else "/conversation/reject")
                        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                            raise SchemaError("协作审批必须使用 application/json")
                        local_host = f"127.0.0.1:{self.server.server_address[1]}"
                        if (
                            self.headers.get("Host") != local_host
                            or self.headers.get("X-Handoff-Studio-Approval") != "1"
                            or self.headers.get("Origin") is not None
                            or self.headers.get("Sec-Fetch-Site") is not None
                        ):
                            raise SchemaError("请在 DSH Studio 同源面板审批协作请求")
                        self._send_json({"ok": True, **owner.service.act_on_conversation(task_id, payload, approve=approve)})
                        return
                    if path == "/api/sync":
                        self._send_json({"ok": True, **owner.service.sync()})
                        return
                    if path == "/api/mode":
                        self._send_json({"ok": True, **owner.service.set_mode(payload)})
                        return
                    if path == "/api/studio/select":
                        self._send_json({"ok": True, **owner.service.select_model(payload)})
                        return
                    if path == "/api/studio/options":
                        # 执行弹窗要的全部选项：模型 + 每个模型支持的档位 + 执行器表
                        self._send_json(
                            {
                                "ok": True,
                                **owner.service.run_options(
                                    payload.get("model"), payload.get("provider")
                                ),
                            }
                        )
                        return
                    if path == "/api/studio/deployment-landed":
                        # 部署控制台工作流成功后的联动通知：后台刷新部署证据并推进
                        # 本次部署包含的任务（merged→deployed→verified / 待补证据）。
                        self._send_json(
                            {"ok": True, **owner.service.deployment_landed(payload)}
                        )
                        return
                    if path == "/api/studio/catalog":
                        self._send_json({"ok": True, **owner.service.remember_catalog(payload.get("catalog") or {})})
                        return
                    if path == "/api/studio/evidence-options":
                        self._send_json({"ok": True, **owner.service.evidence_options()})
                        return
                    if path == "/api/evidence/generate":
                        # submit=False 只回草稿；submit=True 才写进交接仓（原因见
                        # service.generate_evidence 的文档字符串）。
                        # body：人在弹窗里改过的最终文本；给了就用它，不再重新生成。
                        self._send_json(
                            {
                                "ok": True,
                                **owner.service.generate_evidence(
                                    str(payload.get("task_id") or ""),
                                    model=payload.get("model"),
                                    provider=payload.get("provider"),
                                    effort=payload.get("effort"),
                                    attempt=payload.get("attempt"),
                                    submit=bool(payload.get("submit")),
                                    deliver_after=bool(payload.get("deliver_after")),
                                    body=payload.get("body"),
                                ),
                            }
                        )
                        return
                    if path == "/api/evidence/session":
                        # 面板上填会话 cookie：比让人去改文件现实得多。
                        # 返回值刻意不含 cookie 值，只回名称/长度。
                        self._send_json(
                            {
                                "ok": True,
                                **owner.service.save_session_cookie(
                                    str(payload.get("cookie") or "")
                                ),
                            }
                        )
                        return
                    if path == "/api/evidence/probe":
                        # 服务端直接读本地会话 cookie 去 dev 取只读观测，面板只显示结果。
                        # 这样人不用开 DevTools 复制 JSON，也不会把 Set-Cookie 整串
                        # 当成请求头贴进来。
                        self._send_json(
                            {
                                "ok": True,
                                **owner.service.probe_dev(
                                    str(payload.get("task_id") or ""),
                                    payment_id=payload.get("payment_id"),
                                    keyword=payload.get("keyword"),
                                ),
                            }
                        )
                        return
                    if path == "/api/evidence/interview":
                        # 数据不在手上时先问「还缺什么」：返回的 questions 由人逐条作答，
                        # 再连 qa 一起回灌，第二轮只会问还没答的部分。
                        self._send_json(
                            {
                                "ok": True,
                                **owner.service.interview_evidence(
                                    str(payload.get("task_id") or ""),
                                    model=payload.get("model"),
                                    provider=payload.get("provider"),
                                    effort=payload.get("effort"),
                                    known=payload.get("known"),
                                    qa=payload.get("qa") or [],
                                ),
                            }
                        )
                        return
                    if path == "/api/tasks/create":
                        self._send_json({"ok": True, **owner.service.create_task(payload)})
                        return
                    if path == "/api/runs/cancel":
                        # 并发执行时面板会带 task_id 指到具体一单；不带就沿用旧语义
                        # （取消最近开始的那一单）。
                        task_id = str(payload.get("task_id") or "").strip() or None
                        self._send_json({"ok": True, **owner.service.cancel(task_id)})
                        return
                    if path == "/api/notify/flush":
                        # 手动把 outbox 里到期的完成通知发一轮；面板在「恢复推进」
                        # 结束后会调它兜底（后台线程本身也会自动发）。
                        self._send_json({"ok": True, "flush": owner.service.flush_notifications()})
                        return
                    if path == "/api/runs/steer":
                        self._send_json(
                            {
                                "ok": True,
                                **owner.service.steer(
                                    str(payload.get("text") or ""),
                                    str(payload.get("task_id") or "").strip() or None,
                                ),
                            }
                        )
                        return
                    if path == "/api/runs/security":
                        self._send_json(
                            {
                                "ok": True,
                                **owner.service.set_security_mode(
                                    payload.get("codex_sandbox"),
                                    apply_now=bool(payload.get("apply_now")),
                                ),
                            }
                        )
                        return
                    if path == "/api/deliver":
                        task_id = str(payload.get("task_id") or "")
                        _validate_task_id(task_id)
                        force = bool(payload.get("force"))
                        self._send_json({"ok": True, **owner.service.deliver(task_id, force=force)})
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/run"):
                        task_id = _task_id(path, suffix="/run")
                        self._send_json({"ok": True, **owner.service.run_task(task_id, **_run_kwargs(payload))})
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/session"):
                        # 手动登记「上一轮用的 DSH 会话」：升级前的老任务没有索引，
                        # 引擎换进程后内存里的 run 也没了，靠这条把它补回来。
                        task_id = _task_id(path, suffix="/session")
                        self._send_json({"ok": True, **owner.service.remember_session(task_id, payload)})
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/retry"):
                        self._send_json({"ok": True, **owner.service.retry(_task_id(path, suffix="/retry"))})
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/release"):
                        task_id = _task_id(path, suffix="/release")
                        reason = str(payload.get("reason") or "studio 释放租约")
                        self._send_json({"ok": True, **owner.service.release(task_id, reason)})
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/accept"):
                        task_id = _task_id(path, suffix="/accept")
                        reason = str(payload.get("reason") or "studio：前端验收通过")
                        self._send_json({"ok": True, **owner.service.accept(task_id, reason)})
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/advance"):
                        self._send_json({"ok": True, **owner.service.advance(_task_id(path, suffix="/advance"))})
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/reverify"):
                        task_id = _task_id(path, suffix="/reverify")
                        reason = str(payload.get("reason") or "studio：重新验收")
                        self._send_json({"ok": True, **owner.service.reverify_task(task_id, reason)})
                        return
                    if path.startswith("/api/tasks/") and path.endswith("/resend-notify"):
                        task_id = _task_id(path, suffix="/resend-notify")
                        self._send_json({"ok": True, **owner.service.resend_completed(task_id)})
                        return
                    self._send_json({"ok": False, "error": f"未找到路由: {path}"}, status=404)
                except HandoffError as exc:
                    self._send_error(exc)
                except (OSError, ValueError) as exc:
                    self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=400)
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status=500)

            # -- 基础设施 ----------------------------------------------------
            def _require_loopback(self) -> None:
                ip = self.client_address[0]
                if ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                    raise HandoffError(f"拒绝非本机请求: {ip}")

            def _read_json_body(self) -> dict:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length <= 0:
                    return {}
                if length > 2_000_000:
                    raise HandoffError("请求体过大")
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeError):
                    raise HandoffError("请求体不是合法 JSON") from None
                return data if isinstance(data, dict) else {}

            def _send_json(self, payload: dict, status: int = 200) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                except _DISCONNECT_ERRORS:
                    self.close_connection = True
                    return
                try:
                    self.wfile.write(raw)
                except _DISCONNECT_ERRORS:
                    self.close_connection = True

            def log_message(self, _format: str, *_args) -> None:
                return

            def handle_one_request(self) -> None:
                try:
                    super().handle_one_request()
                except _DISCONNECT_ERRORS:
                    self.close_connection = True

        self._server = _QuietServer((self.host, self.port), Handler)
        self._server.daemon_threads = True
        actual_host, actual_port = self._server.server_address[:2]
        threading.Thread(target=self._server.serve_forever, name="studio-http", daemon=True).start()
        return str(actual_host), int(actual_port)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def _positive_int(query: dict, key: str, *, default: int, cap: int | None = None) -> int:
    """从 query string 读正整数；非法值回退默认，超过 cap 截断。"""
    raw = (query.get(key) or [None])[-1]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value < 1:
        return default
    return min(value, cap) if cap is not None else value


def _status_for(exc: HandoffError) -> int:
    if isinstance(exc, ConflictError):
        return HTTPStatus.CONFLICT
    if isinstance(exc, TaskNotFound):
        return HTTPStatus.NOT_FOUND
    return HTTPStatus.BAD_REQUEST if getattr(exc, "exit_code", 1) in (2, 3) else HTTPStatus.INTERNAL_SERVER_ERROR


def _task_id(path: str, *, prefix: str = "/api/tasks/", suffix: str = "") -> str:
    body = path[len(prefix) : len(path) - len(suffix)] if suffix else path[len(prefix) :]
    task_id = unquote(body).strip("/")
    _validate_task_id(task_id)
    return task_id


def _validate_task_id(task_id: str) -> None:
    # SchemaError 的 exit_code 是 3，_status_for 会把它映射成 400：
    # 非法 id 是调用方的问题，不该报成 500 服务器错误。
    if not task_id or not set(task_id) <= _TASK_ID_CHARS:
        raise SchemaError(f"非法任务 ID: {task_id!r}")


def _run_kwargs(payload: dict) -> dict:
    """把面板执行请求翻成 run_task 的参数。

    executor 缺省为 dsh：新面板的默认执行器就是 DSH Agent。

    `reuse_worktree` 必须透传：续跑/重试一个「上一轮已经改了一半」的任务时，
    它决定本轮落在旧工作区还是新开一份。漏掉它时 service 会退化成「工作目录
    模式」（不建隔离 worktree、不提交不推送），上一轮的改动既没被复用、也不会
    进入交付链路——成果静默丢失。这正是 ho-20261211-01M9HH30H6NJ7CFC9VVNAE67PX
    手工续跑时踩到的坑。
    """
    executor = str(payload.get("executor") or "").strip() or "dsh"
    resume = payload.get("resume_session_id")
    model = str(payload.get("model") or "").strip() or None
    effort = str(payload.get("effort") or "").strip() or None
    provider = str(payload.get("provider") or "").strip() or None
    work_dir = str(payload.get("work_dir") or "").strip() or None
    reuse_worktree = str(payload.get("reuse_worktree") or "").strip() or None
    return {
        "executor": executor,
        "resume_session_id": str(resume) if resume else None,
        "permission_mode": payload.get("permission_mode") or None,
        "codex_sandbox": payload.get("codex_sandbox") or None,
        # 访问权限隔离（dsh）：三档沙箱，走 session 的 sandbox/mode
        "sandbox": str(payload.get("sandbox") or "").strip() or None,
        "auto_merge": payload.get("auto_merge"),
        "wait_deployment": payload.get("wait_deployment"),
        "auto_commit": payload.get("auto_commit"),
        "work_dir": work_dir,
        "reuse_worktree": reuse_worktree,
        "model": model,
        "effort": effort,
        "provider": provider,
    }


__all__ = ["StudioServer"]
