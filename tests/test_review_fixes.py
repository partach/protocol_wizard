"""Regression tests for the bugs and security issues fixed after the code review."""
from __future__ import annotations

import asyncio
import copy
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.protocol_wizard.protocols.base import is_safe_format
from custom_components.protocol_wizard.protocols.bacnet import client as bacnet_client
from custom_components.protocol_wizard.protocols.bacnet.client import BACnetClient
from custom_components.protocol_wizard.protocols.modbus.const import (
    CONF_DETECTED_REGISTER_TYPE,
    effective_register_type,
    register_count,
    swap_bytes,
)
from custom_components.protocol_wizard.protocols.modbus.coordinator import ModbusCoordinator
from custom_components.protocol_wizard.protocols.mqtt import client as mqtt_client_module
from custom_components.protocol_wizard.protocols.mqtt.client import MQTTClient
from custom_components.protocol_wizard.protocols.mqtt.coordinator import MQTTCoordinator
from custom_components.protocol_wizard.protocols.snmp import client as snmp_client
from custom_components.protocol_wizard.protocols.snmp.coordinator import SNMPCoordinator

COMPONENT = Path(__file__).parent.parent / "custom_components" / "protocol_wizard"


# ---------------------------------------------------------------------------
# Format strings (user input that used to go straight into str.format)
# ---------------------------------------------------------------------------

class TestSafeFormat:
    @pytest.mark.parametrize("fmt", [
        "{value}", "{}", "{:.1f}", "{value:.2f} V", "{d}d {h}h {m}m {s}s",
        "{upper}", "{lower}", "plain text", "{value:>8}",
    ])
    def test_accepts_supported_formats(self, fmt):
        assert is_safe_format(fmt)

    @pytest.mark.parametrize("fmt", [
        "{value.__class__}",               # attribute access
        "{value.__class__.__mro__}",
        "{value[0]}",                      # indexing
        "{value:{d}}",                     # nested field
        "{value:>999999999}",              # huge padding (memory)
        "{value:.999999f}",
        "{unknown}",
        "{0.__class__}",
        "{value!r:>100000}",
    ])
    def test_rejects_unsafe_formats(self, fmt):
        assert not is_safe_format(fmt)

    def _coordinator(self):
        coord = object.__new__(SNMPCoordinator)
        coord.protocol_name = "snmp"
        return coord

    def test_positional_and_named_placeholders(self):
        coord = self._coordinator()
        assert coord._format_value(3.14159, {"format": "{:.1f}"}) == "3.1"
        assert coord._format_value(3.14159, {"format": "{value:.2f} V"}) == "3.14 V"
        assert coord._format_value(90061, {"format": "{d}d {h}h {m}m {s}s"}) == "1d 1h 1m 1s"
        assert coord._format_value("abc", {"format": "{upper}"}) == "ABC"

    def test_unsafe_format_leaves_value_untouched(self):
        coord = self._coordinator()
        assert coord._format_value(42, {"format": "{value.__class__}"}) == 42
        assert coord._format_value(42, {"format": "{value:>999999999}"}) == 42


# ---------------------------------------------------------------------------
# Modbus
# ---------------------------------------------------------------------------

def _modbus():
    coord = object.__new__(ModbusCoordinator)
    coord.protocol_name = "modbus"
    coord.client = MagicMock()
    coord._detected_types = {}
    return coord


class TestModbusHelpers:
    def test_register_count(self):
        assert register_count({"data_type": "uint16"}) == 1
        assert register_count({"data_type": "float32", "size": 9}) == 2
        assert register_count({"data_type": "uint64"}) == 4
        # Text uses the configured number of registers, within the Modbus limit
        assert register_count({"data_type": "string", "size": 8}) == 8
        assert register_count({"data_type": "string", "size": 500}) == 125
        assert register_count({"data_type": "string", "size": "x"}) == 1

    def test_swap_bytes(self):
        assert swap_bytes([0x1234, 0x00FF]) == [0x3412, 0xFF00]

    def test_effective_register_type(self):
        assert effective_register_type({"register_type": "input"}) == "input"
        assert effective_register_type({"register_type": "auto"}) == "auto"
        assert effective_register_type(
            {"register_type": "auto", CONF_DETECTED_REGISTER_TYPE: "coil"}
        ) == "coil"


