"""Best-effort, CPU-only warming of local Safetensors files."""
from __future__ import annotations

import ctypes
import mmap
import os
import re
import stat
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Callable

import psutil

from maze.core.local_models import model_dir


_CHUNK = 4 * 1024 * 1024
_RESERVE = 512 * 1024 * 1024
_SHARD = re.compile(r"model-(\d{5})-of-(\d{5})\.safetensors")


def _available() -> int:
    available = psutil.virtual_memory().available
    # A container can have much less headroom than its host.
    root = Path("/sys/fs/cgroup")
    try:
        limit = (root / "memory.max").read_text().strip()
        if limit != "max":
            available = min(available, int(limit) - int((root / "memory.current").read_text()))
    except (OSError, ValueError):
        pass
    return max(0, available - _RESERVE)


def _resident(fd: int, size: int) -> bytes | None:
    """One byte per page. Probing the mapping does not touch the weights."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        pages = (size + mmap.PAGESIZE - 1) // mmap.PAGESIZE
        vector = ctypes.create_string_buffer(pages)
        with mmap.mmap(fd, size, access=mmap.ACCESS_COPY) as mapping:
            address = ctypes.addressof(ctypes.c_char.from_buffer(mapping))
            if ctypes.CDLL(None).mincore(ctypes.c_void_p(address), ctypes.c_size_t(size), vector):
                return None
        return vector.raw.translate(bytes(i & 1 for i in range(256)))
    except (AttributeError, OSError, ValueError, OverflowError, MemoryError):
        return None


def _open_weights(stack, path):
    # Open each path component against a pinned directory descriptor.
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open(model_dir(), flags | os.O_DIRECTORY)
    stack.callback(os.close, parent)
    for component in path.parts:
        parent = os.open(component, flags | os.O_DIRECTORY, dir_fd=parent)
        stack.callback(os.close, parent)
    names = os.listdir(parent)
    if "model.safetensors" in names:
        names = ["model.safetensors"]
    else:
        names = sorted(n for n in names if _SHARD.fullmatch(n))
        if not names or len(names) > 256 or any(
            name != f"model-{i:05d}-of-{len(names):05d}.safetensors"
            for i, name in enumerate(names, 1)
        ):
            return []
    weights = []
    for name in names:
        if not stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
            return []
        fd = os.open(name, flags | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return []
        weights.append((fd, info.st_size))
    return weights


def _fraction(vectors):
    if any(v is None for v in vectors):
        return None
    return sum(v.count(1) for v in vectors) / sum(map(len, vectors))


def warm_files(relative_model: str, budget_bytes: int, cancelled: Callable[[], bool]) -> dict:
    """Warm at most one checkpoint, without retaining model objects or pinning pages."""
    start = time.monotonic()
    result = dict(status="skipped", bytes_read=0, total_bytes=0,
                  resident_before=None, resident_after=None)
    try:
        path = Path(relative_model)
        if not path.parts or path.is_absolute() or ".." in path.parts or budget_bytes <= 0:
            return result
        if cancelled():
            result["status"] = "cancelled"
            return result
        with ExitStack() as stack:
            weights = _open_weights(stack, path)
            total = sum(size for _, size in weights)
            result["total_bytes"] = total
            if not 0 < total <= budget_bytes:
                return result
            before = [_resident(fd, size) for fd, size in weights]
            result["resident_before"] = _fraction(before)
            if result["resident_before"] == 1:
                result.update(status="cached", resident_after=1.0)
                return result
            if total > _available():
                return result
            buf = memoryview(bytearray(min(_CHUNK, total)))
            for (fd, size), pages in zip(weights, before):
                for pos in range(0, size, _CHUNK):
                    if cancelled():
                        result["status"] = "cancelled"
                        return result
                    if pos and pos % (64 * _CHUNK) == 0 and _available() < _CHUNK:
                        return result
                    end = min(pos + _CHUNK, size)
                    if pages is not None and 0 not in pages[pos // mmap.PAGESIZE:(end + mmap.PAGESIZE - 1) // mmap.PAGESIZE]:
                        continue
                    while pos < end:
                        count = os.preadv(fd, [buf[:end-pos]], pos)
                        if not count:
                            raise OSError("Short checkpoint read")
                        result["bytes_read"] += count
                        pos += count
                    # Some network mounts serve reads without filling the Linux page cache.
                    if end == _CHUNK and pages is not None:
                        probe = _resident(fd, end)
                        if probe is not None and 1 not in probe:
                            result.update(status="uncached", resident_after=0.0)
                            return result
            result["resident_after"] = _fraction([_resident(fd, size) for fd, size in weights])
            result["status"] = "warmed" if result["resident_after"] == 1 else "unverified"
    except (FileNotFoundError, NotADirectoryError):
        pass
    except Exception:
        # Advisory work never fails a task or reports user paths.
        result["status"] = "error"
    finally:
        result["elapsed_ms"] = round((time.monotonic() - start) * 1000, 3)
    return result
