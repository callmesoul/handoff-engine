"""直接验证 last_run 的存取行为，绕开需要 engine/config 的 fixture。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from handoff_studio import service as studio  # noqa: E402


class Fake(studio.StudioService):
    """只测状态读写，不碰父类构造（它要读 config/panel.yaml）。"""

    def __init__(self, tmp: Path):
        self._panel_state = {"mode": "manual", "auto": {}}
        self._lock = __import__("threading").RLock()
        self.state_path = tmp / "studio-state.json"

    def _save_state(self):
        self.state_path.write_text(json.dumps(self._panel_state), encoding="utf-8")


def test_records_and_restores(tmp_path: Path):
    svc = Fake(tmp_path)
    svc._remember_last_run(
        "dsh",
        provider="workbuddy",
        model="deepseek-v4.1-flash",
        effort="high",
        sandbox="danger-full-access",
        auto_merge=True,
        wait_deployment=False,
        auto_commit=False,
        work_dir=None,
        resume_session_id="session-should-not-be-remembered",
    )
    got = svc.last_run_options()
    assert got["executor"] == "dsh", got
    assert got["model"] == "deepseek-v4.1-flash", got
    assert got["provider"] == "workbuddy", got
    assert got["effort"] == "high", got
    assert got["sandbox"] == "danger-full-access", got
    # 布尔值必须保留，不能被当成空串丢掉
    assert got["auto_merge"] is True, got
    assert got["wait_deployment"] is False, got
    assert got["auto_commit"] is False, got
    # work_dir 留空 = 隔离 worktree
    assert got["dir_mode"] == "worktree", got
    # 续跑会话不该被记住：那会让下一个任务静默跑进别人的会话
    assert "resume_session_id" not in got, got


def test_custom_dir_round_trip(tmp_path: Path):
    svc = Fake(tmp_path)
    svc._remember_last_run("dsh", model="m", work_dir=r"D:\project\repo")
    got = svc.last_run_options()
    assert got["dir_mode"] == "custom", got
    assert got["work_dir"] == r"D:\project\repo", got


def test_empty_state_returns_empty(tmp_path: Path):
    svc = Fake(tmp_path)
    assert svc.last_run_options() == {}


def test_survives_restart(tmp_path: Path):
    first = Fake(tmp_path)
    first._remember_last_run("dsh", model="m1", effort="low")
    second = Fake(tmp_path)
    second._panel_state = json.loads(first.state_path.read_text(encoding="utf-8"))
    assert second.last_run_options()["model"] == "m1"
    assert second.last_run_options()["effort"] == "low"


if __name__ == "__main__":
    import tempfile

    ok = 0
    for fn in (
        test_records_and_restores,
        test_custom_dir_round_trip,
        test_empty_state_returns_empty,
        test_survives_restart,
    ):
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d))
            print(f"PASS {fn.__name__}")
            ok += 1
    print(f"\n{ok} passed")