class TestModbusEncode:
    def test_int16_negative_is_twos_complement(self):
        assert _modbus()._encode_value(-5, {"data_type": "int16"}) == [0xFFFB]

    def test_int16_out_of_range_is_clamped_not_wrapped(self):
        coord = _modbus()
        # -40000 used to wrap around to a positive 25536
        assert coord._encode_value(-40000, {"data_type": "int16"}) == [0x8000]
        assert coord._encode_value(40000, {"data_type": "int16"}) == [0x7FFF]

    def test_uint16_is_clamped(self):
        coord = _modbus()
        assert coord._encode_value(70000, {"data_type": "uint16"}) == [65535]
        assert coord._encode_value(-1, {"data_type": "uint16"}) == [0]

    def test_byte_order_little_swaps_bytes(self):
        assert _modbus()._encode_value(0x1234, {"data_type": "uint16", "byte_order": "little"}) == [0x3412]

    def test_word_order_is_passed_as_text(self):
        coord = _modbus()
        coord.client.raw_client.convert_to_registers.return_value = [0x5678, 0x1234]
        coord._encode_value(0x12345678, {"data_type": "uint32", "word_order": "little"})
        assert coord.client.raw_client.convert_to_registers.call_args.kwargs["word_order"] == "little"

    def test_string_is_padded_and_cut_to_size(self):
        coord = _modbus()
        coord.client.raw_client.convert_to_registers.return_value = [0x4142]
        assert coord._encode_value("AB", {"data_type": "string", "size": 3}) == [0x4142, 0, 0]
        coord.client.raw_client.convert_to_registers.return_value = [1, 2, 3, 4]
        assert coord._encode_value("ABCDEFGH", {"data_type": "string", "size": 2}) == [1, 2]


class TestModbusAutoDetection:
    def test_resolve_uses_stored_then_remembered_type(self):
        coord = _modbus()
        entity = {"name": "Level", "address": 5, "register_type": "auto"}
        assert coord.resolve_register_type(entity) == "auto"
        coord._detected_types[coord._detect_key(entity)] = "input"
        assert coord.resolve_register_type(entity) == "input"
        assert coord.resolve_register_type({**entity, CONF_DETECTED_REGISTER_TYPE: "coil"}) == "coil"
        assert coord.resolve_register_type({"register_type": "holding"}) == "holding"

    def test_detection_is_saved_without_touching_stored_options(self):
        """Home Assistant only saves options it is handed as a changed copy."""
        coord = _modbus()
        entity = {"name": "Level", "address": 5, "register_type": "auto"}
        stored = {"slaves": [{"slave_id": 1, "registers": [entity]}]}
        before = copy.deepcopy(stored)
        coord.my_config_entry = MagicMock(options=stored)
        coord.hass = MagicMock()
        coord.slave_index = 0
        coord._detected_types[coord._detect_key(entity)] = "input"

        coord._persist_detected_types([entity])

        assert stored == before, "stored options must not be changed in place"
        update = coord.hass.config_entries.async_update_entry
        update.assert_called_once()
        saved = update.call_args.kwargs["options"]
        saved_entity = saved["slaves"][0]["registers"][0]
        assert saved_entity["register_type"] == "auto"
        assert saved_entity[CONF_DETECTED_REGISTER_TYPE] == "input"

    async def test_write_to_undetected_auto_register_fails_cleanly(self):
        coord = _modbus()
        ok = await coord.async_write_entity("5", 1, {"name": "x", "address": 5, "register_type": "auto"})
        assert ok is False
        coord.client.write.assert_not_called()


# ---------------------------------------------------------------------------
# SNMP
# ---------------------------------------------------------------------------

