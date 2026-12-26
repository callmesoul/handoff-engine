"""事件 ID 使用 ULID；任务 ID 使用可读 UTC 日期 + 40 位随机段。

两者的随机段都用 Crockford Base32 编码。不做目录序号扫描，避免多写者撞号。
"""

from __future__ import annotations

import os
import re
import threading
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_DECODE = {c: i for i, c in enumerate(_ALPHABET)}
_ENCODE_TIME_LEN = 10
_ENCODE_RANDOM_LEN = 16
_TASK_ID_RANDOM_BYTES = 5
_TASK_ID_RANDOM_LEN = 8
_lock = threading.Lock()
_last_ms = -1
_last_random = 0
# 短格式用于新任务；26 位随机段仅用于兼容存量任务。
_TASK_ID_RE = re.compile(r"^ho-[0-9]{8}-(?:[0-9A-HJKMNP-TV-Z]{8}|[0-9A-HJKMNP-TV-Z]{26})$")


def _encode(value: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(out))


def _random_bits() -> int:
    return int.from_bytes(os.urandom(10), "big")


def ulid(timestamp_ms: int | None = None) -> str:
    """生成单调递增的 ULID。同一毫秒内递增随机段，保证严格有序。"""
    global _last_ms, _last_random
    with _lock:
        ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
        if ms == _last_ms:
            _last_random = (_last_random + 1) & ((1 << 80) - 1)
        else:
            _last_ms = ms
            _last_random = _random_bits()
        return _encode(ms, _ENCODE_TIME_LEN) + _encode(_last_random, _ENCODE_RANDOM_LEN)


def is_ulid(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 26:
        return False
    return all(c in _DECODE for c in value)


def ulid_time(value: str) -> int:
    if not is_ulid(value):
        raise ValueError(f"not a ULID: {value!r}")
    ms = 0
    for c in value[:_ENCODE_TIME_LEN]:
        ms = (ms << 5) | _DECODE[c]
    return ms


def task_id(when_ms: int | None = None) -> str:
    """ho-YYYYMMDD-<8 位随机段>。日期为 UTC，只用于可读性；唯一性由 40 位随机段保证。"""
    ms = int(time.time() * 1000) if when_ms is None else int(when_ms)
    day = time.strftime("%Y%m%d", time.gmtime(ms / 1000))
    random_value = int.from_bytes(os.urandom(_TASK_ID_RANDOM_BYTES), "big")
    return f"ho-{day}-{_encode(random_value, _TASK_ID_RANDOM_LEN)}"


def is_task_id(value: str) -> bool:
    """校验新旧任务 ID 格式，避免用户输入被当成文件路径。"""
    return isinstance(value, str) and _TASK_ID_RE.fullmatch(value) is not None
