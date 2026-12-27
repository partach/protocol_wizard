# custom_components/protocol_wizard/protocols/snmp/coordinator.py
"""SNMP protocol coordinator implementation."""
from __future__ import annotations

import logging
from typing import Any
from datetime import timedelta
import asyncio
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import UpdateFailed

from ..base import BaseProtocolCoordinator
from .. import ProtocolRegistry
from .client import SNMPClient
from .const import CONF_ENTITIES, oid_key

_LOGGER = logging.getLogger(__name__)

_NUMERIC_TYPES = ("integer", "counter32", "counter64", "gauge32", "timeticks", "float")


def _walk_lines(walk_results: list) -> list[str]:
    """Format walk results as "oid = value" lines."""
    lines = []
    for item in walk_results:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            oid_str, value = item
            value = value.prettyPrint() if hasattr(value, "prettyPrint") else value
            lines.append(f"{oid_str} = {value}")
        else:
            lines.append(str(item))
    return lines


@ProtocolRegistry.register("snmp")
class SNMPCoordinator(BaseProtocolCoordinator):
    """SNMP protocol coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: SNMPClient,
        config_entry: ConfigEntry,
        update_interval: timedelta,
    ):
        """Initialize SNMP coordinator."""
        super().__init__(
            hass=hass,
            client=client,
            config_entry=config_entry,
            update_interval=update_interval,
            name="SNMP Monitor",
        )
        self.protocol_name = "snmp"
        self._lock = asyncio.Lock()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch latest data from configured SNMP entities."""
        entities = self.my_config_entry.options.get(CONF_ENTITIES, [])

        # Raising marks the entities unavailable instead of "unknown"
        if not await self._async_connect():
            raise UpdateFailed("SNMP device is not responding")
        if not entities:
            return {}

        new_data = {}
        failed_count = 0
        consecutive_failures = 0
        max_consecutive_failures = 2
        # Also limit total failures to prevent long update cycles
        max_total_failures = min(5, max(2, len(entities) // 3))

        async with self._lock:
            for entity in entities:
                # The last request got no answer at all: the device is gone, and
                # every further request would only wait for another timeout
                if not self.client.is_connected:
                    break

                # Early abort if device is clearly dead (consecutive failures)
                if consecutive_failures >= max_consecutive_failures:
                    _LOGGER.warning(
                        "[SNMP] Too many consecutive failures (%d) — aborting update cycle",
                        max_consecutive_failures
                    )
                    break

                # Also abort if too many total failures (even if not consecutive)
                if failed_count >= max_total_failures:
                    _LOGGER.warning(
                        "[SNMP] Too many total failures (%d/%d) — aborting update cycle",
                        failed_count, len(entities)
                    )
                    break

                read_mode = entity.get("read_mode", "get")
                oid = entity.get("address")

                try:
                    key = oid_key(entity["name"])
                    oid = entity["address"]
                    if read_mode == "walk":
                        walk_results = await self.client.walk(oid)

                        if not walk_results:
                            new_data[key] = "No results"
                            new_data[f"{key}_raw"] = []  # empty list
                            failed_count += 1
                            consecutive_failures += 1
                        else:
                            consecutive_failures = 0  # reset on success
                            # Simple, straight OID = value dump
                            walk_lines = _walk_lines(walk_results)

                            new_data[key] = f"Attr.({len(walk_lines)} lines)"
                            new_data[f"{key}_raw"] = walk_lines
                    else:
                        raw_value = await self.client.read(oid)
                        if raw_value is None:
                            failed_count += 1
                            consecutive_failures += 1
                            continue
                        consecutive_failures = 0  # reset on success
                        # Decode / format
                        decoded = self._decode_value(raw_value, entity)
                        formatted = self._format_value(decoded, entity)
                        new_data[key] = formatted

                except Exception as err:
                    _LOGGER.error("Error processing %s %s: %s", read_mode, oid, err)
                    failed_count += 1
                    consecutive_failures += 1

        if not self.client.is_connected:
            raise UpdateFailed("SNMP device stopped responding")

        # Log summary if there were failures
        if failed_count > 0:
            _LOGGER.info("[SNMP] Update completed with %d/%d failures", failed_count, len(entities))

        return new_data

    def _decode_value(self, raw_value: Any, entity_config: dict) -> Any | None:
        """Decode SNMP value to Python type with scale/offset support."""
        if raw_value is None:
            return None

        try:
            # pysnmp returns typed objects — convert to basic Python types
            if hasattr(raw_value, "prettyPrint"):
                decoded = raw_value.prettyPrint()
            else:
                decoded = str(raw_value)

            # Attempt numeric conversion based on data_type
            data_type = entity_config.get("data_type", "string").lower()

            if data_type in ("integer", "counter32", "counter64", "gauge32", "timeticks"):
                try:
                    decoded = int(decoded)
                except (ValueError, TypeError):
                    _LOGGER.warning("Failed to convert %s to int for %s", decoded, entity_config.get("name"))
                    return None
            elif data_type == "float":
                try:
                    decoded = float(decoded)
                except (ValueError, TypeError):
                    return None

            # Apply scale and offset (only for numeric values)
            if isinstance(decoded, (int, float)):
                scale = entity_config.get("scale", 1.0)
                offset = entity_config.get("offset", 0.0)
                # Leave whole numbers whole (a counter stays 42, not 42.0, and
                # 64-bit counters keep their full precision)
                if scale != 1 or offset != 0:
                    decoded = decoded * scale + offset

            return decoded

        except Exception as err:
            _LOGGER.error("Decode error for OID %s: %s", entity_config.get("address"), err)
            return None

    def _encode_value(self, value: Any, entity_config: dict) -> Any:
        """Encode Python value for SNMP SET (reverse scale/offset).

        Returns a plain Python value; the client wraps it in the SNMP type
        that matches the entity's data_type.
        """
        try:
            data_type = str(entity_config.get("data_type", "string")).lower()

            if data_type in _NUMERIC_TYPES:
                if isinstance(value, bool):
                    value = int(value)
                elif isinstance(value, str):
                    value = float(value.strip())

                # Reverse scale/offset
                scale = entity_config.get("scale", 1.0)
                offset = entity_config.get("offset", 0.0)
                if scale not in (0, None):
                    value = (value - (offset or 0.0)) / scale

                if data_type != "float":
                    value = int(round(float(value)))

            return value

        except Exception as err:
            _LOGGER.error("Encode error for %s: %s", entity_config.get("name"), err)
            return None

    async def async_read_entity(
        self,
        address: str,
        entity_config: dict,
        **kwargs,
    ) -> Any | None:
        """Read a single SNMP OID (used by services).

        A scalar OID is read with GET and decoded using data_type. If there is
        nothing at the OID itself (or read_mode is "walk"), the subtree is
        walked and returned as "oid = value" lines.
        """
        if not await self._async_connect():
            return None

        raw = kwargs.get("raw", False)
        read_mode = kwargs.get("read_mode") or entity_config.get("read_mode") or "get"

        async with self._lock:
            try:
                if read_mode != "walk":
                    raw_value = await self.client.read(address)
                    if raw_value is not None:
                        if raw:
                            return {
                                "value": raw_value.prettyPrint() if hasattr(raw_value, "prettyPrint") else str(raw_value),
                                "type": type(raw_value).__name__,
                                "oid": address,
                            }
                        return self._decode_value(raw_value, entity_config)

                    if not self.client.is_connected:
                        return None

                # Subtree: walk it
                walk_results = await self.client.walk(address)
                if not walk_results:
                    return None

                lines = _walk_lines(walk_results)
                if raw:
                    return {"value": lines, "type": "walk", "oid": address}
                return "\n".join(lines)

            except Exception as err:
                _LOGGER.error("Service read failed for OID %s: %s", address, err)
                return None

    async def async_write_entity(
        self,
        address: str,
        value: Any,
        entity_config: dict,
        **kwargs,
    ) -> bool:
        """Write to a single SNMP OID."""
        if not await self._async_connect():
            return False

        try:
            encoded = self._encode_value(value, entity_config)
            if encoded is None:
                return False

            async with self._lock:
                success = await self.client.write(
                    address,
                    encoded,
                    data_type=entity_config.get("data_type", "string"),
                )

            if success:
                # Immediate refresh so UI updates instantly
                await self.async_request_refresh()

            return success

        except Exception as err:
            _LOGGER.error("Write failed for OID %s: %s", address, err)
            return False
