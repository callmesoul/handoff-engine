"""只读探测：用交接仓里的会话 cookie 去 dev 取真实观测。

## 为什么放在服务端

面板原来的做法是「人自己去浏览器复制响应，再贴进回答框」。那要求人开
DevTools、找请求、复制 JSON——正是这一步让人放弃。既然会话 cookie 本来就在
交接仓的 `secrets/` 里，取数这件事应该由服务端做，面板只负责显示结果。

## 纪律

- **只读**：只发 GET /version 与两个 read 接口，绝不调用任何写接口。
- **不泄漏**：cookie 值不进返回值、不进日志、不进证据正文。这里读出来只用于
  构造请求头，函数返回的是**响应内容**。
- **不猜**：401 就报 401，让上层如实记「未取得」。不重试、不换账号、不编数据。
"""
from __future__ import annotations

import json
from pathlib import Path

#: 只取这些值做判定；其余响应字段原样带回但会被上层按需裁剪。
DEFAULT_PAYMENT_ID = 86

#: 业务接口 base 的候选前缀。
#:
#: 这里容易搞错的一点：下面是**给 `/v1/...` 用的 base**，不是完整路径。dev 的真实
#: 路由是 `/api/v1/payment/review/detail`，即 `/v1/...` 挂在 `/api` 下；若把前缀写成
#: `/api/v1`，拼出来就是 `/api/v1/v1/payment/review/detail`——一次必然的 404，
#: 白打一轮网络还污染 tried 记录。实测（2026-12-11）：`/api` → 200，根 `/` → 404。
#: 候选按「最可能」排序，第一个不是 404 的即为真实前缀，并带进结果留痕。
API_PREFIXES = ("/api", "")

#: 业务接口的固定路径段。与前缀分开：前缀是环境相关的事实（有的部署在 `/api`
#: 下、有的直接在根上），这一段才是接口契约的一部分。
REVIEW_PATH = "/v1/payment/review"


def _api_bases(base: str) -> list[str]:
    """按候选顺序生成业务接口的 base。

    `base` 可能已经是带前缀的地址（有人把部署地址填成 `https://host/api` 或整条
    业务地址 `https://host/api/v1`）。前者直接用；后者先剥掉接口段再当 base，
    否则会拼出 `/api/v1/v1/...`。
    """
    base = (base or "").rstrip("/")
    if not base:
        return [""]
    for suffix in ("/api/v1", "/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    if base.endswith("/api"):
        return [base]
    out: list[str] = []
    for prefix in API_PREFIXES:
        candidate = base + prefix
        if candidate not in out:
            out.append(candidate)
    return out


#: 会话文件在交接仓里的位置（与引擎 `local.yaml` 的 SAAS_TEST_SESSION_COOKIE 一致）。
SECRET_RELPATH = Path(".handoff-run") / "secrets" / "saas-test-session"


def _cookie_path(root: str | Path) -> Path:
    return Path(root) / SECRET_RELPATH


def normalize_cookie(raw: str) -> str | None:
    """把用户贴进来的内容规整成 `name=value`。

    人在 DevTools 里复制到的可能是三种东西，都要能吃下：

    1. 裸的 64 位值                      -> 补上 `saas-test-session=`
    2. `name=value`                      -> 原样用
    3. 完整 Set-Cookie 串（带 max-age/path/HttpOnly/Secure/SameSite）
                                         -> 只留第一段

    第 3 种最容易出问题：整串塞进 Cookie 头一定 401，而报错看起来像「会话过期」，
    会让人以为要去重新登录。
    """
    text = (raw or "").strip()
    if not text:
        return None
    # 多行时取第一行非空内容，避免把整段复制文本都塞进来
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        text = candidate
        break
    first = text.split(";")[0].strip()
    if not first:
        return None
    if "=" not in first:
        return f"saas-test-session={first}"
    return first


def write_cookie(root: str | Path, raw: str) -> dict:
    """把用户提供的会话写进交接仓，返回**不含 cookie 值**的结果。"""
    cookie = normalize_cookie(raw)
    if not cookie:
        return {"ok": False, "error": "内容为空"}
    path = _cookie_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cookie, encoding="utf-8")
    name = cookie.split("=", 1)[0]
    return {
        "ok": True,
        "path": str(path),
        "name": name,
        "length": len(cookie),
        "note": "已保存。点「自动取数」验证它是否有效。",
    }


