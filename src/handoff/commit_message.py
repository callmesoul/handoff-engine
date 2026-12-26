"""提交信息规范化。

引擎把执行器写的提交信息直接喂给 `git commit -m`，但执行器的上下文里混着交接仓
的任务单：任务 ID、attempt 号、验收项、自动补证据链路的内部状态。那些是交接仓的
事实，不是本仓库的历史，写进去有两个实际后果：

    - 读 `git log` 的人被引向一个他打不开的任务单，提交信息失去自解释性；
    - 任务 ID 与 attempt 号随重放/重试变化，同一次改动产生不同的提交信息。

提示词早就写了「不要带任务 ID 或 markdown 标题」（见 codex_runner.build_prompt），
执行器仍然照抄任务单正文，所以这里做确定性清洗，不依赖执行器自觉。

两个出口，都保证不带任务 ID：

    normalize(text)  执行器写的信息还像在讲代码改动 → 清洗后返回；
                     被任务单叙事淹没了 → 返回空串，交给 fallback()。
    fallback(...)    引擎自己按改动清单拼一条，内容必然与本仓库相关。

分成两档而不是硬洗一份烂信息，是因为「删掉半句话」比「换一条干净的」更难读：
把任务叙事里的碎片拼起来，会得到「任务 又卡在…」这种没有主语的残句。
"""

from __future__ import annotations

import re

from .sanitize import clean

#: subject 上限。git 惯例 50~72，超出后 `log --oneline` 会截断。
MAX_SUBJECT = 72
#: 正文行数与字符上限：只讲「改了什么、为什么」时用不到更多。
MAX_BODY_LINES = 20
MAX_BODY_CHARS = 900
#: subject 太短基本是残句（「验证」「新增通道」），不够当标题。
MIN_SUBJECT = 8

#: 任务 ID：新版为 ho-YYYYMMDD-<8 位随机段>，同时识别存量 26 位 ULID 格式。
_TASK_ID = re.compile(
    r"\bho-[0-9]{8}-(?:[0-9A-HJKMNP-TV-Z]{26}|[0-9A-HJKMNP-TV-Z]{8})\b",
    re.I,
)

#: 引擎自己往提交信息里塞的元数据行：task: xxx / attempt: 2 / codex-run: run-xxx
_META_LINE = re.compile(
    r"^\s*(?:task|attempt|run|run_id|codex[_-]?run|zcode[_-]?run|executor[_-]?run"
    r"|session|session_id|thread|thread_id|prompt[_-]?version"
    r"|(?:变更|改动|影响)\s*文件)\s*[:：]\s*\S*\s*$",
    re.I,
)

#: markdown 标题前缀。
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*")
#: 列表符号，与标题分开判断：正文的列表项要保留。
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")

#: 交接仓任务单的硬标志。命中整行丢弃——这些行讲的是某一张任务单跑到哪一步了，
#: 对本仓库的代码读者没有意义。
#:
#: 判据必须窄到「不可能出现在一句正常提交信息里」。反面例子是「任务单」「任务 ID」
#: 「交接仓」这类词：它们会出现在*讨论*提交信息规范本身的提交里（本模块的提交就是
#: 一例），按词删会把自己的说明删掉。所以只留那些必然指向具体任务实例的说法。
#: 同理「面板」「证据」「自动补证据」「探测器」都是本仓库的真实功能，一律不删。
_STORE_VOCAB = re.compile(
    r"卡单|待补证据|判\s*idle|自动线程"
    r"|^\s*(?:该任务|本任务|本单|这一单|该单)"
    r"|^\s*至此"
    r"|验收项|验收检查"
    r"|acceptance\.(?:checks|evidence)"
    r"|requirement\s*里|需求正文"
    r"|引擎已重启|已重启加载",
    re.I,
)

#: 续行收尾符：以这些收尾说明句子没写完，当标题就是残句。
_CONTINUATION_END = "，、；：,;:"

#: 常规提交前缀：`feat:` / `fix(scope):` / `chore(deps)!:`。
_CONVENTIONAL = re.compile(r"^(?:feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert|release)(?:\([^)]+\))?!?:", re.I)


def strip_task_ids(text: str) -> str:
    """抹掉残留的任务 ID。最后一道保险，兜底信息也要过一遍。"""
    return _TASK_ID.sub("", text or "")


def _is_story(line: str) -> bool:
    """这一行是不是在讲任务单，而不是代码。"""
    stripped = line.strip()
    if not stripped:
        return False
    if _META_LINE.match(stripped):
        return True
    if _TASK_ID.search(stripped):
        # 提到任务 ID 的整行都是交接仓坐标，不做「只抠掉 ID 留半句」。
        return True
    if _STORE_VOCAB.search(stripped):
        return True
    return False