class TestSnmpTypedValues:
    def test_integer_types(self):
        value = snmp_client.to_snmp_value("42", "integer")
        assert isinstance(value, snmp_client.Integer32) and value.value == 42
        assert isinstance(snmp_client.to_snmp_value(7, "gauge32"), snmp_client.Gauge32)
        assert isinstance(snmp_client.to_snmp_value(7.6, "counter64"), snmp_client.Counter64)
        assert snmp_client.to_snmp_value(7.6, "counter64").value == 8

    def test_text_and_fallbacks(self):
        assert isinstance(snmp_client.to_snmp_value("abc", "string"), snmp_client.OctetString)
        assert isinstance(snmp_client.to_snmp_value("10.0.0.1", "ipaddress"), snmp_client.IpAddress)
        # Unknown data type: pick by the Python type
        assert isinstance(snmp_client.to_snmp_value(5, None), snmp_client.Integer32)
        assert isinstance(snmp_client.to_snmp_value("x", "whatever"), snmp_client.OctetString)

    def test_encode_accepts_text_numbers_and_reverses_scale(self):
        coord = object.__new__(SNMPCoordinator)
        coord.protocol_name = "snmp"
        assert coord._encode_value("5", {"data_type": "integer", "name": "n"}) == 5
        assert coord._encode_value(21.5, {"data_type": "integer", "scale": 0.1, "name": "n"}) == 215

    def test_whole_numbers_stay_whole(self):
        coord = object.__new__(SNMPCoordinator)
        coord.protocol_name = "snmp"
        big = 2**60 + 1
        result = coord._decode_value(str(big), {"data_type": "counter64", "scale": 1.0, "offset": 0.0})
        assert result == big and isinstance(result, int)


# ---------------------------------------------------------------------------
# MQTT
# ---------------------------------------------------------------------------

def _mqtt():
    coord = object.__new__(MQTTCoordinator)
    coord.protocol_name = "mqtt"
    coord.client = MagicMock()
    coord.client.write = AsyncMock(return_value=True)
    coord._lock = asyncio.Lock()
    return coord


class TestMqtt:
    def test_scale_and_offset_apply_to_numbers(self):
        coord = _mqtt()
        config = {"data_type": "float", "scale": 2, "offset": 1}
        assert coord._decode_value("21.5", config) == 44.0
        # ... but never to text
        assert coord._decode_value("ON", {"data_type": "string", "scale": 2}) == "ON"

    async def test_write_uses_entity_qos_retain_and_reverses_scale(self):
        coord = _mqtt()
        config = {"data_type": "float", "scale": 2, "offset": 1, "qos": 1, "retain": True}
        assert await coord.async_write_entity("home/temp", 51, config)
        call = coord.client.write.call_args
        assert call.args[0] == "home/temp" and float(call.args[1]) == 25.0
        assert call.kwargs["qos"] == 1 and call.kwargs["retain"] is True

    async def test_explicit_qos_retain_win_over_entity_settings(self):
        coord = _mqtt()
        config = {"data_type": "string", "qos": 2, "retain": True}
        assert await coord.async_write_entity("cmd", "go", config, qos=0, retain=False)
        kwargs = coord.client.write.call_args.kwargs
        assert kwargs["qos"] == 0 and kwargs["retain"] is False

    def test_client_ids_are_unique_and_tls_is_stored(self):
        first, second = MQTTClient("broker"), MQTTClient("broker", tls=True)
        assert first._client_id != second._client_id
        assert first.tls is False and second.tls is True

    def test_topic_matching(self):
        matches = mqtt_client_module._topic_matches
        assert matches("a/#", "a/b/c") and matches("a/#", "a")
        assert matches("a/+/c", "a/b/c") and not matches("a/+/c", "a/b/d")
        assert matches("a/b", "a/b") and not matches("a/b", "a/b/c")
        assert not matches("a/+", "a") and not matches("a/b/c", "a/b")

    async def test_unsubscribe_drops_cached_messages(self):
        client = MQTTClient("broker")
        client._subscribed_topics = {"a/#": 0, "b/x": 1}
        client._message_cache = {"a/1": {"payload": 1}, "b/x": {"payload": 2}}
        await client.unsubscribe("a/#")
        assert client._subscribed_topics == {"b/x": 1}
        assert list(client._message_cache) == ["b/x"]