def read_cookie(root: str | Path) -> str | None:
    """读出可直接放进 `Cookie` 请求头的值。

    会话文件里存的常常是**完整 Set-Cookie 串**
    （`name=value; max-age=...; path=...; HttpOnly; Secure; SameSite=...`）。
    把整串塞进 Cookie 头一定 401——那是头格式错，不是会话过期。这里只留第一段。
    """
    path = Path(root) / SECRET_RELPATH
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not raw:
        return None
    first = raw.split(";")[0].strip()
    if not first:
        return None
    if "=" not in first:
        return f"saas-test-session={first}"
    return first


def _http(client, method: str, url: str, cookie: str, body: str | None = None):
    headers = {"Cookie": cookie, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    response = client.request(method, url, headers=headers, body=body)
    parsed = None
    if response.body:
        try:
            parsed = json.loads(response.body)
        except (ValueError, TypeError):
            parsed = None
    return response.status, parsed


def _rows(payload) -> list:
    """从 list 响应里挖出数据行；结构不确定时尽量宽容。"""
    if not isinstance(payload, dict):
        return []
    for key in ("data", "result"):
        node = payload.get(key)
        if isinstance(node, dict):
            for inner in ("list", "rows", "items"):
                if isinstance(node.get(inner), list):
                    return node[inner]
        if isinstance(node, list):
            return node
    for key in ("list", "rows", "items"):
        if isinstance(payload.get(key), list):
            return payload[key]
    return []


def _detail_data(payload):
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), dict):
            return payload["data"]
        if isinstance(payload.get("result"), dict):
            return payload["result"]
    return None


def _brief_row(row: dict) -> dict:
    """只保留判定需要的字段，避免把整行（可能含客户信息）带进证据。"""
    if not isinstance(row, dict):
        return {}
    keep = ("paymentId", "payment_id", "status", "coverage", "remainingAmount",
            "amountDue", "reference", "orderCode")
    out = {}
    for key in keep:
        if key in row:
            out[key] = row[key]
    return out


