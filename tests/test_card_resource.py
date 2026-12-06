"""Registering the card as a dashboard resource."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import custom_components.protocol_wizard as integration

HACS = "/hacsfiles/protocol_wizard/protocol_wizard.js"
LOCAL = "/local/community/protocol_wizard/protocol_wizard.js"
OTHER = "/hacsfiles/mushroom/mushroom.js"
VERSION = "9.9.9"


class StorageResources:
    """Stands in for Home Assistant's storage-mode resource collection."""

    def __init__(self, urls):
        self.loaded = False
        self.items = [{"id": str(i), "url": url, "type": "module"} for i, url in enumerate(urls)]
        self.updates = 0

    async def async_load(self):
        self.loaded = True

    def async_items(self):
        return list(self.items)

    async def async_create_item(self, data):
        self.items.append({"id": "new", "url": data["url"], "type": data["res_type"]})

    async def async_update_item(self, item_id, updates):
        self.updates += 1
        for item in self.items:
            if item["id"] == item_id:
                item.update(updates)

    async def async_delete_item(self, item_id):
        self.items = [item for item in self.items if item["id"] != item_id]


class YamlResources:
    """YAML-mode dashboards: the collection is read-only."""

    loaded = True

    def __init__(self, urls):
        self.items = [{"url": url} for url in urls]

    def async_items(self):
        return self.items


@pytest.fixture(autouse=True)
def _real_error_class_and_version():
    """The stubbed HomeAssistantError is not an exception class; the version comes from the manifest."""
    with (
        patch.object(integration, "HomeAssistantError", RuntimeError),
        patch.object(
            integration,
            "async_get_integration",
            AsyncMock(return_value=SimpleNamespace(version=VERSION)),
        ),
    ):
        yield


async def _register(resources):
    hass = SimpleNamespace(data={"lovelace": SimpleNamespace(resources=resources)})
    await integration.async_register_card(hass, None)
    return [item["url"] for item in resources.items]


async def test_new_install_registers_the_card_with_its_version():
    assert await _register(StorageResources([OTHER])) == [OTHER, f"{LOCAL}?v={VERSION}"]


async def test_existing_entry_gets_the_version_and_keeps_its_path():
    """So browsers load the new card after an update instead of a cached one."""
    assert await _register(StorageResources([HACS])) == [f"{HACS}?v={VERSION}"]
    assert await _register(StorageResources([f"{LOCAL}?v=0.0.1"])) == [f"{LOCAL}?v={VERSION}"]
    assert await _register(StorageResources([f"{LOCAL}?hacstag=123"])) == [f"{LOCAL}?v={VERSION}"]


async def test_restarts_do_not_add_or_rewrite_anything():
    resources = StorageResources([OTHER])
    first = await _register(resources)
    assert await _register(resources) == first
    assert await _register(resources) == first
    assert len(first) == 2
    assert resources.updates == 0


async def test_duplicates_from_earlier_versions_are_removed():
    urls = await _register(StorageResources([LOCAL, OTHER, LOCAL, HACS]))
    assert urls == [f"{LOCAL}?v={VERSION}", OTHER]


async def test_yaml_mode_is_left_alone():
    assert await _register(YamlResources([OTHER])) == [OTHER]


async def test_unknown_version_keeps_the_plain_url():
    with patch.object(integration, "async_get_integration", AsyncMock(side_effect=RuntimeError("no manifest"))):
        assert await _register(StorageResources([])) == [LOCAL]
        assert await _register(StorageResources([HACS])) == [HACS]
