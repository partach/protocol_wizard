#------------------------------------------
#-- base init.py protocol wizard
#------------------------------------------
"""The Protocol Wizard integration."""
import copy
import shutil
import logging
import os
import asyncio
import re

import voluptuous as vol

from homeassistant.helpers import device_registry as dr, entity_registry as er, config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from pymodbus.client import AsyncModbusSerialClient, AsyncModbusTcpClient, AsyncModbusUdpClient
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, Unauthorized
from homeassistant.helpers.service import SupportsResponse
from homeassistant.loader import async_get_integration
from datetime import timedelta
# Import protocol registry and plugins
from .protocols import ProtocolRegistry
from .protocols.modbus import ModbusClient
from .protocols.snmp import SNMPClient
from .protocols.mqtt import MQTTClient
from .protocols.bacnet.client import BACnetClient
from .protocols.base import is_safe_format
from .protocols.modbus.const import (
    MAX_REGISTER_COUNT,
    REGISTER_TYPES,
    TYPE_SIZES,
    register_count,
)
from .template_utils import ensure_user_template_dirs, load_template

from .const import (
    CONF_BAUDRATE,
    CONF_BYTESIZE,
    CONF_CONNECTION_TYPE,
    CONF_HOST,
    CONF_PARITY,
    CONF_PORT,
    CONF_SERIAL_PORT,
    CONF_SLAVE_ID,
    CONF_STOPBITS,
    CONF_UPDATE_INTERVAL,
    CONF_NAME,
    CONNECTION_TYPE_SERIAL,
    CONNECTION_TYPE_IP,
    CONNECTION_TYPE_UDP,
    CONNECTION_TYPE_TCP,
    DEFAULT_BAUDRATE,
    DEFAULT_BYTESIZE,
    DEFAULT_PARITY,
    DEFAULT_STOPBITS,
    DOMAIN,
    CONF_PROTOCOL_MODBUS,
    CONF_PROTOCOL_SNMP,
    CONF_PROTOCOL_MQTT,
    CONF_PROTOCOL_BACNET,
    CONF_PROTOCOL,
    CONF_TEMPLATE,
    CONF_TEMPLATE_APPLIED,
    CONF_ENTITIES,
    CONF_REGISTERS,
    CONF_SLAVES,
    CONF_BACNET_DEVICES,
    CONF_IP,
    DEFAULT_UPDATE_INTERVAL,
    SIGNAL_ENTITY_SYNC,
)


_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.NUMBER, Platform.SELECT, Platform.SWITCH]

# This integration can only be set up via config entries
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# async_install_frontend_resource() copies the card into www/community/<domain>/
# ourselves, so /local/community resolves with or without HACS/Marketplace.
CARD_URL = f"/local/community/{DOMAIN}/{DOMAIN}.js"
CARD_PATH_SUFFIX = f"/{DOMAIN}/{DOMAIN}.js"

# The card itself, plus the Lit library it imports from the same folder
FRONTEND_FILES = (f"{DOMAIN}.js", "lit.min.js")


async def async_install_frontend_resource(hass: HomeAssistant):
    """Ensure the frontend JS files are copied to the www/community folder."""

    def install():
        source_dir = hass.config.path("custom_components", DOMAIN, "frontend")
        target_dir = hass.config.path("www", "community", DOMAIN)

        try:
            if not os.path.exists(target_dir):
                _LOGGER.debug("Creating directory: %s", target_dir)
                os.makedirs(target_dir, exist_ok=True)

            for filename in FRONTEND_FILES:
                source_path = os.path.join(source_dir, filename)
                target_path = os.path.join(target_dir, filename)

                if os.path.exists(source_path):
                    shutil.copy2(source_path, target_path)
                    _LOGGER.debug("Updated frontend resource: %s", target_path)
                else:
                    _LOGGER.warning("Frontend source file missing at %s", source_path)

        except Exception as err:
            _LOGGER.error("Failed to install frontend resource: %s", err)

    await hass.async_add_executor_job(install)

def _is_card_resource(url: str) -> bool:
    """Return True if a Lovelace resource URL points at our card.

    Only the path is compared. HACS served the card from /hacsfiles/..., while
    the 2026.11 Marketplace serves it from /local/community/... and rewrites
    existing entries in place, keeping their ID. Comparing the full URL misses
    the rewritten entry, so a fresh duplicate was appended on every restart.
    """
    return url.split("?")[0].endswith(CARD_PATH_SUFFIX)


def _versioned_url(url: str, version: str | None) -> str:
    """Return url with ?v=<version>, so browsers fetch the card again after an update."""
    path = url.split("?")[0]
    return f"{path}?v={version}" if version else path


async def async_register_card(hass: HomeAssistant, entry: ConfigEntry):
    """Register the custom card as a Lovelace resource, exactly once."""
    lovelace_data = hass.data.get("lovelace")
    if not lovelace_data:
        _LOGGER.debug("Unable to get lovelace data")
        return

    resources = lovelace_data.resources
    if not resources:
        _LOGGER.debug("Unable to get resources")
        return

    if not getattr(resources, "loaded", True):
        await resources.async_load()

    # Browsers cache the card by its URL. Carrying the integration version in
    # it makes them load the new card after an update without a cache clear.
    try:
        version = str((await async_get_integration(hass, DOMAIN)).version or "") or None
    except Exception as err:
        _LOGGER.debug("Could not read the integration version: %s", err)
        version = None

    existing = [
        item for item in resources.async_items()
        if _is_card_resource(item.get("url", ""))
    ]

    # In YAML mode the resource collection is read-only.
    if not hasattr(resources, "async_create_item"):
        if not existing:
            _LOGGER.warning(
                "Lovelace is in YAML mode — add %s to your resources manually", CARD_URL
            )
        return

    if existing:
        # Clear up duplicates accumulated by earlier versions, keeping the first.
        for duplicate in existing[1:]:
            item_id = duplicate.get("id")
            if not item_id:
                continue
            try:
                await resources.async_delete_item(item_id)
            except (HomeAssistantError, KeyError, ValueError) as err:
                _LOGGER.debug(
                    "Could not remove duplicate card resource %s: %s",
                    duplicate.get("url"), err
                )
            else:
                _LOGGER.info("Removed duplicate card resource: %s", duplicate.get("url"))

        # Keep the entry and its path (whoever wrote it), but point it at this version.
        current = existing[0]
        wanted = _versioned_url(current.get("url", ""), version)
        if (
            version
            and current.get("id")
            and current.get("url") != wanted
            and hasattr(resources, "async_update_item")
        ):
            try:
                await resources.async_update_item(current["id"], {"url": wanted})
            except (HomeAssistantError, KeyError, ValueError) as err:
                _LOGGER.debug("Could not update card resource %s: %s", current.get("url"), err)
            else:
                _LOGGER.debug("Card resource updated: %s", wanted)
        else:
            _LOGGER.debug("Card already registered: %s", current.get("url"))
        return

    url = _versioned_url(CARD_URL, version)
    try:
        await resources.async_create_item({
            "res_type": "module",
            "url": url,
        })
    except (HomeAssistantError, KeyError, ValueError) as err:
        _LOGGER.warning("Could not register card resource %s: %s", url, err)
        return

    _LOGGER.debug("Card registered: %s", url)


