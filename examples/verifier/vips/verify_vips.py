"""Check vips, restoring a missing verifier image from the approved local base."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid


IMAGE = "handoff-vips-verify:1"
BASE_IMAGE = "dropspot-image-worker@sha256:2ff31e708ee1415a542f83fc2c39241b826ec7b3bff20b3f7461b36fee94bfe1"
LOCAL_DOCKER = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"


def docker(args: list[str], *, timeout: int, capture: bool = False) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    for key in ("DOCKER_CONTEXT", "DOCKER_HOST", "BUILDX_BUILDER"):
        env.pop(key, None)
    return subprocess.run(
        ["docker", "--host", LOCAL_DOCKER, *args],
        timeout=timeout, check=False, env=env, text=True, capture_output=capture,
        encoding="utf-8", errors="replace",
    )


def ensure_image() -> bool:
    images = docker(["image", "ls", "--filter", f"reference={IMAGE}",
                     "--format", "{{.Repository}}:{{.Tag}}"], timeout=10, capture=True)
    if images.returncode:
        print("本机 Docker 不可用，未尝试重建验证镜像。", file=sys.stderr)
        if images.stderr:
            print(images.stderr.rstrip(), file=sys.stderr)
        return False
    if IMAGE in images.stdout.splitlines():
        return True

    base = docker(["image", "inspect", BASE_IMAGE], timeout=10, capture=True)
    if base.returncode:
        print(f"缺少已审核的本机基底 {BASE_IMAGE}；未拉取或替换镜像。", file=sys.stderr)
        if base.stderr:
            print(base.stderr.rstrip(), file=sys.stderr)
        return False
    source = Path(__file__).resolve().parent
    files = ("Dockerfile", "smoke.sh")
    if not all((source / name).is_file() for name in files):
        print("缺少随脚本分发的 Dockerfile 或 smoke.sh，无法恢复镜像。", file=sys.stderr)
        return False

    print(f"本机缺少 {IMAGE}，正在从已审核的本机基底重建。", flush=True)
    # Keep repository contents, test fixtures and secrets out of the Docker build context.
    with tempfile.TemporaryDirectory(prefix="handoff-vips-build-") as context:
        for name in files:
            shutil.copyfile(source / name, Path(context) / name)
        result = docker([
            "build", "--pull=false", "--network=none",
            "--build-arg", f"VIPS_BASE_IMAGE={BASE_IMAGE}", "-t", IMAGE, context,
        ], timeout=75)
    if result.returncode:
        print("验证镜像重建失败；未运行 vips 检查。", file=sys.stderr)
        return False
    return True


def main() -> int:
    name = f"handoff-vips-check-{uuid.uuid4().hex}"
    argv = [
        "run", "--rm", "--name", name, "--pull=never",
        "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=64",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m", IMAGE,
    ]
    try:
        if not ensure_image():
            return 1
    except FileNotFoundError:
        print("Docker CLI 未安装或不在 PATH；未运行 vips 检查。", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("本机 Docker 查询或验证镜像重建超时；未运行 vips 检查。", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"无法准备本机验证环境：{exc}", file=sys.stderr)
        return 1
    try:
        result = docker(argv, timeout=30)
    except subprocess.TimeoutExpired:
        try:
            docker(["rm", "-f", name], timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            print(f"无法清理验证容器 {name}，请检查 Docker。", file=sys.stderr)
        print("vips 检查超时。", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"无法启动本机验证容器：{exc}", file=sys.stderr)
        return 1
    if result.returncode == 125:
        print(f"Docker 未能启动验证容器；请检查本机 Docker 和镜像 {IMAGE}。", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
