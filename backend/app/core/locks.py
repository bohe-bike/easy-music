from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

# Shared in-process target path reservation across downloader & quality_upgrade (#01)
_path_locks: dict[str, asyncio.Lock] = {}
_global_lock = asyncio.Lock()


@asynccontextmanager
async def reserve_target_path(target_path: Path) -> AsyncIterator[None]:
    key = str(target_path.resolve()).lower()
    async with _global_lock:
        lock = _path_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _path_locks[key] = lock
    async with lock:
        yield
