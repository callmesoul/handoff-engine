"""部署联动：部署工作流成功后，工作台自动推进属于该次部署的交付任务。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest


def _repo_root() -> Path:
    override = os.environ.get("HANDOFF_ROOT", "").strip()
    if override:
        return Path(override)
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "config" / "repositories.yaml").is_file():
            return candidate
    return Path(__file__).resolve().parents[2]


REPO_ROOT = _repo_root()
ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
for extra in (str(ENGINE_SRC), str(ENGINE_DIR)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from handoff.config import Config  # noqa: E402
from handoff.errors import SchemaError  # noqa: E402
import handoff_studio.service as studio  # noqa: E402

REPO = "lunaXtech/dropspot-api"
DEPLOYED = "a" * 40
OLDER = "b" * 40


@pytest.fixture()
def service(tmp_path: Path, monkeypatch):
    root = tmp_path / "store"
    root.mkdir()
    shutil.copytree(REPO_ROOT / "config", root / "config")
    for name in ("tasks", "events", "contracts"):
        (root / name).mkdir()
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    svc = studio.StudioService(root, Config.load(root))
    # 联动只负责调度；同步、部署证据探测与自动补证据由各自的既有链路测试覆盖。
    monkeypatch.setattr(svc._shared_store, "sync", lambda: None)
    monkeypatch.setattr(studio, "refresh_deployment_evidence", lambda *a, **k: [])
    monkeypatch.setattr(svc, "auto_evidence_sweep", lambda: [])
    return svc


def _task(task_id: str, status: str, *, merge_sha: str | None = OLDER, **extra) -> dict:
    task = {
        "id": task_id,
        "schema_version": 1,
        "revision": 1,
        "attempt": 1,
        "status": status,
        "target": {"role": "backend", "repo": REPO, "base_ref": "develop"},
        "acceptance": {"environment": "dev", "checks": []},
        "result": {"merge_sha": merge_sha, "head_sha": None, "verification_outcome": None},
        "deployment": {"status": "pending", "target_sha": None},
    }
    task.update(extra)
    return task


def _write_task(root: Path, task: dict) -> None:
    (root / "tasks" / f"{task['id']}.json").write_text(
        json.dumps(task, ensure_ascii=False), encoding="utf-8"
    )


def _wait_record(service, predicate, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        history = service._deploy_link_snapshot()["history"]
        if history and predicate(history[-1]):
            return history[-1]
        time.sleep(0.02)
    raise AssertionError(f"deployment link did not finish in {timeout}s: {service._deploy_link_snapshot()}")


class _FakeAncestry:
    def __init__(self, root, repo):
        self.root = root
        self.repo = repo

    def contains(self, target: str, observed: str):
        # 只有 OLDER 是这次部署提交的祖先；本次部署之后的合并（NEWER）不算。
        return target in (OLDER, DEPLOYED), None


def test_deployment_landed_advances_only_tasks_included_in_the_deployment(service, monkeypatch):
    root = Path(service.root)
    _write_task(root, _task("ho-merged-exact", "merged", merge_sha=DEPLOYED))
    _write_task(root, _task("ho-merged-ancestor", "merged", merge_sha=OLDER))
    _write_task(root, _task("ho-merged-newer", "merged", merge_sha="c" * 40))
    _write_task(root, _task("ho-awaiting-evidence", "deployed", result={"verification_outcome": "awaiting_business_evidence"}))
    _write_task(root, _task("ho-delivered", "delivered"))
    _write_task(root, _task("ho-other-repo", "merged", target={"repo": "other/repo"}))
    _write_task(root, _task("ho-conversation", "merged", conversation_origin={"session": "s"}))
    monkeypatch.setattr(studio, "CommitAncestry", _FakeAncestry)

    advanced: list[str] = []

    def fake_advance(task_id: str):
        advanced.append(task_id)
        task = json.loads((root / "tasks" / f"{task_id}.json").read_text(encoding="utf-8"))
        task["status"] = "verified"
        _write_task(root, task)
        service._advance = {"task_id": task_id, "done": True, "result": "verified", "error": None}
        return {"task_id": task_id, "done": False}

    monkeypatch.setattr(service, "advance", fake_advance)
    result = service.deployment_landed({"repo": REPO, "sha": DEPLOYED, "run_id": 9001, "run_url": "https://github.com/runs/9001"})
    assert result["accepted"] is True and result["duplicate"] is False

    record = _wait_record(service, lambda r: r["state"] == "done")
    assert record["sha"] == DEPLOYED
    assert record["run_id"] == 9001
    assert sorted(advanced) == ["ho-merged-ancestor", "ho-merged-exact"]
    assert {t["task_id"]: t["result"] for t in record["tasks"]} == {
        "ho-merged-exact": "verified",
        "ho-merged-ancestor": "verified",
    }

    # 幂等：同一 (repo, sha, run_id) 重发不重复推进。
    again = service.deployment_landed({"repo": REPO, "sha": DEPLOYED, "run_id": 9001})
    assert again["accepted"] is True and again["duplicate"] is True
    assert sorted(advanced) == ["ho-merged-ancestor", "ho-merged-exact"]
    assert service.state()["deployment_link"]["history"][-1]["state"] == "done"


def test_deployment_landed_validates_repo_and_sha(service):
    with pytest.raises(SchemaError):
        service.deployment_landed({"repo": "not/registered", "sha": DEPLOYED})
    with pytest.raises(SchemaError):
        service.deployment_landed({"repo": REPO, "sha": "deadbeef"})
    # 前端仓库不是部署目标
    with pytest.raises(SchemaError):
        service.deployment_landed({"repo": "lunaXtech/dropspot-website", "sha": DEPLOYED})


def test_deployment_landed_with_no_matching_task_finishes_cleanly(service):
    result = service.deployment_landed({"repo": REPO, "sha": DEPLOYED, "run_id": 77})
    assert result["accepted"] is True
    record = _wait_record(service, lambda r: r["state"] == "done")
    assert record["tasks"] == []
    assert "没有" in (record["message"] or "")


def test_deployment_link_waits_for_busy_advance_and_does_not_lose_the_queue(service, monkeypatch):
    """验收/补证据线程占用时，联动任务应等待并在释放后继续，而不是丢弃。"""
    root = Path(service.root)
    _write_task(root, _task("ho-wait", "merged", merge_sha=DEPLOYED))
    monkeypatch.setattr(studio, "CommitAncestry", _FakeAncestry)
    calls: list[str] = []
    busy_until = [time.monotonic() + 0.25]

    def fake_advance(task_id: str):
        calls.append(task_id)
        task = json.loads((root / "tasks" / f"{task_id}.json").read_text(encoding="utf-8"))
        task["status"] = "verified"
        _write_task(root, task)
        service._advance = {"task_id": task_id, "done": True, "result": "verified", "error": None}
        return {"task_id": task_id}

    def fake_active():
        return time.monotonic() < busy_until[0]

    monkeypatch.setattr(service, "_advance_is_active", fake_active)
    monkeypatch.setattr(service, "advance", fake_advance)

    service.deployment_landed({"repo": REPO, "sha": DEPLOYED, "run_id": 78})
    time.sleep(0.1)
    assert calls == [], "busy 期间不能抢推进"
    busy_until[0] = time.monotonic() - 1
    record = _wait_record(service, lambda r: r["state"] == "done")
    assert calls == ["ho-wait"]
    assert record["tasks"][0]["result"] == "verified"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
