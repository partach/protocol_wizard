# custom_components/protocol_wizard/protocols/snmp/client.py
"""SNMP protocol client implementation."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    SnmpEngine,
    CommunityData,
    UdpTransportTarget,
    ContextData,
    ObjectType,
    ObjectIdentity,
    get_cmd,
    set_cmd,
    walk_cmd,
)
from pysnmp.proto.rfc1902 import (
    Counter32,
    Counter64,
    Gauge32,
    Integer32,
    IpAddress,
    ObjectIdentifier,
    OctetString,
    TimeTicks,
)

from ..base import BaseProtocolClient

_LOGGER = logging.getLogger(__name__)

# A single PySNMP engine is shared by every SNMP client in this process. Creating
# one is expensive (it loads MIB modules from disk), so it is built once inside an
# executor and kept for the lifetime of the process.
_SNMP_ENGINE: SnmpEngine | None = None
_ENGINE_LOCK = asyncio.Lock()


# data_type (as used in entity configs and the card) -> SNMP value class
_SNMP_VALUE_TYPES = {
    "string": OctetString,
    "octetstring": OctetString,
    "float": OctetString,  # SNMP has no float type; sent as text
    "integer": Integer32,
    "integer32": Integer32,
    "counter32": Counter32,
    "counter64": Counter64,
    "gauge32": Gauge32,
    "unsigned32": Gauge32,
    "timeticks": TimeTicks,
    "ipaddress": IpAddress,
    "objectid": ObjectIdentifier,
}
_SNMP_INTEGER_TYPES = (Integer32, Counter32, Counter64, Gauge32, TimeTicks)

# Placeholder values an SNMPv2c agent returns instead of an error
_SNMP_MISSING_TYPES = ("NoSuchObject", "NoSuchInstance", "EndOfMibView")


def _is_missing(value: Any) -> bool:
    """True if a varbind value means 'nothing exists at this OID'."""
    return type(value).__name__ in _SNMP_MISSING_TYPES


def to_snmp_value(value: Any, data_type: str | None) -> Any:
    """Wrap a Python value in the SNMP type named by data_type.

    pysnmp can only pick the type itself for OIDs found in its bundled MIBs,
    so writes to vendor OIDs need an explicitly typed value.
    """
    if hasattr(value, "prettyPrint"):
        return value  # already an SNMP value

    key = str(data_type or "").lower()
    value_class = _SNMP_VALUE_TYPES.get(key)
    if value_class is None:
        if isinstance(value, bool):
            return Integer32(int(value))
        if isinstance(value, int):
            return Integer32(value)
        return OctetString(str(value))

    if value_class in _SNMP_INTEGER_TYPES:
        if isinstance(value, str):
            value = float(value.strip())
        return value_class(int(round(float(value))))

    if value_class is OctetString and isinstance(value, bytes):
        return OctetString(value)

    return value_class(str(value))


def _iter_pysnmp_mib_module_names(mib_builder):
    """Yield bundled PySNMP MIB module names from file-backed MIB sources."""
    seen = set()

    for mib_source in mib_builder.get_mib_sources():
        source_dir = getattr(mib_source, "_srcName", None)
        if not source_dir or not os.path.isdir(source_dir):
            continue

        for _root, _dirs, files in os.walk(source_dir):
            for filename in files:
                if not filename.endswith(".py") or filename == "__init__.py":
                    continue

                module_name = os.path.splitext(filename)[0]
                if module_name not in seen:
                    seen.add(module_name)
                    yield module_name


def _create_engine() -> SnmpEngine:
    """Create and warm PySNMP's engine before it is used on the event loop."""
    engine = SnmpEngine()

    # PySNMP lazily loads bundled MIB modules during the first request and
    # response. Home Assistant flags those file reads when they happen on the
    # event loop, so force the lazy work into the executor with engine creation.
    mib_builder = engine.get_mib_builder()
    module_names = [
        "SNMPv2-SMI",
        "SNMPv2-TC",
        "SNMPv2-CONF",
        "SNMPv2-TM",
        "SNMPv2-MIB",
        "PYSNMP-SOURCE-MIB",
        "__SNMPv2-MIB",
    ]
    module_names.extend(_iter_pysnmp_mib_module_names(mib_builder))

    for module_name in dict.fromkeys(module_names):
        try:
            mib_builder.load_modules(module_name)
        except Exception as err:
            _LOGGER.debug("Unable to preload PySNMP MIB module %s: %s", module_name, err)

    try:
        mib_builder.import_symbols("SNMPv2-MIB", "snmpInPkts", "snmpOutPkts")
    except Exception as err:
        _LOGGER.debug("Unable to preload PySNMP MIB symbols: %s", err)

    return engine


async def _async_get_shared_engine(hass=None) -> SnmpEngine:
    """Return the process-wide SNMP engine, creating it off the event loop."""
    global _SNMP_ENGINE

    async with _ENGINE_LOCK:
        if _SNMP_ENGINE is None:
            if hass is not None:
                _SNMP_ENGINE = await hass.async_add_executor_job(_create_engine)
            else:
                loop = asyncio.get_running_loop()
                _SNMP_ENGINE = await loop.run_in_executor(None, _create_engine)
            _LOGGER.debug("SNMP engine created")

    return _SNMP_ENGINE


