"""Inicializacion de la integracion Renfe Cercanias."""

from __future__ import annotations

import hashlib
import logging
import asyncio
from dataclasses import dataclass
import os
import voluptuous as vol
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.exceptions import ConfigEntryNotReady
from .services import async_setup_services

from .const import (
    CONF_ACTIVE_FROM,
    CONF_ACTIVE_TO,
    CONF_DESTINATION_ID,
    CONF_DESTINATION_NAME,
    CONF_JOURNEY_NAME,
    CONF_LINE,
    CONF_N_TRAINS,
    CONF_STOP_ID,
    CONF_STOP_NAME,
    DEFAULT_N_TRAINS,
    DOMAIN,
    KEY_COORDINATOR,
    KEY_EXPLORER,
    KEY_EXPLORER_ENTITY_CREATED,
    KEY_EXPLORER_OWNER_ENTRY,
    KEY_GTFS,
)
from .coordinator import RenfeGtfsManager, RenfeRTCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = ["sensor", "button", "select"]

_JOURNEY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_JOURNEY_NAME): cv.string,
        vol.Required(CONF_STOP_ID): cv.string,
        vol.Optional(CONF_STOP_NAME): cv.string,
        vol.Optional(CONF_DESTINATION_ID, default=""): cv.string,
        vol.Optional(CONF_DESTINATION_NAME, default=""): cv.string,
        vol.Optional(CONF_LINE, default=""): cv.string,
        vol.Optional(CONF_N_TRAINS, default=DEFAULT_N_TRAINS): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=5)
        ),
        vol.Optional(CONF_ACTIVE_FROM, default=""): cv.string,
        vol.Optional(CONF_ACTIVE_TO, default=""): cv.string,
    }
)

CONFIG_SCHEMA = vol.Schema(
    {DOMAIN: vol.All(cv.ensure_list, [_JOURNEY_SCHEMA])},
    extra=vol.ALLOW_EXTRA,
)

