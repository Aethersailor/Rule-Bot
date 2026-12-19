"""One current private screen per user, with separately scoped group approvals."""

from dataclasses import dataclass, field
from enum import StrEnum
from secrets import token_urlsafe
from time import monotonic

from ..utils.cache import TTLCache


class Step(StrEnum):
    QUERY = "query"
    ADD = "add"
    RESULT = "result"
    PREVIEW = "preview"
    NOTE = "note"
    ADMIN = "admin"
    FORCE = "force"
    REISSUE = "reissue"
    REVOKE = "revoke"
    WITHDRAW = "withdraw"


@dataclass(frozen=True, slots=True)
class Screen:
    step: Step
    domain: str = ""
    description: str = ""
    reason: str = ""
    author: str = ""
    summary: str = ""
    details: str = ""
    can_add: bool = False
    token: str = field(default_factory=lambda: token_urlsafe(9))
    created: float = field(default_factory=monotonic)

    def accepts(self, token: str, *steps: Step) -> bool:
        return (
            self.step in steps
            and self.token == token
            and monotonic() - self.created <= 900
        )


class Conversations:
    def __init__(self):
        self._private = TTLCache[int, Screen](4096, 1800)
        self._groups = TTLCache[tuple[int, int, str], Screen](4096, 900)

    def current(self, user_id: int) -> Screen | None:
        return self._private.get(user_id)

    def show(self, user_id: int, screen: Screen) -> Screen:
        self._private.set(user_id, screen)
        return screen

    def reset(self, user_id: int) -> None:
        self._private.pop(user_id)

    def group_button(self, chat_id: int, user_id: int, screen: Screen) -> str:
        self._groups.set((chat_id, user_id, screen.token), screen)
        return screen.token

    def group_action(
        self, chat_id: int, user_id: int, token: str, step: Step
    ) -> Screen | None:
        key = (chat_id, user_id, token)
        screen = self._groups.get(key)
        if screen and screen.accepts(token, step):
            self._groups.pop(key)
            return screen
        return None
