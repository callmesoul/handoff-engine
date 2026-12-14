"""验证 run_options 把 last_run 透传给面板，以及 run_task 真的会记录。"""

import json
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "engine"))

from handoff_studio import service as studio  # noqa: E402


class Fake(studio.StudioService):
    def __init__(self, tmp: Path):
        self._panel_state = {"mode": "manual", "auto": {}}
        self._lock = threading.RLock()
        self.state_path = tmp / "studio-state.json"

    def _save_state(self):
        self.state_path.write_text(json.dumps(self._panel_state), encoding="utf-8")


def test_run_options_exposes_last_run(tmp_path):
    svc = Fake(tmp_path)
    svc._remember_last_run("dsh", model="m1", provider="p1", effort="high")
    # run_options 需要 config/studio 目录，这里只验证它取的那份数据源
    exposed = svc.last_run_options()
    assert exposed["model"] == "m1"
    assert exposed["provider"] == "p1"
    assert exposed["effort"] == "high"


def test_run_options_would_carry_it(tmp_path):
    """run_options 里确实引用了 last_run_options（源码级断言，避开 config 依赖）。"""
    src = Path(studio.__file__).read_text(encoding="utf-8")
    assert '"last_run": self.last_run_options()' in src, "run_options 没有透传 last_run"


def test_run_task_records_before_validation(tmp_path):
    """run_task 必须在校验前记录，否则人填过的值会在报错单里丢掉。"""
    src = Path(studio.__file__).read_text(encoding="utf-8")
    marker = "self._remember_last_run(executor, provider=provider, **kwargs)"
    assert marker in src, "run_task 没有调用 _remember_last_run"
    idx_recall = src.index(marker)
    idx_validate = src.index("_resolve_provider(model, provider, rows)", idx_recall)
    assert idx_recall < idx_validate, "记录发生在 provider 校验之后，失败单会丢配置"


if __name__ == "__main__":
    ok = 0
    for fn in (
        test_run_options_exposes_last_run,
        test_run_options_would_carry_it,
        test_run_task_records_before_validation,
    ):
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d))
            print(f"PASS {fn.__name__}")
            ok += 1
    print(f"\n{ok} passed")
