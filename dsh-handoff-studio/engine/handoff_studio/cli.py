"""`python -m handoff_studio` 入口：起一个只跑 JSON API 的 studio 服务。

用法（Windows）：

    D:\\handoff\\app\\.venv-win\\Scripts\\python.exe -m handoff_studio ^
        --root ~/code/handoff-store --port 8791

插件会以这个命令拉起它；手工调试也用它。端口默认 8791：8790 是原面板、
8789 是 frontend-listener、8788 是唤醒监听，都不占。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from threading import Event, Thread

from handoff.config import Config
from handoff.errors import HandoffError

from .server import StudioServer
from .service import StudioService


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="handoff_studio", description="Handoff Studio 引擎（JSON API）")
    parser.add_argument("--root", default=None, help="交接仓根目录（默认按当前目录找）")
    parser.add_argument("--host", default="127.0.0.1", help="绑定地址（只允许回环）")
    parser.add_argument("--port", type=int, default=8791, help="监听端口（0 = 由系统分配）")
    parser.add_argument("--once", action="store_true", help="只打印一次状态就退出（自检用）")
    parser.add_argument("--parent-stdin", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    stopping = Event()
    if args.parent_stdin and not args.once:
        # The host owns this pipe. Windows venv launchers forward it to the
        # real interpreter, which receives EOF even if the host dies.
        def watch_parent() -> None:
            try:
                fd = sys.stdin.fileno()
                # Raw reads avoid holding a buffered-reader lock at shutdown
                # if startup fails while the host still holds the pipe open.
                while os.read(fd, 1):
                    pass
            except OSError:
                pass
            finally:
                stopping.set()

        Thread(target=watch_parent, name="studio-parent", daemon=True).start()

    root = Path(args.root).resolve() if args.root else _find_root()
    try:
        config = Config.load(root)
    except HandoffError as exc:
        print(f"配置加载失败: {exc.message}", file=sys.stderr, flush=True)
        return 2

    try:
        service = StudioService(root, config)
    except HandoffError as exc:
        print(f"Studio 初始化失败: {exc.message}", file=sys.stderr, flush=True)
        return 2

    if args.once:
        state = service.state()
        print(
            json.dumps(
                {
                    "root": str(root),
                    "executors": list(state.get("executor_options") or {}),
                    "studio": service.studio_models(),
                    "tasks": len(service.list_tasks()),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    server = StudioServer(service, host=args.host, port=args.port)
    actual_host, actual_port = server.start()
    url = f"http://{actual_host}:{actual_port}"
    print(f"studio 引擎已启动: {url}（root={root}）", file=sys.stderr, flush=True)
    # 横幅之后、进入空转之前：按落盘的 mode 补起自动循环与唤醒监听。
    # 放在 banner 之后是因为插件靠这行 stderr 判定引擎就绪；放这里的另一个好处是
    # 恢复失败（8788 被旧 worker 占着）只影响自动模式，不影响引擎本身可用——
    # 原因会写进 /api/state 的 wake_listener，面板照样打得开。
    try:
        restored = service.resume_saved_mode()
    except Exception as exc:  # noqa: BLE001 - 恢复失败不能把引擎带崩
        print(f"恢复自动模式失败: {exc}", file=sys.stderr, flush=True)
    else:
        if restored.get("mode") == "auto":
            wake = restored.get("wake_listener") or {}
            if wake.get("ok"):
                print(f"已恢复全自动模式，唤醒监听 {wake.get('url')}", file=sys.stderr, flush=True)
            else:
                print(f"全自动模式已恢复，但唤醒监听未启动：{wake.get('reason')}", file=sys.stderr, flush=True)
    service.start_conversations()
    try:
        while not stopping.wait(1):
            # A finite wait also allows Ctrl+C on Windows Python < 3.14.
            pass
    except KeyboardInterrupt:
        pass
    finally:
        try:
            service.shutdown()
        except AttributeError:
            pass
        server.stop()
    return 0


def _find_root() -> Path:
    """默认从当前目录往上找 config/repositories.yaml。"""
    here = Path.cwd().resolve()
    for candidate in (here, *here.parents):
        if (candidate / "config" / "repositories.yaml").is_file():
            return candidate
    raise SystemExit("找不到交接仓根目录（config/repositories.yaml）；用 --root 指定")


if __name__ == "__main__":
    raise SystemExit(main())