def _get_update_interval(entry: ConfigEntry) -> timedelta:
    """Polling interval for an entry.

    The options flow stores a changed interval in the options; the interval
    chosen during setup is stored in the entry data.
    """
    interval = entry.options.get(
        CONF_UPDATE_INTERVAL,
        entry.data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
    )
    try:
        interval = max(1, int(interval))
    except (TypeError, ValueError):
        interval = DEFAULT_UPDATE_INTERVAL
    return timedelta(seconds=interval)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Protocol Wizard integration (domain-level, runs once)."""
    # Initialize domain data storage
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault("connections", {})
    hass.data[DOMAIN].setdefault("coordinators", {})
    hass.data[DOMAIN].setdefault("entry_coordinator_keys", {})
    hass.data[DOMAIN].setdefault("bus_locks", {})

    # Ensure template directories exist (file system work, so not on the event loop)
    await hass.async_add_executor_job(ensure_user_template_dirs, hass)

    # Register services (domain-level, shared across all entries)
    await async_setup_services(hass)

    # Install frontend resources (domain-level, shared across all entries)
    await async_install_frontend_resource(hass)
    # Note: Card registration needs an entry, so it's done in first entry setup

    _LOGGER.info("Protocol Wizard domain setup complete")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Protocol Wizard from a config entry."""
    # Domain data already initialized in async_setup()

    config = entry.data
    # Determine protocol
    protocol_name = config.get(CONF_PROTOCOL)
    if protocol_name is None:
        connection_type = config.get(CONF_CONNECTION_TYPE)
        if connection_type in (CONNECTION_TYPE_SERIAL, CONNECTION_TYPE_IP):
            protocol_name = CONF_PROTOCOL_MODBUS
        else:
            protocol_name = CONF_PROTOCOL_MODBUS

    # Get protocol-specific coordinator class
    CoordinatorClass = ProtocolRegistry.get_coordinator_class(protocol_name)
    if not CoordinatorClass:
        _LOGGER.error("Unknown protocol: %s", protocol_name)
        return False

    # Create protocol-specific client
    try:
        if protocol_name == CONF_PROTOCOL_MODBUS:
            # Get list of slaves (defaults to single slave from CONF_SLAVE_ID for backward compatibility)
            slaves = entry.options.get(CONF_SLAVES)

            _LOGGER.debug("[Modbus Setup] Entry: %s, has CONF_SLAVES: %s, count: %d",
                        entry.title, CONF_SLAVES in entry.options, len(slaves) if slaves else 0)

            if slaves is None:
                # Backward compatibility: CONF_SLAVES key doesn't exist = use CONF_SLAVE_ID and global CONF_REGISTERS
                default_slave_id = config.get(CONF_SLAVE_ID, 1)
                # Check if there are entities in the old location (backward compatibility)
                old_registers = entry.options.get(CONF_REGISTERS, [])

                # Check if there's a pending template from config_flow
                pending_template = entry.options.get(CONF_TEMPLATE)

                _LOGGER.info("[Modbus Setup] Migrating: slave_id=%d, %d entities, template=%s",
                             default_slave_id, len(old_registers), pending_template or "None")

                # Build slave structure
                slave_data = {
                    "slave_id": default_slave_id,
                    "name": entry.title or "Primary",
                    "registers": old_registers  # Migrate old entities to slave AS-IS
                }

                # Copy pending template to slave so it gets loaded
                if pending_template:
                    slave_data["template"] = pending_template
                    _LOGGER.info("Migrating template '%s' to slave structure", pending_template)

                slaves = [slave_data]

                # Save the migration to options so it persists
                options = dict(entry.options)
                options[CONF_SLAVES] = copy.deepcopy(slaves)
                # Remove old CONF_REGISTERS and CONF_TEMPLATE (moved to slave)
                options.pop(CONF_REGISTERS, None)
                options.pop(CONF_TEMPLATE, None)
                hass.config_entries.async_update_entry(entry, options=options)
                _LOGGER.info("[Modbus Setup] Migration complete")
            elif not slaves:
                # CONF_SLAVES exists but is empty. Still finish the setup (with no
                # devices) so the hub can be reloaded and a slave added again.
                _LOGGER.warning("[Modbus Setup] No slaves configured - add one in the hub's options")
            else:
                _LOGGER.debug("[Modbus Setup] Using existing slaves: %d slaves", len(slaves))

            # Create a shared bus lock for this connection
            bus_lock_key = _get_bus_lock_key(config)
            if bus_lock_key not in hass.data[DOMAIN]["bus_locks"]:
                hass.data[DOMAIN]["bus_locks"][bus_lock_key] = asyncio.Lock()
            shared_lock = hass.data[DOMAIN]["bus_locks"][bus_lock_key]

            # Create a coordinator for each slave
            coordinators_created = []
            for idx, slave_info in enumerate(slaves):
                slave_id = slave_info["slave_id"]
                slave_name = slave_info.get("name", f"Slave {slave_id}")

                _LOGGER.info("[Modbus Setup] Creating coordinator for slave %d (%s), %d entities",
                            slave_id, slave_name, len(slave_info.get('registers', [])))

                # Override slave_id in config for this slave
                slave_config = dict(config)
                slave_config[CONF_SLAVE_ID] = slave_id

                # Create client (uses shared connection via existing caching)
                client = await _create_modbus_client(hass, slave_config, entry)
                _LOGGER.debug("[Modbus Setup] Created client for slave %d, client.slave_id=%d",
                             slave_id, client.slave_id)

                # Create coordinator with slave-specific entity list
                coordinator = CoordinatorClass(
                    hass=hass,
                    client=client,
                    config_entry=entry,
                    update_interval=_get_update_interval(entry),
                )

                # Store slave_id in coordinator so it knows which entities to read
                coordinator.slave_id = slave_id
                coordinator.slave_index = idx  # Index in slaves list
                # Inject shared bus lock for cross-slave safety
                coordinator._lock = shared_lock

                # Load template for this specific slave if specified
                slave_template = slave_info.get("template")
                current_register_count = len(slave_info.get("registers", []))
                _LOGGER.debug("[Modbus Setup] Slave %d: template=%s, template_applied=%s, current_registers=%d",
                             slave_id, slave_template, slave_info.get("template_applied"), current_register_count)

                if slave_template and not slave_info.get("template_applied"):
                    _LOGGER.info("Loading template '%s' for slave %d (%s)", slave_template, slave_id, slave_name)
                    template_entities = await load_template(hass, protocol_name, slave_template)
                    if template_entities:
                        # Save to options. Work on a copy: changing the stored
                        # options in place would not be detected (or saved).
                        options = copy.deepcopy(dict(entry.options))
                        options[CONF_SLAVES][idx]["registers"] = template_entities
                        options[CONF_SLAVES][idx]["template_applied"] = True
                        hass.config_entries.async_update_entry(entry, options=options)
                        _LOGGER.info("[Modbus Setup] Loaded %d entities from template for slave %d",
                                    len(template_entities), slave_id)
                        _LOGGER.debug("[Modbus Setup] Saved template entities to options for slave %d", slave_id)
                    else:
                        _LOGGER.warning("[Modbus Setup] Template '%s' returned no entities for slave %d",
                                       slave_template, slave_id)
                elif slave_template and slave_info.get("template_applied"):
                    _LOGGER.debug("[Modbus Setup] Slave %d: template already applied, using %d existing entities",
                                 slave_id, current_register_count)

                # A slave that is offline must not block the hub (or the other
                # slaves): its entities are unavailable until it answers.
                await coordinator.async_refresh()

                # Always use consistent coordinator_key format
                coordinator_key = f"{entry.entry_id}_slave_{slave_id}"

                # Store coordinator_key in coordinator for device identification
                coordinator.coordinator_key = coordinator_key

                hass.data[DOMAIN]["coordinators"][coordinator_key] = coordinator

                # BACKWARD COMPAT: Also store first slave with entry.entry_id for platform access
                if idx == 0:
                    hass.data[DOMAIN]["coordinators"][entry.entry_id] = coordinator

                coordinators_created.append((coordinator_key, slave_name, slave_id))

            # Store coordinator keys for this entry (for platform access)
            hass.data[DOMAIN]["entry_coordinator_keys"][entry.entry_id] = [
                key for key, _, _ in coordinators_created
            ]

            # Create device registry entries for each slave
            device_registry = dr.async_get(hass)
            for coordinator_key, slave_name, slave_id in coordinators_created:
                hub_name = entry.title or entry.data.get(CONF_NAME) or f"{protocol_name.title()} Device"
                # Always include slave name for clarity (even for single slave)
                devicename = f"{hub_name} - {slave_name}"

                # Check if device already exists (may need name update after adding slaves)
                # async_get_device(identifiers=...) is deprecated since identifiers are
                # only unique per config entry. Use the scoped lookup where available and
                # fall back for cores older than it (manifest supports HA 2025.6+).
                identifier = (DOMAIN, coordinator_key)
                if hasattr(device_registry, "async_get_device_by_identifier"):
                    existing_device = device_registry.async_get_device_by_identifier(
                        identifier, entry.entry_id
                    )
                else:
                    existing_device = device_registry.async_get_device(identifiers={identifier})
                if existing_device:
                    # Update name if it changed (e.g., was "Hub" now should be "Hub - Slave 1")
                    if existing_device.name != devicename:
                        device_registry.async_update_device(existing_device.id, name=devicename)
                else:
                    device_registry.async_get_or_create(
                        config_entry_id=entry.entry_id,
                        identifiers={(DOMAIN, coordinator_key)},
                        name=devicename,
                        manufacturer=protocol_name.title(),
                        model=f"Protocol Wizard (Slave {slave_id})",
                        configuration_url=f"homeassistant://config/integrations/integration/{entry.entry_id}",
                    )

            # Platforms (forward to all platforms once for all slaves)
            await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

        elif protocol_name == CONF_PROTOCOL_BACNET:
            # BACnet handling
            bacnet_devices = entry.options.get(CONF_BACNET_DEVICES, [])

            _LOGGER.info("[BACnet Setup] Entry: %s, has %d devices",
                        entry.title, len(bacnet_devices))

            _LOGGER.debug("[BACnet Setup] Full bacnet_devices structure: %s", bacnet_devices)

            if not bacnet_devices:
                _LOGGER.warning("No BACnet devices configured - skipping")
                return False

            # For now, only support first device
            device_info = bacnet_devices[0]
            device_id = device_info["device_id"]
            device_name = device_info.get("name", f"BACnet Device {device_id}")
            device_address = device_info["address"]

            _LOGGER.info("[BACnet Setup] Creating client for device %d (%s) at %s, %d entities",
                        device_id, device_name, device_address, len(device_info.get('entities', [])))

            bacnet_client = BACnetClient(
                hass=hass,
                host=device_address,
                device_id=device_id,
                port=device_info.get("port", 47808),
                network_number=config.get("network_number")
            )

            if not await bacnet_client.connect():
                # Usually temporary (network not up yet, port still in use), so
                # let Home Assistant retry the setup.
                raise ConfigEntryNotReady(
                    f"Could not open the BACnet/IP port for device {device_id} at {device_address}"
                )

            from .protocols.bacnet.coordinator import BACnetCoordinator

            coordinator = BACnetCoordinator(
                hass=hass,
                client=bacnet_client,
                config_entry=entry,
                update_interval=_get_update_interval(entry),
            )

            # Store device index for entity lookup (always 0 for single device)
            coordinator.device_index = 0

            # Handle template loading
            template_name = device_info.get("template")
            if template_name and not device_info.get("template_applied"):
                _LOGGER.info("Loading template '%s' for BACnet device %d", template_name, device_id)
                template_entities = await load_template(hass, CONF_PROTOCOL_BACNET, template_name)
                if template_entities:
                    # Save to options (on a copy, never in place)
                    options = copy.deepcopy(dict(entry.options))
                    options[CONF_BACNET_DEVICES][0]["entities"] = template_entities
                    options[CONF_BACNET_DEVICES][0]["template_applied"] = True
                    hass.config_entries.async_update_entry(entry, options=options)

            # An offline device does not block the setup: its entities are
            # unavailable until it answers.
            await coordinator.async_refresh()

            hass.data[DOMAIN]["coordinators"][entry.entry_id] = coordinator
            hass.data[DOMAIN]["entry_coordinator_keys"][entry.entry_id] = [entry.entry_id]

            devicename = entry.title or entry.data.get(CONF_NAME) or "BACnet Device"

            device_registry = dr.async_get(hass)
            device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, entry.entry_id)},
                name=devicename,
                manufacturer="BACnet",
                model=f"BACnet Device {device_id}",
                configuration_url=f"homeassistant://config/integrations/integration/{entry.entry_id}",
            )

            await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

        elif protocol_name == CONF_PROTOCOL_SNMP:
            client = _create_snmp_client(config, hass)
        elif protocol_name == CONF_PROTOCOL_MQTT:
            client = _create_mqtt_client(config)
        else:
            _LOGGER.error("Protocol %s not yet implemented", protocol_name)
            return False
    except ConfigEntryNotReady:
        raise
    except Exception as err:
        _LOGGER.error("Failed to create client for %s: %s", protocol_name, err)
        return False

    # For non-Modbus, non-BACnet protocols, create single coordinator
    if protocol_name not in (CONF_PROTOCOL_MODBUS, CONF_PROTOCOL_BACNET):
        # Create coordinator
        coordinator = CoordinatorClass(
            hass=hass,
            client=client,
            config_entry=entry,
            update_interval=_get_update_interval(entry),
        )

        template_name = entry.options.get(CONF_TEMPLATE)

        if (template_name and not entry.options.get(CONF_TEMPLATE_APPLIED)):
            _LOGGER.info("Loading template '%s' for new device", template_name)
            await _load_template_into_options(hass, entry, protocol_name, template_name)

            # mark as applied - but reload entry first to get the updated options!
            entry = hass.config_entries.async_get_entry(entry.entry_id)
            options = dict(entry.options)
            options[CONF_TEMPLATE_APPLIED] = True
            hass.config_entries.async_update_entry(entry, options=options)


        # An unreachable device or broker does not block the setup: the entities
        # are unavailable until it answers.
        await coordinator.async_refresh()

        hass.data[DOMAIN]["coordinators"][entry.entry_id] = coordinator
        hass.data[DOMAIN]["entry_coordinator_keys"][entry.entry_id] = [entry.entry_id]

        devicename = entry.title or entry.data.get(CONF_NAME) or f"{protocol_name.title()} Device"

        # CREATE DEVICE REGISTRY ENTRY
        device_registry = dr.async_get(hass)
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name=devicename,
            manufacturer=protocol_name.title(),
            model="Protocol Wizard",
            configuration_url=f"homeassistant://config/integrations/integration/{entry.entry_id}",
        )

        # Platforms
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register Lovelace card (needs entry parameter, so done here on first entry)
    if not hass.data[DOMAIN].get("card_registered"):
        await async_register_card(hass, entry)
        hass.data[DOMAIN]["card_registered"] = True

    return True


