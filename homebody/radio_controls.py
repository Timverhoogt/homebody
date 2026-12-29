"""Paired station and movement controls. Neither grants a motor lease."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from .config import AppConfig, config_transaction, merge_config, save_config

_LOGGER = logging.getLogger("homebody.runtime")


class RadioControlsMixin:
    def _radio_can_move(self, config: AppConfig) -> bool:
        # Also called from the SDK callback under the playback lock. Read flags only:
        # no config I/O, no power transition and no lock inversion on audio threads.
        return bool(
            config.radio_output == "reachy" and self.control_ready
            and not self.stop_event.is_set() and not self._privacy_requested.is_set()
            and self._power_mode == "awake" and self._motors_enabled is True and not self._head_safely_folded
            and self._capability_profile == "conversation" and not self._kids_active and not self._kids_locked
            and config.motion_enabled and config.robot_tools_enabled
            and self._motion is not None and self._motion.enabled
        )

    def _apply_radio_motion(self, player, config: AppConfig) -> None:
        # Caller holds Everyday ownership. A voice turn restores normal speech
        # movement in speaking(); a paused radio must never override that turn.
        if player.external or self._motion is None or self._radio_voice_active:
            return

        generation = self._conversation_stop_generation

        def current() -> bool:
            return bool(
                self._conversation_stop_generation == generation and self._radio is player
                and not self._radio_voice_active and not player.cancelled.is_set()
                and not player.error and self._radio_dance != "still" and self._radio_can_move(config)
            )

        mode = self._radio_dance if self._radio_can_move(config) else "still"
        self._motion.set_radio_motion(mode, current)

    def revoke_radio_motion(self) -> None:
        """Retire the current tap without affecting the speaker or a voice owner."""
        with self._everyday_lock:
            try:
                if (self._radio_dance != "still" and not self._radio_voice_active
                        and self._motion is not None and self._current_radio() is not None):
                    # The callback still checks power, Stop and ownership for the final zero.
                    self._motion.set_radio_motion("still")
            finally:
                self._radio_dance = "still"

    def _require_radio_access(self) -> None:
        self._require_speaker_access(agent=True)
        if self._capability_profile != "conversation":
            raise RuntimeError("Radio controls are only available in Everyday")

    def _current_radio(self):
        player = self._radio
        if player is None or player.cancelled.is_set() or player.error or not player.thread.is_alive():
            return None
        return player

    def radio_outputs(self, require_owner: Callable[[], None], output: str | None = None) -> dict:
        """Only a paired owner may inspect speaker names or set the next radio output."""
        from .bluetooth_radio import choices

        def check_idle():
            self._require_radio_access()
            require_owner()
            if self._radio is not None and self._radio.thread.is_alive():
                raise RuntimeError("Stop the radio before changing speakers")

        with self._motor_transition_lock, self._kids_lock, self._everyday_lock:
            check_idle()
            generation = self._radio_stop_generation
        # No system-bus request under runtime locks. Switching back works even without BlueZ.
        options = choices() if output != "reachy" else {}
        with self._motor_transition_lock, self._kids_lock, self._everyday_lock:
            check_idle()
            if generation != self._radio_stop_generation:
                raise RuntimeError("Radio selection was cancelled")
            if output is None:
                return options
            name = ""
            if output != "reachy":
                match = [item for item in options["speakers"] if item["id"] == output]
                if len(match) != 1:
                    raise RuntimeError("Refresh the list of paired speakers and choose again")
                name = match[0]["name"]
            with config_transaction():
                updated = merge_config(self.config_loader(), {"radio_output": output, "radio_output_name": name})
                require_owner()
                save_config(updated)
            return self.owner_radio()

    def set_radio_volume(self, output: str, session: str, volume: int, require_owner: Callable[[], None]) -> dict:
        """Change only the selected Bluetooth radio stream. Never claim a new output."""
        with self._motor_transition_lock, self._kids_lock, self._everyday_lock:
            self._require_radio_access()
            player = self._current_radio()
            if session != (self._radio_session if player else ""):
                raise RuntimeError("Radio session changed; check the current volume")
            with config_transaction():
                config = self.config_loader()
                if output == "reachy" or config.radio_output != output or (player and player.output != output):
                    raise RuntimeError("Radio speaker changed; check the current volume")
                updated = merge_config(config, {"radio_bluetooth_volume": volume})
                require_owner()
                save_config(updated)
                if player:
                    player.set_bluetooth_volume(volume)
            return self.owner_radio()

    def owner_radio(self) -> dict:
        with self._motor_transition_lock, self._kids_lock, self._everyday_lock:
            self._require_radio_access()
            player = self._current_radio()
            config = self.config_loader()
            preferences = {"default_station": config.radio_station}
            if config.radio_output != "reachy":
                preferences.update(speaker=config.radio_output_name, output_id=config.radio_output,
                                   bluetooth_volume=config.radio_bluetooth_volume)
            if player is None:
                if self._radio and self._radio.error and self._radio.output == config.radio_output:
                    preferences["output_error"] = self._radio.error
                return {"active": False, **preferences}
            movable = self._radio_can_move(config)
            return {
                **preferences,
                "active": True, "session": self._radio_session, **player.status(),
                "mode": self._radio_dance if movable else "still", "can_move": movable,
            }

    def _save_radio_station(self, station: str, require_owner: Callable[[], None]) -> None:
        with config_transaction():
            updated = merge_config(self.config_loader(), {"radio_station": station})
            require_owner()
            save_config(updated)

    def _select_radio_station(self, station: str, session: str, require_owner: Callable[[], None]) -> dict:
        with self._motor_transition_lock, self._kids_lock, self._everyday_lock:
            self._require_radio_access()
            require_owner()
            player = self._current_radio()
            if player is None and not session:
                self._save_radio_station(station, require_owner)
                return self.owner_radio()  # Preference only; never start audio here.
            if player is None or session != self._radio_session:
                raise RuntimeError("This radio session is no longer active")
            ticket = player.request_station(station)
        # Stop, privacy and voice must remain responsive during a slow connection.
        with player.tuning(ticket):
            with self._motor_transition_lock, self._kids_lock, self._everyday_lock:
                self._require_radio_access()
                if player is not self._current_radio() or session != self._radio_session or player.ready is not ticket:
                    raise RuntimeError("This radio request was superseded")
                self._save_radio_station(station, require_owner)
                player.confirm_station(ticket)
                return self.owner_radio()

    def _play_radio(self, require_owner: Callable[[], None]) -> dict:
        """Start the saved station from the paired dashboard. Returns while connecting, so Stop works at once."""
        with self._motor_transition_lock, self._kids_lock:
            self._require_radio_access()
            require_owner()
            if self._current_radio() is not None:
                raise RuntimeError("The radio is already on")
            if self._effective_power_mode() == "standby" and (
                    self._motors_enabled is not False or not self._head_safely_folded):
                raise RuntimeError("Reachy is still moving to Standby. Try again in a moment")
            fence = self.everyday_tool_fence()
            player, ticket, new_player = self._begin_radio(fence, spoken=False)

        def finish() -> None:
            try:
                self._finish_radio(fence, player, ticket, new_player, spoken=False)
            except RuntimeError as exc:
                # Fixed sentences only. A failed station or speaker is also kept on the player for the dashboard.
                _LOGGER.warning("Radio button did not start playback (reason=%s)", str(exc)[:80])

        threading.Thread(target=finish, name="homebody-radio-play", daemon=True).start()
        return self.owner_radio()

    def change_radio(self, action: str, *, session: str = "", fence=None,
                     require_owner: Callable[[], None] | None = None) -> dict:
        """Owner controls persist a preference. Voice may only change this playback."""
        if action == "play":
            if require_owner is None or fence is not None:
                raise RuntimeError("Play requires a paired owner")
            return self._play_radio(require_owner)
        if fence is None and action in ("lofi", "npo_radio_2"):
            if require_owner is None:
                raise RuntimeError("Station selection requires a paired owner")
            return self._select_radio_station(action, session, require_owner)
        with self._motor_transition_lock, self._kids_lock:
            self._require_radio_access()
            if fence is not None:
                self._require_everyday_current(fence)
            with self._everyday_lock:
                player = self._current_radio()
                if player is None or (fence is None and session != self._radio_session):
                    raise RuntimeError("This radio session is no longer active")
                if fence is not None and (
                    fence.radio_session != self._radio_session
                    or fence.radio_generation != self._radio_handoff_generation
                    or fence.stop_generation != self._conversation_stop_generation
                    or (fence.cancelled is not None and fence.cancelled.is_set())
                ):
                    raise RuntimeError("This radio request was superseded")
                if action == "stop":
                    self._stop_radio()
                    return {"active": False}
                if player.external:
                    raise RuntimeError("Radio dance is available only on Reachy's built-in speaker")
                with config_transaction():
                    config = self.config_loader()
                    if action != "still" and not self._radio_can_move(config):
                        raise RuntimeError("Radio dance needs an awake robot and movement permission")
                    if fence is None:
                        save_config(merge_config(config, {"radio_dance": action}))
                if action == "still":
                    self.revoke_radio_motion()
                else:
                    self._radio_dance = action
                    self._apply_radio_motion(player, config)
                if fence is not None:
                    self._radio_handoff = self._radio_voice_active
                    return {"ok": True, "mode": action}
            return self.owner_radio()
