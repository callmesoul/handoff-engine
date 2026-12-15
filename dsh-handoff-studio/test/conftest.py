"""测试公共设施：把「连不上就干等」的两处网络调用挡掉。

## 慢在哪里（实测）

本机 `127.0.0.1` 上连接一个**没人监听**的端口，不是立刻 RST，而是要等约
2.1 秒才失败。而 studio 的 `state()` 里有两条路都会去连 `HANDOFF_STUDIO_URL`
（测试里统一指向 `127.0.0.1:59999`，一个死端口）：

1. `_executor_health("dsh")` —— 每个 service 实例第一次 `state()` 时探活，
   `HttpClient` 默认重试 1 次并退避，实测约 4.6 秒；
2. `sync_catalog()` —— 同样走 HTTP，`timeout=10`，实测约 2.2 秒。

两处都带 20–30 秒缓存，所以**每个新建的 service 实例都要重付一次**。8 个
「重启」类测试就是 40 秒以上，全量 3 分钟里大半花在这上面——而它们验证的是
「配置能不能落盘、重启后还在不在」，和 DSH 在不在线毫无关系。

## 怎么挡

`autouse` 夹具把两处对外调用换成立刻返回的桩，**不改被测语义**：

* `_executor_health` 仍被调用、仍写入缓存，只是 dsh 那一项直接判「未就绪」，
  与地址不通时的可观察结果一致；
* `sync_catalog` 仍被调用、仍会更新 `_catalog_synced_at`，只是不发请求——
  `studio_models()` 返回的内容和「请求失败」那条路一样（保留已记住的目录，
  把原因写进 `error`）。

需要真实行为的测试（例如验证「请求失败时 error 里写什么」）可以用
`real_dsh_network` 夹具退出这层拦截。
"""

from __future__ import annotations

import pytest

#: 测试里统一用的「死端口」地址。指向这里就是为了让「连不上」这条路被覆盖，
#: 只是不必真的等超时。
DEAD_ROUTE = "http://127.0.0.1:59999/handoff-studio"


class _OfflineDshRunner:
    """DSH 不在线时 runner 的最小可观察面（不发任何网络请求）。"""

    def __init__(self, route: str = DEAD_ROUTE):
        self.bridge_url = route

    def version(self) -> str | None:
        return None

    def binary(self) -> str:
        return self.bridge_url


@pytest.fixture(autouse=True)
def _fast_network(request, monkeypatch):
    """默认让「连不上的 DSH」立刻失败，而不是干等 2–5 秒。"""
    if "real_dsh_network" in request.keywords:
        return

    import handoff_studio.service as studio

    def fake_health(self, name):
        # 没配地址时走真实实现：那里本来就短路、不发请求，而且错误文案
        # （「找不到 DSH Studio 地址」）本身就是被测行为，不能替换。
        if name != "dsh" or getattr(self, "_route", None) is None:
            return _original_health(self, name)
        info = {"ok": False, "version": None, "error": "DSH Studio 未连接（测试桩）"}
        self._health_cache[name] = (__import__("time").monotonic(), info)
        return info

    def fake_sync(self, *, force=False, min_interval=20.0):
        # 语义同「请求失败」：不动已记住的目录，把原因写进 error，并更新节流时间
        import time as _time

        if not force and _time.monotonic() - self._catalog_synced_at < min_interval:
            return self.studio_models()
        self._catalog_error = self._catalog_error or "DSH 模型目录不可达（测试桩）"
        self._catalog_synced_at = _time.monotonic()
        return self.studio_models()

    _original_health = studio.StudioService._executor_health
    monkeypatch.setattr(studio.StudioService, "_executor_health", fake_health, raising=True)
    monkeypatch.setattr(studio.StudioService, "sync_catalog", fake_sync, raising=True)


@pytest.fixture()
def dsh_offline():
    """需要显式注入 dsh 替身时用（例如直接构造 StudioService）。"""
    return {"dsh": _OfflineDshRunner()}
