"""核心功能测试：只跑与「模型选择 / 候选链 / 前端弹窗」直接相关的用例。

## 为什么需要它

全量套件约 50 秒，其中不少时间花在 git 校验、唤醒监听 bind、轮询退避这些
与「模型怎么选、换模型怎么走」无关的地方。改这两块时，先用这条命令拿到
几秒内的反馈，全量留给合并前跑一次。

用法（在 dsh-handoff-studio 目录下）：

    python test/run_core.py            # 只跑核心
    python test/run_core.py -v         # 带上用例名

退出码与 pytest 一致：0 = 全过。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent

#: 核心用例：模型目录解析、provider 路由、候选链换模型、前端自动配置弹窗。
CORE = [
    # 候选链：什么时候换、换到哪、换的时候接不接续会话
    "test/test_runner_fallback.py",
    # 模型选择与 provider 解析：同名模型跨 provider、档位校验、状态落盘
    "test/test_studio_service.py::test_remember_catalog_drops_an_effort_the_model_no_longer_declares",
    "test/test_studio_service.py::test_remember_catalog_drops_an_effort_when_the_model_stops_declaring_any",
    "test/test_studio_service.py::test_studio_models_expose_the_fallback_chain",
    "test/test_studio_service.py::test_auto_mode_provider_survives_a_restart",
    "test/test_studio_service.py::test_fallback_chain_survives_a_restart",
    "test/test_studio_service.py::test_a_hand_broken_fallback_entry_does_not_break_startup",
    "test/test_studio_service.py::test_route_discovery_uses_env",
    "test/test_studio_service.py::test_missing_route_does_not_block_panel_startup",
    # 面板接口：选项、选模型
    "test/test_studio_server.py::test_run_options_route",
    "test/test_studio_server.py::test_studio_models_route",
    "test/test_studio_server.py::test_select_model_route",
    "test/test_studio_server.py::test_select_model_rejects_unsupported_effort",
]


def main(argv: list[str]) -> int:
    # 条目写成 `test/xxx.py::用例`（相对包目录），这里按包目录解析。
    root = HERE.parent
    args = [str(root / item) for item in CORE]
    return pytest.main([*args, "-q", "--no-header", "-p", "no:cacheprovider", *argv])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
