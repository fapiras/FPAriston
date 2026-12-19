"""A settings outage must not discard a fresh state or mask a state outage."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed
from custom_components.fp_ariston_consumi.coordinator import DeviceDataUpdateCoordinator
from custom_components.fp_ariston_consumi.const import COORDINATOR
from custom_components.fp_ariston_consumi.vendor.ariston_net_api import ConnectionException
from .test_setup import fake_device


async def test_settings_500_does_not_discard_state_and_next_poll_recovers(hass):
    device = SimpleNamespace(name='Boiler', async_update_settings=AsyncMock(side_effect=ConnectionException(500)))
    state = AsyncMock(return_value={'temperature':47})
    c = DeviceDataUpdateCoordinator(hass, device,600,COORDINATOR,state)
    assert await c._async_update_device_state() == {'temperature':47}
    assert c.settings_update_success is False
    assert c.settings_error == 'HTTP 500'
    state.assert_awaited_once()
    device.async_update_settings.assert_awaited_once()
    device.async_update_settings.side_effect = None
    await c._async_update_device_state()
    assert c.settings_update_success is True
    assert c.settings_error is None


async def test_state_500_remains_an_error_and_does_not_request_settings(hass):
    device = SimpleNamespace(name='Boiler',async_update_settings=AsyncMock())
    c = DeviceDataUpdateCoordinator(hass,device,600,COORDINATOR,AsyncMock(side_effect=ConnectionException(500)))
    with pytest.raises(UpdateFailed,match='500'):
        await c._async_update_device_state()
    device.async_update_settings.assert_not_awaited()


async def test_optional_coordinators_do_not_refresh_core_settings(hass):
    device = SimpleNamespace(name='Boiler',async_update_settings=AsyncMock())
    c = DeviceDataUpdateCoordinator(hass,device,600,'bus_errors_coordinator',AsyncMock(return_value=[]))
    assert await c._async_update_device_state() == []
    device.async_update_settings.assert_not_awaited()


@pytest.mark.parametrize("normal, recovery", [(600, 300), (900, 300), (300, 300), (180, 180)])
async def test_lydos_retry_schedule_expiry_and_recovery(hass, normal, recovery):
    from datetime import timedelta
    from custom_components.fp_ariston_consumi.sensor import AristonSensor, CommunicationSensor
    from custom_components.fp_ariston_consumi.const import ARISTON_SENSOR_TYPES, EvoOneDeviceProperties

    device = fake_device()
    state = device.api.async_get_velis_plant_data
    c = DeviceDataUpdateCoordinator(hass, device, normal, COORDINATOR, device.async_update_state)
    temp = AristonSensor(c, next(d for d in ARISTON_SENSOR_TYPES if d.key == EvoOneDeviceProperties.TEMP))
    link = CommunicationSensor(c, "connection", "Stato")
    await c.async_refresh()
    stamp = c.last_read
    assert link.native_value == "regolare"
    state.reset_mock()
    device.api.async_get_velis_plant_settings.reset_mock()
    state.side_effect = ConnectionException(500)
    for count, delay in enumerate((30, 120, recovery, recovery), 1):
        await c._async_refresh(scheduled=True)
        assert not c.last_update_success
        assert c.update_interval == timedelta(seconds=delay)
        assert c.failures == state.await_count == count
        assert c.last_read == stamp
        assert temp.available and temp.native_value == 48.0
        assert temp.extra_state_attributes["dato_obsoleto"]
        assert link.available and link.native_value == "recupero"
    device.api.async_get_velis_plant_settings.assert_not_awaited()
    device.api._async_get.assert_not_awaited()
    c.cancel_expiry()
    c._expire()
    assert not temp.available and link.native_value == "disconnesso"
    c.last_read = stamp - timedelta(minutes=31)
    await c._async_refresh(scheduled=True)
    assert c.update_interval == timedelta(seconds=recovery)
    assert not temp.available and not c.recovering
    state.side_effect = None
    await c._async_refresh(scheduled=True)
    assert c.last_update_success and c.failures == 0
    assert not temp.extra_state_attributes["dato_obsoleto"]
    assert c.update_interval == timedelta(seconds=normal)
    assert link.native_value == "regolare"


async def test_lydos_first_retry_succeeds_and_cancels_expiry(hass):
    device = fake_device()
    c = DeviceDataUpdateCoordinator(hass, device, 600, COORDINATOR, device.async_update_state)
    await c.async_refresh()
    state = device.api.async_get_velis_plant_data
    state.side_effect = [ConnectionException(500), {"temp": 49.0}, ConnectionException(503)]
    await c._async_refresh(scheduled=True)
    expiry = c._expiry
    await c._async_refresh(scheduled=True)
    assert expiry.cancelled() and c.cached_temperature == 49.0
    assert c.update_interval == c.normal_interval and c.retry_step == 0
    await c._async_refresh(scheduled=True)
    assert not c.recovering and c.update_interval == c.normal_interval
