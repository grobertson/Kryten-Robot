"""Fixtures that pin the version-1 Console request/reply boundary."""

import pytest
from pydantic import ValidationError

from kryten.console_contract import (
    ROBOT_CONSOLE_COMMAND_SUBJECT,
    ConsoleLiveUserReply,
    ConsoleLiveUserRequest,
    ConsoleSendPmReply,
    ConsoleSendPmRequest,
)
from kryten.subject_builder import build_command_subject


def test_console_uses_unified_robot_request_reply_subject() -> None:
    assert ROBOT_CONSOLE_COMMAND_SUBJECT == build_command_subject("robot")
    assert ROBOT_CONSOLE_COMMAND_SUBJECT == "kryten.robot.command"


def test_live_user_request_and_reply_fixture_shapes() -> None:
    request_fixture = {
        "service": "robot",
        "command": "console.live_user",
        "domain": "cytu.be",
        "channel": "fixture",
        "username": "Alice",
    }
    reply_fixture = {
        "service": "robot",
        "command": "console.live_user",
        "success": True,
        "domain": "cytu.be",
        "channel": "fixture",
        "data": {"status": "online", "username": "Alice", "rank": 3},
    }

    assert ConsoleLiveUserRequest.model_validate(request_fixture).model_dump() == request_fixture
    assert ConsoleLiveUserReply.model_validate(reply_fixture).model_dump() == reply_fixture

    with pytest.raises(ValidationError):
        ConsoleLiveUserReply.model_validate(
            {**reply_fixture, "data": {"status": "online", "username": "Alice", "rank": "3"}}
        )


def test_pm_request_and_sent_ack_fixture_shapes() -> None:
    request_fixture = {
        "service": "robot",
        "command": "console.send_pm",
        "domain": "cytu.be",
        "channel": "fixture",
        "username": "Alice",
        "message": "fixture message",
    }
    reply_fixture = {
        "service": "robot",
        "command": "console.send_pm",
        "success": True,
        "domain": "cytu.be",
        "channel": "fixture",
        "data": {"status": "sent"},
    }

    assert ConsoleSendPmRequest.model_validate(request_fixture).model_dump() == request_fixture
    assert ConsoleSendPmReply.model_validate(reply_fixture).model_dump() == reply_fixture
