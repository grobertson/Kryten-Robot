"""NATS command handler for kryten-robot service.

Handles system commands on the kryten.robot.command subject, including:
- system.ping - Service discovery and health check
- system.health - Detailed health status
- system.stats - Service statistics
"""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, cast

from nats.aio.msg import Msg
from nats.aio.subscription import Subscription
from pydantic import ValidationError

from .console_contract import (
    ROBOT_CONSOLE_COMMAND_SUBJECT,
    ConsoleLiveUserOffline,
    ConsoleLiveUserOnline,
    ConsoleLiveUserReply,
    ConsoleLiveUserRequest,
    ConsoleLiveUserUnavailable,
    ConsolePmSent,
    ConsoleRobotErrorReply,
    ConsoleSendPmReply,
    ConsoleSendPmRequest,
)
from .live_user_roster import LiveUserRoster
from .nats_client import NatsClient
from .subject_builder import build_subject


class RobotCommandHandler:
    """Handles system commands on kryten.robot.command subject."""

    def __init__(
        self,
        nats_client: NatsClient,
        logger: logging.Logger,
        version: str = "unknown",
        config: Any = None,
        connector: Any = None,
        publisher: Any = None,
        cmd_subscriber: Any = None,
        sender: Any = None,
        live_user_roster: LiveUserRoster | None = None,
    ):
        """Initialize robot command handler.

        Args:
            nats_client: NatsClient instance for NATS operations
            logger: Logger instance
            version: Service version string
            config: KrytenConfig for accessing health port etc
            connector: CytubeConnector for connection status
            publisher: EventPublisher for stats
            cmd_subscriber: CommandSubscriber for stats
            sender: CytubeEventSender for sending messages
            live_user_roster: Fresh, connection-scoped CyTube roster
        """
        self.nats = nats_client
        self.logger = logger
        self.version = version
        self.config = config
        self.connector = connector
        self.publisher = publisher
        self.cmd_subscriber = cmd_subscriber
        self.sender = sender
        self.live_user_roster = live_user_roster

        self._subscription: Subscription | None = None
        self._commands_processed = 0

    async def start(self) -> None:
        """Subscribe to command subject."""
        # New style subject: kryten.robot.command
        subject = ROBOT_CONSOLE_COMMAND_SUBJECT
        self._subscription = await self.nats.subscribe_request_reply(subject, self._handle_command)
        self.logger.info(f"Robot command handler subscribed to {subject}")

    async def stop(self) -> None:
        """Unsubscribe from command subject."""
        if self._subscription:
            await self.nats.unsubscribe(self._subscription)
            self._subscription = None
        self.logger.info("Robot command handler stopped")

    async def _await_cytube_event(
        self,
        event_name: str,
        sender_coro,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Send a request to CyTube and await the async event response.

        Subscribes to the NATS subject for the expected response event,
        sends the request via the sender coroutine, then awaits the response
        with a timeout.

        Args:
            event_name: CyTube event name expected in response (e.g. "banlist")
            sender_coro: Awaitable that triggers the CyTube request
            timeout: Seconds to wait for the response event

        Returns:
            Parsed event payload dict

        Raises:
            TimeoutError: If CyTube does not respond within timeout
            RuntimeError: If NATS connection is unavailable
        """
        if not self.nats._nc:
            raise RuntimeError("NATS connection unavailable")

        channel = self.config.cytube.channel if self.config else "lounge"
        domain = self.config.cytube.domain if self.config else "cytu.be"
        subject = build_subject(domain, channel, event_name)

        # Subscribe without callback to use next_msg() pattern
        sub = await self.nats._nc.subscribe(subject)
        try:
            # Send the request to CyTube
            success = await sender_coro
            if not success:
                raise RuntimeError(f"Failed to send {event_name} request to CyTube")

            # Await the response event
            msg = await sub.next_msg(timeout=timeout)
            return cast(dict[str, Any], json.loads(msg.data.decode()))
        except TimeoutError:
            raise TimeoutError(
                f"CyTube did not respond with '{event_name}' within {timeout}s"
            ) from None
        finally:
            await sub.unsubscribe()

    async def _handle_command(self, msg) -> None:
        """Handle incoming command messages.

        Args:
            msg: NATS message with .data and .reply
        """
        self._commands_processed += 1

        try:
            request = json.loads(msg.data.decode())
            command = request.get("command", "")
            meta = request.get("meta", {})

            if not command:
                await self._send_response(
                    msg.reply,
                    {
                        "service": "robot",
                        "success": False,
                        "error": "Missing 'command' field",
                    },
                )
                return

            if command in ("console.live_user", "console.send_pm"):
                await self._handle_console_command(msg, request)
                return

            # Log every received command at INFO so it's visible in production logs.
            meta_channel = meta.get("channel", "?")
            meta_domain = meta.get("domain", "?")
            meta_source = meta.get("source", "?")
            self.logger.info(
                f"Received command '{command}' from {meta_source} "
                f"(target: {meta_domain}/{meta_channel})"
            )

            # Channel/domain routing guard: if the command carries a meta channel/domain
            # and it doesn't match this robot's configured channel/domain, ignore it.
            # This prevents a robot for channel-A from executing commands sent for channel-B
            # when multiple robot instances share the same NATS server.
            if self.config:
                my_domain = self.config.cytube.domain
                my_channel = self.config.cytube.channel
                # Only filter if the sender supplied both meta fields.
                if meta_channel != "?" and meta_domain != "?":
                    if meta_domain != my_domain or meta_channel.lower() != my_channel.lower():
                        self.logger.debug(
                            f"Ignoring command '{command}': intended for "
                            f"{meta_domain}/{meta_channel}, I am {my_domain}/{my_channel}"
                        )
                        return

            # Check service routing
            service = request.get("service")
            if service and service not in ("robot", "system"):
                await self._send_response(
                    msg.reply,
                    {
                        "service": "robot",
                        "success": False,
                        "error": f"Command intended for '{service}', not 'robot'",
                    },
                )
                return

            # Dispatch command
            handlers = {
                "system.ping": self._handle_ping,
                "system.health": self._handle_health,
                "system.stats": self._handle_stats,
                "playlist.move": self._handle_playlist_move,
                "playlist.queue": self._handle_playlist_queue,
                "playlist.delete": self._handle_playlist_delete,
                # Robot control commands
                "restart": self._handle_restart,
                "halt": self._handle_halt,
                "reconnect": self._handle_reconnect,
                "say": self._handle_say,
                "pm": self._handle_pm,
                "mute": self._handle_mute,
                "smute": self._handle_smute,
                "kick": self._handle_kick,
                "ban": self._handle_ban,
                "unkick": self._handle_unkick,  # Note: Cytube doesn't have unkick, but unban.
                # Playlist commands
                "addvideo": self._handle_add_video,
                "rmvideo": self._handle_delete_video,
                "mvvideo": self._handle_move_video,
                "jump": self._handle_jump,
                "clear": self._handle_clear,
                "shuffle": self._handle_shuffle,
                "settemp": self._handle_set_temp,
                "pause": self._handle_pause,
                "play": self._handle_play,
                "seek": self._handle_seek,
                "voteskip": self._handle_voteskip,
                "assignLeader": self._handle_assign_leader,
                "playNext": self._handle_play_next,
                # Phase 2: Admin commands (rank 3+)
                "setMotd": self._handle_set_motd,
                "set_motd": self._handle_set_motd,
                "setChannelCSS": self._handle_set_channel_css,
                "set_channel_css": self._handle_set_channel_css,
                "setChannelJS": self._handle_set_channel_js,
                "set_channel_js": self._handle_set_channel_js,
                "setOptions": self._handle_set_options,
                "set_options": self._handle_set_options,
                "setPermissions": self._handle_set_permissions,
                "set_permissions": self._handle_set_permissions,
                "updateEmote": self._handle_update_emote,
                "update_emote": self._handle_update_emote,
                "removeEmote": self._handle_remove_emote,
                "remove_emote": self._handle_remove_emote,
                "setEmotes": self._handle_set_emotes,
                "set_emotes": self._handle_set_emotes,
                "addFilter": self._handle_add_filter,
                "add_filter": self._handle_add_filter,
                "updateFilter": self._handle_update_filter,
                "update_filter": self._handle_update_filter,
                "removeFilter": self._handle_remove_filter,
                "remove_filter": self._handle_remove_filter,
                # Phase 3: Advanced admin commands
                "newPoll": self._handle_new_poll,
                "new_poll": self._handle_new_poll,
                "vote": self._handle_vote,
                "closePoll": self._handle_close_poll,
                "close_poll": self._handle_close_poll,
                "setChannelRank": self._handle_set_channel_rank,
                "set_channel_rank": self._handle_set_channel_rank,
                "requestChannelRanks": self._handle_request_channel_ranks,
                "request_channel_ranks": self._handle_request_channel_ranks,
                "requestBanlist": self._handle_request_banlist,
                "request_banlist": self._handle_request_banlist,
                "unban": self._handle_unban,
                "readChanLog": self._handle_read_chan_log,
                "read_chan_log": self._handle_read_chan_log,
                "searchLibrary": self._handle_search_library,
                "search_library": self._handle_search_library,
                "deleteFromLibrary": self._handle_delete_from_library,
                "delete_from_library": self._handle_delete_from_library,
            }

            handler = handlers.get(command)
            if not handler:
                self.logger.warning(f"Unknown command ignored: '{command}'")
                return

            # Extract arguments from request for standard format handlers
            # Some existing handlers might expect the full request, so we check
            args = request.get("args", {})
            if command.startswith("system.") or command.startswith("playlist."):
                result = await handler(request)
            else:
                result = await handler(args)

            success = result.get("success", True) if isinstance(result, dict) else True
            if success:
                self.logger.info(f"Command '{command}' executed successfully")
            else:
                self.logger.warning(
                    f"Command '{command}' execution failed: {result.get('error', 'unknown')}"
                )

            await self._send_response(
                msg.reply,
                {
                    "service": "robot",
                    "command": command,
                    "success": True,
                    "data": result,
                },
            )

        except json.JSONDecodeError as e:
            self.logger.error(f"Invalid JSON in command: {e}")
            await self._send_response(
                msg.reply,
                {
                    "service": "robot",
                    "success": False,
                    "error": f"Invalid JSON: {e}",
                },
            )
        except Exception as e:
            self.logger.error(f"Error handling command: {e}", exc_info=True)
            await self._send_response(
                msg.reply,
                {
                    "service": "robot",
                    "success": False,
                    "error": str(e),
                },
            )

    async def _handle_restart(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle restart command."""
        self.logger.info("Restart command received")
        # In a real service, this might trigger a graceful shutdown/restart
        # For now, we'll just log it and potentially trigger a reconnect
        if self.connector:
            await self.connector.disconnect()
            # The watchdog or main loop should handle reconnection
        return {"message": "Restarting connection"}

    async def _handle_halt(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle halt command."""
        self.logger.info("Halt command received")
        if self.connector:
            await self.connector.disconnect()
        return {"message": "Halting connection"}

    async def _handle_reconnect(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle reconnect command."""
        self.logger.info("Reconnect command received")
        if self.connector:
            await self.connector.disconnect()
            # Watchdog will pick it up
        return {"message": "Reconnecting"}

    async def _handle_say(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle say command."""
        message = args.get("message") or args.get("msg")
        if not message:
            raise ValueError("Missing message")

        if self.sender:
            await self.sender.send_chat(message)
            return {"success": True}

        if self.connector:
            # Fallback if sender not provided but connector is (though connector doesn't have send_chat directly usually)
            # Keeping for compatibility if connector was patched, but preferably use sender
            try:
                await self.connector.send_chat(message)
                return {"success": True}
            except AttributeError:
                pass

        raise RuntimeError("Not connected or sender not available")

    async def _handle_pm(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle PM command."""
        username = args.get("username") or args.get("to")
        message = args.get("message") or args.get("msg")

        if not username or not message:
            raise ValueError("Missing username or message")

        if self.sender:
            await self.sender.send_pm(username, message)
            return {"success": True}

        if self.connector:
            # Fallback/Legacy check
            try:
                await self.connector.send_pm(username, message)
                return {"success": True}
            except AttributeError:
                pass

        raise RuntimeError("Not connected or sender not available")

    async def _handle_console_command(self, msg: Msg, request: dict[str, Any]) -> None:
        """Handle a strictly scoped Console command without disclosing payloads."""

        domain = request.get("domain")
        channel = request.get("channel")
        if not isinstance(domain, str) or not isinstance(channel, str):
            self.logger.warning("Rejected Console command with an invalid scope")
            return

        configured_domain, configured_channel = self._console_scope()
        if domain != configured_domain or channel != configured_channel:
            self.logger.debug("Ignored Console command for a different channel")
            return

        command = request.get("command")
        try:
            if command == "console.live_user":
                parsed_live = ConsoleLiveUserRequest.model_validate(request)
                live_response = ConsoleLiveUserReply(
                    service="robot",
                    command="console.live_user",
                    success=True,
                    domain=parsed_live.domain,
                    channel=parsed_live.channel,
                    data=self._live_user_result(parsed_live.username),
                )
                await self._send_response(msg.reply, live_response.model_dump())
                return

            if command == "console.send_pm":
                parsed_pm = ConsoleSendPmRequest.model_validate(request)
                dispatch_result = await self._console_pm_result(
                    parsed_pm.username, parsed_pm.message
                )
                pm_response = ConsoleSendPmReply(
                    service="robot",
                    command="console.send_pm",
                    success=True,
                    domain=parsed_pm.domain,
                    channel=parsed_pm.channel,
                    data=dispatch_result,
                )
                await self._send_response(msg.reply, pm_response.model_dump())
                return
        except ValidationError:
            self.logger.warning("Rejected malformed scoped Console command")

        if command in ("console.live_user", "console.send_pm"):
            error = ConsoleRobotErrorReply(
                service="robot",
                command=command,
                success=False,
                domain=domain,
                channel=channel,
                error="Invalid Console command",
            )
            await self._send_response(msg.reply, error.model_dump())

    def _console_scope(self) -> tuple[str | None, str | None]:
        """Return this Robot's exact configured CyTube identity."""

        if not self.config:
            return None, None
        return self.config.cytube.domain, self.config.cytube.channel

    def _live_user_result(
        self, username: str
    ) -> ConsoleLiveUserOnline | ConsoleLiveUserOffline | ConsoleLiveUserUnavailable:
        """Return an authorization-safe result from the fresh live roster."""

        if (
            not self.connector
            or not self.connector.is_connected
            or not self.live_user_roster
            or not self.live_user_roster.ready
        ):
            return ConsoleLiveUserUnavailable(status="unavailable")

        user = self.live_user_roster.lookup(username)
        if user is None:
            return ConsoleLiveUserOffline(status="offline")
        return ConsoleLiveUserOnline(status="online", username=user.username, rank=user.rank)

    async def _console_pm_result(
        self, username: str, message: str
    ) -> ConsolePmSent | ConsoleLiveUserUnavailable:
        """Confirm only successful completion of the CyTube socket emit."""

        if not self.connector or not self.connector.is_connected or not self.sender:
            return ConsoleLiveUserUnavailable(status="unavailable")

        try:
            dispatched = await self.sender.send_pm(username, message)
        except Exception:
            # The message can be an OTP; never include exception/payload data in
            # diagnostics for this path.
            self.logger.error("Failed to dispatch scoped CyTube private message")
            return ConsoleLiveUserUnavailable(status="unavailable")

        if dispatched is True:
            return ConsolePmSent(status="sent")
        return ConsoleLiveUserUnavailable(status="unavailable")

    async def _handle_mute(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle mute command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        username = args.get("username") or args.get("name")
        if not username:
            raise ValueError("Missing username")

        success = await self.sender.mute_user(username)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to mute user"}

    async def _handle_smute(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle shadow mute command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        username = args.get("username") or args.get("name")
        if not username:
            raise ValueError("Missing username")

        success = await self.sender.shadow_mute_user(username)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to shadow mute user"}

    async def _handle_kick(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle kick command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        username = args.get("username") or args.get("name")
        reason = args.get("reason", "")
        if not username:
            raise ValueError("Missing username")

        success = await self.sender.kick_user(username, reason)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to kick user"}

    async def _handle_ban(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle ban command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        username = args.get("username") or args.get("name")
        reason = args.get("reason", "")
        if not username:
            raise ValueError("Missing username")

        success = await self.sender.ban_user(username, reason)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to ban user"}

    async def _handle_unkick(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle unkick/unban command."""
        return {"error": "Not implemented in handler yet"}

    async def _handle_add_video(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle add video command. Returns UID of newly added item."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")
        if not self.connector:
            raise RuntimeError("CytubeConnector not available")

        requested_id = args.get("id") or args.get("url")

        loop = asyncio.get_running_loop()
        # Resolves to {"uid": int|None} on success or {"error": str, "detail": dict} on queueFail
        result_future: asyncio.Future[dict[str, Any]] = loop.create_future()

        def _on_queue_event(event_name: str, payload: dict) -> None:
            # Called synchronously from _fire_callbacks while the event loop is running.
            # Resolve only the FIRST matching event; ignore subsequent ones.
            if result_future.done():
                return
            item = payload.get("item", {})
            uid = item.get("uid")
            result_future.set_result({"uid": int(uid) if uid is not None else None})

        def _on_queue_fail(event_name: str, payload: dict) -> None:
            if result_future.done():
                return
            # CyTube sends {msg, link, id}. Only resolve on the failure for the
            # item we just requested (when an id is available to compare).
            fail_id = payload.get("id") or payload.get("link")
            if requested_id and fail_id and fail_id != requested_id:
                return
            result_future.set_result(
                {"error": payload.get("msg", "Queue failed"), "detail": payload}
            )

        self.connector.on_event("queue", _on_queue_event)
        self.connector.on_event("queueFail", _on_queue_fail)
        try:
            success = await self.sender.add_video(
                url=args.get("url"),
                media_type=args.get("type"),
                media_id=args.get("id"),
                position=args.get("pos", "end"),
                temp=args.get("temp", True),
            )

            if not success:
                return {"success": False, "error": "Failed to add video"}

            try:
                outcome = await asyncio.wait_for(result_future, timeout=8.0)
            except TimeoutError:
                self.logger.warning("Timed out waiting for CyTube queue confirmation")
                return {"success": True, "uid": None}

        finally:
            self.connector.off_event("queue", _on_queue_event)
            self.connector.off_event("queueFail", _on_queue_fail)

        if "error" in outcome:
            return {
                "success": False,
                "error": outcome["error"],
                "queue_fail": outcome.get("detail", {}),
            }
        return {"success": True, "uid": outcome.get("uid")}

    async def _handle_delete_video(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle delete video command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        uid = args.get("uid")
        if uid is None:
            raise ValueError("Missing uid")

        success = await self.sender.delete_video(uid)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to delete video"}

    async def _handle_move_video(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle move video command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        # client.py sends: from, after
        uid = args.get("from")
        after = args.get("after")

        if uid is None or after is None:
            raise ValueError("Missing 'from' or 'after'")

        success = await self.sender.move_video(uid, after)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to move video"}

    async def _handle_jump(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle jump to video command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        uid = args.get("uid")
        if uid is None:
            raise ValueError("Missing uid")

        success = await self.sender.jump_to(uid)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to jump to video"}

    async def _handle_clear(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle clear playlist command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        success = await self.sender.clear_playlist()
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to clear playlist"}

    async def _handle_shuffle(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle shuffle playlist command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        success = await self.sender.shuffle_playlist()
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to shuffle playlist"}

    async def _handle_set_temp(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle set temporary command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        uid = args.get("uid")
        temp = args.get("temp")

        if uid is None or temp is None:
            raise ValueError("Missing uid or temp")

        success = await self.sender.set_temp(uid, temp)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to set temp"}

    async def _handle_pause(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle pause command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        success = await self.sender.pause()
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to pause"}

    async def _handle_play(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle play command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        success = await self.sender.play()
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to play"}

    async def _handle_seek(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle seek command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        time_val = args.get("time")
        if time_val is None:
            raise ValueError("Missing time")

        success = await self.sender.seek_to(time_val)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to seek"}

    async def _handle_voteskip(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle voteskip command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        success = await self.sender.voteskip()
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to voteskip"}

    async def _handle_assign_leader(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle assign leader command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        name = args.get("name", "")
        success = await self.sender.assign_leader(name)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to assign leader"}

    # --- Phase 2: Admin commands (rank 3+) ---

    async def _handle_play_next(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle play next command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        success = await self.sender.play_next()
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to play next"}

    async def _handle_set_motd(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle set MOTD command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        motd = args.get("motd", "")
        success = await self.sender.set_motd(motd)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to set MOTD"}

    async def _handle_set_channel_css(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle set channel CSS command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        css = args.get("css", "")
        success = await self.sender.set_channel_css(css)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to set channel CSS"}

    async def _handle_set_channel_js(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle set channel JS command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        js = args.get("js", "")
        success = await self.sender.set_channel_js(js)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to set channel JS"}

    async def _handle_set_options(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle set channel options command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        options = args.get("options", {})
        if not options:
            raise ValueError("Missing options")

        success = await self.sender.set_options(options)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to set options"}

    async def _handle_set_permissions(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle set channel permissions command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        permissions = args.get("permissions", {})
        if not permissions:
            raise ValueError("Missing permissions")

        success = await self.sender.set_permissions(permissions)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to set permissions"}

    async def _handle_update_emote(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle update emote command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        name = args.get("name")
        image = args.get("image")

        if not name or not image:
            raise ValueError("Missing name or image")

        success = await self.sender.update_emote(name, image)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to update emote"}

    async def _handle_remove_emote(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle remove emote command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        name = args.get("name")
        if not name:
            raise ValueError("Missing name")

        success = await self.sender.remove_emote(name)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to remove emote"}

    async def _handle_set_emotes(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle bulk set-emotes command (replaces the whole list in one shot)."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        emotes = args.get("emotes")
        if not emotes:
            raise ValueError("Missing emotes")

        success = await self.sender.set_emotes(emotes)
        if success:
            return {"success": True, "count": len(emotes)}
        return {"success": False, "error": "Failed to set emotes"}

    async def _handle_add_filter(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle add filter command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        name = args.get("name")
        source = args.get("source")
        flags = args.get("flags", "gi")
        replace = args.get("replace", "")
        filterlinks = args.get("filterlinks", False)
        active = args.get("active", True)

        if not name or not source:
            raise ValueError("Missing name or source")

        success = await self.sender.add_filter(name, source, flags, replace, filterlinks, active)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to add filter"}

    async def _handle_update_filter(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle update filter command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        name = args.get("name")
        source = args.get("source")
        flags = args.get("flags", "gi")
        replace = args.get("replace", "")
        filterlinks = args.get("filterlinks", False)
        active = args.get("active", True)

        if not name or not source:
            raise ValueError("Missing name or source")

        success = await self.sender.update_filter(name, source, flags, replace, filterlinks, active)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to update filter"}

    async def _handle_remove_filter(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle remove filter command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        name = args.get("name")
        if not name:
            raise ValueError("Missing name")

        success = await self.sender.remove_filter(name)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to remove filter"}

    # --- Phase 3: Advanced admin commands ---

    async def _handle_new_poll(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle new poll command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        title = args.get("title")
        options = args.get("options", [])
        obscured = args.get("obscured", False)
        timeout = args.get("timeout", 0)

        if not title or not options:
            raise ValueError("Missing title or options")

        success = await self.sender.new_poll(title, options, obscured, timeout)
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to create poll"}

    async def _handle_vote(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle vote command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        option = args.get("option")
        if option is None:
            raise ValueError("Missing option")

        success = await self.sender.vote(int(option))
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to vote"}

    async def _handle_close_poll(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle close poll command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        success = await self.sender.close_poll()
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to close poll"}

    async def _handle_set_channel_rank(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle set channel rank command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        username = args.get("username") or args.get("name")
        rank = args.get("rank")

        if not username or rank is None:
            raise ValueError("Missing username or rank")

        success = await self.sender.set_channel_rank(username, int(rank))
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to set channel rank"}

    async def _handle_request_channel_ranks(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle request channel ranks command.

        Sends requestChannelRanks to CyTube and awaits the channelRanks event.
        """
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        data = await self._await_cytube_event(
            "channelRanks",
            self.sender.request_channel_ranks(),
            timeout=5.0,
        )
        return {"ranks": data}

    async def _handle_request_banlist(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle request banlist command.

        Sends requestBanlist to CyTube and awaits the banlist event.
        """
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        data = await self._await_cytube_event(
            "banlist",
            self.sender.request_banlist(),
            timeout=5.0,
        )
        return {"banlist": data}

    async def _handle_unban(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle unban command.

        CyTube's "unban" frame requires both the numeric ban ``id`` and the
        banned ``name``. Callers (e.g. kryten-moderator) generally only know the
        username, so when no explicit ``ban_id`` is supplied we fetch the
        channel banlist and resolve the id(s) by name before unbanning.
        """
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        username = args.get("username") or args.get("name")
        ban_id = args.get("ban_id") or args.get("id")

        # Explicit id + name path (id and name both known).
        if ban_id is not None and username:
            success = await self.sender.unban(int(ban_id), username)
            if success:
                return {"success": True}
            return {"success": False, "error": "Failed to unban"}

        if not username:
            raise ValueError("Missing username or ban_id")

        # Resolve ban id(s) by name from the current banlist.
        banlist_event = await self._await_cytube_event(
            "banlist",
            self.sender.request_banlist(),
            timeout=5.0,
        )
        entries = (
            banlist_event.get("payload", banlist_event)
            if isinstance(banlist_event, dict)
            else banlist_event
        )
        if not isinstance(entries, list):
            entries = []

        target = username.lower()
        matches = [
            b for b in entries if isinstance(b, dict) and str(b.get("name", "")).lower() == target
        ]
        if not matches:
            return {"success": False, "error": f"No active ban for '{username}'"}

        removed = 0
        for entry in matches:
            entry_id = entry.get("id")
            if entry_id is None:
                continue
            if await self.sender.unban(int(entry_id), entry.get("name", username)):
                removed += 1

        if removed:
            return {"success": True, "removed": removed}
        return {"success": False, "error": "Failed to unban"}

    async def _handle_read_chan_log(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle read channel log command.

        Sends readChanLog to CyTube and awaits the readChanLog event.
        """
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        count = args.get("count", 100)
        data = await self._await_cytube_event(
            "readChanLog",
            self.sender.read_chan_log(int(count)),
            timeout=5.0,
        )
        return {"log": data}

    async def _handle_search_library(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle search library command.

        Sends searchMedia to CyTube and awaits the searchResults event.
        """
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        query = args.get("query")
        source = args.get("source", "library")

        if not query:
            raise ValueError("Missing query")

        data = await self._await_cytube_event(
            "searchResults",
            self.sender.search_library(query, source),
            timeout=5.0,
        )
        return {"results": data}

    async def _handle_delete_from_library(self, args: dict[str, Any]) -> dict[str, Any]:
        """Handle delete from library command."""
        if not self.sender:
            raise RuntimeError("CytubeEventSender not available")

        media_id = args.get("media_id") or args.get("id")
        if not media_id:
            raise ValueError("Missing media_id")

        success = await self.sender.delete_from_library(str(media_id))
        if success:
            return {"success": True}
        return {"success": False, "error": "Failed to delete from library"}

    async def _send_response(self, reply_to: str | None, response: dict) -> None:
        """Send response to reply subject.

        Args:
            reply_to: Reply subject
            response: Response dict to send
        """
        if reply_to:
            try:
                data = json.dumps(response).encode()
                await self.nats.publish(reply_to, data)
            except Exception as e:
                self.logger.error(f"Failed to send response: {e}")

    async def _handle_ping(self, request: dict) -> dict:
        """Handle system.ping - Simple liveness check with metadata."""
        uptime_seconds = self._get_nats_uptime()

        result = {
            "pong": True,
            "service": "robot",
            "version": self.version,
            "uptime_seconds": uptime_seconds,
            "timestamp": datetime.now(UTC).isoformat(),
        }

        # Add metrics endpoint if health is enabled
        if self.config and self.config.health.enabled:
            result["metrics_endpoint"] = (
                f"http://{self.config.health.host}:{self.config.health.port}/health"
            )

        # Add CyTube connection info
        if self.connector:
            result["cytube_connected"] = self.connector.is_connected
            if self.connector.is_connected:
                result["channel"] = self.config.cytube.channel if self.config else "unknown"
                result["domain"] = self.config.cytube.domain if self.config else "unknown"

        return result

    async def _handle_health(self, request: dict) -> dict:
        """Handle system.health - Detailed health status."""
        uptime_seconds = self._get_nats_uptime()

        health = {
            "service": "robot",
            "status": "healthy",
            "version": self.version,
            "uptime_seconds": uptime_seconds,
        }

        # NATS status
        health["nats_connected"] = self.nats.is_connected
        health["nats_reconnect_count"] = self.nats.reconnect_count

        # CyTube status
        if self.connector:
            health["cytube_connected"] = self.connector.is_connected
            if self.config:
                health["channel"] = self.config.cytube.channel
                health["domain"] = self.config.cytube.domain

        # Metrics endpoint
        if self.config and self.config.health.enabled:
            health["metrics_endpoint"] = (
                f"http://{self.config.health.host}:{self.config.health.port}/health"
            )

        return health

    async def _handle_playlist_move(self, request: dict) -> dict:
        """Handle playlist.move command.

        Payload should contain:
        - from_uid: UID of item to move
        - after_uid: UID of item to place after (or "prepend"/"append")
        """
        payload = request.get("payload", {})
        from_uid = payload.get("from_uid")
        after_uid = payload.get("after_uid")

        if not from_uid or not after_uid:
            raise ValueError("Missing from_uid or after_uid in payload")

        if not self.connector or not self.connector.is_connected:
            raise RuntimeError("CytubeConnector not connected")

        # CyTube expects: { "from": uid, "after": uid }
        await self.connector.emit("moveVideo", {"from": from_uid, "after": after_uid})

        self.logger.info(f"Sent moveVideo command: {from_uid} after {after_uid}")
        return {"status": "sent", "from_uid": from_uid, "after_uid": after_uid}

    async def _handle_playlist_queue(self, request: dict) -> dict:
        """Handle playlist.queue command (add item)."""
        payload = request.get("payload", {})
        item = payload.get("item")

        if not item:
            raise ValueError("Missing item in payload")

        if not self.connector or not self.connector.is_connected:
            raise RuntimeError("CytubeConnector not connected")

        await self.connector.emit("queue", {"media": item})
        return {"status": "sent", "title": item.get("title", "unknown")}

    async def _handle_playlist_delete(self, request: dict) -> dict:
        """Handle playlist.delete command."""
        payload = request.get("payload", {})
        uid = payload.get("uid")

        if not uid:
            raise ValueError("Missing uid in payload")

        if not self.connector or not self.connector.is_connected:
            raise RuntimeError("CytubeConnector not connected")

        await self.connector.emit("delete", {"uid": uid})
        return {"status": "sent", "uid": uid}

    async def _handle_stats(self, request: dict) -> dict:
        """Handle system.stats - Service statistics."""
        uptime_seconds = self._get_nats_uptime()

        stats = {
            "service": "robot",
            "version": self.version,
            "uptime_seconds": uptime_seconds,
            "commands_processed": self._commands_processed,
        }

        # NATS stats
        nats_stats = self.nats.stats
        stats["messages_published"] = nats_stats.get("messages_published", 0)
        stats["bytes_sent"] = nats_stats.get("bytes_sent", 0)
        stats["nats_errors"] = nats_stats.get("errors", 0)

        # Event publisher stats
        if self.publisher:
            stats["events_published"] = getattr(self.publisher, "_event_count", 0)

        # Command subscriber stats
        if self.cmd_subscriber:
            cmd_stats = self.cmd_subscriber.stats
            stats["cytube_commands_processed"] = cmd_stats.get("commands_processed", 0)
            stats["cytube_commands_succeeded"] = cmd_stats.get("commands_succeeded", 0)
            stats["cytube_commands_failed"] = cmd_stats.get("commands_failed", 0)

        return stats

    def _get_nats_uptime(self) -> float:
        """Get NATS connection uptime in seconds."""
        if self.nats.connected_since:
            return time.time() - self.nats.connected_since
        return 0.0
