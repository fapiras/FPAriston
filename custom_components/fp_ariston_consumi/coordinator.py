"""Coordinator class for Ariston module."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from aiohttp import ClientError
from .vendor.ariston_net_api import ConnectionException, RateLimitException
from .vendor.ariston_net_api.base_device import AristonBaseDevice
from .vendor.ariston_net_api.lydos_hybrid_device import AristonLydosHybridDevice
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import COORDINATOR, DOMAIN

_LOGGER = logging.getLogger(__name__)
STATE_RETRY_DELAYS = (30, 120)
MAX_RECOVERY_INTERVAL = timedelta(minutes=5)

DEVICE_WRITE_PROPS: dict[str, str] = {
    "temperature": "water_heater_target_temperature",
    "operation_mode": "water_heater_current_mode_text",
}


@dataclass
class PendingWrite:
    """A write that must be confirmed by a later regular state poll."""

    prop: str
    expected: Any


class DeviceDataUpdateCoordinator(DataUpdateCoordinator):
    """Manages polling for state changes from the device."""

    def __init__(
        self,
        hass: HomeAssistant,
        device: AristonBaseDevice,
        scan_interval_seconds: int,
        coordinator_name: str,
        async_update_state: Callable,
    ) -> None:
        """Initialize the data update coordinator."""
        self._async_device_update_state = async_update_state
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}-{device.name}-{coordinator_name}",
            update_interval=timedelta(seconds=scan_interval_seconds),
            update_method=self._async_update_and_verify,
        )

        self.device = device
        self.pending_writes: dict[str, PendingWrite] = {}
        self.write_lock = asyncio.Lock()
        self._verify_pending_writes = False
        self._poll_settings = coordinator_name == COORDINATOR
        self.settings_update_success = None
        self.settings_error = None
        self.normal_interval = self.update_interval
        self.last_read = None
        self.failures = 0
        self.retry_step = 0
        self.cached_temperature = None
        self.recovering = False
        self._expiry = None

    def cancel_expiry(self):
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None

    def _expire(self):
        self._expiry = None
        self.recovering = False
        self.async_update_listeners()

    async def _async_refresh(
        self,
        log_failures: bool = True,
        raise_on_auth_failed: bool = False,
        scheduled: bool = False,
        raise_on_entry_error: bool = False,
    ) -> None:
        """Track whether Home Assistant initiated a scheduled poll."""
        previous_verification_state = self._verify_pending_writes
        self._verify_pending_writes = scheduled
        try:
            await super()._async_refresh(
                log_failures=log_failures,
                raise_on_auth_failed=raise_on_auth_failed,
                scheduled=scheduled,
                raise_on_entry_error=raise_on_entry_error,
            )
        finally:
            self._verify_pending_writes = previous_verification_state

    async def _async_update_and_verify(self):
        """Poll once, normalize cloud failures, then verify pending writes."""
        # Keep every cloud snapshot atomic with respect to optimistic local
        # changes made by user commands. Only scheduled polls consume pending
        # confirmations, but manual refreshes must use the same lock.
        async with self.write_lock:
            data = await self._async_update_device_state()
            if self._verify_pending_writes:
                await self._async_check_pending_writes_locked()
            return data

    async def _async_update_device_state(self):
        """Poll once and normalize cloud failures for Home Assistant."""
        try:
            result = await self._async_read_state()
        except RateLimitException as error:
            raise UpdateFailed(
                f"Ariston cloud rate limited; retry after {error.retry_after} seconds"
            ) from error
        except (ConnectionException, ClientError, TimeoutError) as error:
            raise UpdateFailed(f"Ariston state request failed: {error}") from error

        # A fresh state response must not be discarded because the separate
        # settings endpoint fails. Keep its last valid cache, explicitly stale.
        # Do not reauthenticate, retry immediately or request energy here.
        if getattr(self, '_poll_settings', True) and hasattr(self.device, 'async_update_settings'):
            try:
                await self.device.async_update_settings()
            except (ConnectionException, ClientError, TimeoutError) as error:
                if getattr(self, 'settings_update_success', None) is not False:
                    _LOGGER.warning('Ariston settings refresh failed; fresh device state remains available')
                self.settings_update_success = False
                code = error.args[0] if error.args and type(error.args[0]) is int else None
                self.settings_error = f'HTTP {code}' if code else type(error).__name__
            else:
                self.settings_update_success = True
                self.settings_error = None
        return result

    async def _async_read_state(self):
        """Schedule recovery through HA without sleeping under the write lock."""
        if not self._poll_settings or not isinstance(self.device, AristonLydosHybridDevice):
            return await self._async_device_update_state()
        try:
            result = await self._async_device_update_state()
        except (ConnectionException, ClientError, TimeoutError) as error:
            self.failures += 1
            self.update_interval = self.normal_interval
            self.cancel_expiry()
            self.recovering = False
            if (isinstance(error, ConnectionException) and error.args == (500,)
                    and self._verify_pending_writes and self.last_read is not None):
                if self.retry_step < len(STATE_RETRY_DELAYS):
                    self.update_interval = timedelta(seconds=STATE_RETRY_DELAYS[self.retry_step])
                    self.retry_step += 1
                else:
                    self.update_interval = min(self.normal_interval, MAX_RECOVERY_INTERVAL)
                remaining = 1800 - (datetime.now(timezone.utc) - self.last_read).total_seconds()
                if remaining > 0:
                    self.recovering = True
                    self._expiry = self.hass.loop.call_later(remaining, self._expire)
            if not self.last_update_success:
                # HA suppresses listener updates on consecutive failures.
                self.async_update_listeners()
            raise
        self.cancel_expiry()
        self.recovering = False
        self.retry_step = self.failures = 0
        self.update_interval = self.normal_interval
        self.last_read = datetime.now(timezone.utc)
        self.cached_temperature = self.device.water_heater_current_temperature
        return result

    async def async_execute_tracked_write(
        self,
        prop: str,
        expected: Any,
        write_method: Callable[[Any], Awaitable[None]],
        *,
        track_confirmation: bool = True,
    ) -> None:
        """Serialize a device write with its pending confirmation state."""
        async with self.write_lock:
            # A new user command supersedes any older confirmation even if the
            # cloud response for the new command is lost or reports an error.
            self.pending_writes.pop(prop, None)
            await write_method(expected)
            if track_confirmation:
                self.pending_writes[prop] = PendingWrite(
                    prop=prop,
                    expected=expected,
                )

        # The library updates its local device model after a successful write.
        # Notify every entity backed by this coordinator without another request.
        self.async_update_listeners()

    async def _async_check_pending_writes(self) -> None:
        """Passively verify a water-heater write on a later regular poll."""
        async with self.write_lock:
            await self._async_check_pending_writes_locked()

    async def _async_check_pending_writes_locked(self) -> None:
        """Verify pending writes while the caller owns the device write lock."""
        for prop, pending in list(self.pending_writes.items()):
            # A user command may have replaced or removed this pending write
            # before the lock was acquired. Never replay a stale command.
            if self.pending_writes.get(prop) is not pending:
                continue

            read_attribute = DEVICE_WRITE_PROPS.get(prop)
            if read_attribute is None:
                self.pending_writes.pop(prop, None)
                continue

            actual = getattr(self.device, read_attribute, None)
            self.pending_writes.pop(prop, None)
            if actual == pending.expected:
                continue

            _LOGGER.warning(
                "Ariston write for %s was not confirmed by the next regular "
                "poll (actual %s, expected %s); it will not be retried",
                prop,
                actual,
                pending.expected,
            )
