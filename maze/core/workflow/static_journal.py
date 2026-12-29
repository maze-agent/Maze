"""Per-run change log for active static workflows. The Core lease provides one writer."""
from __future__ import annotations

import json
import os
from collections import OrderedDict
from contextlib import ExitStack
from pathlib import Path
import uuid

from maze.core.scheduler.result_summary import to_json_safe


# Keep replay bounded even for long runs. Public snapshots do not expose the pointer.
POINTER = "_state_journal"
MAX_UPDATES = 64
_SECTIONS = ("task_nodes", "finish_continuations")


class JournalError(ValueError):
    """A committed state update could not be recovered."""


def _compact(value):
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, OverflowError):
        return json.dumps(to_json_safe(value), ensure_ascii=False, separators=(",", ":"))


def _parts(snapshot):
    # Store immutable encodings, since later Core transitions mutate nested dicts in place.
    for key, value in snapshot.items():
        if key in _SECTIONS:
            for task_id, task in value.items():
                yield (key, task_id), _compact(task)
        else:
            yield ("", key), _compact(value)


def journal_path(directory: Path, token: str) -> Path:
    if not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        raise JournalError("Invalid run journal identifier")
    return directory / f".state-{token}.jsonl"


class AppendFiles:
    """Bounded descriptor reuse, with one flush and sync per committed record."""

    def __init__(self, limit=64):
        self.limit = limit
        self._files = OrderedDict()

    def _stream(self, path, create):
        stream = self._files.get(path)
        if stream is not None:
            if not os.path.samestat(path.lstat(), os.fstat(stream.fileno())):
                raise JournalError("An active run log was replaced")
            self._files.move_to_end(path)
            return stream
        if len(self._files) >= self.limit:
            self._files.popitem(last=False)[1].close()
        flags = os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        if create:
            flags |= os.O_CREAT
        stream = os.fdopen(os.open(path, flags, 0o600), "ab")
        self._files[path] = stream
        if hasattr(os, "fchmod"):
            os.fchmod(stream.fileno(), 0o600)
        return stream

    def append(self, path: Path, record: bytes, *, create=False):
        try:
            stream = self._stream(path, create)
            stream.write(record)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            self.release(path)
            raise

    def release(self, path: Path):
        stream = self._files.pop(path, None)
        if stream is not None:
            stream.close()

    def close(self):
        with ExitStack() as stack:
            while self._files:
                stack.callback(self._files.popitem()[1].close)


class RunJournal:
    def __init__(self, directory: Path, snapshot: dict, writers: AppendFiles):
        self.writers = writers
        self.token = uuid.uuid4().hex
        self.path = journal_path(directory, self.token)
        self.parts = dict(_parts(snapshot))
        self.sequence = 0
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            os.fsync(stream.fileno())

    def append(self, snapshot: dict) -> bool:
        if self.sequence >= MAX_UPDATES:
            return False
        parts = dict(_parts(snapshot))
        if self.parts.keys() - parts.keys():
            return False  # A deletion requires a new checkpoint.
        return self._append_parts(parts)

    def append_changes(self, changes: dict) -> bool:
        """Write an explicit subset of fields at a known transition boundary."""
        if self.sequence >= MAX_UPDATES:
            return False
        return self._append_parts(dict(_parts(changes)))

    def _append_parts(self, parts: dict) -> bool:
        changed = [(section, key, json.loads(value)) for (section, key), value in parts.items()
                   if self.parts.get((section, key)) != value]
        if not changed:
            return True
        record = (_compact([self.sequence + 1, changed]) + "\n").encode("utf-8")
        self.writers.append(self.path, record)
        self.parts.update(parts)
        self.sequence += 1
        return True


def replay(directory: Path, snapshot: dict) -> dict:
    token = snapshot.pop(POINTER)
    path = journal_path(directory, token)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            for expected, line in enumerate(stream, 1):
                if not line.endswith(b"\n"):
                    break  # Only an incomplete last record can be ignored.
                sequence, changes = json.loads(line)
                if type(sequence) is not int or sequence != expected or expected > MAX_UPDATES:
                    raise JournalError("Invalid run journal sequence")
                if not isinstance(changes, list) or not changes:
                    raise JournalError("Empty run journal update")
                for change in changes:
                    if not isinstance(change, list) or len(change) != 3:
                        raise JournalError("Invalid run journal record")
                    section, key, value = change
                    if section not in ("", *_SECTIONS) or not isinstance(key, str):
                        raise JournalError("Invalid run journal field")
                    if not section and key in (POINTER, "run_id", *_SECTIONS):
                        raise JournalError("Invalid run journal update")
                    target = snapshot[section] if section else snapshot
                    target[key] = value
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise JournalError(f"Cannot replay static run {directory.name}") from exc
    return snapshot