def _get_bus_lock_key(config: dict) -> str:
    """Get a unique key for the physical bus connection."""
    connection_type = config.get(CONF_CONNECTION_TYPE, CONNECTION_TYPE_SERIAL)
    if connection_type == CONNECTION_TYPE_SERIAL:
        return f"serial:{config.get(CONF_SERIAL_PORT, 'unknown')}"
    return f"ip:{config.get(CONF_HOST, 'unknown')}:{config.get(CONF_PORT, 502)}"


async def _load_template_into_options(
    hass: HomeAssistant,
    entry: ConfigEntry,
    protocol: str,
    template_name: str,
) -> None:
    """Load template entities into entry options."""

    try:

        template_data = await load_template(hass, protocol, template_name)

        if not template_data:
            _LOGGER.warning("Template %s is empty", template_name)
            return

        # Update options with template entities (on a copy, never in place)
        new_options = copy.deepcopy(dict(entry.options))

        if protocol == CONF_PROTOCOL_MODBUS:
            # For Modbus, check if we have slave structure
            slaves = new_options.get(CONF_SLAVES, [])
            if slaves:
                # Put entities into first slave's registers
                slaves[0]["registers"] = template_data
                new_options[CONF_SLAVES] = slaves
                _LOGGER.info("Loaded %d entities from template '%s' into slave %d",
                            len(template_data), template_name, slaves[0]["slave_id"])
            else:
                # Fallback to old structure (shouldn't happen after migration)
                new_options[CONF_REGISTERS] = template_data
                _LOGGER.info("Loaded %d entities from template '%s' (old structure)", len(template_data), template_name)
        elif protocol == CONF_PROTOCOL_BACNET:
            # For BACnet, check if we have device structure
            bacnet_devices = new_options.get(CONF_BACNET_DEVICES, [])
            if bacnet_devices:
                bacnet_devices[0]["entities"] = template_data
                new_options[CONF_BACNET_DEVICES] = bacnet_devices
                _LOGGER.info("Loaded %d entities from template '%s' into BACnet device %d",
                            len(template_data), template_name, bacnet_devices[0]["device_id"])
            else:
                # Fallback to old structure
                new_options[CONF_ENTITIES] = template_data
                _LOGGER.info("Loaded %d entities from template '%s' (old structure)", len(template_data), template_name)
        else:
            # Other protocols (SNMP, MQTT, etc.) use CONF_ENTITIES
            new_options[CONF_ENTITIES] = template_data
            _LOGGER.info("Loaded %d entities from template '%s'", len(template_data), template_name)

        hass.config_entries.async_update_entry(entry, options=new_options)

    except Exception as err:
        _LOGGER.error("Failed to load template %s: %s", template_name, err)


