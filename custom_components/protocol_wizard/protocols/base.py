#------------------------------------------
#-- protocol base.py protocol wizard
#------------------------------------------
# protocols/base.py

"""Base protocol abstractions for Protocol Wizard."""
from __future__ import annotations

import logging
import re
import string
from abc import ABC, abstractmethod
from typing import Any
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# Placeholders a user format string may reference.
_FORMAT_FIELDS = frozenset({"", "0", "value", "d", "h", "m", "s", "upper", "lower"})
# A format spec such as ".2f" or ">8". Kept short, and widths/precisions are
# capped, so a format string (which may come from a shared template file) cannot
# make a poll build an enormous string.
_FORMAT_SPEC_MAX_LEN = 16
_FORMAT_NUMBER_MAX = 64


def is_safe_format(format_str: str) -> bool:
    """Return True if a user format string only does plain value formatting.

    Attribute access ("{value.__class__}"), indexing, nested fields and very
    large widths are rejected.
    """
    try:
        parsed = list(string.Formatter().parse(format_str))
    except ValueError:
        return False

    for _literal, field_name, format_spec, _conversion in parsed:
        if field_name is None:
            continue
        if field_name not in _FORMAT_FIELDS:
            return False
        spec = format_spec or ""
        if len(spec) > _FORMAT_SPEC_MAX_LEN or "{" in spec or "}" in spec:
            return False
        if any(int(number) > _FORMAT_NUMBER_MAX for number in re.findall(r"\d+", spec)):
            return False
    return True


class BaseProtocolClient(ABC):
    """Abstract base for protocol clients."""
    
    @abstractmethod
    async def connect(self) -> bool:
        """Establish connection. Returns True if successful."""
        pass
    
    @abstractmethod
    async def disconnect(self) -> None:
        """Close connection."""
        pass
    
    @abstractmethod
    async def read(self, address: str, **kwargs) -> Any:
        """Read value from address. Protocol-specific kwargs."""
        pass
    
    @abstractmethod
    async def write(self, address: str, value: Any, **kwargs) -> bool:
        """Write value to address. Returns True if successful."""
        pass
    
    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Connection status."""
        pass

class _SafeFormatDict(dict):
    """Returns placeholder unchanged if key is missing."""
    def __missing__(self, key):
        return "{" + key + "}"
            
class BaseProtocolCoordinator(DataUpdateCoordinator, ABC):
    """Abstract coordinator for any protocol."""
    
    def __init__(
        self,
        hass: HomeAssistant,
        client: BaseProtocolClient,
        config_entry: ConfigEntry,
        update_interval: timedelta,
        name: str = "Protocol Wizard",
    ):
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=name,
            update_interval=update_interval,
        )
        
        self.client = client
        self.my_config_entry = config_entry
        self.protocol_name = "unknown"
    
    @abstractmethod
    async def _async_update_data(self) -> dict[str, Any]:
        """
        Protocol-specific polling logic.
        
        Should return a dict where keys are entity identifiers
        and values are the decoded/processed values.
        """
        pass
    
    @abstractmethod
    def _decode_value(self, raw_value: Any, entity_config: dict) -> Any:
        """
        Protocol-specific decoding.
        
        Args:
            raw_value: Raw value from protocol (registers, OID value, etc.)
            entity_config: Entity configuration dict with data_type, etc.
            
        Returns:
            Decoded Python value (int, float, str, bool, etc.)
        """
        pass
    
    @abstractmethod
    def _encode_value(self, value: Any, entity_config: dict) -> Any:
        """
        Protocol-specific encoding for writes.
        
        Args:
            value: Python value to encode
            entity_config: Entity configuration dict with data_type, etc.
            
        Returns:
            Protocol-specific encoded value
        """
        pass

    def _format_value(self, value: Any, entity_config: dict) -> Any:
        """Apply the entity's optional format string to a decoded value.

        Supported placeholders: {value} (or a bare {} / {:.1f}), {d} {h} {m} {s}
        for a number of seconds, and {upper} / {lower} for text.
        """
        format_str = str(entity_config.get("format", "") or "").strip()
        if not format_str or value is None:
            return value

        if not is_safe_format(format_str):
            _LOGGER.debug(
                "Ignoring unsupported format '%s' for entity '%s'",
                format_str,
                entity_config.get("name"),
            )
            return value

        try:
            ctx = _SafeFormatDict(value=value)

            # ---------- TRY NUMERIC ----------
            numeric = None
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                pass

            if numeric is not None:
                total = int(numeric)
                ctx.update({
                    "d": total // 86400,
                    "h": (total % 86400) // 3600,
                    "m": (total % 3600) // 60,
                    "s": total % 60,
                })

            # ---------- STRING HELPERS ----------
            if isinstance(value, str):
                ctx["upper"] = value.upper()
                ctx["lower"] = value.lower()

            # vformat (rather than format_map) so "{}" / "{:.1f}" also work
            result = string.Formatter().vformat(format_str, (value,), ctx)

            # Never leak format strings
            if "{" in result:
                return value

            return result

        except Exception as err:
            _LOGGER.debug(
                "Format error for entity '%s': %s",
                entity_config.get("name"),
                err,
            )
            return value

    @abstractmethod
    async def async_read_entity(
        self,
        address: str,
        entity_config: dict,
        **kwargs
    ) -> Any | None:
        """
        Read a single entity value (used by services).
        
        Args:
            address: Protocol-specific address
            entity_config: Entity configuration
            **kwargs: Protocol-specific options
            
        Returns:
            Decoded value or None if failed
        """
        pass
    
    @abstractmethod
    async def async_write_entity(
        self,
        address: str,
        value: Any,
        entity_config: dict,
        **kwargs
    ) -> bool:
        """
        Write a single entity value (used by services/number entities).
        
        Args:
            address: Protocol-specific address
            value: Value to write
            entity_config: Entity configuration
            **kwargs: Protocol-specific options
            
        Returns:
            True if successful
        """
        pass
    
    async def _async_connect(self) -> bool:
        """
        Ensure client is connected.
        Default implementation - protocols can override if needed.
        """
        if self.client.is_connected:
            return True
        
        try:
            return await self.client.connect()
        except Exception as err:
            _LOGGER.error("[%s] Failed to connect: %s", self.protocol_name, err)
            return False