def probe(root: str | Path, base_url: str, *, payment_id: int = DEFAULT_PAYMENT_ID,
          keyword: str | None = None, timeout: float = 30.0) -> dict:
    """跑一遍只读探测，返回结构化结果。

    返回的 `checks` 是逐条判定，取值 `"pass"` / `"fail"` / `"missing"`。
    **拿不到数据一律 `missing`**，绝不因为「期望是通过」就填成通过。
    """
    root = Path(root)
    base = (base_url or "").rstrip("/")
    cookie = read_cookie(root)
    if not cookie:
        return {
            "ok": False,
            "auth_failed": True,
            "error": "读不到会话文件，请先写入 .handoff-run/secrets/saas-test-session",
            "base": base,
            "checks": {},
        }

    from handoff.http_client import HttpClient

    client = HttpClient(timeout=float(timeout), allow_private=True, retries=0)
    out: dict = {"ok": False, "base": base, "auth_failed": False, "checks": {}}

    # 1) 版本（公开接口，不需要会话；有它会话失效时也能确认环境版本）
    try:
        status, payload = _http(client, "GET", f"{base}/version", cookie)
        out["version"] = {
            "http": status,
            "sha": (payload or {}).get("sha") if isinstance(payload, dict) else None,
        }
    except Exception as exc:  # noqa: BLE001 - 网络异常要如实回报，不能吞掉
        out["version"] = {"http": None, "sha": None, "error": str(exc)[:300]}

    # 2) 详情：先确定业务前缀，再用它请求。
    #    不能把 `/v1/...` 直接拼到站点根上：dev 的业务路由是 `/api/v1/...`，
    #    即 `/v1/...` 挂在 `/api` 下。拼错会得到 404
    #    `Cannot POST /v1/payment/review/detail`。那个 404 曾被当成「接口不存在 /
    #    未取得观测」写进证据，于是验收永远判待补证据——探测器自己的地址错了，
    #    却让交付方看起来像没做验证。
    detail_body = json.dumps({"paymentId": payment_id})
    status = None
    payload = None
    chosen = None
    tried: list[dict] = []
    for candidate in _api_bases(base):
        try:
            st, pl = _http(client, "POST", f"{candidate}{REVIEW_PATH}/detail",
                           cookie, detail_body)
        except Exception as exc:  # noqa: BLE001 - 网络异常要如实回报，不能吞掉
            tried.append({"base": candidate, "http": None, "error": str(exc)[:200]})
            continue
        tried.append({"base": candidate, "http": st})
        if st == 404:
            # 路由不存在：这个前缀不对，换下一个。
            continue
        chosen, status, payload = candidate, st, pl
        break
    out["api"] = {"base": chosen, "tried": tried}
    if chosen is None:
        # 所有候选都是 404：这是探测器自己的问题，不是会话问题，也不是业务结论。
        out["detail"] = {"http": 404, "data": None}
        out["error"] = (
            "业务接口在候选前缀下都是 404："
            + "、".join(item["base"] for item in tried)
            + "。请确认部署地址是否指向站点的 API 根。"
        )
        out["checks"] = {}
        return out

    data = _detail_data(payload)
    out["detail"] = {"http": status, "data": data}
    if status in (401, 403):
        out["auth_failed"] = True
        out["error"] = f"会话无效或已过期（detail 返回 {status}）。请重新登录 dev 并更新会话文件。"
        return out

    # 3) 两个列表筛选（只有详情通了才查；详情都拿不到时列表也没有意义）
    key = keyword
    if not key:
        # 从详情里找参考号，找不到就不带关键词（仍能看筛选是否一致）
        for field in ("reference", "orderCode", "paymentReference", "order_code"):
            value = (data or {}).get(field) if isinstance(data, dict) else None
            if value:
                key = str(value)
                break

    lists = {}
    for status_name in ("pending", "paid"):
        flt = {"status": status_name}
        if key:
            flt["keyword"] = key
        body = json.dumps({"page": 1, "pageSize": 10, "filter": flt})
        try:
            st, payload = _http(client, "POST", f"{chosen}{REVIEW_PATH}/list", cookie, body)
            rows = _rows(payload)
            lists[status_name] = {
                "http": st,
                "count": len(rows),
                "rows": [_brief_row(r) for r in rows if isinstance(r, dict)],
            }
        except Exception as exc:  # noqa: BLE001
            lists[status_name] = {"http": None, "error": str(exc)[:300]}
    out["lists"] = lists

    # 4) 逐条判定
    cov = (data or {}).get("coverage") if isinstance(data, dict) else None
    actions = (data or {}).get("allowedActions") if isinstance(data, dict) else None
    detail_status = (data or {}).get("status") if isinstance(data, dict) else None

    def verdict(cond):
        return "pass" if cond else "fail"

    pending_rows = lists.get("pending", {}).get("rows") or []
    paid_rows = lists.get("paid", {}).get("rows") or []
    checks = {
        "detail_status_pending": verdict(detail_status == "pending"),
        "coverage_partial": verdict(isinstance(cov, dict) and cov.get("state") == "PARTIAL"),
        "remaining_188": verdict(isinstance(cov, dict) and cov.get("remainingAmount") == 188),
        "allowed_actions_apply": verdict(isinstance(actions, list) and "apply" in actions),
        "pending_list_has_row": verdict(len(pending_rows) > 0),
        "paid_list_absent": verdict(len(paid_rows) == 0),
    }
    # 列表与详情一致性：两边都取到该行才判，取不到就 missing
    if pending_rows:
        row = pending_rows[0]
        row_cov = row.get("coverage")
        same = (
            row.get("status") == detail_status
            and isinstance(row_cov, dict) and isinstance(cov, dict)
            and row_cov.get("state") == cov.get("state")
        )
        checks["list_detail_consistent"] = verdict(same)
    else:
        checks["list_detail_consistent"] = "missing"

    out["checks"] = checks
    out["ok"] = all(v == "pass" for v in checks.values())
    out["findings"] = _findings(checks, detail_status, cov, actions, pending_rows, paid_rows)
    out["repair_prompt"] = build_repair_prompt(out, payment_id=payment_id)
    return out