async def _create_modbus_client(hass: HomeAssistant, config: dict, entry: ConfigEntry) -> ModbusClient:
    """Create and cache Modbus client."""
    connection_type = config.get(CONF_CONNECTION_TYPE, CONNECTION_TYPE_SERIAL)
    # TCP or UDP, as chosen in the config flow
    transport = str(config.get(CONF_IP) or CONNECTION_TYPE_TCP).lower()

    # Create connection key for shared clients
    if connection_type == CONNECTION_TYPE_SERIAL:
        key = (
            f"serial:"
            f"{config[CONF_SERIAL_PORT]}:"
            f"{config.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)}:"
            f"{config.get(CONF_PARITY, DEFAULT_PARITY)}:"
            f"{config.get(CONF_STOPBITS, DEFAULT_STOPBITS)}:"
            f"{config.get(CONF_BYTESIZE, DEFAULT_BYTESIZE)}"
        )

        if key not in hass.data[DOMAIN]["connections"]:
            _LOGGER.debug("Creating serial Modbus client")
            hass.data[DOMAIN]["connections"][key] = AsyncModbusSerialClient(
                port=config[CONF_SERIAL_PORT],
                baudrate=config.get(CONF_BAUDRATE, DEFAULT_BAUDRATE),
                parity=config.get(CONF_PARITY, DEFAULT_PARITY),
                stopbits=config.get(CONF_STOPBITS, DEFAULT_STOPBITS),
                bytesize=config.get(CONF_BYTESIZE, DEFAULT_BYTESIZE),
                timeout=3,
                retries=1,  # Reduce from default 3 to speed up failure detection
            )
    elif connection_type == CONNECTION_TYPE_IP and transport == CONNECTION_TYPE_UDP:
        key = f"ip_udp:{config[CONF_HOST]}:{config[CONF_PORT]}"

        if key not in hass.data[DOMAIN]["connections"]:
            _LOGGER.debug("Creating IP-UDP Modbus client")
            hass.data[DOMAIN]["connections"][key] = AsyncModbusUdpClient(
                host=config[CONF_HOST],
                port=config[CONF_PORT],
                timeout=3,
                retries=1,  # Reduce from default 3 to speed up failure detection
            )
    else:  # TCP
        key = f"ip_tcp:{config[CONF_HOST]}:{config[CONF_PORT]}"

        if key not in hass.data[DOMAIN]["connections"]:
            _LOGGER.debug("Creating IP-TCP Modbus client")
            hass.data[DOMAIN]["connections"][key] = AsyncModbusTcpClient(
                host=config[CONF_HOST],
                port=config[CONF_PORT],
                timeout=3,
                retries=1,  # Reduce from default 3 to speed up failure detection
            )

    pymodbus_client = hass.data[DOMAIN]["connections"][key]
    slave_id = int(config[CONF_SLAVE_ID])

    _LOGGER.debug("[Modbus] Creating ModbusClient wrapper for slave_id=%d (pymodbus_client id=%d)",
                 slave_id, id(pymodbus_client))
    return ModbusClient(pymodbus_client, slave_id)

def _create_snmp_client(config: dict, hass: HomeAssistant | None = None) -> SNMPClient:
    """Create SNMP client (no caching needed - connectionless)."""
    from .protocols.snmp import SNMPClient

    return SNMPClient(
        host=config[CONF_HOST],
        port=config.get(CONF_PORT, 161),
        community=config.get("community", "public"),
        version=config.get("version", "2c"),
        hass=hass,
    )

def _create_mqtt_client(config: dict) -> MQTTClient:
    """Create MQTT client (no caching needed - manages its own connection)."""
    from .protocols.mqtt import MQTTClient, CONF_BROKER, CONF_USERNAME, CONF_PASSWORD, DEFAULT_PORT
    from .protocols.mqtt.const import CONF_TLS

    return MQTTClient(
        broker=config[CONF_BROKER],
        port=config.get(CONF_PORT, DEFAULT_PORT),
        username=config.get(CONF_USERNAME) or None,
        password=config.get(CONF_PASSWORD) or None,
        timeout=10.0,
        tls=bool(config.get(CONF_TLS, False)),
    )

