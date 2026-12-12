"""Incremental inventory. The caller serializes refreshes under the Library lock."""

from __future__ import annotations

import os
import stat
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from threading import Thread
from uuid import uuid4

Stamp = tuple[int, int, int, int, int]


def file_stamp(info: os.stat_result) -> Stamp:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class Directory:
    stamp: Stamp
    children: tuple[Path, ...]
    files: dict[Path, Stamp]


def _scan(path: Path, stamp: Stamp, extensions: set[str]) -> Directory:
    children = []
    files = {}
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                children.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                file = Path(entry.path)
                if file.suffix.lower() in extensions:
                    files[file] = file_stamp(entry.stat(follow_symlinks=False))
    return Directory(stamp, tuple(children), files)


def _changed(directory: Directory) -> bool:
    for path, stamp in directory.files.items():
        try:
            if file_stamp(path.lstat()) != stamp:
                return True
        except OSError:
            return True
    return False


def _check_edits(snapshot: dict[Path, Directory], result: Future) -> None:
    # Only inspect immutable snapshots. Never wait for the request lock or
    # publish items from a worker that may have outlived its configuration.
    result.set_result({p: d for p, d in snapshot.items() if _changed(d)})


class LibraryIndex:
    def __init__(self, extensions: set[str], interval: float = 5.0):
        self.extensions = extensions | {".json", ".bin"}
        self.directories: dict[Path, Directory] = {}
        self.files: dict[Path, dict[Path, Stamp]] = {}
        self.revision = uuid4().hex
        self._interval = interval
        self._next_check = 0.0
        self._pending: Future | None = None

    def refresh(self, roots: tuple[Path, ...], exclude: Path) -> str:
        now = time.monotonic()
        dirty = {}
        if self._pending is not None and self._pending.done():
            dirty = self._pending.result()
            self._pending = None
        current = {}
        changed = tuple(self.files) != roots
        for root in roots:
            stack = [root]
            while stack:
                path = stack.pop()
                if path == exclude or path in current:
                    continue
                try:
                    info = path.lstat()
                    if not stat.S_ISDIR(info.st_mode):
                        continue
                    stamp = file_stamp(info)
                    old = self.directories.get(path)
                    if old is None or old.stamp != stamp or dirty.get(path) is old:
                        current[path] = _scan(path, stamp, self.extensions)
                        changed = True
                    else:
                        current[path] = old
                    stack.extend(current[path].children)
                except OSError:
                    # An inaccessible or concurrently removed subtree must not
                    # leave its old entries accessible. Retry on the next read.
                    continue
        if changed or len(current) != len(self.directories):
            self.directories = current
            self.files = {}
            for root in roots:
                files = self.files[root] = {}
                stack = [root]
                while stack:
                    directory = current.get(stack.pop())
                    if directory:
                        files.update(directory.files)
                        stack.extend(directory.children)
            self.revision = uuid4().hex
        # Directory changes are synchronous. Editors can also modify files in
        # place without touching the directory. Reconcile those off-request.
        if self._next_check == 0:
            self._next_check = now + self._interval
        elif now >= self._next_check and self._pending is None:
            self._next_check = now + self._interval
            self._pending = Future()
            Thread(
                target=_check_edits,
                args=(self.directories, self._pending),
                name="library-reconcile",
                daemon=True,
            ).start()
        return self.revision
