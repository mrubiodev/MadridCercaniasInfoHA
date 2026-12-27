"""Domain-level admin services for Renfe Cercanías."""
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers import config_validation as cv
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import voluptuous as vol
from .const import (DOMAIN, KEY_GTFS, KEY_COORDINATOR, KEY_EXPLORER, DEFAULT_NUCLEUS, CONF_STOP_ID, CONF_DESTINATION_ID, CONF_LINE, CONF_N_TRAINS, SERVICE_EXPLORE, SERVICE_CLEAR_EXPLORER, SIGNAL_EXPLORER_UPDATED)

SERVICE_REFRESH_GTFS = "refresh_gtfs"
_EXPLORE_SCHEMA = vol.Schema({vol.Optional("query", default=""):cv.string, vol.Optional(CONF_STOP_ID):cv.string, vol.Optional(CONF_DESTINATION_ID):cv.string, vol.Optional(CONF_LINE,default=""):cv.string, vol.Optional(CONF_N_TRAINS,default=5):vol.All(vol.Coerce(int),vol.Range(min=1,max=10))})


def _get_running(hass: HomeAssistant):
    domain = hass.data.get(DOMAIN, {})
    if not domain.get("loaded_entries") or KEY_COORDINATOR not in domain:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
    return domain


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register all authorized admin services once, independently of entries."""
    if not hass.services.has_service(DOMAIN, SERVICE_REFRESH_GTFS):

        async def _async_handle_refresh_gtfs(call) -> None:
            """Servicio para forzar refresco GTFS y recargar sensores."""
            domain = _get_running(hass)
            try:
                await domain[KEY_GTFS].force_refresh()
                await domain[KEY_COORDINATOR].async_request_refresh()
            except Exception as err:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="refresh_failed") from err

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_REFRESH_GTFS,
            _async_handle_refresh_gtfs,
            schema=vol.Schema({}),
        )

    if not hass.services.has_service(DOMAIN, SERVICE_EXPLORE):

        async def _async_handle_explore(call) -> None:
            """Busca estacion/linea temporal y publica resultado para el Explorador."""
            domain = _get_running(hass)
            request_id = object()
            domain["explorer_request_id"] = request_id
            gtfs = domain[KEY_GTFS]
            coordinator = domain[KEY_COORDINATOR]

            query = (call.data.get("query") or "").strip()
            stop_id = (call.data.get(CONF_STOP_ID) or "").strip()
            destination_id = (call.data.get(CONF_DESTINATION_ID) or "").strip()
            line = (call.data.get(CONF_LINE) or "").strip()
            n_trains = int(call.data.get(CONF_N_TRAINS, 5))

            state = {
                "query": query,
                "stop_id": None,
                "stop_name": None,
                "destination": destination_id or None,
                "line": line or None,
                "nucleus": DEFAULT_NUCLEUS,
                "nuclei": [DEFAULT_NUCLEUS],
                "n_trains": n_trains,
                "trains": [],
                "last_error": None,
            }

            try:
                stop_result = None
                if stop_id:
                    stop_result = await hass.async_add_executor_job(
                        gtfs._get_stop_by_id_sync,
                        stop_id,
                    )
                    if not stop_result:
                        state["last_error"] = f"stop_id_not_found:{stop_id}"
                elif query:
                    stop_results = await gtfs.search_stops(query, limit=30)
                    if stop_results:
                        stop_result = stop_results[0]
                    else:
                        state["last_error"] = f"no_results:{query}"

                if stop_result:
                    state["stop_id"] = stop_result.get("stop_id")
                    state["stop_name"] = stop_result.get("name")
                    nuclei = await hass.async_add_executor_job(
                        gtfs.get_stop_nuclei,
                        state["stop_id"],
                    )
                    state["nuclei"] = nuclei
                    state["nucleus"] = nuclei[0] if nuclei else DEFAULT_NUCLEUS
                    trip_updates = (coordinator.data or {}).get("trip_updates", {})
                    state["trains"] = await gtfs.get_next_trains(
                        state["stop_id"],
                        state["line"],
                        state["n_trains"],
                        trip_updates,
                        state["destination"],
                    )
            except Exception:
                state["last_error"] = "explore_error"

            if domain.get("explorer_request_id") is not request_id or domain.get(KEY_COORDINATOR) is not coordinator or not domain.get("loaded_entries"):
                return
            hass.data[DOMAIN][KEY_EXPLORER] = state
            async_dispatcher_send(hass, SIGNAL_EXPLORER_UPDATED)

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_EXPLORE,
            _async_handle_explore,
            schema=_EXPLORE_SCHEMA,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_CLEAR_EXPLORER):

        async def _async_handle_clear_explorer(call) -> None:
            """Limpia el estado del explorador temporal."""
            domain = _get_running(hass)
            domain["explorer_request_id"] = object()
            hass.data[DOMAIN][KEY_EXPLORER] = {
                "query": "",
                "stop_id": None,
                "stop_name": None,
                "line": None,
                "nucleus": DEFAULT_NUCLEUS,
                "nuclei": [DEFAULT_NUCLEUS],
                "n_trains": 5,
                "trains": [],
                "last_error": None,
            }
            async_dispatcher_send(hass, SIGNAL_EXPLORER_UPDATED)

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_CLEAR_EXPLORER,
            _async_handle_clear_explorer,
            schema=vol.Schema({}),
        )
