"""Bounded Telegram update concurrency with per-user ordering."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any

from telegram.ext import BaseUpdateProcessor


@dataclass(slots=True)
class _Lane:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class PerUserUpdateProcessor(BaseUpdateProcessor):
    """Process different users concurrently while preserving each user's order."""

    def __init__(self, max_concurrent_updates: int = 8):
        # BaseUpdateProcessor acquires its semaphore before per-key logic. Keep
        # that outer queue roomy so a burst from one user cannot occupy every
        # slot while waiting on the same lock; the inner semaphore is the real
        # active-work bound.
        super().__init__(max(256, max_concurrent_updates * 32))
        self._work_semaphore = asyncio.Semaphore(max_concurrent_updates)
        self._lanes: dict[tuple[str, int], _Lane] = {}

    @staticmethod
    def _key(update: object) -> tuple[str, int]:
        user = getattr(update, "effective_user", None)
        if user and getattr(user, "id", None) is not None:
            return ("user", int(user.id))
        chat = getattr(update, "effective_chat", None)
        if chat and getattr(chat, "id", None) is not None:
            return ("chat", int(chat.id))
        return ("update", id(update))

    async def do_process_update(
        self, update: object, coroutine: Awaitable[Any]
    ) -> None:
        # Count holders and queued waiters before yielding. Removal is safe
        # even when a cancelled waiter hands off to the next update.
        key = self._key(update)
        lane = self._lanes.get(key)
        if lane is None:
            lane = self._lanes[key] = _Lane()
        lane.users += 1
        started = False
        try:
            async with lane.lock, self._work_semaphore:
                started = True
                _ = await coroutine
        finally:
            if not started:
                close = getattr(coroutine, "close", None)
                if close:
                    close()
            lane.users -= 1
            if not lane.users:
                del self._lanes[key]

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        self._lanes.clear()
