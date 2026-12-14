"""Run the integration in a real Home Assistant core against a fake WLED."""
from collections import defaultdict
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.wled_taskmap as integration


class FakeResponse:
    status = 200

    def __init__(self, data):
        self._data = data

    async def json(self):
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeWled:
    """A WLED strip behind an aiohttp-like session."""

    def __init__(self):
        self.pixels = ["112233"] * 30
        self.on = True
        self.offline = False
        self.posts = []
        self.gate = None  # set to an asyncio.Event to hold writes in flight

    def get(self, url, timeout=None):
        if self.offline:
            raise OSError("unreachable")
        if url.endswith("/json/info"):
            return FakeResponse({"leds": {"count": 30}, "uptime": 100})
        if url.endswith("/json/live"):
            return FakeResponse({"leds": list(self.pixels), "n": 1})
        return FakeResponse({"on": self.on})

    @asynccontextmanager
    async def post(self, url, json=None, timeout=None):
        if self.gate:
            await self.gate.wait()
        if self.offline:
            raise OSError("unreachable")
        self.posts.append(json)
        self.on = json.get("on", self.on)
        for segment in json.get("seg", []):
            leds = segment["i"]
            for led, color in zip(leds[::2], leds[1::2]):
                self.pixels[led] = color
        yield FakeResponse({})


class FakeSession:
    """Routes requests to the right strip by host name."""

    def __init__(self, strips):
        self._strips = strips

    def get(self, url, **kwargs):
        return self._strips[url.split("/")[2]].get(url, **kwargs)

    def post(self, url, **kwargs):
        return self._strips[url.split("/")[2]].post(url, **kwargs)


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def strips():
    return defaultdict(FakeWled)


@pytest.fixture
def wled(strips):
    return strips["wled.test"]


@pytest.fixture
async def setup_entry(hass, strips):
    """Return a function that sets up a config entry and returns its manager."""
    for component in ("http", "websocket_api", "webhook"):
        assert await async_setup_component(hass, component, {})
    # The frontend package isn't installed in the test environment
    hass.config.components.add("frontend")

    entries = []

    async def _setup(host="wled.test", **options):
        entry = MockConfigEntry(
            domain="wled_taskmap",
            title="Strip",
            data={"host": host, "segment": 0},
            options=options,
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entries.append(entry)
        return hass.data["wled_taskmap"][entry.entry_id]

    with (
        patch.object(integration, "async_get_clientsession", lambda hass: FakeSession(strips)),
        patch.object(integration, "add_extra_js_url") as extra_js,
    ):
        _setup.extra_js = extra_js
        yield _setup
        for entry in entries:
            if entry.state is ConfigEntryState.LOADED:
                await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