def _build_versioned_card_urls(frontend_dir: str) -> list[str]:
    """Genera URLs con hash de contenido para invalidar caché del navegador al actualizar."""
    filenames = [
        "renfe-cercanias-card.js",
        "renfe-cercanias-map-card.js",
        "renfe-cercanias-config-card.js",
    ]
    urls: list[str] = []
    for filename in filenames:
        file_path = os.path.join(frontend_dir, filename)
        version = "1"
        try:
            with open(file_path, "rb") as fp:
                version = hashlib.sha256(fp.read()).hexdigest()[:8]
        except OSError:
            pass
        urls.append(f"/renfe_cercanias_frontend/{filename}?v={version}")
    return urls


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """Serve the frontend once for the lifetime of the domain."""
    from homeassistant.components.http import StaticPathConfig

    domain = hass.data.setdefault(DOMAIN, {})
    if domain.get("frontend_registered"):
        return
    frontend_dir = os.path.join(os.path.dirname(__file__), "frontend")
    await hass.http.async_register_static_paths([
        StaticPathConfig("/renfe_cercanias_frontend", frontend_dir, False)
    ])
    domain["card_urls"] = await hass.async_add_executor_job(_build_versioned_card_urls, frontend_dir)
    domain["frontend_registered"] = True


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Importa trayectos declarados en configuration.yaml."""
    hass.data.setdefault(DOMAIN, {})
    await _async_register_frontend(hass)
    async_setup_services(hass)

    for journey in config.get(DOMAIN, []):
        hass.async_create_task(hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_IMPORT},
            data=journey,
        ))

    return True


@dataclass
class RenfeRuntimeData:
    """References to the shared catalog and realtime coordinator."""
    gtfs: RenfeGtfsManager
    coordinator: RenfeRTCoordinator


RenfeConfigEntry = ConfigEntry[RenfeRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: RenfeConfigEntry) -> bool:
    """Set up one journey, reusing a domain-owned coordinator only after a successful refresh."""
    from homeassistant.components.frontend import add_extra_js_url

    domain = hass.data.setdefault(DOMAIN, {})
    lock = domain.setdefault("entry_lock", asyncio.Lock())
    async with lock:
        if KEY_GTFS not in domain:
            domain[KEY_GTFS] = RenfeGtfsManager(hass)
        gtfs = domain[KEY_GTFS]
        coordinator = domain.get(KEY_COORDINATOR)
        created = coordinator is None
        try:
            await gtfs.ensure_gtfs()
            if created:
                coordinator = RenfeRTCoordinator(hass)
                await coordinator.async_refresh()
                if not coordinator.last_update_success:
                    raise ConfigEntryNotReady("Renfe realtime data unavailable")
                domain[KEY_COORDINATOR] = coordinator
            entry.runtime_data = RenfeRuntimeData(gtfs, coordinator)
            await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        except Exception as err:
            if created and coordinator is not None:
                await coordinator.async_shutdown()
                domain.pop(KEY_COORDINATOR, None)
            if domain.get(KEY_EXPLORER_OWNER_ENTRY) == entry.entry_id:
                domain.pop(KEY_EXPLORER_OWNER_ENTRY, None)
                domain.pop(KEY_EXPLORER_ENTITY_CREATED, None)
            if isinstance(err, ConfigEntryNotReady):
                raise
            raise ConfigEntryNotReady("Unable to load Renfe data or platforms") from err
        domain.setdefault("loaded_entries", set()).add(entry.entry_id)
        for card_url in domain.get("card_urls", []):
            add_extra_js_url(hass, card_url)
        entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RenfeConfigEntry) -> bool:
    """Unload an entry without discarding shared resources used by other journeys."""
    from homeassistant.components.frontend import remove_extra_js_url

    domain = hass.data[DOMAIN]
    transfer_to = None
    async with domain["entry_lock"]:
        if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
            return False
        loaded = domain.setdefault("loaded_entries", set())
        loaded.discard(entry.entry_id)
        if (domain.get(KEY_EXPLORER_OWNER_ENTRY) == entry.entry_id
                and domain.get(KEY_EXPLORER_ENTITY_CREATED)):
            domain.pop(KEY_EXPLORER_ENTITY_CREATED, None)
            domain.pop(KEY_EXPLORER_OWNER_ENTRY, None)
            if loaded:
                transfer_to = sorted(loaded)[0]
                domain[KEY_EXPLORER_OWNER_ENTRY] = transfer_to
        if not loaded:
            coordinator = domain.pop(KEY_COORDINATOR, None)
            if coordinator is not None:
                await coordinator.async_shutdown()
            for card_url in domain.get("card_urls", []):
                remove_extra_js_url(hass, card_url)
            domain.pop(KEY_EXPLORER, None)
    if transfer_to:
        # Transfer the one logical explorer registry entry before loading it under
        # another config entry. Core 2026.8+ devices are owned by one config entry.
        try:
            _transfer_explorer_registry(hass, entry.entry_id, transfer_to)
        except Exception:
            _LOGGER.warning("No se pudo transferir el registro del explorador; se intentará recrear", exc_info=True)
        # Avoid nested unload while holding the domain lock; the reserved owner
        # has no explorer entity yet, so its reload cannot transfer it back.
        hass.async_create_task(hass.config_entries.async_reload(transfer_to))
    return True


def _transfer_explorer_registry(hass: HomeAssistant, old_entry: str, new_entry: str) -> None:
    """Move the global explorer without changing its unique ID or entity ID."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    registry = dr.async_get(hass)
    identifier = (DOMAIN, "explorer")
    if hasattr(registry, "async_get_device_by_identifier"):
        device = registry.async_get_device_by_identifier(identifier, new_entry)
        if device is None:
            old = registry.async_get_device_by_identifier(identifier, old_entry)
            if old:
                device = registry.async_update_device(old.id, new_config_entry_id=new_entry)
    else:
        device = registry.async_get_device(identifiers={identifier})
        if device:
            device = registry.async_update_device(device.id, add_config_entry_id=new_entry, remove_config_entry_id=old_entry)
    entities = er.async_get(hass)
    entity_id = entities.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_explorer")
    if entity_id:
        update = {"config_entry_id": new_entry}
        if device:
            update["device_id"] = device.id
        entities.async_update_entity(entity_id, **update)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Recarga la entrada al guardar opciones."""
    await hass.config_entries.async_reload(entry.entry_id)