def _create_bacnet_client(config: dict, hass: HomeAssistant) -> BACnetClient:
    """Create BACnet client (no caching needed - connectionless)."""
    return BACnetClient(
        host=config[CONF_HOST],
        hass = hass,
        device_id=config["device_id"],
        port=config.get(CONF_PORT, 47808),
        network_number=config.get("network_number")
    )

# ----------------------------------------------------------------------------
# Service input validation
# ----------------------------------------------------------------------------

_SNMP_DATA_TYPES = [
    "string", "integer", "counter32", "counter64", "gauge32",
    "timeticks", "ipaddress", "objectid", "float",
]
_BACNET_DATA_TYPES = ["float", "integer", "boolean", "string", "enumerated", "enum", "unsigned"]
_MODBUS_DATA_TYPES = [*TYPE_SIZES, "string"]

_VALUE = vol.Any(bool, int, float, cv.string)
_ORDER = vol.All(cv.string, vol.Lower, vol.In(["big", "little"]))
_REGISTER_ADDRESS = vol.All(vol.Coerce(int), vol.Range(min=0, max=65535))
_REGISTER_TYPE = vol.All(cv.string, vol.Lower, vol.In(["auto", *REGISTER_TYPES]))
_REGISTER_SIZE = vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_REGISTER_COUNT))
_QOS = vol.All(vol.Coerce(int), vol.In([0, 1, 2]))
_PRIORITY = vol.All(vol.Coerce(int), vol.Range(min=1, max=16))
_SHORT_TEXT = vol.All(cv.string, vol.Length(max=255))


def _mqtt_topic(value) -> str:
    """Validate an MQTT topic (wildcards allowed)."""
    topic = cv.string(value)
    if not topic or len(topic.encode("utf-8")) > 65535 or "\x00" in topic:
        raise vol.Invalid("invalid MQTT topic")
    return topic


def _mqtt_publish_topic(value) -> str:
    """Validate an MQTT topic to publish to (no wildcards)."""
    topic = _mqtt_topic(value)
    if "+" in topic or "#" in topic:
        raise vol.Invalid("wildcards (+, #) are not allowed when publishing")
    return topic


def _bacnet_address(value) -> str:
    """Validate a BACnet address: objectType:instance:property."""
    from .protocols.bacnet.const import parse_bacnet_address

    address = cv.string(value).strip()
    try:
        parse_bacnet_address(address)
    except (ValueError, TypeError) as err:
        raise vol.Invalid(f"invalid BACnet address: {err}") from err
    return address


def _format_string(value) -> str:
    """Validate an entity format string."""
    format_str = cv.string(value)
    if format_str.strip() and not is_safe_format(format_str):
        raise vol.Invalid(
            "unsupported format; use {value}, {d} {h} {m} {s}, {upper} or {lower}"
        )
    return format_str


# The card and service targets pass the hub as entity_id and/or device_id
_TARGET_FIELDS = {
    vol.Optional("entity_id"): cv.entity_ids,
    vol.Optional("device_id"): vol.Any(cv.string, [cv.string]),
}

WRITE_REGISTER_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("address"): _REGISTER_ADDRESS,
    vol.Required("value"): _VALUE,
    vol.Optional("register_type", default="holding"): _REGISTER_TYPE,
    vol.Optional("data_type", default="uint16"): vol.All(cv.string, vol.Lower, vol.In(_MODBUS_DATA_TYPES)),
    vol.Optional("byte_order", default="big"): _ORDER,
    vol.Optional("word_order", default="big"): _ORDER,
    vol.Optional("scale", default=1.0): vol.Coerce(float),
    vol.Optional("offset", default=0.0): vol.Coerce(float),
    vol.Optional("size"): _REGISTER_SIZE,
}, extra=vol.ALLOW_EXTRA)

READ_REGISTER_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("address"): _REGISTER_ADDRESS,
    vol.Optional("register_type", default="holding"): _REGISTER_TYPE,
    vol.Optional("data_type", default="uint16"): vol.All(cv.string, vol.Lower, vol.In(_MODBUS_DATA_TYPES)),
    vol.Optional("byte_order", default="big"): _ORDER,
    vol.Optional("word_order", default="big"): _ORDER,
    vol.Optional("scale", default=1.0): vol.Coerce(float),
    vol.Optional("offset", default=0.0): vol.Coerce(float),
    vol.Optional("size"): _REGISTER_SIZE,
    vol.Optional("raw", default=False): cv.boolean,
}, extra=vol.ALLOW_EXTRA)

_SNMP_OID = vol.All(cv.string, vol.Strip, vol.Length(min=1, max=512))

READ_SNMP_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("oid"): _SNMP_OID,
    vol.Optional("data_type", default="string"): vol.All(cv.string, vol.Lower, vol.In(_SNMP_DATA_TYPES)),
    vol.Optional("read_mode"): vol.In(["get", "walk"]),
    vol.Optional("raw", default=False): cv.boolean,
}, extra=vol.ALLOW_EXTRA)

WRITE_SNMP_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("oid"): _SNMP_OID,
    vol.Required("value"): _VALUE,
    vol.Optional("data_type", default="string"): vol.All(cv.string, vol.Lower, vol.In(_SNMP_DATA_TYPES)),
}, extra=vol.ALLOW_EXTRA)

READ_MQTT_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("topic"): _mqtt_topic,
    vol.Optional("wait_time", default=5.0): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=60)),
}, extra=vol.ALLOW_EXTRA)

WRITE_MQTT_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("topic"): _mqtt_publish_topic,
    vol.Required("payload"): vol.Any(bool, int, float, cv.string, dict, list),
    vol.Optional("qos", default=0): _QOS,
    vol.Optional("retain", default=False): cv.boolean,
}, extra=vol.ALLOW_EXTRA)

READ_BACNET_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("address"): _bacnet_address,
    vol.Optional("data_type"): vol.In(_BACNET_DATA_TYPES),
    vol.Optional("device_instance"): vol.All(vol.Coerce(int), vol.Range(min=0, max=4194303)),
}, extra=vol.ALLOW_EXTRA)

WRITE_BACNET_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("address"): _bacnet_address,
    vol.Required("value"): _VALUE,
    vol.Optional("data_type"): vol.In(_BACNET_DATA_TYPES),
    vol.Optional("priority", default=8): _PRIORITY,
    vol.Optional("device_instance"): vol.All(vol.Coerce(int), vol.Range(min=0, max=4194303)),
}, extra=vol.ALLOW_EXTRA)

ADD_ENTITY_SCHEMA = vol.Schema({
    **_TARGET_FIELDS,
    vol.Required("name"): vol.All(cv.string, vol.Strip, vol.Length(min=1, max=100)),
    vol.Required("address"): vol.All(vol.Coerce(str), vol.Strip, vol.Length(min=1, max=1024)),
    vol.Optional("data_type"): vol.All(cv.string, vol.Lower, vol.Length(max=32)),
    vol.Optional("rw", default="read"): vol.In(["read", "write", "rw"]),
    vol.Optional("scale", default=1.0): vol.Coerce(float),
    vol.Optional("offset", default=0.0): vol.Coerce(float),
    vol.Optional("slave_id"): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
    vol.Optional("register_type", default="holding"): _REGISTER_TYPE,
    vol.Optional("byte_order", default="big"): _ORDER,
    vol.Optional("word_order", default="big"): _ORDER,
    vol.Optional("size"): _REGISTER_SIZE,
    vol.Optional("read_mode", default="get"): vol.In(["get", "walk"]),
    vol.Optional("qos", default=0): _QOS,
    vol.Optional("retain", default=False): cv.boolean,
    vol.Optional("write_priority"): _PRIORITY,
    vol.Optional("format"): _format_string,
    vol.Optional("options"): vol.Any(dict, cv.string),
    vol.Optional("device_class"): _SHORT_TEXT,
    vol.Optional("state_class"): _SHORT_TEXT,
    vol.Optional("entity_category"): _SHORT_TEXT,
    vol.Optional("icon"): _SHORT_TEXT,
    vol.Optional("unit"): _SHORT_TEXT,
    vol.Optional("min"): vol.Coerce(float),
    vol.Optional("max"): vol.Coerce(float),
    vol.Optional("step"): vol.All(vol.Coerce(float), vol.Range(min=0, min_included=False)),
}, extra=vol.ALLOW_EXTRA)