class SNMPClient(BaseProtocolClient):
    """SNMP client using pysnmp asyncio v3arch."""

    def __init__(
        self,
        host: str,
        port: int = 161,
        community: str = "public",
        version: str = "2c",
        timeout: float = 5.0,
        retries: int = 3,
        hass=None,
    ):
        self.hass = hass
        self.host = host
        self.port = port
        self.community = community
        self.version = version
        self.timeout = timeout
        self.retries = retries

        self._engine: SnmpEngine | None = None
        self._transport: UdpTransportTarget | None = None
        self._engine_lock = asyncio.Lock()
        self._connected = False

        if version not in ("1", "2c"):
            raise NotImplementedError("Only SNMP v1 and v2c are supported")

        self._community_data = CommunityData(
            community,
            mpModel=0 if version == "1" else 1,
        )
        self._context = ContextData()

    async def _ensure_engine(self) -> None:
        """Lazily attach the shared engine and create this client's transport."""
        async with self._engine_lock:
            if self._engine is None:
                # Engine creation reads MIB files from disk, so it is done once in
                # an executor rather than on Home Assistant's event loop.
                self._engine = await _async_get_shared_engine(self.hass)
                self._transport = await UdpTransportTarget.create(
                    (self.host, self.port),
                    timeout=self.timeout,
                    retries=self.retries,
                )
                _LOGGER.debug("SNMP engine initialized for %s:%s", self.host, self.port)

    async def connect(self) -> bool:
        """Test connectivity by reading sysDescr.0.

        Any answer from the agent counts, including "no such object".
        """
        try:
            await self._ensure_engine()
            await self.read("1.3.6.1.2.1.1.1.0")  # sysDescr
            return self._connected
        except Exception as err:
            _LOGGER.error("SNMP connection test failed for %s:%s: %s", self.host, self.port, err)
            self._connected = False
            return False

    async def disconnect(self) -> None:
        """Release this client's SNMP resources.

        The engine is shared process-wide, so its dispatcher is deliberately left
        open here — closing it would break every other SNMP client still in use.
        """
        self._engine = None
        self._transport = None
        self._connected = False

    async def read(self, address: str, **kwargs) -> Any | None:
        """Read a single OID.

        Returns None if the agent does not answer or has nothing at this OID.
        """
        await self._ensure_engine()

        try:
            error_indication, error_status, error_index, var_binds = await get_cmd(
                self._engine,
                self._community_data,
                self._transport,
                self._context,
                ObjectType(ObjectIdentity(address)),
            )

            if error_indication:
                # No (usable) answer at all, e.g. a timeout
                self._connected = False
                _LOGGER.debug("SNMP error indication for %s: %s", address, error_indication)
                return None

            # The agent answered, so the device is reachable
            self._connected = True

            if error_status:
                _LOGGER.debug(
                    "SNMP error %s at %s",
                    error_status.prettyPrint(),
                    error_index and var_binds[int(error_index) - 1][0] or "?",
                )
                return None
            if var_binds:
                value = var_binds[0][1]
                if _is_missing(value):
                    return None
                return value
            return None

        except Exception as err:
            _LOGGER.error("SNMP read failed for OID %s: %s", address, err)
            return None

    async def walk(self, base_oid: str) -> list[tuple[str, str]]:
        """Perform SNMP walk on a subtree.

        Returns a list of (oid, value) text tuples. If base_oid is itself a
        leaf, its own value is the first item.
        """
        await self._ensure_engine()
        if not base_oid or not base_oid.strip():
            _LOGGER.debug("SNMP walk no oid %s", base_oid)
            return []

        base_oid = base_oid.strip()
        results: list[tuple[str, str]] = []

        try:
            # Step 1: GET on the base OID itself (for leaf nodes)
            value = await self.read(base_oid)
            if value is not None:
                pretty_value = value.prettyPrint() if hasattr(value, 'prettyPrint') else str(value)
                results.append((base_oid, pretty_value))
            elif not self._connected:
                # No answer at all - a walk would only run into more timeouts
                return results

            # Step 2: walk the subtree
            iterator = walk_cmd(
                self._engine,
                self._community_data,
                self._transport,
                self._context,
                ObjectType(ObjectIdentity(base_oid)),
                lexicographicMode=False,
                ignoreNonIncreasingOid=True,
            )

            async for error_indication, error_status, error_index, var_binds in iterator:
                if error_indication:
                    _LOGGER.debug("SNMP walk error indication: %s", error_indication)
                    break
                if error_status:
                    break  # Normal end of MIB
                for var_bind in var_binds:
                    oid, value = var_bind
                    if _is_missing(value):
                        continue
                    pretty_oid = oid.prettyPrint()
                    pretty_value = value.prettyPrint() if hasattr(value, 'prettyPrint') else str(value)
                    results.append((pretty_oid, pretty_value))

        except Exception as err:
            _LOGGER.error("SNMP walk failed for %s: %s", base_oid, err)

        return results

    async def write(self, address: str, value: Any, **kwargs) -> bool:
        """Write to a single OID.

        Kwargs:
            data_type: entity data type ("integer", "string", "gauge32", ...)
        """
        await self._ensure_engine()

        try:
            snmp_value = to_snmp_value(value, kwargs.get("data_type"))
        except (TypeError, ValueError) as err:
            _LOGGER.error(
                "SNMP write: cannot convert %r to %s for OID %s: %s",
                value, kwargs.get("data_type"), address, err,
            )
            return False

        try:
            error_indication, error_status, error_index, var_binds = await set_cmd(
                self._engine,
                self._community_data,
                self._transport,
                self._context,
                ObjectType(ObjectIdentity(address), snmp_value),
            )

            if error_indication:
                _LOGGER.error("SNMP SET error indication: %s", error_indication)
                return False
            if error_status:
                _LOGGER.error(
                    "SNMP SET error %s at %s",
                    error_status.prettyPrint(),
                    error_index and var_binds[int(error_index) - 1][0] or "?",
                )
                return False

            return True

        except Exception as err:
            _LOGGER.error("SNMP write failed for OID %s: %s", address, err)
            return False

    @property
    def is_connected(self) -> bool:
        """Return connection status."""
        return self._connected