# ---------------------------------------------------------------------------
# BACnet
# ---------------------------------------------------------------------------

@pytest.fixture
def bacnet(monkeypatch):
    """A connected BACnetClient whose bacpypes3 application is a mock."""
    monkeypatch.setattr(bacnet_client, "HAS_BACPYPES3", True)
    monkeypatch.setattr(bacnet_client, "_SHARED_APP", None)
    monkeypatch.setattr(bacnet_client, "_SHARED_APP_USERS", set())
    client = BACnetClient(MagicMock(), "10.0.0.5", device_id=1)
    client.app = MagicMock()
    client._connected = True
    return client


class TestBacnetErrorReplies:
    """bacpypes3 returns OR raises a device's error reply, and it is a BaseException."""

    def test_error_reply_is_not_an_exception_subclass(self):
        assert not issubclass(bacnet_client.ErrorRejectAbortNack, Exception)

    async def test_read_error_reply_raised(self, bacnet):
        bacnet.app.read_property = AsyncMock(side_effect=bacnet_client.ErrorRejectAbortNack())
        assert await bacnet.read_property("analogValue", 99, "presentValue") is None
        assert bacnet.is_connected, "an error reply means the device is reachable"

    async def test_read_error_reply_returned(self, bacnet):
        bacnet.app.read_property = AsyncMock(return_value=bacnet_client.ErrorRejectAbortNack())
        assert await bacnet.read_property("analogValue", 99, "presentValue") is None

    async def test_read_timeout_marks_device_unreachable(self, bacnet):
        bacnet.app.read_property = AsyncMock(side_effect=asyncio.TimeoutError())
        assert await bacnet.read_property("analogValue", 1, "presentValue") is None
        assert not bacnet.is_connected

    async def test_refused_write_is_a_failure(self, bacnet):
        # Used to be reported as a successful write
        bacnet.app.write_property = AsyncMock(return_value=bacnet_client.ErrorRejectAbortNack())
        assert await bacnet.write_property("analogValue", 1, "presentValue", 5.0) is False
        bacnet.app.write_property = AsyncMock(side_effect=bacnet_client.ErrorRejectAbortNack())
        assert await bacnet.write_property("analogValue", 1, "presentValue", 5.0) is False
        bacnet.app.write_property = AsyncMock(return_value=None)
        assert await bacnet.write_property("analogValue", 1, "presentValue", 5.0) is True

    async def test_probe(self, bacnet):
        bacnet.app.read_property = AsyncMock(return_value="x")
        assert await bacnet.probe() is True
        bacnet.app.read_property = AsyncMock(side_effect=bacnet_client.ErrorRejectAbortNack())
        assert await bacnet.probe() is True
        bacnet.app.read_property = AsyncMock(side_effect=asyncio.TimeoutError())
        assert await bacnet.probe() is False


class TestBacnetSharedApplication:
    """Only one application can own the BACnet/IP port, so hubs share it."""

    async def test_two_clients_share_one_application(self, monkeypatch):
        monkeypatch.setattr(bacnet_client, "HAS_BACPYPES3", True)
        monkeypatch.setattr(bacnet_client, "_SHARED_APP", None)
        monkeypatch.setattr(bacnet_client, "_SHARED_APP_USERS", set())
        app = MagicMock()
        created = AsyncMock(return_value=app)
        monkeypatch.setattr(BACnetClient, "_initialize_bacpypes3", created)

        first = BACnetClient(MagicMock(), "10.0.0.5", device_id=1)
        second = BACnetClient(MagicMock(), "10.0.0.6", device_id=2)
        assert await first.connect() and await second.connect()
        assert created.await_count == 1
        assert first.app is second.app is app

        await first.disconnect()
        app.close.assert_not_called()   # still used by the second hub
        assert second.connected

        await second.disconnect()
        app.close.assert_called_once()
        assert bacnet_client._SHARED_APP is None


