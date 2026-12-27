"""Real Home Assistant test fixture (Linux CI); all feeds mocked, no live HA."""
from datetime import datetime
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry
import pytest

from custom_components.renfe_cercanias.const import DOMAIN
from custom_components.renfe_cercanias.coordinator import RenfeGtfsManager, RenfeRTCoordinator


@pytest.fixture(autouse=True)
def fake_feed():
    """Never reach the Renfe network or build a real GTFS DB."""
    with (
        patch.object(RenfeGtfsManager, "ensure_gtfs", new_callable=AsyncMock),
        patch.object(RenfeGtfsManager, "search_stops", new_callable=AsyncMock, return_value=[{"stop_id":"A","name":"Synthetic A"}]),
        patch.object(RenfeGtfsManager, "_get_stop_by_id_sync", return_value={"stop_id":"A","name":"Synthetic A"}),
        patch.object(RenfeGtfsManager, "get_destinations_for_stop", return_value=[{"stop_id":"B","name":"Synthetic B"}]),
        patch.object(RenfeGtfsManager, "get_lines_for_stop", return_value=["C1"]),
        patch.object(RenfeGtfsManager, "get_stop_nuclei", return_value=["10"]),
        patch.object(RenfeGtfsManager, "get_cache_status", return_value={"downloaded":True,"usable":True,"stops_count":2}),
        patch.object(RenfeGtfsManager, "get_next_trains", new_callable=AsyncMock, return_value=[{"minutes":5,"departure":"12:00","scheduled":"12:00","line":"C1","headsign":"Synthetic B","delay_min":0}]),
        patch.object(RenfeRTCoordinator, "_async_update_data", new_callable=AsyncMock, return_value={"trip_updates":{},"positions":[],"fetched_at":datetime.now().astimezone()}),
        patch("custom_components.renfe_cercanias._async_register_frontend", new_callable=AsyncMock),
    ):
        yield


async def test_entry_setup_and_unload(hass: HomeAssistant):
    entry=MockConfigEntry(domain=DOMAIN,title="Synthetic",data={"journey_name":"Synthetic","stop_id":"A","stop_name":"Synthetic A","line":"C1","n_trains":3},unique_id="A__C1_Synthetic")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinator.last_update_success
    assert any(state.state=="5" for state in hass.states.async_all("sensor"))
    assert hass.services.has_service(DOMAIN,"refresh_gtfs")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert hass.services.has_service(DOMAIN,"refresh_gtfs")


async def test_user_flow(hass: HomeAssistant):
    result=await hass.config_entries.flow.async_init(DOMAIN,context={"source":config_entries.SOURCE_USER})
    assert result["step_id"]=="user"
    with patch.object(RenfeGtfsManager,"_get_stop_by_id_sync",return_value=None):
        bad=await hass.config_entries.flow.async_configure(result["flow_id"],{"journey_name":"Synthetic","stop_id":"A","line":"C1","n_trains":3,"active_from":"","active_to":""})
        assert bad["errors"]=={"stop_id":"invalid_station"}
    result=await hass.config_entries.flow.async_configure(result["flow_id"],{"journey_name":"Synthetic","stop_id":"A","line":"C1","n_trains":3,"active_from":"","active_to":""})
    assert result["step_id"]=="destination_select"
    result=await hass.config_entries.flow.async_configure(result["flow_id"],{"destination_id":"B"})
    assert result["step_id"]=="preview"
    with patch("custom_components.renfe_cercanias.async_setup_entry",new_callable=AsyncMock,return_value=True):
        result=await hass.config_entries.flow.async_configure(result["flow_id"],{"confirm_create":True,"change_stop":False})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id=="A_B_C1_Synthetic"
