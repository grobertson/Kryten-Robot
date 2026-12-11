"""Fresh in-memory CyTube roster used by scoped Robot commands.

This state is deliberately separate from the persisted userlist KV.  A live
authorization lookup must never fall back to state from an earlier connection.
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class LiveUser:
    """Canonical identity and rank from the current CyTube roster."""

    username: str
    rank: int


class LiveUserRoster:
    """Track only the current connection's authoritative CyTube userlist."""

    _USER_EVENTS = frozenset({"userlist", "addUser", "userLeave", "setUserRank"})

    def __init__(self) -> None:
        self._ready = False
        self._users: dict[str, LiveUser] = {}

    @property
    def ready(self) -> bool:
        """Return whether the current connection has a complete initial roster."""

        return self._ready

    def invalidate(self) -> None:
        """Fail closed until a fresh full userlist arrives."""

        self._ready = False
        self._users.clear()

    def apply_event(self, event_name: str, payload: Any) -> None:
        """Apply one CyTube roster event or invalidate on an incomplete update."""

        if event_name == "userlist":
            self._replace_userlist(payload)
            return

        if event_name not in self._USER_EVENTS:
            return

        # Delta events cannot establish a complete roster. Ignore them until the
        # connection has delivered its initial full userlist.
        if not self._ready:
            return

        if event_name == "addUser":
            user = self._parse_user(payload)
            if user is None:
                self.invalidate()
                return
            self._users[user.username.casefold()] = user
            return

        if event_name == "userLeave":
            username = self._parse_username(payload)
            if username is None:
                self.invalidate()
                return
            self._users.pop(username.casefold(), None)
            return

        if event_name == "setUserRank":
            username = self._parse_username(payload)
            rank = self._parse_rank(payload)
            if username is None or rank is None:
                self.invalidate()
                return
            existing = self._users.get(username.casefold())
            if existing is None:
                # CyTube provides a current authoritative name and numeric rank.
                # Repair a missed join delta instead of stranding the whole roster
                # unavailable until another reconnect-only full userlist arrives.
                self._users[username.casefold()] = LiveUser(username, rank)
                return
            self._users[username.casefold()] = LiveUser(existing.username, rank)

    def lookup(self, username: str) -> LiveUser | None:
        """Return a canonical live user, case-insensitively, when ready."""

        if not self._ready:
            return None
        return self._users.get(username.casefold())

    def _replace_userlist(self, payload: Any) -> None:
        if not isinstance(payload, list):
            self.invalidate()
            return

        users: dict[str, LiveUser] = {}
        for raw_user in payload:
            user = self._parse_user(raw_user)
            if user is None:
                self.invalidate()
                return
            users[user.username.casefold()] = user

        self._users = users
        self._ready = True

    @staticmethod
    def _parse_username(payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return None
        username = payload.get("name")
        if not isinstance(username, str) or not username:
            return None
        return username

    @classmethod
    def _parse_rank(cls, payload: Any) -> int | None:
        if not isinstance(payload, dict):
            return None
        rank = payload.get("rank")
        if not isinstance(rank, int) or isinstance(rank, bool) or rank < 0:
            return None
        return rank

    @classmethod
    def _parse_user(cls, payload: Any) -> LiveUser | None:
        username = cls._parse_username(payload)
        rank = cls._parse_rank(payload)
        if username is None or rank is None:
            return None
        return LiveUser(username=username, rank=rank)
