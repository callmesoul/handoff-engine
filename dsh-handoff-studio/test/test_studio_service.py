"""StudioService 的行为测试：执行器表、模型目录、路由发现。

不起 HTTP 服务，只在进程内构造服务对象；用一个假交接仓把 Config 真实加载起来，
确保继承关系与父类契约都是真的（而不是 mock 出来的）。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from pathlib import Path

import pytest


def _repo_root() -> Path:
    """交接仓根：优先 HANDOFF_ROOT，否则往上找 config/repositories.yaml。"""
    override = os.environ.get("HANDOFF_ROOT", "").strip()
    if override:
        return Path(override)
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "config" / "repositories.yaml").is_file():
            return candidate
    return Path(__file__).resolve().parents[2]


REPO_ROOT = _repo_root()
ENGINE_DIR = Path(__file__).resolve().parents[1] / "engine"
# handoff 包从引擎仓的 src/ 加载；交接仓只提供 config/ 与 schemas/。
ENGINE_SRC = Path(__file__).resolve().parents[1].parent / "src"
for extra in (str(ENGINE_SRC), str(ENGINE_DIR)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from handoff.config import Config  # noqa: E402
from handoff.notification import load_secret  # noqa: E402
from handoff import notification  # noqa: E402
from handoff.panel import service as panel_service  # noqa: E402
import handoff_studio.service as studio  # noqa: E402
from handoff_studio import secrets_bridge  # noqa: E402


@pytest.fixture()
def store_root(tmp_path: Path) -> Path:
    """把交接仓的 config/ 与 schemas/ 拷到一个临时目录，得到可加载的根。"""
    root = tmp_path / "store"
    root.mkdir()
    shutil.copytree(REPO_ROOT / "config", root / "config")
    # schemas 是 handoff 包的内部资源（src/handoff/schemas），仓根不一定有副本；
    # 只在旧布局里存在时才拷，避免测试绑死目录结构。
    if (REPO_ROOT / "schemas").is_dir():
        shutil.copytree(REPO_ROOT / "schemas", root / "schemas")
    (root / "tasks").mkdir()
    (root / "events").mkdir()
    (root / "contracts").mkdir()
    return root


@pytest.fixture()
def service(store_root: Path, monkeypatch, tmp_path):
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    config = Config.load(store_root)
    return studio.StudioService(store_root, config)


def test_task_list_brief_preserves_pending_evidence_without_changing_status():
    task = {
        "id": "ho-x",
        "status": "deployed",
        "require_business_evidence": True,
        "result": {"verification_outcome": "awaiting_business_evidence"},
    }
    service = object.__new__(studio.StudioService)
    brief = service._brief(task)
    assert brief["status"] == "deployed"
    assert brief["verification_outcome"] == "awaiting_business_evidence"
    assert service._brief({"id": "ho-legacy", "status": "verified"})["verification_outcome"] is None


def test_studio_uses_its_own_state_file(service):
    """不能与原面板共用 panel-state.json：那边的 auto.executor 是 codex。"""
    assert service.state_path.name == "studio-state.json"
    state = service.state()
    assert state["state_file"].endswith("studio-state.json")
    # 原面板的 auto.executor=codex 没有泄漏进来
    assert state["auto"]["executor"] == "dsh"


def test_shared_panel_state_does_not_leak_into_studio(store_root, monkeypatch):
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    # 模拟原面板留下的状态文件
    panel_state = store_root / ".handoff-run" / "panel-state.json"
    panel_state.parent.mkdir(parents=True, exist_ok=True)
    panel_state.write_text(
        json.dumps(
            {
                "mode": "auto",
                "auto": {
                    "executor": "codex",
                    "model": "gpt-6.1-sol",
                    "effort": "medium",
                    "work_dir": "D:/project/api",
                },
            }
        ),
        encoding="utf-8",
    )
    config = Config.load(store_root)
    service = studio.StudioService(store_root, config)
    state = service.state()
    assert state["auto"]["executor"] == "dsh"
    assert state["auto"].get("work_dir") is None
    # 也没有去改动原面板那份文件
    untouched = json.loads(panel_state.read_text(encoding="utf-8"))
    assert untouched["auto"]["executor"] == "codex"


def test_studio_writes_do_not_touch_the_original_state(store_root, monkeypatch):
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    panel_state = store_root / ".handoff-run" / "panel-state.json"
    panel_state.parent.mkdir(parents=True, exist_ok=True)
    original = {"mode": "auto", "auto": {"executor": "codex", "auto_merge": True}}
    panel_state.write_text(json.dumps(original), encoding="utf-8")

    service = studio.StudioService(store_root, Config.load(store_root))
    service.select_model({"model": "m", "provider": "p"})

    assert json.loads(panel_state.read_text(encoding="utf-8")) == original
    assert (store_root / ".handoff-run" / "studio-state.json").is_file()
    assert studio.EXECUTORS == ("dsh", "codex", "zcode")
    assert service._default_executor() == "dsh"
    state = service.state()
    assert state["default_executor"] == "dsh"
    assert set(state["executors"]) == {"dsh", "codex", "zcode"}
    assert state["executors_order"] == ["dsh", "codex", "zcode"]


def test_parent_module_table_is_widened_in_this_process(service):
    # 父类的校验读的是模块级常量；这里必须是拓宽后的版本，否则 run_task 会拒 dsh
    assert panel_service.EXECUTORS == ("dsh", "codex", "zcode")


def test_unknown_executor_is_rejected(service):
    with pytest.raises(Exception) as exc:
        service._ensure_executor("nope")
    assert "未知执行器" in str(exc.value)


def test_route_discovery_uses_env(service):
    assert service._require_route() == "http://127.0.0.1:59999/handoff-studio"


def test_route_discovery_rejects_non_loopback(monkeypatch):
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://10.0.0.5:1/handoff-studio")
    with pytest.raises(Exception) as exc:
        studio.discover_route()
    assert "loopback" in str(exc.value)


def test_catalog_remembers_models_and_efforts(service):
    catalog = {
        "default": {"provider": "workbuddy", "model": "deepseek-v4.1-flash", "reasoningEffort": "high"},
        "groups": [
            {
                "id": "workbuddy",
                "name": "WorkBuddy",
                "models": [
                    {
                        "id": "deepseek-v4.1-flash",
                        "name": "DeepSeek-V4.1-Flash",
                        "reasoning": {"efforts": [{"id": "low"}, {"id": "high"}], "defaultEffort": "high"},
                    }
                ],
            }
        ],
    }
    remembered = service.remember_catalog(catalog)
    assert remembered["model"] == "deepseek-v4.1-flash"
    assert remembered["provider"] == "workbuddy"
    assert remembered["effort"] == "high"
    assert remembered["models"][0]["id"] == "deepseek-v4.1-flash"
    assert remembered["models"][0]["provider_name"] == "WorkBuddy"
    assert remembered["efforts"] == ["low", "high"]

    options = service._executor_options()
    assert options["dsh"]["catalog"] == "live"
    assert options["dsh"]["models"][0]["id"] == "deepseek-v4.1-flash"
    # 原有执行器的选项完全没被动
    assert set(options) == {"dsh", "codex", "zcode"}


def test_select_model_switches_effort_set(service):
    service.remember_catalog(
        {
            "groups": [
                {
                    "id": "p",
                    "name": "P",
                    "models": [
                        {"id": "a", "reasoning": {"efforts": [{"id": "low"}]}},
                        {"id": "b", "reasoning": {"efforts": [{"id": "max"}]}},
                    ],
                }
            ]
        }
    )
    picked = service.select_model({"model": "b", "effort": "max"})
    assert picked["model"] == "b"
    assert picked["effort"] == "max"
    assert picked["efforts"] == ["max"]

    with pytest.raises(Exception) as exc:
        service.select_model({"model": "a", "effort": "max"})
    assert "不支持思考程度" in str(exc.value)


def test_selection_survives_a_restart(store_root, monkeypatch):
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    config = Config.load(store_root)
    first = studio.StudioService(store_root, config)
    first.remember_catalog(
        {"groups": [{"id": "p", "name": "P", "models": [{"id": "m1", "reasoning": {"efforts": [{"id": "low"}]}}]}]}
    )
    first.select_model({"model": "m1", "provider": "p", "effort": "low"})

    second = studio.StudioService(store_root, config)
    state = second.studio_models()
    assert state["model"] == "m1"
    assert state["provider"] == "p"
    assert state["effort"] == "low"
    # 目录也一起持久化了，重启后下拉不会空
    assert state["models"][0]["id"] == "m1"


def test_missing_route_does_not_block_panel_startup(store_root, monkeypatch):
    """插件没装时面板仍要能用：列表/详情能开，只是执行会报错。"""
    monkeypatch.delenv("HANDOFF_STUDIO_URL", raising=False)
    monkeypatch.setenv("DSH_HOME", str(store_root / "no-such-home"))
    monkeypatch.delenv("DSH_WEB_URL", raising=False)
    config = Config.load(store_root)
    service = studio.StudioService(store_root, config)
    health = service.state()["executors"]["dsh"]
    assert health["ok"] is False
    assert "找不到 DSH Studio 地址" in health["error"]
    with pytest.raises(Exception) as exc:
        service._require_route()
    assert "找不到 DSH Studio 地址" in str(exc.value)


def test_sessions_rejects_unknown_executor(service):
    with pytest.raises(Exception) as exc:
        service.sessions("nope")
    assert "未知执行器" in str(exc.value)
    # dsh 没有历史会话时返回空表，不抛错
    assert service.sessions("dsh") == []


# -- 候选模型链 --------------------------------------------------------------
# 实机需求：主模型额度用完时，自动模式要能往下换候选模型，而不是把任务退回队列
# 等人发现。链存在 auto.fallback_models 里，跟其它自动配置放一起。

CATALOG = {
    "groups": [
        {
            "id": "p1",
            "name": "Provider One",
            "models": [
                {"id": "m1", "reasoning": {"efforts": [{"id": "low"}, {"id": "high"}]}},
                {"id": "m2", "reasoning": {"efforts": [{"id": "max"}]}},
            ],
        },
        {
            "id": "p2",
            "name": "Provider Two",
            "models": [
                # 同名模型在另一个 provider 下档位不同——这正是要按 provider 对齐的原因
                {"id": "m2", "reasoning": {"efforts": [{"id": "xhigh"}]}},
            ],
        },
    ]
}


def test_fallback_chain_defaults_to_empty(service):
    assert service.state()["auto"]["fallback_models"] == []
    # 空链不能报错，也不能被当成「配置有误」
    assert service.set_mode({"mode": "manual", "auto": {"fallback_models": []}})["auto"]["fallback_models"] == []


def test_set_mode_stores_the_fallback_chain(service):
    service.remember_catalog(CATALOG)
    state = service.set_mode(
        {
            "mode": "auto",
            "auto": {
                "executor": "dsh",
                "model": "m1",
                "fallback_models": [
                    {"provider": "p1", "model": "m1", "effort": "high"},
                    {"provider": "p2", "model": "m2", "effort": "xhigh"},
                ],
            },
        }
    )
    assert state["auto"]["fallback_models"] == [
        {"provider": "p1", "model": "m1", "effort": "high"},
        {"provider": "p2", "model": "m2", "effort": "xhigh"},
    ]
    # 顺序即优先级：读回来必须一样
    assert [item["model"] for item in service._fallback_chain()] == ["m1", "m2"]


def test_set_mode_rejects_a_fallback_without_a_model(service):
    with pytest.raises(Exception) as exc:
        service.set_mode({"mode": "manual", "auto": {"fallback_models": [{"provider": "p1"}]}})
    assert "fallback_models" in str(exc.value)


def test_set_mode_rejects_a_non_list_fallback_chain(service):
    with pytest.raises(Exception) as exc:
        service.set_mode({"mode": "manual", "auto": {"fallback_models": "m1"}})
    assert "fallback_models" in str(exc.value)


def test_a_rejected_fallback_chain_leaves_the_old_one_intact(service):
    """校验失败不能留下半套配置：先校验后落盘。"""
    service.remember_catalog(CATALOG)
    service.set_mode({"mode": "manual", "auto": {"fallback_models": [{"model": "m1"}]}})
    with pytest.raises(Exception):
        service.set_mode({"mode": "manual", "auto": {"fallback_models": [{"provider": "p1"}]}})
    assert service.state()["auto"]["fallback_models"] == [{"provider": None, "model": "m1", "effort": None}]


def test_auto_mode_keeps_the_provider_of_its_model(service):
    """`auto.provider` 必须能存下来：父类白名单不认识它，不自己兜底就会被丢掉。

    丢掉之后的后果不是「少一个字段」，而是自动派单只带 model、没有 provider，
    同名多路由时每一单都会撞上「不属于 provider」。
    """
    service.remember_catalog(CATALOG_SHARED_MODEL)
    state = service.set_mode(
        {
            "mode": "auto",
            "auto": {"executor": "dsh", "model": "gpt-6.1-terra", "provider": "openai-codex"},
        }
    )
    assert state["auto"]["provider"] == "openai-codex"

    # 清空也要能落库：改成 null 表示「不指定，交宿主按 model 路由」
    cleared = service.set_mode({"mode": "auto", "auto": {"provider": ""}})
    assert cleared["auto"]["provider"] is None


def test_auto_mode_provider_survives_a_restart(store_root, monkeypatch):
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    config = Config.load(store_root)
    first = studio.StudioService(store_root, config)
    first.remember_catalog(CATALOG_SHARED_MODEL)
    first.set_mode(
        {
            "mode": "auto",
            "auto": {"executor": "dsh", "model": "gpt-6.1-terra", "provider": "workbuddy-global"},
        }
    )

    second = studio.StudioService(store_root, config)
    # 父类只合并它认识的 auto 键，studio 必须自己把它读回来
    assert second.state()["auto"]["provider"] == "workbuddy-global"


def test_auto_dispatch_of_a_shared_model_does_not_fail_the_run(service):
    """自动派单只传 model：同名多路由时不能整单判死，也不能留空 provider。"""
    service.remember_catalog(CATALOG_SHARED_MODEL)
    runner = service._build_runner("dsh", model="gpt-6.1-terra", effort=None)
    assert runner.model == "gpt-6.1-terra"
    assert runner.provider, "自动派单也必须落成一条具体路由"

    # 但目录里根本没有的模型仍要明确失败，不能静默跑一个不存在的名字
    with pytest.raises(Exception):
        service.run_task("ho-test", executor="dsh", model="no-such-model")


def test_fallback_chain_never_carries_an_empty_provider(service):
    """候选链里的空 provider 会在「主模型刚失败、最需要接上」的时候炸掉。"""
    service.remember_catalog(CATALOG_SHARED_MODEL)
    service.set_mode(
        {
            "mode": "auto",
            "auto": {
                "executor": "dsh",
                "model": "deepseek-v4.1-flash",
                # 同名多路由且没指定：保存时允许，构造链时必须补成具体路由
                "fallback_models": [{"model": "gpt-6.1-terra"}],
            },
        }
    )
    chain = service._fallback_chain()
    assert [item["model"] for item in chain] == ["gpt-6.1-terra"]
    assert chain[0]["provider"], "a fallback entry must resolve to a concrete provider"



    service.remember_catalog(CATALOG)
    service.set_mode(
        {
            "mode": "manual",
            "auto": {"fallback_models": [{"model": "m1"}, {"model": "retired-model"}]},
        }
    )
    # 保存时照收（面板允许保留一条「不在目录」的候选给人自己决定），
    # 但真正构造链时只留下还能路由的
    assert len(service.state()["auto"]["fallback_models"]) == 2
    assert [item["model"] for item in service._fallback_chain()] == ["m1"]


def test_fallback_chain_resolves_the_provider_from_the_catalog(service):
    service.remember_catalog(CATALOG)
    service.set_mode({"mode": "manual", "auto": {"fallback_models": [{"model": "m1"}]}})
    chain = service._fallback_chain()
    assert chain[0]["provider"] == "p1", "a bare model must be pinned to its provider"


def test_fallback_chain_clears_an_effort_the_model_does_not_declare(service):
    service.remember_catalog(CATALOG)
    service.set_mode(
        {
            "mode": "manual",
            "auto": {"fallback_models": [{"provider": "p2", "model": "m2", "effort": "max"}]},
        }
    )
    # p2 的 m2 只声明 xhigh：把 max 留着会在派单时被宿主拒掉
    assert service._fallback_chain()[0]["effort"] is None


#: 免费模型常常**一个档位都不声明**（token-harbor 的 `xxx:free` 就是这样）：
#: 它不是「档位未知」，而是「不接受思考档位」——宿主会以
#: UNSUPPORTED_REASONING_EFFORT 整轮拒绝。这条链必须能表达这种模型。
CATALOG_WITH_FREE = {
    "groups": [
        {
            "id": "p1",
            "name": "Provider One",
            "models": [{"id": "m1", "reasoning": {"efforts": [{"id": "low"}, {"id": "high"}]}}],
        },
        {
            "id": "harbor",
            "name": "Harbor",
            "models": [{"id": "m-free"}],
        },
    ]
}


def test_select_model_clears_a_stale_effort_when_the_model_declares_none(service):
    """换到不声明档位的模型时，上一个模型的档位不能跟着换过去。"""
    service.remember_catalog(CATALOG_WITH_FREE)
    service.select_model({"provider": "p1", "model": "m1", "effort": "high"})
    picked = service.select_model({"provider": "harbor", "model": "m-free"})
    assert picked["model"] == "m-free"
    assert picked["effort"] is None


def test_select_model_rejects_an_explicit_effort_on_a_model_that_declares_none(service):
    """显式给了档位就必须说「不支持」：静默改成别的值会让人以为设置生效了。"""
    service.remember_catalog(CATALOG_WITH_FREE)
    with pytest.raises(Exception) as exc:
        service.select_model({"provider": "harbor", "model": "m-free", "effort": "high"})
    assert "不支持思考程度" in str(exc.value)


def test_remember_catalog_drops_an_effort_the_model_no_longer_declares(service):
    """目录更新后旧档位可能已经不适用：留着，下一轮就会被 provider 整轮拒掉。"""
    service.remember_catalog(
        {
            "groups": [
                {
                    "id": "p1",
                    "name": "P1",
                    "models": [
                        {"id": "m1", "reasoning": {"efforts": [{"id": "low"}, {"id": "max"}]}}
                    ],
                }
            ]
        }
    )
    service.select_model({"provider": "p1", "model": "m1", "effort": "max"})
    assert service.studio_models()["effort"] == "max"

    service.remember_catalog(
        {
            "groups": [
                {
                    "id": "p1",
                    "name": "P1",
                    "models": [{"id": "m1", "reasoning": {"efforts": [{"id": "low"}]}}],
                }
            ]
        }
    )
    assert service.studio_models()["effort"] is None


def test_remember_catalog_drops_an_effort_when_the_model_stops_declaring_any(service):
    service.remember_catalog(
        {
            "groups": [
                {"id": "p1", "name": "P1", "models": [{"id": "m1", "reasoning": {"efforts": [{"id": "high"}]}}]}
            ]
        }
    )
    service.select_model({"provider": "p1", "model": "m1", "effort": "high"})
    service.remember_catalog({"groups": [{"id": "p1", "name": "P1", "models": [{"id": "m1"}]}]})
    assert service.studio_models()["effort"] is None


def test_fallback_chain_clears_an_effort_for_a_model_that_declares_none(service):
    service.remember_catalog(CATALOG_WITH_FREE)
    service.set_mode(
        {
            "mode": "manual",
            "auto": {"fallback_models": [{"provider": "harbor", "model": "m-free", "effort": "high"}]},
        }
    )
    assert service._fallback_chain()[0]["effort"] is None


def test_the_runner_never_gets_an_effort_the_model_does_not_declare(service):
    """真机 bug 的复现：面板上换成不声明档位的免费模型，旧档位 high 仍被派下去，
    宿主第一条 turn 就 UNSUPPORTED_REASONING_EFFORT，一单任务直接判死。
    执行器构造是手动执行与自动模式的唯一汇合点，所以这条规则钉在这里。
    """
    service.remember_catalog(CATALOG_WITH_FREE)
    service._pending.provider = "harbor"
    runner = service._build_runner("dsh", model="m-free", effort="high")
    assert runner.model == "m-free"
    assert runner.effort is None
    assert runner.model_chain()[0]["effort"] is None


def test_the_runner_gets_the_provider_the_model_actually_belongs_to(service):
    """provider 与 model 对不上时按目录纠正：别把对的模型派到错的 provider 上。"""
    service.remember_catalog(CATALOG_WITH_FREE)
    runner = service._build_runner("dsh", model="m-free", effort=None)
    assert runner.provider == "harbor"


def test_an_unknown_model_keeps_the_effort(service):
    """目录里查不到 ≠ 不支持：拿不到元数据时不能改动用户的选择。"""
    service.remember_catalog(CATALOG_WITH_FREE)
    service._pending.provider = "p9"
    runner = service._build_runner("dsh", model="not-in-catalog", effort="high")
    assert runner.effort == "high"


#: 复刻真机目录里 `gpt-6.1-terra` 的处境：它在 openai-codex 与 workbuddy-global
#: 下都存在，唯独不在 workbuddy 下。选它时若还带着上一个模型留下的
#: provider=workbuddy，旧逻辑就报「不属于 provider」并把人挡回去。
CATALOG_SHARED_MODEL = {
    "groups": [
        {
            "id": "workbuddy",
            "name": "WorkBuddy",
            "models": [
                {"id": "deepseek-v4.1-flash", "reasoning": {"efforts": [{"id": "high"}]}},
            ],
        },
        {
            "id": "openai-codex",
            "name": "ChatGPT subscription",
            "models": [
                {"id": "gpt-6.1-terra", "reasoning": {"efforts": [{"id": "low"}, {"id": "high"}]}},
            ],
        },
        {
            "id": "workbuddy-global",
            "name": "WorkBuddy Global",
            "models": [
                {"id": "gpt-6.1-terra", "reasoning": {"efforts": [{"id": "max"}]}},
            ],
        },
    ]
}


def test_a_model_shared_by_several_providers_can_be_dispatched(service):
    """真机 bug：gpt-6.1-terra + workbuddy 被整单拒掉，而它其实跑得通。

    同名模型挂在多个 provider 下时，旧逻辑既纠正不了也拒绝，于是「目录里明明
    选得到」的模型永远派不出去。正确做法是**明确选中的那条路由**能直接用。
    """
    service.remember_catalog(CATALOG_SHARED_MODEL)

    runner = service._build_runner("dsh", model="gpt-6.1-terra", effort=None)
    assert runner.model == "gpt-6.1-terra"
    # 没给 provider 时也不能留空：宿主的 AgentModel.current() 是
    # `provider && model ? ... : undefined`，provider 为空第一条 turn 就抛
    # 「agent ... has no provider/model」。按目录顺序挑第一条可用路由。
    assert runner.provider == "openai-codex"

    # 面板带上 provider 后必须原样落到 runner 上，这是能跑通的那条路
    service._pending.provider = "openai-codex"
    picked = service._build_runner("dsh", model="gpt-6.1-terra", effort="low")
    assert picked.model == "gpt-6.1-terra"
    assert picked.provider == "openai-codex"
    # 档位按选中那条路由声明的那组校验：openai-codex 声明了 low
    assert picked.effort == "low"


def test_dispatch_never_leaves_the_provider_empty(service):
    """带 model 派单时 provider 必须非空，否则宿主整单在开工前就死了。

    这是「agent ... has no provider/model: set AgentOptions.provider and
    AgentOptions.model」的直接成因：空 provider 不是「跟随配置」，是必炸。
    """
    service.remember_catalog(CATALOG_SHARED_MODEL)
    for given in (None, "workbuddy", "openai-codex", "workbuddy-global", "p-不存在"):
        model, provider, _effort = service._dispatch_target("gpt-6.1-terra", given, None)
        assert model == "gpt-6.1-terra"
        assert provider, f"provider must never be empty (given {given!r})"
        assert provider in ("openai-codex", "workbuddy-global")


def test_efforts_follow_the_provider_that_actually_serves_the_model(service):
    """同一个模型在两条路由下档位不同，档位候选必须按选中的那条取。"""
    service.remember_catalog(CATALOG_SHARED_MODEL)
    assert service._efforts_for("gpt-6.1-terra", "openai-codex") == ["low", "high"]
    assert service._efforts_for("gpt-6.1-terra", "workbuddy-global") == ["max"]


def test_a_genuinely_unknown_provider_is_still_rejected(service):
    """纠正只对「模型确实在别处」生效；目录里根本没有的模型仍要明确拒绝。"""
    service.remember_catalog(CATALOG_SHARED_MODEL)
    with pytest.raises(Exception) as exc:
        service.run_task("ho-test", executor="dsh", model="no-such-model", provider="workbuddy")
    assert "不在当前可用模型目录里" in str(exc.value)


def test_run_options_reports_the_provider_of_the_saved_model(service):
    """弹窗要能把已保存的选择还原成 `provider/model` 键，少了 provider 就对不上。"""
    service.remember_catalog(CATALOG_SHARED_MODEL)
    service.select_model({"provider": "openai-codex", "model": "gpt-6.1-terra"})
    dsh = service.run_options()["executors"][0]
    assert dsh["selected_model"] == "gpt-6.1-terra"
    assert dsh["selected_provider"] == "openai-codex"
    # 档位候选来自 openai-codex 那一行，而不是 workbuddy-global 的 max
    assert dsh["efforts"] == ["low", "high"]


def test_run_options_exposes_the_auto_config_default_model(service):
    """执行弹窗的默认模型要对齐自动执行配置，而不是面板残留的 studio 选择。"""
    service.remember_catalog(CATALOG_SHARED_MODEL)
    # 面板残留的旧选择：workbuddy 那条路由
    service.select_model({"provider": "workbuddy-global", "model": "gpt-6.1-terra"})
    # 自动执行配置的默认模型：openai-codex 那条路由
    service.set_mode(
        {
            "mode": "manual",
            "auto": {
                "executor": "dsh",
                "provider": "openai-codex",
                "model": "gpt-6.1-terra",
                "effort": "high",
            },
        }
    )
    auto = service.run_options()["auto"]
    assert auto == {
        "executor": "dsh",
        "provider": "openai-codex",
        "model": "gpt-6.1-terra",
        "effort": "high",
    }


def test_fallback_chain_is_deduped(service):
    service.remember_catalog(CATALOG)
    service.set_mode(
        {
            "mode": "manual",
            "auto": {
                "fallback_models": [
                    {"provider": "p1", "model": "m1"},
                    {"provider": "p1", "model": "m1", "effort": "high"},
                ]
            },
        }
    )
    # 同一条重复只会让额度耗尽时白试一轮
    assert len(service._fallback_chain()) == 1


def test_fallback_chain_survives_a_restart(store_root, monkeypatch):
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    config = Config.load(store_root)
    first = studio.StudioService(store_root, config)
    first.remember_catalog(CATALOG)
    first.set_mode({"mode": "manual", "auto": {"fallback_models": [{"provider": "p2", "model": "m2"}]}})

    second = studio.StudioService(store_root, config)
    assert second.state()["auto"]["fallback_models"] == [
        {"provider": "p2", "model": "m2", "effort": None}
    ]
    assert [item["model"] for item in second._fallback_chain()] == ["m2"]


def test_a_hand_broken_fallback_entry_does_not_break_startup(store_root, monkeypatch):
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    state_path = store_root / ".handoff-run" / "studio-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "mode": "manual",
                "auto": {
                    "executor": "dsh",
                    "fallback_models": ["nope", {"provider": "p1"}, {"model": "  m1  ", "effort": "  "}],
                },
            }
        ),
        encoding="utf-8",
    )
    service = studio.StudioService(store_root, Config.load(store_root))
    # 坏条目被丢掉，好条目被清洗后留下——不是整份状态作废
    assert service.state()["auto"]["fallback_models"] == [
        {"provider": None, "model": "m1", "effort": None}
    ]


def test_run_options_expose_the_fallback_chain(service):
    service.remember_catalog(CATALOG)
    service.set_mode({"mode": "manual", "auto": {"fallback_models": [{"provider": "p1", "model": "m1"}]}})
    options = service.run_options()
    dsh = options["executors"][0]
    assert dsh["fallbacks"] == [
        {
            "provider": "p1",
            "model": "m1",
            "effort": None,
            "available": True,
            "efforts": ["low", "high"],
        }
    ]


def test_studio_models_expose_the_fallback_chain(service):
    service.remember_catalog(CATALOG)
    service.set_mode({"mode": "manual", "auto": {"fallback_models": [{"provider": "p1", "model": "m1"}]}})
    assert service.studio_models()["fallbacks"][0]["model"] == "m1"


def test_the_runner_is_built_with_the_fallback_chain(service, monkeypatch):
    """真正的接线点：构造 DshAgentRunner 时必须把链带上，否则一次都不换。"""
    service.remember_catalog(CATALOG)
    service.set_mode(
        {
            "mode": "manual",
            "auto": {
                "executor": "dsh",
                "model": "m1",
                "fallback_models": [{"provider": "p2", "model": "m2", "effort": "xhigh"}],
            },
        }
    )
    service._pending.provider = "p1"
    # 自动模式会把这些作为 run_task 参数传下来（父类 _auto_loop 就是这么做的）
    runner = service._build_runner("dsh", model="m1", effort=None)
    assert runner.model == "m1"
    assert runner.provider == "p1"
    assert runner.model_chain() == [
        {"provider": "p1", "model": "m1", "effort": None},
        {"provider": "p2", "model": "m2", "effort": "xhigh"},
    ]


def test_strict_conversation_builder_returns_an_isolated_runner(service, monkeypatch):
    monkeypatch.setattr(studio, "studio_token", lambda: "test-token")
    session = "session-12345678-1234-4123-8123-123456789abc"

    runner = service._strict_conversation_runner(session)

    assert isinstance(runner, studio.DshAgentRunner)
    assert runner.strict_resume is True
    assert runner.resume_session == session
    assert runner.sandbox == "workspace-write"
    assert runner.question_bridge is None


def test_dsh_task_runner_has_a_question_bridge_to_the_shared_store(service, monkeypatch):
    monkeypatch.setattr(studio, "studio_token", lambda: "test-token")
    notices = []

    def enqueue(*args, deadline_at):
        notices.append((args, deadline_at))
        return {"status": "pending"}
    monkeypatch.setattr(studio, "emit_frontend_agent_question", enqueue)
    runner = service._build_runner("dsh")

    assert isinstance(runner.question_bridge, studio.AgentQuestionBridge)
    assert runner.question_bridge.questions.store is service._store()
    assert runner.question_bridge.emit == runner._emit
    task = {"id": "test-task"}
    deadline = "2026-12-28T08:30:00+00:00"
    assert runner.question_bridge.notify(task, "a" * 40, "question-1", deadline_at=deadline) == {"status": "pending"}
    assert notices == [((service.root, service.config.notifications, task, "a" * 40, "question-1"), deadline)]


def test_the_runner_gets_a_twelve_hour_budget_not_the_codex_one(service, monkeypatch):
    """这一单 Agent 的预算必须是 12 小时，不能沿用 codex 的 1 小时。

    真机踩到的坑：`_build_runner` 直接拿 `config.codex.timeout_seconds`（3600）
    当 Agent 的时间预算，于是一单做到一半、agent 还在改工作区，引擎就判
    「DSH 执行超时（3600s）」并作废那一轮。
    """
    monkeypatch.delenv("HANDOFF_STUDIO_RUN_TIMEOUT", raising=False)
    service.remember_catalog(CATALOG)
    service.set_mode({"mode": "manual", "auto": {"executor": "dsh", "model": "m1"}})
    service._pending.provider = "p1"

    runner = service._build_runner("dsh", model="m1", effort=None)

    assert runner.timeout_seconds == 12 * 3600
    # 与 codex 的 1 小时刻意分开：两者是不同的东西，不能共用一个数
    assert runner.timeout_seconds != service.config.codex.timeout_seconds


def test_the_run_budget_can_be_overridden_by_the_environment(service, monkeypatch):
    """插件 spawn 引擎时会注入 HANDOFF_STUDIO_RUN_TIMEOUT；它要能覆盖默认值。"""
    monkeypatch.setenv("HANDOFF_STUDIO_RUN_TIMEOUT", "7200")

    assert service._run_timeout_seconds() == 7200


def test_an_unusable_run_budget_falls_back_instead_of_failing(service, monkeypatch):
    """环境变量填错不该让整单跑不了：非法值一律回退默认 12 小时。"""
    for bad in ("", "abc", "0", "-5"):
        monkeypatch.setenv("HANDOFF_STUDIO_RUN_TIMEOUT", bad)
        assert service._run_timeout_seconds() == 12 * 3600, bad


def test_the_runner_uses_the_configured_sandbox_when_the_request_omits_it(service, monkeypatch):
    """配置里选的访问权限必须真的生效，不能只在请求里带才生效。

    真机踩到的坑：自动配置里写的是「完全权限」，但面板的「执行」按钮只发
    executor，`run_task` 又只认请求参数，于是每一轮都退回部署默认的
    workspace-write——每个新建 worktree 都要现场补 ACL，补不上就是
    SANDBOX_PREPARATION_FAILED，agent 的每个 shell 工具全部失败。
    """
    service.remember_catalog(CATALOG)
    service.set_mode(
        {
            "mode": "manual",
            "auto": {"executor": "dsh", "model": "m1", "sandbox": "danger-full-access"},
        }
    )
    captured = {}

    def fake_run_task(self_, task_id, **kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(panel_service.PanelService, "run_task", fake_run_task)
    service.run_task("ho-test", executor="dsh")

    assert captured.get("sandbox") == "danger-full-access"


def test_an_explicit_sandbox_in_the_request_wins_over_the_config(service, monkeypatch):
    """请求显式给了档位就按请求走：那是这一轮的临时选择。"""
    service.remember_catalog(CATALOG)
    service.set_mode(
        {"mode": "manual", "auto": {"executor": "dsh", "model": "m1", "sandbox": "danger-full-access"}}
    )
    captured = {}

    def fake_run_task(self_, task_id, **kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(panel_service.PanelService, "run_task", fake_run_task)
    service.run_task("ho-test", executor="dsh", sandbox="read-only")

    assert captured.get("sandbox") == "read-only"


def test_an_unknown_sandbox_value_falls_back_to_the_config(service, monkeypatch):
    """拼错的档位不能原样派给宿主，也不能把配置里的有效值一起弄丢。"""
    service.remember_catalog(CATALOG)
    service.set_mode(
        {"mode": "manual", "auto": {"executor": "dsh", "model": "m1", "sandbox": "workspace-write"}}
    )
    captured = {}

    def fake_run_task(self_, task_id, **kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(panel_service.PanelService, "run_task", fake_run_task)
    service.run_task("ho-test", executor="dsh", sandbox="totally-wrong")

    assert captured.get("sandbox") == "workspace-write"


def test_token_env_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("HANDOFF_STUDIO_TOKEN", "abc")
    assert studio.studio_token() == "abc"


def test_token_file_is_read_when_env_is_absent(monkeypatch, tmp_path):
    monkeypatch.delenv("HANDOFF_STUDIO_TOKEN", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    (home / studio.TOKEN_FILENAME).write_text("from-file\n", encoding="utf-8")
    monkeypatch.setenv("DSH_HOME", str(home))
    assert studio.studio_token() == "from-file"


def test_token_file_missing_is_a_clear_error(monkeypatch, tmp_path):
    monkeypatch.delenv("HANDOFF_STUDIO_TOKEN", raising=False)
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "empty"))
    with pytest.raises(Exception) as exc:
        studio.studio_token()
    assert "读取 DSH Studio 令牌失败" in str(exc.value)


def test_endpoint_file_is_preferred_over_web_url(store_root, monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / studio.ENDPOINT_FILENAME).write_text(
        json.dumps({"version": studio.ENDPOINT_VERSION, "url": "http://127.0.0.1:51234/handoff-studio"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DSH_HOME", str(home))
    monkeypatch.delenv("HANDOFF_STUDIO_URL", raising=False)
    monkeypatch.setenv("DSH_WEB_URL", "http://127.0.0.1:1")
    route, endpoint = studio.discover_route()
    assert route == "http://127.0.0.1:51234/handoff-studio"
    assert endpoint["url"].endswith("/handoff-studio")


def test_endpoint_with_wrong_version_falls_back(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / studio.ENDPOINT_FILENAME).write_text(
        json.dumps({"version": 99, "url": "http://127.0.0.1:1/handoff-studio"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DSH_HOME", str(home))
    monkeypatch.delenv("HANDOFF_STUDIO_URL", raising=False)
    monkeypatch.setenv("DSH_WEB_URL", "http://127.0.0.1:2")
    route, _ = studio.discover_route()
    assert route == "http://127.0.0.1:2/handoff-studio"


# -- 通知密钥发现 ------------------------------------------------------------
# -- 通知密钥发现 ----------------------------------------------------------
# 实机 bug：studio 引擎是 DSH 插件 spawn 的，不继承 run-panel.ps1 注入的
# HANDOFF_NOTIFY_SECRET，于是每次用到通知都报「密钥缺失或少于 32 字节」——
# 密钥其实好好躺在 secrets/notify-secret.txt 里。这组测试锁住按文件发现这条路。
LONG_SECRET = "a1" * 32  # 64 个十六进制字符 = 32 字节随机值的十六进制编码


def _clear_secret_env(monkeypatch):
    for name in (
        "HANDOFF_NOTIFY_SECRET",
        "HANDOFF_NOTIFY_SECRET_FILE",
        "HANDOFF_STUDIO_NOTIFY_SECRET_FILE",
    ):
        monkeypatch.delenv(name, raising=False)


def test_notify_secret_found_next_to_store(store_root: Path, monkeypatch):
    """本机布局：store-github + 上一级 secrets/notify-secret.txt。"""
    _clear_secret_env(monkeypatch)
    secrets = store_root.parent / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "notify-secret.txt").write_text(LONG_SECRET + "\n", encoding="utf-8")

    status = secrets_bridge.discover_notify_secret(store_root)
    assert status.ok is True
    assert status.length == len(LONG_SECRET)
    assert os.environ["HANDOFF_NOTIFY_SECRET"] == LONG_SECRET
    # 状态里绝不能出现密钥本身
    assert LONG_SECRET not in json.dumps(status.as_dict())


def test_short_secret_is_reported_not_injected(store_root: Path, monkeypatch):
    """短密钥是配置错误：不能静默降级成「能用」。"""
    _clear_secret_env(monkeypatch)
    secrets = store_root / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "notify-secret.txt").write_text("too-short", encoding="utf-8")
    status = secrets_bridge.discover_notify_secret(store_root)
    assert status.ok is False
    assert "少于" in (status.error or "")
    assert "HANDOFF_NOTIFY_SECRET" not in os.environ


def test_service_seeds_environment_before_parent_starts(store_root: Path, monkeypatch):
    """服务构造完就该能用：父类唤醒监听第一件事就是读密钥。"""
    _clear_secret_env(monkeypatch)
    secrets = store_root.parent / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "notify-secret.txt").write_text(LONG_SECRET, encoding="utf-8")
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    service = studio.StudioService(store_root, Config.load(store_root))

    state = service.state()
    assert state["notify_secret"]["ok"] is True
    assert state["notify_secret"]["length"] == len(LONG_SECRET)
    # app 自己的 load_secret 现在能过（原始报错发生的地方）
    config = Config.load(store_root)
    assert load_secret(config.notifications) == LONG_SECRET.encode("utf-8")


def test_auto_work_dir_ignores_repo_paths_fallback(service):
    """自动配置选了「隔离 worktree」（work_dir 空）就不能再跑进指定目录。

    父类在配置为空时按 verifier.repo_paths 回退；studio 必须短路这个回退，
    否则人在自动配置里选的隔离模式会被 repo_paths 静默覆盖成目录模式。
    """
    service.config.checks.verifier.repo_paths["example/api"] = "D:/project/api"
    assert service._auto_work_dir("ho-1", {"work_dir": None}) is None
    assert service._auto_work_dir("ho-1", {}) is None
    # 显式选了目录仍然生效
    assert service._auto_work_dir("ho-1", {"work_dir": "D:/project/api"}) == "D:/project/api"


def test_background_state_write_does_not_resurrect_stale_auto(service):
    """后台模型目录同步重写状态文件时，不能把内存里的旧 auto 配置带回去。

    曾经的故障形态：两个引擎并存时，旧实例每 20 秒同步一次目录，把刚保存的
    worktree 隔离覆盖回「指定目录」。落盘前刷新 mode/auto 就是防这一手。
    """
    service._panel_state["auto"]["work_dir"] = "D:/stale/dir"
    # 磁盘上存的是用户刚保存的隔离配置（先落一次盘，保证状态文件存在）
    service._remember_studio({"catalog_updated_at": "seed"})
    disk_state = json.loads(service.state_path.read_text(encoding="utf-8"))
    disk_state["auto"]["work_dir"] = None
    service.state_path.write_text(json.dumps(disk_state), encoding="utf-8")

    service._remember_studio({"catalog_updated_at": "now"})

    saved = json.loads(service.state_path.read_text(encoding="utf-8"))
    assert saved["auto"]["work_dir"] is None
    assert saved["studio"]["catalog_updated_at"] == "now"
    assert service._panel_state["auto"]["work_dir"] is None


def test_second_engine_cannot_bind_the_same_port(store_root: Path, monkeypatch):
    """Windows 上必须禁止双引擎同端口：旧实例会分走请求、覆盖新配置。"""
    from handoff_studio.server import StudioServer

    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    config = Config.load(store_root)
    first = StudioServer(studio.StudioService(store_root, config), port=0)
    host, port = first.start()
    try:
        second = StudioServer(studio.StudioService(store_root, config), port=port)
        with pytest.raises(OSError):
            second.start()
    finally:
        first.stop()


# -- 重启后恢复自动模式 ------------------------------------------------------
# 实机 bug：引擎是插件 spawn 的，命令行没有 `--mode`，构造时也不调 set_mode；
# 而父类**只有** set_mode 会调 _ensure_auto_loop()。于是重启后状态文件里写着
# `mode: auto`，自动线程和 8788 唤醒监听却都不存在，面板上「全自动」亮着、
# 端口是黑的，人必须手动切走再切回才把它拽起来。

def _auto_service(store_root: Path, monkeypatch, *, port: int = 0):
    """构造一个服务，并把唤醒监听指到临时端口（不碰真实 8788）。

    唤醒监听启动第一件事就是读通知密钥（`WakeServer.__post_init__`），所以先按本机
    布局在 store 的上一级放一份 secrets/notify-secret.txt；否则测试只会测到
    「密钥缺失，测不到端口有没有绑上」。
    """
    _clear_secret_env(monkeypatch)
    secrets = store_root.parent / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "notify-secret.txt").write_text(LONG_SECRET, encoding="utf-8")
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    config = Config.load(store_root)
    # NotificationConfig 是 frozen dataclass：测试不想占真实 8788，改 0 = 系统分配
    object.__setattr__(config.notifications, "listen_port", port)
    object.__setattr__(config.notifications, "listen_host", "127.0.0.1")
    return studio.StudioService(store_root, config)


def _save_auto_mode(store_root: Path, monkeypatch) -> None:
    first = _auto_service(store_root, monkeypatch)
    try:
        first.set_mode({"mode": "auto"})
    finally:
        first.shutdown()


def test_restart_does_not_start_the_auto_loop_by_itself(store_root, monkeypatch):
    """先钉住故障本身：光有落盘的 auto，构造完是没有自动线程、没有监听的。"""
    _save_auto_mode(store_root, monkeypatch)
    service = _auto_service(store_root, monkeypatch)
    try:
        assert service.state()["mode"] == "auto"
        assert service._auto_thread is None
        assert service.state()["wake_listener"]["ok"] is False
    finally:
        service.shutdown()


def test_resume_saved_mode_starts_the_auto_loop_and_the_wake_listener(store_root, monkeypatch):
    """恢复后自动线程在跑，8788 那类监听真的 bind 上了。"""
    _save_auto_mode(store_root, monkeypatch)
    service = _auto_service(store_root, monkeypatch)
    try:
        state = service.resume_saved_mode()
        assert state["mode"] == "auto"
        assert service._auto_thread is not None and service._auto_thread.is_alive()
        wake = state["wake_listener"]
        assert wake["ok"] is True, wake
        assert wake["url"].endswith(notification.WAKE_PATH)
        # 端口是真的绑上了，不是只改了个状态字段
        assert service._wake_server is not None
    finally:
        service.shutdown()
    assert service._wake_server is None


def test_resume_keeps_the_stored_auto_config(store_root, monkeypatch):
    """恢复不能顺手把自动配置改回默认值。"""
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    first = _auto_service(store_root, monkeypatch)
    try:
        first.set_mode(
            {
                "mode": "auto",
                "auto": {"model": "m1", "effort": "high", "auto_merge": False},
            }
        )
    finally:
        first.shutdown()

    service = _auto_service(store_root, monkeypatch)
    try:
        auto = service.resume_saved_mode()["auto"]
        assert auto["model"] == "m1"
        assert auto["effort"] == "high"
        assert auto["auto_merge"] is False
    finally:
        service.shutdown()


def test_resume_is_idempotent(store_root, monkeypatch):
    """重复恢复不能起第二条自动线程（两条会同时认领任务）。"""
    _save_auto_mode(store_root, monkeypatch)
    service = _auto_service(store_root, monkeypatch)
    try:
        service.resume_saved_mode()
        first_thread = service._auto_thread
        first_server = service._wake_server
        service.resume_saved_mode()
        assert service._auto_thread is first_thread
        assert service._wake_server is first_server
    finally:
        service.shutdown()


def test_resume_saved_manual_mode_still_starts_the_wake_listener(store_root, monkeypatch):
    """半自动重启恢复：不起自动线程，8788 照样绑上。"""
    service = _auto_service(store_root, monkeypatch)
    try:
        assert service.state()["mode"] == "manual"
        state = service.resume_saved_mode()
        assert state["mode"] == "manual"
        assert service._wake_server is not None
        wake = state["wake_listener"]
        assert wake["ok"] is True, wake
        assert service._auto_thread is None
    finally:
        service.shutdown()


def test_manual_mode_keeps_the_wake_listener(store_root, monkeypatch):
    """半自动:切到手动只停「自动认领」,8788 照旧在听,前端才推得进来。"""
    service = _auto_service(store_root, monkeypatch)
    try:
        state = service.set_mode({"mode": "manual"})
        assert state["mode"] == "manual"
        assert service._auto_thread is None
        wake = state["wake_listener"]
        assert wake["ok"] is True, wake
        assert wake["url"].endswith(notification.WAKE_PATH)
        assert service._wake_server is not None
    finally:
        service.shutdown()
    assert service._wake_server is None


def test_switching_manual_to_auto_does_not_rebind_the_wake_listener(store_root, monkeypatch):
    """手动已经绑过 8788;切回全自动时自动线程不能再绑一次(第二次必然失败)。"""
    service = _auto_service(store_root, monkeypatch)
    try:
        service.set_mode({"mode": "manual"})
        first = service._wake_server
        state = service.set_mode({"mode": "auto"})
        assert state["wake_listener"]["ok"] is True, state["wake_listener"]
        assert service._wake_server is first
    finally:
        service.shutdown()


def test_pending_auto_mode_does_not_claim_manual_mode(store_root, monkeypatch):
    """重启后还没恢复的那一小段，不要谎报「未启动（手动模式）」。"""
    _save_auto_mode(store_root, monkeypatch)
    service = _auto_service(store_root, monkeypatch)
    try:
        reason = service.state()["wake_listener"]["reason"]
        assert "手动模式" not in reason
        assert "重启后尚未启动" in reason
    finally:
        service.shutdown()


# -- 并行执行 ----------------------------------------------------------------
def test_parallel_defaults_to_one(service):
    """默认单并发：旧行为一行没变，并行要人显式打开。"""
    assert service._parallel_requested() == 1
    assert service._max_concurrent_runs() == 1
    assert service.state()["concurrency"]["effective"] == 1


def test_parallel_is_enabled_only_for_isolated_worktrees(service):
    """隔离 worktree 才能并行；指定目录模式必须串行。

    两个执行器写同一个目录时，后交付的那个 `git add -A` 会把对方的改动一起提交，
    路径 gate 也就查不出谁改了什么——所以「配了 3 并行」在目录模式下必须夹回 1。
    """
    service.set_mode({"mode": "manual", "auto": {"max_parallel": 3}})
    # 默认（work_dir 为空）= 隔离 worktree → 并行真的生效
    assert service._max_concurrent_runs() == 3

    service.set_mode({"mode": "manual", "auto": {"work_dir": "D:/project/api"}})
    assert service._max_concurrent_runs() == 1
    note = service.state()["concurrency"]["note"]
    assert "串行" in note


def test_parallel_is_capped(service):
    """再大的配置也夹到硬顶，不能靠一个数字把本机拖死。"""
    service.set_mode({"mode": "manual", "auto": {"max_parallel": 99}})
    assert service._parallel_requested() == service.MAX_PARALLEL_LIMIT


def test_a_task_running_in_a_direct_directory_blocks_parallelism(service):
    """手动执行可以单独指定目录：那种单在跑时不能再派并行任务。

    判据看运行记录里的 work_dir，不看配置——手动执行带 work_dir 时配置里
    仍然是「隔离 worktree」，这时放行第二单会让两单写同一个目录。
    """
    from handoff.panel.service import ActiveRun
    from handoff.timeutil import iso

    service.set_mode({"mode": "manual", "auto": {"max_parallel": 4}})
    assert service._max_concurrent_runs() == 4

    run = ActiveRun(
        task_id="ho-direct",
        executor="dsh",
        trigger="manual",
        started_at=iso(),
        cancel_event=threading.Event(),
        work_dir="D:/project/api",
    )
    service._runs.append(run)
    try:
        assert service._max_concurrent_runs() == 1
        assert "指定目录" in service.state()["concurrency"]["note"]
    finally:
        service._runs.remove(run)


def test_an_isolated_run_does_not_block_parallelism(service):
    """隔离 worktree 的单不占用「共享目录」这条限制。"""
    from handoff.panel.service import ActiveRun
    from handoff.timeutil import iso

    service.set_mode({"mode": "manual", "auto": {"max_parallel": 3}})
    run = ActiveRun(
        task_id="ho-isolated",
        executor="dsh",
        trigger="auto",
        started_at=iso(),
        cancel_event=threading.Event(),
    )
    service._runs.append(run)
    try:
        assert service._max_concurrent_runs() == 3
    finally:
        service._runs.remove(run)


def test_resuming_a_task_does_not_turn_off_parallelism(service, monkeypatch, tmp_path):
    """续跑「继续上次会话」不能把整台机器的并发压回 1。

    真机故障：配了 5 并行，点「新任务」却报
    「已有任务在执行: ho-…（dsh），等它结束或先取消」——即 capacity 掉成了 1。

    根因：续跑时 `run_task` 会把上一轮的会话 cwd 塞进 `kwargs["work_dir"]`
    （为了让 DSH 回到同一个目录 resume）。那个 cwd 是**隔离 worktree**，
    但 `_max_concurrent_runs()` 只看「run.work_dir 有没有值」就判定
    「这一单在指定目录里跑」，于是整个进程退回串行——一单续跑就把并行关掉，
    而且只要它还在跑，新单永远被拒。

    这里钉住两件事：
      1. 续跑那一单仍然回到它自己的工作区（resume 的语义不能丢）；
      2. 它不因此被当成「共享目录单」，并发放行。
    """
    from handoff.panel.service import ActiveRun
    from handoff.timeutil import iso
    from handoff_studio import session_index

    service.set_mode({"mode": "manual", "auto": {"max_parallel": 4}})

    # 隔离 worktree 的布局必须是 <store>/.handoff-run/worktrees/<task>/attempt-<n>：
    # 判据靠这条路径把「这一单自己的 worktree」与「共享目录」分开。
    worktree = service.root / ".handoff-run" / "worktrees" / "ho-resume" / "attempt-1"
    worktree.mkdir(parents=True)

    # 会话索引里记着上一轮的 cwd：这正是续跑时会拿来当 work_dir 的那个值
    session_index.record(
        session_index.index_path(service.root),
        task_id="ho-resume",
        attempt=1,
        session_id="session-resume",
        cwd=str(worktree),
        status="failed",
    )

    captured: dict = {}

    def fake_super_run_task(self, task_id, *, executor="dsh", **kwargs):
        captured.update(kwargs)
        # 父类在这里把 work_dir 记进 ActiveRun；模拟它「正在跑」
        run = ActiveRun(
            task_id=task_id,
            executor=executor,
            trigger=kwargs.get("trigger") or "manual",
            started_at=iso(),
            cancel_event=threading.Event(),
            work_dir=kwargs.get("work_dir"),
            resume_session_id=kwargs.get("resume_session_id"),
        )
        self._runs.append(run)
        return {"task_id": task_id, "result": "started"}

    monkeypatch.setattr(panel_service.PanelService, "run_task", fake_super_run_task)

    service.run_task("ho-resume", executor="dsh", resume_session_id="last")
    try:
        # 1) 续跑仍然回到它自己的工作区
        assert captured.get("work_dir") == str(worktree)
        # 2) 但并发放行：这一单没有把整台机器锁成串行
        assert service._max_concurrent_runs() == 4
        note = service.state()["concurrency"]["note"]
        assert "指定目录" not in note
    finally:
        service._runs.clear()


def test_own_running_task_does_not_block_the_auto_busy_gate(service, monkeypatch):
    """并发关键回归：本面板自己正在跑的单不能再把自动派单闸死。

    capacity 明明是 3，但父类的 `_auto_busy_task()` 把所有新鲜心跳的 in_progress
    都当作「有人在处理」。并发模式下第一单刚认领就带心跳，第二单会被那个闸拦下，
    于是永远只跑 1 个。studio 覆盖后必须排除自己 `_runs` 里的单。
    """
    from handoff.panel.service import ActiveRun
    from handoff.timeutil import iso

    service.set_mode({"mode": "manual", "auto": {"max_parallel": 3}})
    run = ActiveRun(
        task_id="ho-own",
        executor="dsh",
        trigger="auto",
        started_at=iso(),
        cancel_event=threading.Event(),
    )
    service._runs.append(run)

    class FakeStore:
        def __init__(self, tasks):
            self.tasks = tasks

        def peek_tasks(self, status=None):
            return self.tasks

    try:
        # 只有自己这一单在跑：不能阻塞
        monkeypatch.setattr(
            service,
            "_store",
            lambda: FakeStore([{
                "id": "ho-own",
                "status": "in_progress",
                "claim": {"worker_id": service.config.panel.worker_id, "heartbeat_at": iso()},
            }]),
        )
        assert service._auto_busy_task() is None

        # 外面常驻 worker 还占着一单：仍然要阻塞（不能把这套保护一起丢掉）
        monkeypatch.setattr(
            service,
            "_store",
            lambda: FakeStore([
                {"id": "ho-own", "status": "in_progress",
                 "claim": {"worker_id": service.config.panel.worker_id, "heartbeat_at": iso()}},
                {"id": "ho-external", "status": "in_progress",
                 "claim": {"worker_id": "another-worker", "heartbeat_at": iso()}},
            ]),
        )
        assert service._auto_busy_task() == "ho-external"
    finally:
        service._runs.remove(run)


def test_set_mode_rejects_a_bad_parallel_value(service):
    """0 / 负数 / 非整数是写错了：明确拒绝，别静默当成 1。"""
    for bad in (0, -1, "many"):
        with pytest.raises(Exception) as exc:
            service.set_mode({"mode": "manual", "auto": {"max_parallel": bad}})
        assert "max_parallel" in str(exc.value)


def test_parallel_survives_a_restart(store_root, monkeypatch):
    """父类只合并它认识的 auto 键，不补回来重启后就退回 1 了。"""
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    config = Config.load(store_root)
    first = studio.StudioService(store_root, config)
    try:
        first.set_mode({"mode": "manual", "auto": {"max_parallel": 4}})
    finally:
        first.shutdown()

    second = studio.StudioService(store_root, config)
    try:
        assert second.state()["auto"]["max_parallel"] == 4
        assert second._max_concurrent_runs() == 4
    finally:
        second.shutdown()


def test_state_reports_the_concurrency_contract(service):
    """面板顶栏据此显示「几并发 / 为什么不是更多」。"""
    service.set_mode({"mode": "manual", "auto": {"max_parallel": 2}})
    concurrency = service.state()["concurrency"]
    assert concurrency["requested"] == 2
    assert concurrency["effective"] == 2
    assert concurrency["limit"] == service.MAX_PARALLEL_LIMIT
    assert concurrency["note"]


def test_a_bad_parallel_value_on_disk_does_not_break_startup(store_root, monkeypatch):
    """手改坏的 max_parallel 不能让服务起不来：退回 1。"""
    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    state_path = store_root / ".handoff-run" / "studio-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"mode": "manual", "auto": {"executor": "dsh", "max_parallel": "lots"}}),
        encoding="utf-8",
    )
    service = studio.StudioService(store_root, Config.load(store_root))
    try:
        assert service.state()["auto"]["max_parallel"] == 1
        assert service._max_concurrent_runs() == 1
    finally:
        service.shutdown()


class _FakeStore:
    """只实现 _force_to_deliverable 用到的接口；不做校验，只记录写了什么。"""

    def __init__(self, task):
        self.task = dict(task)
        self.task.setdefault("result", {})
        self.updates = []

    def peek(self, task_id):
        return dict(self.task)

    def update(self, task_id, *, expected_revision, mutate, **kwargs):
        mutate(self.task)
        self.updates.append(kwargs)
        return dict(self.task)


def _force_service(task):
    """最小假服务：不起引擎、不碰远端仓库，只钉住归一结果与父类看到的状态。"""

    class FakeService(studio.StudioService):
        def __init__(self):
            self._lock = threading.Lock()
            self._deliver = None
            self._store_obj = _FakeStore(task)
            self.kicked = []
            self.base_calls = []

        def _store(self, *, push=True):
            return self._store_obj

        def _watch_deliver(self, task_id):
            self.kicked.append(task_id)

    return FakeService()


def _stub_base_deliver(monkeypatch):
    def fake_base_deliver(self, task_id, force=False):
        self._prepare_deliver(task_id, force)
        # 后台验收看到的必须已经是可验收状态；force 必须透传到底层引擎
        self.base_calls.append((self._store_obj.peek(task_id)["status"], force))
        return {"task_id": task_id, "result": "started"}

    monkeypatch.setattr(panel_service.PanelService, "deliver", fake_base_deliver)


def test_force_deliver_normalizes_merged_pr_before_the_real_pipeline(monkeypatch):
    """「直接进入验收」只跳过状态门槛，之后仍走同一套 cmd_deliver。

    有 merge_sha 的任务归一到 merged（PR 模式专属，cmd_deliver 用 merge_sha
    对齐部署），并照旧调用父类的 deliver、kick 投递线程。
    """
    _stub_base_deliver(monkeypatch)
    svc = _force_service(
        {"id": "ho-x", "status": "open", "revision": 1, "result": {"merge_sha": "c" * 40}}
    )
    result = svc.deliver("ho-x", force=True)
    assert result["task_id"] == "ho-x"
    assert svc._store_obj.task["status"] == "merged"
    assert svc.base_calls == [("merged", True)]
    assert svc.kicked == ["ho-x"]
    assert svc._store_obj.updates[0]["metadata"]["force"] is True
    assert svc._store_obj.updates[0]["metadata"]["to_status"] == "merged"


def test_force_deliver_rejects_evidence_required_before_first_attempt(monkeypatch):
    task = {
        "id": "ho-x",
        "status": "open",
        "revision": 1,
        "attempt": 0,
        "require_business_evidence": True,
        "result": {"merge_sha": "c" * 40},
    }
    _stub_base_deliver(monkeypatch)
    service = _force_service(task)
    with pytest.raises(panel_service.ConflictError, match="必须先由交付方认领"):
        service.deliver(task["id"], force=True)
    assert service._store_obj.task == task
    assert service._store_obj.updates == []
    assert service.base_calls == []


def test_force_deliver_leaves_pending_evidence_to_core(monkeypatch):
    task = {
        "id": "ho-x",
        "status": "deployed",
        "revision": 3,
        "attempt": 1,
        "require_business_evidence": True,
        "result": {"verification_outcome": "awaiting_business_evidence"},
    }
    service = _force_service(task)

    def base_deliver(self, task_id, force=False):
        assert force is True
        self._prepare_deliver(task_id, force)
        assert self._store_obj.peek(task_id) == task
        return {"done": True, "result": {"result": "awaiting_business_evidence"}}

    monkeypatch.setattr(panel_service.PanelService, "deliver", base_deliver)
    assert service.deliver(task["id"], force=True)["result"]["result"] == "awaiting_business_evidence"
    assert service._store_obj.updates == []


def test_force_deliver_normalizes_failed_with_head_sha_to_delivered(monkeypatch):
    """没有 merge_sha 但有可部署 head_sha 的任务归一到 delivered，而不是 merged。

    merged 在语义校验里必须带 merge_sha；对这类任务写 merged 会被 store 拒绝。
    cmd_deliver 对没有 PR 的 delivered 任务用 head_sha 对齐部署。
    """
    _stub_base_deliver(monkeypatch)
    svc = _force_service(
        {
            "id": "ho-h",
            "status": "failed",
            "revision": 3,
            "result": {"branch": "dsh/ho-h", "head_sha": "d" * 40, "merge_sha": None},
        }
    )
    svc.deliver("ho-h", force=True)
    assert svc._store_obj.task["status"] == "delivered"
    assert svc.base_calls == [("delivered", True)]
    assert svc._store_obj.updates[0]["metadata"]["to_status"] == "delivered"


def test_force_deliver_keeps_directory_mode_delivered(monkeypatch):
    """目录模式（没有 PR）的 delivered/awaiting_merge 本就被 cmd_deliver 接受：不写。"""
    _stub_base_deliver(monkeypatch)
    svc = _force_service(
        {
            "id": "ho-d",
            "status": "delivered",
            "revision": 2,
            "result": {"head_sha": "e" * 40, "pr_number": None, "worktree": "wt", "notes": "n"},
        }
    )
    svc.deliver("ho-d", force=True)
    assert svc._store_obj.updates == []
    assert svc.base_calls == [("delivered", True)]


def test_force_deliver_refuses_unmerged_pr(monkeypatch):
    """PR 没合并又没有 merge_sha：merged 写不得、delivered 也过不了 cmd_deliver，直接拒绝并指路。"""
    from handoff.errors import ConflictError

    _stub_base_deliver(monkeypatch)
    svc = _force_service(
        {"id": "ho-p", "status": "awaiting_merge", "revision": 2, "result": {"pr_number": 7}}
    )
    with pytest.raises(ConflictError, match="恢复推进"):
        svc.deliver("ho-p", force=True)
    assert svc._store_obj.updates == []
    assert svc.base_calls == []


def test_force_deliver_passes_task_without_deliverable_to_engine(monkeypatch):
    """没有交付物的任务不再被拦：「直接进入验收」把 force 透传给引擎。

    引擎的 force-no-target 分支会以环境当前版本为目标完成对齐并跑检查；
    这里只钉住 studio 这层：不写 status、不拒绝、force=True 透传到底。
    """
    _stub_base_deliver(monkeypatch)
    svc = _force_service(
        {
            "id": "ho-20261202-01M8TYCHDSZWX581EVSDKTHQV7",
            "status": "failed",
            "revision": 16,
            "result": {"branch": None, "head_sha": None, "pr_number": None, "merge_sha": None},
        }
    )
    result = svc.deliver("ho-20261202-01M8TYCHDSZWX581EVSDKTHQV7", force=True)
    assert result["task_id"] == "ho-20261202-01M8TYCHDSZWX581EVSDKTHQV7"
    # 不动状态：交给 cmd_deliver 的 force-no-target 分支处理
    assert svc._store_obj.task["status"] == "failed"
    assert svc._store_obj.updates == []
    assert svc.base_calls == [("failed", True)]


def test_force_deliver_surfaces_validator_reasons(monkeypatch):
    """万一归一写入仍被校验拒绝，也要把校验原因带给人，而不是一句「校验失败」。"""
    from handoff.errors import ConflictError, SchemaError

    _stub_base_deliver(monkeypatch)
    svc = _force_service({"id": "ho-v", "status": "open", "revision": 1, "result": {"merge_sha": "c" * 40}})

    def failing_update(task_id, *, expected_revision, mutate, **kwargs):
        raise SchemaError(f"{task_id}: 任务单校验失败（1 处）", errors=["result.merge_sha: 状态 merged 必须已记录合并提交"])

    svc._store_obj.update = failing_update
    with pytest.raises(ConflictError, match="result.merge_sha") as excinfo:
        svc.deliver("ho-v", force=True)
    assert not isinstance(excinfo.value, SchemaError)
    assert svc.base_calls == []


def test_force_deliver_rejects_terminal_cancelled(monkeypatch):
    """终态 cancelled 不能强制验收——强制不是万能钥匙。"""
    from handoff.errors import HandoffError

    _stub_base_deliver(monkeypatch)
    svc = _force_service({"id": "ho-y", "status": "cancelled", "revision": 1})
    with pytest.raises(HandoffError, match="无法直接进入验收"):
        svc.deliver("ho-y", force=True)


def _real_task(task_id: str, config: Config, **overrides) -> dict:
    """按测试交接仓注册表造一张可落库的 failed 任务单。"""
    source = next(repo for repo in config.repositories.values() if repo.role == "frontend")
    target = next(repo for repo in config.repositories.values() if repo.role == "backend")
    task = {
        "schema_version": 1,
        "id": task_id,
        "revision": 1,
        "attempt": 0,
        "title": "直接进入验收回归",
        "source": {"role": "frontend", "repo": source.id, "commit_sha": "a" * 40},
        "target": {
            "role": "backend",
            "repo": target.id,
            "base_ref": target.allowed_base_refs[0],
            "base_sha": "b" * 40,
        },
        "requirement": "回归：强制进入验收不能写出语义非法的任务单",
        "contract": None,
        "repro": None,
        "scope": {"out_of_scope": [], "allowed_paths": ["router/**"], "forbidden_paths": [".github/**", "infra/prod/**"]},
        "acceptance": {"environment": "dev", "checks": []},
        "migration": {
            "required": False,
            "backward_compatible": True,
            "plan": "",
            "rollback": "",
            "manual_approval_required": False,
        },
        "status": "failed",
        "claim": None,
        "result": {
            "branch": None,
            "head_sha": None,
            "pr_url": None,
            "pr_number": None,
            "merge_sha": None,
            "executor": None,
            "executor_session_id": None,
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
            "environment": "dev",
            "url": None,
            "updated_at": None,
            "error": None,
        },
        "failure": {
            "stage": "codex",
            "message": "DSH 执行超时（3600s）",
            "check_id": None,
            "observed_sha": None,
            "at": "2026-12-02T11:28:37Z",
        },
    }
    for key, value in overrides.items():
        if key == "result":
            task["result"].update(value)
        else:
            task[key] = value
    return task


def test_force_deliver_writes_pass_real_store_validation(store_root, monkeypatch):
    """用真 TaskStore 走完整写入路径：强制归一的结果必须过得了 store 的语义校验。

    假 store 不校验，所以以前那个「open 任务一律变 merged」的测试反而把 bug 钉成了
    预期。覆盖：有 merge_sha → merged；只有 head_sha → delivered；无交付物 → 不动
    状态（交给 cmd_deliver 的 force-no-target 分支）；仅有旧版共享报告说明 → 仍可归一。
    """
    from handoff import ids

    monkeypatch.setenv("HANDOFF_STUDIO_URL", "http://127.0.0.1:59999/handoff-studio")
    # 真写入路径会 commit；临时交接仓得先是个 git 仓（无远端，sync/push 自然跳过）。
    import subprocess

    subprocess.run(["git", "init", "-q", str(store_root)], check=True)
    subprocess.run(["git", "-C", str(store_root), "config", "user.name", "studio-test"], check=True)
    subprocess.run(["git", "-C", str(store_root), "config", "user.email", "studio@test"], check=True)
    config = Config.load(store_root)
    service = studio.StudioService(store_root, config)
    try:
        store = service._store(push=False)

        merged_id = ids.task_id()
        store.create(_real_task(merged_id, config, result={"merge_sha": "c" * 40}))
        service._force_to_deliverable(merged_id)
        merged = store.peek(merged_id)
        assert merged["status"] == "merged"
        assert merged["revision"] == 2
        assert list((store_root / "events" / merged_id).glob("*.json"))

        delivered_id = ids.task_id()
        store.create(_real_task(delivered_id, config, result={"branch": "dsh/x", "head_sha": "d" * 40}))
        service._force_to_deliverable(delivered_id)
        assert store.peek(delivered_id)["status"] == "delivered"

        bare_id = ids.task_id()
        store.create(_real_task(bare_id, config))
        service._force_to_deliverable(bare_id)
        bare = store.peek(bare_id)
        assert bare["status"] == "failed"
        assert bare["revision"] == 1

        report_id = ids.task_id()
        store.create(_real_task(
            report_id,
            config,
            result={"merge_sha": "c" * 40},
            acceptance={"environment": "dev", "checks": [], "report": "说明排查结论"},
        ))
        service._force_to_deliverable(report_id)
        assert store.peek(report_id)["status"] == "merged"
        assert store.peek(report_id)["revision"] == 2
    finally:
        service.shutdown()