def _first(value):
    """First item of a list, or the value itself."""
    if isinstance(value, (list, tuple, set)):
        return next(iter(value), None)
    return value


def _json_safe(value):
    """Make a protocol value safe to return in a service response."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def _default_bacnet_data_type(address: str) -> str:
    """Data type that fits a BACnet address, for ad-hoc reads and writes."""
    object_type = address.partition(":")[0]
    property_name = address.rpartition(":")[2]
    if property_name.strip().lower() != "presentvalue":
        # Names, descriptions, units, flags ... are returned as they are
        return "string"
    object_type = object_type.lower()
    if object_type.startswith("binary"):
        return "boolean"
    if object_type.startswith("multistate"):
        return "unsigned"
    return "float"


def _entity_key(name) -> str:
    """Key an entity's value is stored under (must match the entity managers)."""
    return str(name or "").lower().strip().replace(" ", "_")


async def async_setup_services(hass: HomeAssistant) -> None:
    """Set up protocol-agnostic services."""

    def _admin_only(handler):
        """Only let administrators and automations call a service.

        A script started by a user runs as that user, so it needs an
        administrator too.

        These services read and write arbitrary registers, OIDs, topics and
        BACnet properties and change the configuration, so they are not for
        every logged-in user.
        """
        async def wrapper(call: ServiceCall):
            if call.context.user_id:
                user = await hass.auth.async_get_user(call.context.user_id)
                if user is None or not user.is_admin:
                    raise Unauthorized(context=call.context)
            return await handler(call)

        return wrapper

    def _get_coordinator(call: ServiceCall, protocol: str | None = None):
        """Find the right coordinator for a service call."""
        coordinator = _find_coordinator(call)
        if protocol and coordinator.protocol_name != protocol:
            raise HomeAssistantError(
                f"This service needs a {protocol} hub, but the selected device "
                f"is a {coordinator.protocol_name} hub"
            )
        return coordinator

    def _find_coordinator(call: ServiceCall):
        coordinators = hass.data[DOMAIN]["coordinators"]

        # Priority 1: device_id from service data (sent by card)
        device_id = _first(call.data.get("device_id"))
        if device_id:
            dev_reg = dr.async_get(hass)
            device = dev_reg.async_get(device_id)
            if device:
                # Check device identifiers against known coordinator keys
                for identifier in device.identifiers:
                    if identifier[0] == DOMAIN:
                        coordinator_key = identifier[1]
                        coordinator = coordinators.get(coordinator_key)
                        if coordinator:
                            _LOGGER.debug("Coordinator selected by device_id %s: protocol=%s, key=%s",
                                          device_id, coordinator.protocol_name, coordinator_key)
                            return coordinator

                # Fallback: check config entries
                for entry_id in device.config_entries:
                    coordinator = coordinators.get(entry_id)
                    if coordinator:
                        _LOGGER.debug("Coordinator selected by device_id %s (entry fallback): protocol=%s, entry=%s",
                                      device_id, coordinator.protocol_name, entry_id)
                        return coordinator
                raise HomeAssistantError(f"No active coordinator found for device {device_id}")

        # Priority 2: Fallback to entity_id (a service target arrives here too)
        entity_id = _first(call.data.get("entity_id"))

        if entity_id:
            ent_reg = er.async_get(hass)
            entity_entry = ent_reg.async_get(entity_id)
            if entity_entry and entity_entry.config_entry_id:
                entry_id = entity_entry.config_entry_id
                # Try to find coordinator by the entity's device
                if entity_entry.device_id:
                    dev_reg = dr.async_get(hass)
                    device = dev_reg.async_get(entity_entry.device_id)
                    if device:
                        for identifier in device.identifiers:
                            if identifier[0] == DOMAIN:
                                coordinator = coordinators.get(identifier[1])
                                if coordinator:
                                    return coordinator
                # Fallback to entry_id
                coordinator = coordinators.get(entry_id)
                if coordinator:
                    _LOGGER.debug("Coordinator selected by entity_id %s: protocol=%s", entity_id, coordinator.protocol_name)
                    return coordinator

        raise HomeAssistantError("No coordinator found – provide device_id or valid entity_id")

    async def handle_add_entity(call: ServiceCall):
        """Service to add a new entity to the integration configuration."""
        try:
            # The hub entity arrives as entity_id (card) or as the service target
            entity_id = _first(call.data.get("entity_id"))
            if not entity_id:
                raise HomeAssistantError("No target entity provided")

            # Get config entry from entity
            entity_registry = er.async_get(hass)
            entity_entry = entity_registry.async_get(entity_id)
            entry_id = entity_entry.config_entry_id if entity_entry else None

            if not entry_id:
                raise HomeAssistantError("Could not find config entry for target entity")

            entry = hass.config_entries.async_get_entry(entry_id)
            if not entry or entry.domain != DOMAIN:
                raise HomeAssistantError("Invalid config entry")

            # Determine protocol and config key
            protocol = entry.data.get(CONF_PROTOCOL, CONF_PROTOCOL_MODBUS)

            # Work on a deep copy: Home Assistant only saves the entry (and tells
            # listeners) when the new options differ from the stored ones.
            current_options = copy.deepcopy(dict(entry.options))

            # Support slave_id parameter for multi-slave Modbus
            target_slave_id = call.data.get("slave_id")

            # If slave_id not provided, try to extract from hub entity's unique_id or entity_id
            # Hub entity unique_id format: {entry_id}_slave_{slave_id}_{protocol}_hub
            # Hub entity_id format: sensor.slave_{slave_id}_{protocol}_hub
            if protocol == CONF_PROTOCOL_MODBUS and target_slave_id is None:
                # Try unique_id first (more reliable)
                if entity_entry.unique_id:
                    match = re.search(r'_slave_(\d+)_', entity_entry.unique_id)
                    if match:
                        target_slave_id = int(match.group(1))
                        _LOGGER.debug("Extracted slave_id %d from unique_id: %s",
                                     target_slave_id, entity_entry.unique_id)
                # Fallback to entity_id pattern
                if target_slave_id is None:
                    match = re.search(r'slave_(\d+)_', entity_id)
                    if match:
                        target_slave_id = int(match.group(1))
                        _LOGGER.debug("Extracted slave_id %d from entity_id: %s",
                                     target_slave_id, entity_id)

            # Find the list the new entity belongs in (inside current_options)
            if protocol == CONF_PROTOCOL_MODBUS:
                slaves = current_options.get(CONF_SLAVES) or []
                if slaves:
                    # Find the target slave
                    slave_idx = 0
                    if target_slave_id is not None:
                        target_slave_id = int(target_slave_id)
                        for i, s in enumerate(slaves):
                            if s.get("slave_id") == target_slave_id:
                                slave_idx = i
                                break
                        else:
                            # Slave ID from entity not found in slaves list - log warning and use first slave
                            _LOGGER.warning("Slave ID %d not found in slaves list, using first slave",
                                          target_slave_id)
                    target_slave_id = slaves[slave_idx].get("slave_id")
                    entities = slaves[slave_idx].setdefault("registers", [])
                else:
                    # Old structure fallback
                    entities = current_options.setdefault(CONF_REGISTERS, [])
            elif protocol == CONF_PROTOCOL_BACNET and current_options.get(CONF_BACNET_DEVICES):
                # BACnet keeps its entities per device
                entities = current_options[CONF_BACNET_DEVICES][0].setdefault("entities", [])
            else:
                # SNMP, MQTT (and BACnet's old structure)
                entities = current_options.setdefault(CONF_ENTITIES, [])

            # Build new entity config
            name = call.data["name"]
            address = call.data["address"]
            default_data_type = {
                CONF_PROTOCOL_MODBUS: "uint16",
                CONF_PROTOCOL_BACNET: "float",
            }.get(protocol, "string")

            new_entity = {
                "name": name,
                "address": address,
                "data_type": call.data.get("data_type") or default_data_type,
                "rw": call.data["rw"],
                "scale": call.data["scale"],
                "offset": call.data["offset"],
            }

            # Add protocol-specific fields
            if protocol == CONF_PROTOCOL_MODBUS:
                try:
                    new_entity["address"] = _REGISTER_ADDRESS(address)
                except vol.Invalid as err:
                    raise HomeAssistantError(
                        f"'{address}' is not a Modbus register address (0-65535)"
                    ) from err
                if new_entity["data_type"] not in _MODBUS_DATA_TYPES:
                    raise HomeAssistantError(f"Unknown Modbus data type '{new_entity['data_type']}'")

                new_entity.update({
                    "register_type": call.data["register_type"],
                    "byte_order": call.data["byte_order"],
                    "word_order": call.data["word_order"],
                })
                # Fixed-size types define their own size; strings use the given one
                new_entity["size"] = register_count({**new_entity, "size": call.data.get("size", 1)})
            elif protocol == CONF_PROTOCOL_SNMP:
                new_entity["read_mode"] = call.data["read_mode"]
            elif protocol == CONF_PROTOCOL_MQTT:
                _mqtt_topic(address)
                new_entity["qos"] = call.data["qos"]
                new_entity["retain"] = call.data["retain"]
            elif protocol == CONF_PROTOCOL_BACNET:
                try:
                    new_entity["address"] = _bacnet_address(address)
                except vol.Invalid as err:
                    raise HomeAssistantError(str(err)) from err
                new_entity["write_priority"] = call.data.get("write_priority", 8)

            # Add optional fields if provided
            for field in ["format", "options", "device_class", "state_class", "entity_category",
                          "icon", "unit", "min", "max", "step"]:
                value = call.data.get(field)
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                new_entity[field] = value

            # Entity values are keyed by name, so the name must be unique on the device
            if any(_entity_key(e.get("name")) == _entity_key(name) for e in entities):
                raise HomeAssistantError(f"An entity named '{name}' already exists on this device")

            # Add the new entity and update the config entry
            entities.append(new_entity)
            hass.config_entries.async_update_entry(entry, options=current_options)

            # Notify entity managers to sync
            async_dispatcher_send(hass, f"{SIGNAL_ENTITY_SYNC}_{entry.entry_id}")
            _LOGGER.debug("Dispatched entity sync signal for entry %s", entry.entry_id)

            # Trigger coordinator refresh so new entity gets data immediately
            if protocol == CONF_PROTOCOL_MODBUS and target_slave_id is not None:
                coordinator_key = f"{entry.entry_id}_slave_{target_slave_id}"
            else:
                coordinator_key = entry.entry_id
            coordinator = hass.data[DOMAIN]["coordinators"].get(coordinator_key)
            if coordinator:
                # Not async_request_refresh(): that is rate limited and could
                # leave the new entity without a value for several seconds
                await coordinator.async_refresh()
                _LOGGER.debug("Triggered coordinator refresh for %s", coordinator_key)

            # Include slave info in log for multi-slave debugging
            slave_info_str = f" (slave {target_slave_id})" if target_slave_id is not None else ""
            _LOGGER.info(
                "Added new entity '%s' at address '%s' to %s%s",
                new_entity["name"],
                new_entity["address"],
                entry.title,
                slave_info_str
            )

            return {
                "success": True,
                "entity_name": new_entity["name"],
                "entity_count": len(entities)
            }

        except HomeAssistantError:
            raise
        except Exception as err:
            _LOGGER.error("Failed to add entity: %s", err, exc_info=True)
            raise HomeAssistantError(f"Failed to add entity: {str(err)}") from err

    def _modbus_entity_config(call: ServiceCall) -> dict:
        return {
            "data_type": call.data["data_type"],
            "byte_order": call.data["byte_order"],
            "word_order": call.data["word_order"],
            "register_type": call.data["register_type"],
            "scale": call.data["scale"],
            "offset": call.data["offset"],
        }

    async def handle_write_register(call: ServiceCall):
        """Modbus write service."""
        coordinator = _get_coordinator(call, CONF_PROTOCOL_MODBUS)

        address = str(call.data["address"])
        value = call.data["value"]
        entity_config = _modbus_entity_config(call)

        if entity_config["register_type"] == "auto":
            # Find out what lives at this address before writing to it
            meta: dict = {}
            await coordinator.async_read_entity(
                address=address,
                entity_config=entity_config,
                size=1,
                raw=True,
                meta=meta,
            )
            if not meta.get("detected_type"):
                raise HomeAssistantError(
                    f"Could not detect the register type at address {address} – "
                    "set register_type to 'holding' or 'coil'"
                )
            entity_config["register_type"] = meta["detected_type"]

        if entity_config["register_type"] not in ("holding", "coil"):
            raise HomeAssistantError(
                f"Address {address} is a read-only {entity_config['register_type']} register – "
                "only holding registers and coils can be written"
            )

        if entity_config["data_type"] == "string":
            # Number of registers: as given, else just enough for the text
            entity_config["size"] = call.data.get("size") or max(1, (len(str(value)) + 1) // 2)

        success = await coordinator.async_write_entity(
            address=address,
            value=value,
            entity_config=entity_config,
        )

        if not success:
            raise HomeAssistantError(f"Write failed for address {address} – see the log for details")

    async def handle_read_register(call: ServiceCall):
        """Modbus read service."""
        coordinator = _get_coordinator(call, CONF_PROTOCOL_MODBUS)

        entity_config = _modbus_entity_config(call)
        meta: dict = {}

        value = await coordinator.async_read_entity(
            address=str(call.data["address"]),
            entity_config=entity_config,
            size=call.data.get("size"),
            raw=call.data["raw"],
            meta=meta,
        )

        if value is None:
            raise HomeAssistantError(f"Failed to read address {call.data['address']}")

        response = {"value": _json_safe(value)}
        if entity_config["register_type"] == "auto" and meta.get("detected_type"):
            # Tells the caller which type an "auto" read found
            response["detected_type"] = meta["detected_type"]
        return response

    async def handle_read_snmp(call: ServiceCall):
        """SNMP read service."""
        coordinator = _get_coordinator(call, CONF_PROTOCOL_SNMP)

        oid = call.data["oid"]
        entity_config = {
            "data_type": call.data["data_type"],
            "address": oid,  # SNMP uses OID as address
        }

        value = await coordinator.async_read_entity(
            address=oid,
            entity_config=entity_config,
            read_mode=call.data.get("read_mode"),
            raw=call.data["raw"],
        )

        if value is None:
            raise HomeAssistantError(f"Failed to read OID {oid}")

        return {"value": _json_safe(value)}

    async def handle_write_snmp(call: ServiceCall):
        """SNMP write service."""
        coordinator = _get_coordinator(call, CONF_PROTOCOL_SNMP)

        oid = call.data["oid"]
        value = call.data["value"]
        entity_config = {
            "data_type": call.data["data_type"],
            "address": oid,
        }

        _LOGGER.debug(
            "write_snmp service: oid=%s, value=%r, data_type=%s",
            oid, value, entity_config["data_type"]
        )

        success = await coordinator.async_write_entity(
            address=oid,
            value=value,
            entity_config=entity_config,
        )

        if not success:
            raise HomeAssistantError(f"Failed to write to OID {oid} – see the log for details")

    async def handle_read_mqtt(call: ServiceCall):
        """MQTT read service."""
        coordinator = _get_coordinator(call, CONF_PROTOCOL_MQTT)

        topic = call.data["topic"]

        value = await coordinator.async_read_entity(
            address=topic,
            entity_config={"data_type": "string"},
            wait_time=call.data["wait_time"],
        )

        if value is None:
            raise HomeAssistantError(f"Failed to read MQTT topic {topic} (timeout or no data)")

        return {"value": _json_safe(value)}

    async def handle_write_mqtt(call: ServiceCall):
        """MQTT write/publish service."""
        coordinator = _get_coordinator(call, CONF_PROTOCOL_MQTT)

        topic = call.data["topic"]
        payload = call.data["payload"]
        # Structured payloads are published as JSON
        data_type = "json" if isinstance(payload, (dict, list)) else "string"

        success = await coordinator.async_write_entity(
            address=topic,
            value=payload,
            entity_config={"data_type": data_type},
            qos=call.data["qos"],
            retain=call.data["retain"],
        )

        if not success:
            raise HomeAssistantError(f"Failed to publish to MQTT topic {topic}")

        return {"success": True}

    async def handle_read_bacnet(call: ServiceCall):
        """BACnet read service."""
        coordinator = _get_coordinator(call, CONF_PROTOCOL_BACNET)

        address = call.data["address"]
        entity_config = {
            "address": address,
            "data_type": call.data.get("data_type") or _default_bacnet_data_type(address),
            "device_instance": call.data.get("device_instance"),
        }
        value = None
        try:
            value = await coordinator.async_read_entity(
                address=address,
                entity_config=entity_config,
            )
        except Exception as err:
            _LOGGER.debug("BACnet Read failed with error: %s", err)
        if value is None:
            raise HomeAssistantError(f"Failed to read BACnet address {address}")

        return {"value": _json_safe(value)}

    async def handle_write_bacnet(call: ServiceCall):
        """BACnet write service."""
        coordinator = _get_coordinator(call, CONF_PROTOCOL_BACNET)

        address = call.data["address"]
        value = call.data["value"]
        entity_config = {
            "address": address,
            "data_type": call.data.get("data_type") or _default_bacnet_data_type(address),
            "priority": call.data["priority"],  # BACnet write priority
            "device_instance": call.data.get("device_instance"),
        }

        _LOGGER.debug(
            "write_bacnet service: address=%s, value=%r, priority=%s",
            address, value, entity_config.get("priority")
        )
        success = False
        try:
            success = await coordinator.async_write_entity(
                address=address,
                value=value,
                entity_config=entity_config,
            )
        except Exception as err:
            _LOGGER.debug("BACnet write failed with error: %s", err)

        if not success:
            raise HomeAssistantError(f"Failed to write to BACnet address {address}")

        return {"success": True}

    services = [
        ("write_register", handle_write_register, WRITE_REGISTER_SCHEMA, SupportsResponse.NONE),
        ("read_register", handle_read_register, READ_REGISTER_SCHEMA, SupportsResponse.ONLY),
        ("read_snmp", handle_read_snmp, READ_SNMP_SCHEMA, SupportsResponse.ONLY),
        ("write_snmp", handle_write_snmp, WRITE_SNMP_SCHEMA, SupportsResponse.NONE),
        ("add_entity", handle_add_entity, ADD_ENTITY_SCHEMA, SupportsResponse.OPTIONAL),
        ("read_mqtt", handle_read_mqtt, READ_MQTT_SCHEMA, SupportsResponse.OPTIONAL),
        ("write_mqtt", handle_write_mqtt, WRITE_MQTT_SCHEMA, SupportsResponse.OPTIONAL),
        ("read_bacnet", handle_read_bacnet, READ_BACNET_SCHEMA, SupportsResponse.ONLY),
        ("write_bacnet", handle_write_bacnet, WRITE_BACNET_SCHEMA, SupportsResponse.OPTIONAL),
    ]
    for name, handler, schema, supports_response in services:
        hass.services.async_register(
            DOMAIN,
            name,
            _admin_only(handler),
            schema=schema,
            supports_response=supports_response,
        )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # Unload the platforms first, while the coordinators still exist
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    domain_data = hass.data[DOMAIN]
    coordinators = domain_data["coordinators"]

    # Remove every coordinator of this entry (one per Modbus slave, plus the
    # backward-compatible entry_id alias)
    keys = set(domain_data.get("entry_coordinator_keys", {}).pop(entry.entry_id, []))
    keys.add(entry.entry_id)
    keys.update(key for key in coordinators if key.startswith(f"{entry.entry_id}_slave_"))
    removed = [coordinators.pop(key) for key in keys if key in coordinators]

    def _connection(client):
        # Modbus wrappers of several slaves (or hubs) can share one connection
        return getattr(client, "raw_client", client)

    remaining = {id(_connection(c.client)) for c in coordinators.values()}
    closed: set[int] = set()
    for coordinator in removed:
        connection_id = id(_connection(coordinator.client))
        if connection_id in remaining or connection_id in closed:
            continue
        closed.add(connection_id)
        try:
            await coordinator.client.disconnect()
        except Exception as err:
            _LOGGER.debug("Error closing client: %s", err)

    # Drop closed Modbus connections from the pool, so a later setup (possibly
    # with changed settings) starts with a fresh one
    pool = domain_data.get("connections", {})
    for key in [k for k, connection in pool.items() if id(connection) in closed]:
        pool.pop(key, None)

    # Clean up entity managers and their signal subscriptions
    if "entity_managers" in domain_data:
        managers = domain_data["entity_managers"].pop(entry.entry_id, [])
        for manager in managers:
            if hasattr(manager, '_unsub_dispatcher') and manager._unsub_dispatcher:
                manager._unsub_dispatcher()
        _LOGGER.debug("Cleaned up %d entity managers for entry %s", len(managers), entry.entry_id)

    return True
