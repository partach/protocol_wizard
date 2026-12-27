#------------------------------------------
#-- protocol modbus coordinator.py protocol wizard
#------------------------------------------
"""Modbus protocol coordinator implementation."""
from __future__ import annotations

import copy
import logging
import asyncio
from typing import Any
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import UpdateFailed
from pymodbus.client.mixin import ModbusClientMixin
from .client import ModbusClient

from ..base import BaseProtocolCoordinator
from .. import ProtocolRegistry
from .const import (
    CONF_DETECTED_REGISTER_TYPE,
    REGISTER_TYPES,
    TYPE_SIZES,
    reg_key,
    register_count,
    swap_bytes,
)
from ...const import CONF_REGISTERS,CONF_SLAVES

_LOGGER = logging.getLogger(__name__)


def _order(value: Any) -> str:
    """Normalise a byte/word order setting to pymodbus' "big" / "little"."""
    return "little" if str(value or "big").lower() == "little" else "big"


@ProtocolRegistry.register("modbus")
class ModbusCoordinator(BaseProtocolCoordinator):
    """Modbus protocol coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: ModbusClient,
        config_entry: ConfigEntry,
        update_interval: timedelta,
    ):
        """Initialize Modbus coordinator."""
        super().__init__(
            hass=hass,
            client=client,
            config_entry=config_entry,
            update_interval=update_interval,
            name="Modbus Wizard",
        )

        self.protocol_name = "modbus"
        self._lock = asyncio.Lock()
        # Register types found for entities configured as "auto",
        # keyed by (entity key, address)
        self._detected_types: dict[tuple[str, int], str] = {}

    # ----------------------------------------------------------------
    # Connection Management with Recovery
    # ----------------------------------------------------------------
    async def _async_connect_unlocked(self) -> bool:
        """
        Ensure client is connected, with automatic recovery after errors.
        MUST be called while holding self._lock to prevent race conditions.
        """
        # Check if reconnection is needed due to previous errors (shared across all slaves)
        if self.client.needs_reconnect:
            slave_id = getattr(self, 'slave_id', '?')
            _LOGGER.info("[Modbus] Shared connection recovery needed (triggered by slave %s poll), attempting reconnect...", slave_id)
            return await self.client.reconnect()

        # Check if already connected
        if self.client.is_connected:
            return True

        # Need to connect
        try:
            return await self.client.connect()
        except Exception as err:
            _LOGGER.error("[Modbus] Failed to connect: %s", err)
            return False

    async def _async_connect(self) -> bool:
        """
        Ensure client is connected (acquires lock internally).
        For use by _async_update_data which handles its own locking for reads.
        """
        # Fast path: if connected and healthy, return immediately (no lock needed)
        if self.client.is_connected and not self.client.needs_reconnect:
            return True

        # Need to do connection work - acquire the bus lock
        async with self._lock:
            return await self._async_connect_unlocked()

    # ----------------------------------------------------------------
    # Entity configuration helpers
    # ----------------------------------------------------------------
    def _configured_entities(self) -> list[dict]:
        """Entities configured for THIS slave."""
        if hasattr(self, 'slave_id') and hasattr(self, 'slave_index'):
            # Multi-slave mode: read from this slave's register list
            slaves = self.my_config_entry.options.get(CONF_SLAVES, [])
            if slaves and self.slave_index < len(slaves):
                entities = slaves[self.slave_index].get('registers', [])
                _LOGGER.debug("Loaded %d entities for slave %d (index %d)",
                             len(entities), self.slave_id, self.slave_index)
                return entities
            _LOGGER.warning("Slave index %d not found, total slaves: %d",
                           self.slave_index, len(slaves))
            return []

        # Backward compatibility: single slave mode, read from global CONF_REGISTERS
        entities = self.my_config_entry.options.get(CONF_REGISTERS, [])
        _LOGGER.debug("Loaded %d entities from CONF_REGISTERS (backward compat)", len(entities))
        return entities

    @staticmethod
    def _detect_key(entity: dict) -> tuple[str, int]:
        return reg_key(str(entity.get("name", ""))), int(entity.get("address", 0))

    def resolve_register_type(self, entity_config: dict) -> str:
        """Register type for an entity, resolving "auto" to the detected type.

        Returns "auto" if the type has not been detected yet.
        """
        register_type = str(entity_config.get("register_type") or "holding").lower()
        if register_type != "auto":
            return register_type

        detected = entity_config.get(CONF_DETECTED_REGISTER_TYPE)
        if not detected:
            try:
                detected = self._detected_types.get(self._detect_key(entity_config))
            except (TypeError, ValueError):
                detected = None
        return detected or "auto"

    def _persist_detected_types(self, entities: list[dict]) -> None:
        """Store newly detected register types in the config entry.

        The stored options are never changed in place: Home Assistant only
        saves (and notifies listeners) when it is handed a changed copy.
        """
        pending: dict[int, str] = {}
        for idx, entity in enumerate(entities):
            if str(entity.get("register_type", "")).lower() != "auto":
                continue
            if entity.get(CONF_DETECTED_REGISTER_TYPE):
                continue
            detected = self._detected_types.get(self._detect_key(entity))
            if detected:
                pending[idx] = detected

        if not pending:
            return

        try:
            entry = self.my_config_entry
            options = copy.deepcopy(dict(entry.options))
            if hasattr(self, 'slave_index') and options.get(CONF_SLAVES):
                target = options[CONF_SLAVES][self.slave_index].get("registers", [])
            else:
                target = options.get(CONF_REGISTERS, [])

            changed = False
            for idx, detected in pending.items():
                if idx >= len(target):
                    continue
                # The list may have been edited while we were polling
                if self._detect_key(target[idx]) != self._detect_key(entities[idx]):
                    continue
                target[idx][CONF_DETECTED_REGISTER_TYPE] = detected
                changed = True

            if changed:
                self.hass.config_entries.async_update_entry(entry, options=options)
                _LOGGER.debug("[Modbus] Stored %d auto-detected register type(s)", len(pending))
        except Exception as err:
            _LOGGER.debug("[Modbus] Could not store detected register types: %s", err)

    # ----------------------------------------------------------------
    # BaseProtocolCoordinator Implementation
    # ----------------------------------------------------------------
    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch latest data from configured entities."""

        entities = self._configured_entities()

        if not entities:
            _LOGGER.debug("No entities to read")
            # Still attempt to connect so hub entity can report accurate status
            async with self._lock:
                await self._async_connect_unlocked()
            return {}

        new_data = {}
        failed_count = 0
        consecutive_failures = 0
        max_consecutive_failures = 2
        # Also limit total failures to prevent long update cycles
        max_total_failures = min(5, max(2, len(entities) // 3))

        # Single lock acquisition for entire update cycle: connect + all reads
        async with self._lock:
            if not await self._async_connect_unlocked():
                # Raising marks the entities unavailable instead of "unknown"
                raise UpdateFailed("Could not connect to Modbus device")
            for entity in entities:
                # Early abort if device is clearly dead (consecutive failures)
                if consecutive_failures >= max_consecutive_failures:
                    _LOGGER.debug(
                        "[Modbus] Too many consecutive failures (%d) — aborting update cycle",
                        max_consecutive_failures
                    )
                    # Reset the connection in case it is stuck - unless another
                    # slave on the same connection is answering, in which case
                    # the connection is fine and only this slave is silent.
                    interval = self.update_interval.total_seconds() if self.update_interval else 10
                    if not self.client.other_slave_recently_ok(max(30.0, 3 * interval)):
                        await self.client.disconnect()
                    break

                # Also abort if too many total failures (even if not consecutive)
                if failed_count >= max_total_failures:
                    _LOGGER.debug(
                        "[Modbus] Too many total failures (%d/%d) — aborting update cycle",
                        failed_count, len(entities)
                    )
                    break

                try:
                    result = await self._read_entity(entity)
                except (KeyError, TypeError, ValueError) as err:
                    # A malformed entity (e.g. from a hand-written template)
                    # must not take the whole device down
                    _LOGGER.warning("[Modbus] Skipping invalid entity '%s': %s",
                                    entity.get("name"), err)
                    result = None

                if result is None:
                    failed_count += 1
                    consecutive_failures += 1
                    continue

                consecutive_failures = 0  # reset on success
                key = reg_key(entity["name"])
                decoded = self._decode_value(result.values, entity)
                formatted = self._format_value(decoded, entity)
                new_data[key] = formatted

        self._persist_detected_types(entities)

        if not new_data:
            raise UpdateFailed(
                f"No response from Modbus device ({failed_count} of {len(entities)} reads failed)"
            )

        # Log if there were failures
        if failed_count > 0:
            _LOGGER.info("[Modbus] Update completed with %d/%d failures", failed_count, len(entities))

        return new_data

    async def _read_entity(self, entity: dict) -> Any | None:
        """Read one entity — handles auto-detect and direct read."""
        address = int(entity["address"])
        count = register_count(entity)
        reg_type = str(entity.get("register_type") or "holding").lower()

        # Debug: verify coordinator and client slave_id match
        coordinator_slave = getattr(self, 'slave_id', '?')
        client_slave = self.client.slave_id
        if coordinator_slave != '?' and int(coordinator_slave) != int(client_slave):
            _LOGGER.error("[Modbus] SLAVE ID MISMATCH! coordinator.slave_id=%s but client.slave_id=%s",
                         coordinator_slave, client_slave)

        if reg_type == "auto":
            # Use an earlier detection if there is one; otherwise probe now.
            # The configuration itself is left untouched.
            reg_type = self.resolve_register_type(entity)

        if reg_type == "auto":
            detected = await self._auto_detect_type(address, count)
            if detected is None:
                return None
            reg_type, result = detected
            self._detected_types[self._detect_key(entity)] = reg_type
        else:
            result = await self._direct_read(reg_type, address, count)

        if result is None or result.isError():
            return None

        self.client.mark_success()

        # Extract values
        if reg_type in ("coil", "discrete"):
            values = result.bits[:count]
        else:
            values = result.registers[:count]

        if not values:
            _LOGGER.warning("Empty response for '%s'", entity["name"])
            return None

        return type("ReadResult", (), {"values": values})()

    async def _auto_detect_type(self, address: int, count: int) -> tuple[str, Any] | None:
        """Try different register types until one succeeds."""
        methods = [
            ("holding", self.client.raw_client.read_holding_registers),
            ("input", self.client.raw_client.read_input_registers),
            ("coil", self.client.raw_client.read_coils),
            ("discrete", self.client.raw_client.read_discrete_inputs),
        ]

        for name, method in methods:
            try:
                result = await method(address=address, count=count, device_id=self.client.slave_id)
                if not result.isError():
                    return name, result
            except Exception:
                continue

        _LOGGER.warning("Auto-detect failed at address %d", address)
        return None

    async def _direct_read(self, reg_type: str, address: int, count: int) -> Any | None:
        """Perform direct read for known register type."""
        method_map = {
            "holding": self.client.raw_client.read_holding_registers,
            "input": self.client.raw_client.read_input_registers,
            "coil": self.client.raw_client.read_coils,
            "discrete": self.client.raw_client.read_discrete_inputs,
        }

        method = method_map.get(reg_type)
        if method is None:
            _LOGGER.error("Unknown register_type '%s'", reg_type)
            return None

        try:
            return await method(address=address, count=count, device_id=self.client.slave_id)
        except Exception as err:
            _LOGGER.debug("Direct read failed for type %s: %s", reg_type, err)
            return None


    def _decode_value(self, raw_value: Any, entity_config: dict) -> Any | None:
        values = raw_value
        if not values:
            return None

        try:
            data_type = str(entity_config.get("data_type", "uint16")).lower()
            word_order = _order(entity_config.get("word_order"))
            byte_order = _order(entity_config.get("byte_order"))

            if isinstance(values[0], bool):
                if len(values) == 1:
                    return bool(values[0])
                return int("".join("1" if b else "0" for b in values[::-1]), 2)

            expected = register_count(entity_config)
            if len(values) < expected:
                return None
            values = list(values[:expected])

            # Byte order within each 16-bit register
            if byte_order == "little":
                values = swap_bytes(values)

            dt_map = {
                "uint16": ModbusClientMixin.DATATYPE.UINT16,
                "int16": ModbusClientMixin.DATATYPE.INT16,
                "uint32": ModbusClientMixin.DATATYPE.UINT32,
                "int32": ModbusClientMixin.DATATYPE.INT32,
                "float32": ModbusClientMixin.DATATYPE.FLOAT32,
                "uint64": ModbusClientMixin.DATATYPE.UINT64,
                "int64": ModbusClientMixin.DATATYPE.INT64,
                "string": ModbusClientMixin.DATATYPE.STRING,
            }
            target_type = dt_map.get(data_type, ModbusClientMixin.DATATYPE.UINT16)

            # pymodbus expects the literal strings "big" / "little" here
            decoded = self.client.raw_client.convert_from_registers(
                registers=values,
                data_type=target_type,
                word_order="big" if data_type == "string" else word_order,
            )

            if data_type == "float32" and isinstance(decoded, float):
                decoded = round(decoded, 6)
            if data_type == "string" and isinstance(decoded, str):
                decoded = decoded.rstrip("\x00").strip()

            if isinstance(decoded, (int, float)):
                scale = entity_config.get("scale", 1)
                offset = entity_config.get("offset", 0)
                decoded = decoded * scale + offset

                # Preserve integer type for integer data types when result is whole number
                if data_type in ("uint16", "int16", "uint32", "int32", "uint64", "int64"):
                    if isinstance(decoded, float) and decoded.is_integer():
                        decoded = int(decoded)

            return decoded

        except Exception as err:
            _LOGGER.error(
                "Error decoding register '%s' at address %s: %s",
                entity_config.get("name"), entity_config.get("address"), err
            )
            return None

    def _encode_value(self, value: Any, entity_config: dict) -> list[int] | bool | None:
        """Encode value for write – full string support for Wizard card/service."""
        data_type = str(entity_config.get("data_type", "uint16")).lower()
        original_value = value
        try:
            register_type = str(entity_config.get("register_type") or "holding").lower()
            word_order = _order(entity_config.get("word_order"))
            byte_order = _order(entity_config.get("byte_order"))

            # Coil handling – accept strings
            if register_type == "coil":
                if isinstance(value, str):
                    stripped = value.strip().lower()
                    if stripped in ("true", "1", "on", "yes"):
                        return True
                    if stripped in ("false", "0", "off", "no"):
                        return False
                    _LOGGER.error("Invalid coil value '%s' – use true/false, 1/0, on/off", value)
                    return None
                return bool(value)

            # Text registers: pad/cut to the entity's register count
            if data_type == "string":
                count = register_count(entity_config)
                registers = list(self.client.raw_client.convert_to_registers(
                    value=str(value),
                    data_type=ModbusClientMixin.DATATYPE.STRING,
                    word_order="big",
                ))
                registers = (registers + [0] * count)[:count]
                return swap_bytes(registers) if byte_order == "little" else registers

            # Numeric registers – handle string input including true/false
            if isinstance(value, str):
                stripped = value.strip().lower()
                if stripped in ("true", "1", "on", "yes"):
                    value = 1.0
                elif stripped in ("false", "0", "off", "no"):
                    value = 0.0
                else:
                    try:
                        value = float(value)
                    except ValueError:
                        _LOGGER.error("Cannot convert string '%s' to number for data_type %s", original_value, data_type)
                        return None

            # Apply reverse scale/offset
            scale = entity_config.get("scale", 1.0)
            offset = entity_config.get("offset", 0.0)
            if scale != 0:
                try:
                    value = (value - offset) / scale
                except Exception as err:
                    _LOGGER.error("Scale/offset failed for value %s: %s", original_value, err)
                    return None

            # Single register integer
            if data_type in ("uint16", "int16"):
                try:
                    value = int(round(float(value)))
                except Exception:
                    _LOGGER.error("Failed to convert to int for %s: %s", data_type, original_value)
                    return None
                if data_type == "int16":
                    # Clamp to the signed range first, then two's complement
                    value = max(-32768, min(32767, value))
                    if value < 0:
                        value += 65536
                else:
                    value = max(0, min(65535, value))
                registers = [value]
                return swap_bytes(registers) if byte_order == "little" else registers

            # Multi-register types
            dt_map = {
                "uint32": ModbusClientMixin.DATATYPE.UINT32,
                "int32": ModbusClientMixin.DATATYPE.INT32,
                "float32": ModbusClientMixin.DATATYPE.FLOAT32,
                "uint64": ModbusClientMixin.DATATYPE.UINT64,
                "int64": ModbusClientMixin.DATATYPE.INT64,
            }
            target_type = dt_map.get(data_type, ModbusClientMixin.DATATYPE.UINT16)

            if target_type == ModbusClientMixin.DATATYPE.FLOAT32:
                value = float(value)
            else:
                value = int(round(float(value)))
        except Exception as err:
            _LOGGER.error("Encoding error %s (%s): %s", original_value, data_type, err)
            return None

        try:
            # pymodbus expects the literal strings "big" / "little" here
            registers = list(self.client.raw_client.convert_to_registers(
                value=value,
                data_type=target_type,
                word_order=word_order,
            ))
            return swap_bytes(registers) if byte_order == "little" else registers
        except Exception as err:
            _LOGGER.error("pymodbus convert_to_registers failed for %s (%s): %s", original_value, data_type, err)
            return None
    # ----------------------------------------------------------------------------
    # the service read method (naming a bit close to later refactoring above...
    #------------------------------------------------------------------------------

    async def async_read_entity(self, address: str, entity_config: dict, **kwargs) -> Any | None:
        """Read one address on request (service / card).

        Kwargs:
            size: number of registers/bits (defaults to the data type's size)
            raw: return the undecoded registers
            meta: optional dict; receives "detected_type" for an auto read
        """
        from pymodbus.exceptions import ModbusIOException

        addr = int(address)
        size = int(kwargs.get("size") or register_count(entity_config))
        data_type = str(entity_config.get("data_type", "uint16")).lower()
        if data_type != "string" and not kwargs.get("raw"):
            # A 32/64-bit value needs all of its registers to decode
            size = max(size, TYPE_SIZES.get(data_type, 1))
        reg_type = kwargs.get("register_type") or entity_config.get("register_type", "holding")
        raw = kwargs.get("raw", False)
        meta = kwargs.get("meta")

        # Single lock acquisition for entire operation: connect + read
        # This prevents race conditions when multiple slaves share the same connection
        async with self._lock:
            # Check/repair connection while holding lock
            if not await self._async_connect_unlocked():
                return None

            values = None
            detected_type = reg_type

            try:
                # If explicitly not auto, just read once
                if reg_type != "auto":
                    values = await self.client.read(address=address, count=size, register_type=reg_type)

                else:
                    # Proper auto-detect: try in sensible order (same as bulk)
                    for test_type in REGISTER_TYPES:
                        try:
                            test_values = await self.client.read(address=address, count=size, register_type=test_type)
                            if test_values is not None:
                                values = test_values
                                detected_type = test_type
                                break
                        except ModbusIOException:
                            continue  # Try next type

            except ModbusIOException as err:
                _LOGGER.warning("[Modbus] I/O error reading address %s: %s - will attempt reconnect on next request", address, err)
                # Connection will be recovered on next _async_connect call
                return None

            if values is None or len(values) == 0:
                _LOGGER.warning("Read failed for address %s", address)
                return None

            if isinstance(meta, dict):
                meta["detected_type"] = detected_type

            # Raw mode for Wizard card debugging
            if raw:
                is_coil = isinstance(values[0], bool) if values else False
                return {
                    "value": values[0] if size == 1 else list(values),
                    "registers": list(values) if not is_coil else None,
                    "bits": [bool(v) for v in values] if is_coil else None,
                    "detected_type": detected_type,
                    "address": addr,
                    "size": size,
                }

            if str(entity_config.get("data_type", "")).lower() == "string":
                # Decode exactly what was read
                entity_config = {**entity_config, "size": len(values)}

            return self._decode_value(values, entity_config)

    async def async_write_entity(self, address: str, value: Any, entity_config: dict, **kwargs) -> bool:
        register_type = self.resolve_register_type(entity_config)
        if register_type == "auto":
            _LOGGER.error(
                "Write failed – register type of '%s' is 'auto' and has not been detected yet",
                entity_config.get("name", address),
            )
            return False

        encoded_value = self._encode_value(value, {**entity_config, "register_type": register_type})
        if encoded_value is None:
            _LOGGER.error("Write failed – encoding returned None for value %r", value)
            return False

        # Single lock acquisition for entire operation: connect + write
        async with self._lock:
            if not await self._async_connect_unlocked():
                _LOGGER.error("Write failed – could not connect to device")
                return False

            success = await self.client.write(
                address=address,
                value=encoded_value,
                register_type=register_type,
            )

            if not success:
                _LOGGER.error("client.write returned False – check device logs or connection")

        return success
