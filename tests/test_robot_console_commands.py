"""Focused coverage for the version-1 scoped Robot Console commands."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kryten.live_user_roster import LiveUserRoster
from kryten.robot_command_handler import RobotCommandHandler
from kryten.socket_io import SocketIO


def _config(channel: str, domain: str = "cytu.be"):
    return SimpleNamespace(cytube=SimpleNamespace(domain=domain, channel=channel))


def _handler(channel: str, roster: LiveUserRoster, *, sender=None, connected=True):
    return RobotCommandHandler(
        nats_client=AsyncMock(),
        logger=MagicMock(),
        config=_config(channel),
        connector=SimpleNamespace(is_connected=connected),
        sender=sender,
        live_user_roster=roster,
    )


def _message(request: dict) -> SimpleNamespace:
    return SimpleNamespace(data=json.dumps(request).encode(), reply="reply.subject")


def _published_reply(handler: RobotCommandHandler) -> dict:
    data = handler.nats.publish.await_args.args[1]
    return json.loads(data.decode())


async def _request(handler: RobotCommandHandler, request: dict) -> None:
    await handler._handle_command(_message(request))


@pytest.mark.asyncio
async def test_two_channel_robots_only_matching_scope_replies() -> None:
    alpha_roster = LiveUserRoster()
    beta_roster = LiveUserRoster()
    alpha_roster.apply_event("userlist", [{"name": "Alice", "rank": 3}])
    beta_roster.apply_event("userlist", [{"name": "Alice", "rank": 1}])
    alpha = _handler("alpha", alpha_roster)
    beta = _handler("beta", beta_roster)
    request = {
        "service": "robot",
        "command": "console.live_user",
        "domain": "cytu.be",
        "channel": "beta",
        "username": "alice",
    }

    await _request(alpha, request)
    await _request(beta, request)

    alpha.nats.publish.assert_not_awaited()
    assert _published_reply(beta) == {
        "service": "robot",
        "command": "console.live_user",
        "success": True,
        "domain": "cytu.be",
        "channel": "beta",
        "data": {"status": "online", "username": "Alice", "rank": 1},
    }


@pytest.mark.asyncio
async def test_live_user_tracks_rank_changes_and_removal() -> None:
    roster = LiveUserRoster()
    roster.apply_event("userlist", [{"name": "Alice", "rank": 3}])
    handler = _handler("alpha", roster)
    request = {
        "service": "robot",
        "command": "console.live_user",
        "domain": "cytu.be",
        "channel": "alpha",
        "username": "ALICE",
    }

    roster.apply_event("setUserRank", {"name": "Alice", "rank": 2})
    await _request(handler, request)
    assert _published_reply(handler)["data"] == {
        "status": "online",
        "username": "Alice",
        "rank": 2,
    }

    roster.apply_event("setUserRank", {"name": "Bo", "rank": 4})
    assert roster.ready
    bo = roster.lookup("bo")
    assert bo is not None and (bo.username, bo.rank) == ("Bo", 4)

    roster.apply_event("userLeave", {"name": "alice"})
    handler.nats.publish.reset_mock()
    await _request(handler, request)
    assert _published_reply(handler)["data"] == {"status": "offline"}


@pytest.mark.asyncio
async def test_live_user_fails_closed_until_fresh_full_roster() -> None:
    roster = LiveUserRoster()
    handler = _handler("alpha", roster)
    request = {
        "service": "robot",
        "command": "console.live_user",
        "domain": "cytu.be",
        "channel": "alpha",
        "username": "Alice",
    }

    roster.apply_event("addUser", {"name": "Alice", "rank": 3})
    await _request(handler, request)
    assert _published_reply(handler)["data"] == {"status": "unavailable"}

    roster.apply_event("userlist", [{"name": "Alice", "rank": 2}])
    roster.invalidate()
    roster.apply_event("addUser", {"name": "Alice", "rank": 5})
    handler.nats.publish.reset_mock()
    await _request(handler, request)
    assert _published_reply(handler)["data"] == {"status": "unavailable"}

    roster.apply_event("userlist", [{"name": "Alice", "rank": 4}])
    handler.nats.publish.reset_mock()
    await _request(handler, request)
    assert _published_reply(handler)["data"]["rank"] == 4


@pytest.mark.asyncio
async def test_malformed_matching_request_is_rejected_without_dispatch() -> None:
    roster = LiveUserRoster()
    sender = AsyncMock()
    handler = _handler("alpha", roster, sender=sender)

    await _request(
        handler,
        {
            "service": "robot",
            "command": "console.send_pm",
            "domain": "cytu.be",
            "channel": "alpha",
            "username": "Alice",
            "message": 123456,
        },
    )

    assert _published_reply(handler)["success"] is False
    sender.send_pm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dispatched", "connected", "expected"),
    [
        (True, True, "sent"),
        (False, True, "unavailable"),
        (True, False, "unavailable"),
    ],
)
async def test_scoped_pm_confirms_only_successful_socket_dispatch(
    dispatched: bool, connected: bool, expected: str
) -> None:
    secret = "123456"
    roster = LiveUserRoster()
    sender = AsyncMock()
    sender.send_pm.return_value = dispatched
    handler = _handler("alpha", roster, sender=sender, connected=connected)

    await _request(
        handler,
        {
            "service": "robot",
            "command": "console.send_pm",
            "domain": "cytu.be",
            "channel": "alpha",
            "username": "Alice",
            "message": secret,
        },
    )

    response = _published_reply(handler)
    assert response["data"] == {"status": expected}
    assert secret not in json.dumps(response)
    assert secret not in str(handler.logger.method_calls)
    if connected:
        sender.send_pm.assert_awaited_once_with("Alice", secret)
    else:
        sender.send_pm.assert_not_awaited()


@pytest.mark.asyncio
async def test_socket_transport_redacts_private_message_frame() -> None:
    secret = "654321"
    transport = SocketIO.__new__(SocketIO)
    transport._error = None
    transport.logger = MagicMock()
    transport.websocket = AsyncMock()

    await transport.emit("pm", {"to": "Alice", "msg": secret})

    transport.websocket.send.assert_awaited_once()
    assert secret not in str(transport.logger.debug.call_args_list)