#: 每项检查的人话说明：期望什么、实际什么、不符时意味着什么。
#: 放在这里而不是前端，是因为「不符意味着什么」属于领域判断，前端不该复制一份。
_CHECK_SPEC = {
    "detail_status_pending": (
        "详情 status",
        "pending",
        "部分到账的广告订单仍是待付状态",
        "订单被推进到付款后状态，说明状态归约没有把「未足额覆盖」算进去",
    ),
    "coverage_partial": (
        "coverage.state",
        "PARTIAL",
        "银行实收未覆盖应付时标记为部分覆盖",
        "覆盖状态不是 PARTIAL，前端无法据此提示冲突",
    ),
    "remaining_188": (
        "coverage.remainingAmount",
        "188",
        "应付 189、实收 1，剩余应为 188",
        "剩余金额不对，可能是实收未计入或金额字段取错",
    ),
    "allowed_actions_apply": (
        "allowedActions",
        "含 apply",
        "有 review 权限的员工仍能登记后续实收",
        "缺少 apply 会让人无法继续登记银行实收",
    ),
    "pending_list_has_row": (
        "pending 列表",
        "能查到该行",
        "部分到账订单仍留在待付筛选里",
        "待付筛选漏行，用户以为这笔单子消失了",
    ),
    "paid_list_absent": (
        "paid 列表",
        "查不到该行",
        "未足额覆盖不应出现在已付清筛选里",
        "已付清筛选错误地包含了这笔单子，与详情互相矛盾",
    ),
    "list_detail_consistent": (
        "列表与详情一致性",
        "status 与 coverage 一致",
        "同一个订单在两处说法相同",
        "列表与详情口径不一致，用户会看到自相矛盾的页面",
    ),
}


def _findings(checks: dict, detail_status, cov, actions, pending_rows, paid_rows) -> list[dict]:
    """把 checks 展开成「期望 / 实际 / 意味着什么」的可读条目。"""
    actual_map = {
        "detail_status_pending": detail_status,
        "coverage_partial": (cov or {}).get("state") if isinstance(cov, dict) else None,
        "remaining_188": (cov or {}).get("remainingAmount") if isinstance(cov, dict) else None,
        "allowed_actions_apply": actions,
        "pending_list_has_row": len(pending_rows),
        "paid_list_absent": len(paid_rows),
    }
    out = []
    for key, state in checks.items():
        spec = _CHECK_SPEC.get(key)
        if not spec:
            continue
        title, expected, why, consequence = spec
        out.append({
            "key": key,
            "title": title,
            "state": state,
            "expected": expected,
            "actual": actual_map.get(key),
            "meaning": why,
            "consequence": consequence if state != "pass" else "",
        })
    return out


def build_repair_prompt(result: dict, *, payment_id: int = DEFAULT_PAYMENT_ID) -> str:
    """把探测结果拼成一段可直接交给 AI 的修复指令。

    为什么需要它：人拿到一堆 JSON 很难转述给下一个执行者。这里把「不符合哪几条、
    实测值是什么、期望值是什么、改动边界在哪」写成一段自足的文字，复制即可用。
    """
    base = result.get("base") or ""
    sha = ((result.get("version") or {}).get("sha") or "")
    checks = result.get("checks") or {}
    failed = [k for k, v in checks.items() if v != "pass"]

    lines = [
        "请修复 dev 环境下「广告订单部分到账后仍被判为已付清」的后端缺陷。以下是真实只读实测结果，"
        "请以此为准，不要用隔离测试或版本号代替。",
        "",
        f"- 环境：{base}",
        f"- 实测版本 SHA：{sha}",
        f"- 订单：paymentId={payment_id}",
        "",
        "## 实测结果（逐项）",
    ]
    for item in result.get("findings") or []:
        mark = {"pass": "✓ 符合", "fail": "✗ 不符合", "missing": "? 未取得"}.get(item["state"], item["state"])
        lines.append(f"- {item['title']}：{mark}")
        lines.append(f"  - 期望：{item['expected']}")
        actual = item.get("actual")
        if actual is not None:
            lines.append(f"  - 实际：{json.dumps(actual, ensure_ascii=False)[:400]}")
        if item["state"] != "pass" and item.get("consequence"):
            lines.append(f"  - 影响：{item['consequence']}")

    lines += ["", "## 要求"]
    if failed:
        lines.append(f"1. 上列 {len(failed)} 项不符合或未取得，请逐项定位根因并修复：{('、'.join(failed))}。")
    else:
        lines.append("1. 上列各项均符合；若仍要改动，请先说明改哪一项、为什么。")
    lines += [
        "2. 修的是**源头**：状态归约、覆盖计算、读模型或筛选条件，不要只改返回字样。",
        "3. 不要用非空流水、客户声明或凭证替代全额覆盖判断。",
        "4. 保留取消/退款终态、未知覆盖、权限隔离与原有幂等保护；不放开部分到账的驳回/作废。",
        "5. 改完在隔离环境验证：零实收、1/189 部分到账、后续补齐、同一流水重放不重复入账，"
        "以及 pending/paid 筛选、订单生命周期、权限隔离。",
        "6. 交付时说明每项改动的依据（代码/SQL/配置），以及仍无法覆盖的部分。",
    ]
    return "\n".join(lines)