class TestBacnetBinaryIsASwitch:
    def _managers(self, protocol):
        from custom_components.protocol_wizard.number import NumberManager
        from custom_components.protocol_wizard.switch import SwitchManager

        managers = []
        for cls in (NumberManager, SwitchManager):
            manager = object.__new__(cls)
            manager.coordinator = MagicMock(protocol_name=protocol)
            managers.append(manager)
        return managers

    def test_writable_bacnet_boolean(self):
        number, switch = self._managers("bacnet")
        config = {"data_type": "boolean", "rw": "rw", "address": "binaryValue:1:presentValue"}
        assert switch._should_create_entity(config) is True
        assert number._should_create_entity(config) is False
        # read-only: neither
        assert switch._should_create_entity({**config, "rw": "read"}) is False

    def test_other_protocols_are_unchanged(self):
        number, switch = self._managers("mqtt")
        config = {"data_type": "boolean", "rw": "rw", "address": "home/sw"}
        assert switch._should_create_entity(config) is False
        assert number._should_create_entity(config) is True


# ---------------------------------------------------------------------------
# Files shipped with the integration
# ---------------------------------------------------------------------------

class TestShippedFiles:
    def test_flow_error_and_abort_keys_are_translated(self):
        english = json.loads((COMPONENT / "translations" / "en.json").read_text())
        for filename, section in (("config_flow.py", "config"), ("options_flow.py", "options")):
            source = (COMPONENT / filename).read_text()
            errors = set(re.findall(r'errors\[[^\]]+\]\s*=\s*"([a-z_]+)"', source))
            errors |= set(re.findall(r'errors=\{"[a-z_]+":\s*"([a-z_]+)"\}', source))
            aborts = set(re.findall(r'async_abort\(reason="([a-z_]+)"', source))
            assert errors <= set(english[section].get("error", {})), filename
            assert aborts <= set(english[section].get("abort", {})), filename

    def test_translation_files_are_valid_json(self):
        for path in (COMPONENT / "translations").glob("*.json"):
            json.loads(path.read_text(encoding="utf-8"))

    def test_every_config_step_and_field_has_a_text(self):
        """A step without texts shows raw keys in the dialog."""
        config = json.loads((COMPONENT / "translations" / "en.json").read_text())["config"]
        source = (COMPONENT / "config_flow.py").read_text()
        steps = set(re.findall(r'step_id="([a-z_]+)"', source))
        assert {"reconfigure_modbus_ip", "reconfigure_modbus_serial", "reconfigure_snmp",
                "reconfigure_mqtt", "reconfigure_bacnet"} <= steps
        assert steps <= set(config["step"])
        assert {"host", "port", "IP"} <= set(config["step"]["reconfigure_modbus_ip"]["data"])
        assert {"reconfigure_successful", "already_configured"} <= set(config["abort"])

    def test_translation_texts_pass_hassfest_rules(self):
        """Hassfest: braces only around identifier placeholders, never quoted, no HTML."""
        def texts(node, path=""):
            if isinstance(node, dict):
                for key, value in node.items():
                    yield from texts(value, f"{path}.{key}" if path else key)
            else:
                yield path, node

        for path in (COMPONENT / "translations").glob("*.json"):
            for key, text in texts(json.loads(path.read_text(encoding="utf-8"))):
                where = f"{path.name}: {key}"
                assert isinstance(text, str), where
                placeholders = re.findall(r"\{([^{}]*)\}", text)
                assert all(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", name) for name in placeholders), where
                assert text.count("{") == text.count("}") == len(placeholders), where
                assert not re.search(r"'\{[^{}]*\}'", text), where
                assert not re.search(r"<[^>]*>", text), where

    def test_card_loads_no_code_from_the_internet(self):
        card = (COMPONENT / "frontend" / "protocol_wizard.js").read_text()
        imports = re.findall(r'^\s*import\s[^;]*?from\s+["\']([^"\']+)["\']', card, re.MULTILINE)
        assert imports, "the card is expected to import Lit"
        assert all(target.startswith("./") for target in imports), imports
        for target in imports:
            assert (COMPONENT / "frontend" / target[2:]).is_file(), target