def _flatten(line: str) -> str:
    """去掉行首标题/列表记号并压掉多余空白。"""
    out = _HEADING.sub("", line.strip())
    out = _BULLET.sub("- ", out)
    return re.sub(r"[ \t]{2,}", " ", out).rstrip()


def _usable_as_subject(line: str) -> bool:
    """能不能当标题。

    不是靠「句末有句号」判断（正常提交标题本来就不带句号），而是排除掉
    明显不是标题的形态：列表项、裸代码标识符、过短、以及以逗号/顿号收尾的
    残句（清洗时从中间截断留下的）。
    """
    if not line or line.startswith("- ") or line.startswith("`"):
        return False
    if len(line) < MIN_SUBJECT:
        return False
    if _CONVENTIONAL.match(line):
        return True
    return not line.endswith(tuple(_CONTINUATION_END))


def _tidy(lines: list[str]) -> list[str]:
    """连续空行压成一个，首尾空行去掉。"""
    out: list[str] = []
    for line in lines:
        if not line.strip():
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(line)
    while out and out[-1] == "":
        out.pop()
    return out


def _collect(source: str) -> list[str]:
    """按行过筛：丢任务叙事、丢标题、丢接在被丢行后面的续行。"""
    kept: list[str] = []
    dropped_previous = False
    for raw in source.splitlines():
        if not raw.strip():
            kept.append("")
            dropped_previous = False
            continue
        if _is_story(raw):
            dropped_previous = True
            continue
        if _HEADING.match(raw) and not _BULLET.match(raw):
            dropped_previous = True
            continue
        line = _flatten(raw)
        if dropped_previous and not line.startswith("- "):
            # 上一行被当成任务叙事删了，这一行没有列表记号，多半是它的续行：
            # 「这类可能是真实客户数据的值发出去；」单独留下就是一句没头的话。
            dropped_previous = False
            continue
        dropped_previous = False
        kept.append(line)
    return _tidy(kept)


def normalize(text: str | None) -> str:
    """清洗执行器写的提交信息；被任务叙事淹没时返回空串。

    返回形如 `subject` 或 `subject\\n\\n正文`，subject 不超过 MAX_SUBJECT。
    绝不返回带任务 ID 或引擎元数据行的内容。
    """
    source = clean(text or "", 4000).strip()
    if not source:
        return ""

    lines = _collect(source)
    if not lines:
        return ""

    index = next((i for i, line in enumerate(lines) if _usable_as_subject(line)), None)
    if index is None:
        return ""

    subject = lines[index]
    if len(subject) > MAX_SUBJECT:
        subject = subject[: MAX_SUBJECT - 1].rstrip() + "…"

    body = _tidy(lines[index + 1 :])
    message = subject
    if body:
        text_body = "\n".join(body[:MAX_BODY_LINES])
        if len(text_body) > MAX_BODY_CHARS:
            text_body = text_body[: MAX_BODY_CHARS - 1].rstrip() + "…"
        message = f"{subject}\n\n{text_body.strip()}"
    return strip_task_ids(message).strip()


def fallback(
    title: str,
    changed_paths: list[str],
    *,
    summary: str | None = None,
    executor: str | None = None,
) -> str:
    """引擎自己拼的兜底提交信息：标题讲改了什么，正文只列改动清单。

    全部取自引擎已知的结构化字段，因此必然与本仓库相关，也不会带任务单叙事。
    """
    subject = strip_task_ids(clean(title or "", 200)).strip()
    if not subject:
        subject = "更新代码"
    if executor and not subject.startswith(f"{executor}:"):
        subject = f"{executor}: {subject}"
    if len(subject) > MAX_SUBJECT:
        subject = subject[: MAX_SUBJECT - 1].rstrip() + "…"

    paths = [p for p in (changed_paths or []) if p]
    body_lines: list[str] = []
    cleaned_summary = normalize(summary or "")
    if cleaned_summary:
        body_lines.append(cleaned_summary)
    if paths:
        if body_lines:
            body_lines.append("")
        shown = paths[:12]
        body_lines.extend(f"- {p}" for p in shown)
        if len(paths) > len(shown):
            body_lines.append(f"- …另有 {len(paths) - len(shown)} 个文件")
    if not body_lines:
        return subject
    return strip_task_ids(f"{subject}\n\n" + "\n".join(body_lines)).strip()


def compose(
    text: str | None,
    title: str,
    changed_paths: list[str],
    *,
    summary: str | None = None,
    executor: str | None = None,
) -> str:
    """worker 的唯一入口：清洗执行器信息，清不出东西就用兜底。"""
    cleaned = normalize(text)
    if cleaned:
        return cleaned
    return fallback(title, changed_paths, summary=summary, executor=executor)
