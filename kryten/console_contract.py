"""Version 1 request/reply shapes for the scoped Robot Console commands.

The NATS subject intentionally reuses the ecosystem-wide Robot command
subject.  Domain/channel identity is carried in the envelope so one Robot can
ignore a request scoped to another connection.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .subject_builder import build_command_subject

CONSOLE_PROTOCOL_VERSION = 1
ROBOT_CONSOLE_COMMAND_SUBJECT = build_command_subject("robot")


class _ConsoleContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ConsoleLiveUserRequest(_ConsoleContractModel):
    service: Literal["robot"]
    command: Literal["console.live_user"]
    domain: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    username: str = Field(min_length=1)


class ConsoleSendPmRequest(_ConsoleContractModel):
    service: Literal["robot"]
    command: Literal["console.send_pm"]
    domain: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    username: str = Field(min_length=1)
    message: str = Field(min_length=1)


class ConsoleLiveUserOnline(_ConsoleContractModel):
    status: Literal["online"]
    username: str = Field(min_length=1)
    rank: int = Field(ge=0)


class ConsoleLiveUserOffline(_ConsoleContractModel):
    status: Literal["offline"]


class ConsoleLiveUserUnavailable(_ConsoleContractModel):
    status: Literal["unavailable"]


class ConsoleLiveUserReply(_ConsoleContractModel):
    service: Literal["robot"]
    command: Literal["console.live_user"]
    success: Literal[True]
    domain: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    data: ConsoleLiveUserOnline | ConsoleLiveUserOffline | ConsoleLiveUserUnavailable


class ConsolePmSent(_ConsoleContractModel):
    status: Literal["sent"]


class ConsoleSendPmReply(_ConsoleContractModel):
    service: Literal["robot"]
    command: Literal["console.send_pm"]
    success: Literal[True]
    domain: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    data: ConsolePmSent | ConsoleLiveUserUnavailable


class ConsoleRobotErrorReply(_ConsoleContractModel):
    service: Literal["robot"]
    command: Literal["console.live_user", "console.send_pm"]
    success: Literal[False]
    domain: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    error: str = Field(min_length=1)
