"""Test the frigate camera."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
import copy
from dataclasses import dataclass
import datetime
import logging
from time import monotonic
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import (
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from custom_components.frigate import SCAN_INTERVAL
from custom_components.frigate.api import FrigateApiClientError
from custom_components.frigate.camera import (
    TWO_WAY_AUDIO_RETRY_SECONDS,
    CameraEntityCapabilities,
    _frigate_version_at_least,
    _two_way_audio_from_stream,
)
from custom_components.frigate.const import (
    ATTR_COORDINATOR,
    ATTR_DURATION,
    ATTR_END_TIME,
    ATTR_EVENT_ID,
    ATTR_FAVORITE,
    ATTR_LABEL,
    ATTR_PLAYBACK_FACTOR,
    ATTR_PTZ_ACTION,
    ATTR_PTZ_ARGUMENT,
    ATTR_START_TIME,
    CONF_ENABLE_WEBRTC,
    CONF_RTSP_URL_TEMPLATE,
    DOMAIN,
    NAME,
    SERVICE_CREATE_EVENT,
    SERVICE_END_EVENT,
    SERVICE_EXPORT_RECORDING,
    SERVICE_FAVORITE_EVENT,
    SERVICE_PTZ,
)
from homeassistant.components.camera import (
    DOMAIN as CAMERA_DOMAIN,
    SERVICE_DISABLE_MOTION,
    SERVICE_ENABLE_MOTION,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    Camera,
    StreamType,
    async_get_image,
    async_get_stream_source,
    get_camera_from_entity_id,
)
from homeassistant.components.websocket_api.const import TYPE_RESULT
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import homeassistant.util.dt as dt_util

from . import (
    TEST_CAMERA_BIRDSEYE_ENTITY_ID,
    TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
    TEST_CONFIG,
    TEST_CONFIG_ENTRY_ID,
    TEST_FRIGATE_INSTANCE_ID,
    TEST_SERVER_VERSION,
    TEST_STATS,
    TEST_URL,
    create_mock_frigate_client,
    create_mock_frigate_config_entry,
    setup_mock_frigate_config_entry,
    verify_entities_are_setup_correctly_in_registry,
)

_LOGGER = logging.getLogger(__name__)


async def test_frigate_camera_setup(
    hass: HomeAssistant,
    aioclient_mock: Any,
    hass_ws_client: Any,
) -> None:
    """Set up a camera."""

    await setup_mock_frigate_config_entry(hass)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2
    assert get_camera_from_entity_id(
        hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID
    ).camera_capabilities.frontend_stream_types == {StreamType.HLS}

    source = await async_get_stream_source(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert source
    assert source == "rtsp://example.com:8554/front_door"

    aioclient_mock.get(
        "http://example.com/api/front_door/latest.jpg?height=277",
        content=b"data-277",
    )

    image = await async_get_image(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID, height=277)
    assert image
    assert image.content == b"data-277"


async def test_frigate_camera_setup_birdseye(
    hass: HomeAssistant,
    aioclient_mock: Any,
    hass_ws_client: Any,
) -> None:
    """Set up birdseye camera."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["birdseye"] = {"restream": True}
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    entity_state = hass.states.get(TEST_CAMERA_BIRDSEYE_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2
    assert get_camera_from_entity_id(
        hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID
    ).camera_capabilities.frontend_stream_types == {StreamType.HLS}

    source = await async_get_stream_source(hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID)
    assert source
    assert source == "rtsp://example.com:8554/birdseye"

    aioclient_mock.get(
        "http://example.com/api/birdseye/latest.jpg?height=299",
        content=b"data-299",
    )

    image = await async_get_image(hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID, height=299)
    assert image
    assert image.content == b"data-299"


async def test_frigate_camera_setup_webrtc(
    hass: HomeAssistant,
    aioclient_mock: Any,
    hass_ws_client: Any,
) -> None:
    """Set up a camera."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_ENABLE_WEBRTC: True}
    )

    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2
    assert get_camera_from_entity_id(
        hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID
    ).camera_capabilities.frontend_stream_types == {StreamType.WEB_RTC}

    source = await async_get_stream_source(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert source
    assert source == "rtsp://example.com:8554/front_door"

    aioclient_mock.get(
        "http://example.com/api/front_door/latest.jpg?height=277",
        content=b"data-277",
    )

    image = await async_get_image(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID, height=277)
    assert image
    assert image.content == b"data-277"

    client = await hass_ws_client(hass)

    aioclient_mock.post(
        "http://example.com/api/go2rtc/webrtc?src=front_door",
        json={"type": "answer", "sdp": "return_sdp"},
    )

    await client.send_json(
        {
            "id": 5,
            "type": "camera/webrtc/offer",
            "entity_id": TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            "offer": "send_sdp",
        }
    )

    response = await client.receive_json()
    assert response["id"] == 5
    assert response["type"] == TYPE_RESULT
    assert response["success"]

    # Session id
    response = await client.receive_json()
    assert response["id"] == 5
    assert response["type"] == "event"
    assert response["event"]["type"] == "session"

    # Answer
    response = await client.receive_json()
    assert response["id"] == 5
    assert response["type"] == "event"
    assert response["event"] == {
        "type": "answer",
        "answer": "return_sdp",
    }

    await client.send_json(
        {
            "id": 6,
            "type": "camera/webrtc/candidate",
            "entity_id": TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            "session_id": "session_id",
            "candidate": {
                "candidate": "candidate",
            },
        }
    )

    response = await client.receive_json()
    assert response["id"] == 6
    assert response["type"] == TYPE_RESULT
    assert response["success"]


async def test_frigate_camera_webrtc_uses_live_stream_name(
    hass: HomeAssistant,
    aioclient_mock: Any,
    hass_ws_client: Any,
) -> None:
    """Verify WebRTC uses the resolved live.streams go2rtc name, not the camera name."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["go2rtc"] = {
        "streams": {
            "front_door_hd": ["rtsp://example.com/hd"],
            "front_door_sd": ["rtsp://example.com/sd"],
        }
    }
    config["cameras"]["front_door"]["live"] = {
        "streams": {
            "Main": "front_door_hd",
            "Sub": "front_door_sd",
        }
    }
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_ENABLE_WEBRTC: True}
    )

    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )

    ws_client = await hass_ws_client(hass)

    aioclient_mock.post(
        "http://example.com/api/go2rtc/webrtc?src=front_door_hd",
        json={"type": "answer", "sdp": "return_hd_sdp"},
    )

    await ws_client.send_json(
        {
            "id": 1,
            "type": "camera/webrtc/offer",
            "entity_id": TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            "offer": "send_sdp",
        }
    )

    response = await ws_client.receive_json()
    assert response["id"] == 1
    assert response["type"] == TYPE_RESULT
    assert response["success"]

    response = await ws_client.receive_json()
    assert response["event"]["type"] == "session"

    response = await ws_client.receive_json()
    assert response["event"] == {
        "type": "answer",
        "answer": "return_hd_sdp",
    }


async def test_frigate_camera_webrtc_offer_errors(
    hass: HomeAssistant,
    aioclient_mock: Any,
    hass_ws_client: Any,
) -> None:
    """Verify non-200, non-JSON, timeout, auth, client, and invalid answer errors."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_ENABLE_WEBRTC: True}
    )

    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )

    ws_client = await hass_ws_client(hass)

    # Non-200 text/plain error from go2rtc surfaces as webrtc_offer_failed without
    # exposing go2rtc's response body (which may contain camera credentials).
    aioclient_mock.post(
        "http://example.com/api/go2rtc/webrtc?src=front_door",
        status=404,
        text="stream not found: rtsp://cam?password=secret",
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )
    await ws_client.send_json(
        {
            "id": 1,
            "type": "camera/webrtc/offer",
            "entity_id": TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            "offer": "send_sdp",
        }
    )
    response = await ws_client.receive_json()
    assert response["id"] == 1
    assert response["type"] == TYPE_RESULT
    assert response["success"]

    response = await ws_client.receive_json()
    assert response["event"]["type"] == "session"

    response = await ws_client.receive_json()
    assert response["event"]["type"] == "error"
    assert response["event"]["code"] == "webrtc_offer_failed"
    assert "HTTP 404" in response["event"]["message"]
    assert "secret" not in response["event"]["message"]
    assert "http://example.com" not in response["event"]["message"]

    camera_entity = get_camera_from_entity_id(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID)

    # Timeout raises HomeAssistantError with a clear message.
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        "http://example.com/api/go2rtc/webrtc?src=front_door",
        exc=TimeoutError(),
    )
    with pytest.raises(HomeAssistantError, match="timed out"):
        await camera_entity.async_handle_async_webrtc_offer(
            "send_sdp", "session-timeout", lambda _msg: None
        )

    # Connection error from aiohttp is wrapped in HomeAssistantError.
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        "http://example.com/api/go2rtc/webrtc?src=front_door",
        exc=aiohttp.ClientError("connection reset"),
    )
    with pytest.raises(HomeAssistantError, match="connection reset"):
        await camera_entity.async_handle_async_webrtc_offer(
            "send_sdp", "session-1", lambda _msg: None
        )

    # 200 with a non-JSON body raises HomeAssistantError without exposing the URL.
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        "http://example.com/api/go2rtc/webrtc?src=front_door",
        status=200,
        text="not json",
        headers={"Content-Type": "text/plain"},
    )
    with pytest.raises(HomeAssistantError, match="invalid answer") as exc_info:
        await camera_entity.async_handle_async_webrtc_offer(
            "send_sdp", "session-non-json", lambda _msg: None
        )
    assert "http://example.com" not in str(exc_info.value)

    # 200 JSON missing an "sdp" string is rejected with HomeAssistantError.
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        "http://example.com/api/go2rtc/webrtc?src=front_door",
        json={"type": "answer"},
    )
    with pytest.raises(HomeAssistantError, match="invalid answer"):
        await camera_entity.async_handle_async_webrtc_offer(
            "send_sdp", "session-2", lambda _msg: None
        )

    # Auth header failure is wrapped in HomeAssistantError.
    client.get_auth_headers = AsyncMock(side_effect=FrigateApiClientError())
    with pytest.raises(HomeAssistantError, match="authenticate"):
        await camera_entity.async_handle_async_webrtc_offer(
            "send_sdp", "session-auth", lambda _msg: None
        )


async def test_frigate_camera_webrtc_no_stream_configured(
    hass: HomeAssistant,
    aioclient_mock: Any,
) -> None:
    """Verify offering WebRTC when no go2rtc stream resolved raises HomeAssistantError."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["go2rtc"] = {"streams": {}}
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_ENABLE_WEBRTC: True}
    )

    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )

    camera_entity = get_camera_from_entity_id(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    aioclient_mock.clear_requests()
    with pytest.raises(HomeAssistantError, match="no go2rtc stream configured"):
        await camera_entity.async_handle_async_webrtc_offer(
            "send_sdp", "session-none", lambda _msg: None
        )
    assert aioclient_mock.call_count == 0


@dataclass(frozen=True, kw_only=True)
class _CameraEntityCapabilities:
    """Stand-in for CameraEntityCapabilities on Home Assistant < 2026.11."""

    two_way_audio: bool = False


CAPABILITIES = CameraEntityCapabilities or _CameraEntityCapabilities
BACKCHANNEL_STREAM = {
    "producers": [
        {"medias": ["video, recvonly, H264", "audio, recvonly, AAC"]},
        {"medias": ["audio, sendonly, PCMA/8000, PCMU/8000"]},
    ]
}


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        (BACKCHANNEL_STREAM, True),
        ({"producers": [{}, {"medias": ["audio, sendonly, PCMU/8000"]}]}, True),
        ({"producers": [{"medias": ["audio, recvonly, AAC", 1]}]}, False),
        ({"producers": []}, False),
        ({}, False),
        ({"producers": [{"url": "isapi://camera"}]}, None),
        ({"producers": [{"medias": True}]}, None),
        ({"producers": ["bad"]}, None),
        ({"producers": 1}, None),
        (None, None),
    ],
)
def test_two_way_audio_from_stream(stream: Any, expected: bool | None) -> None:
    """Test detecting a go2rtc backchannel."""
    assert _two_way_audio_from_stream(stream) == expected


@pytest.mark.parametrize(
    ("stats", "expected"),
    [
        ({"service": {"version": "0.14.0-f0aea88"}}, True),
        ({"service": {"version": "0.14"}}, True),
        ({"service": {"version": "0.16.1-a1b2c3d"}}, True),
        ({"service": {"version": "0.13.9-6476f8a"}}, False),
        ({"service": {"version": ""}}, False),
        ({"service": {}}, False),
        ({"service": None}, False),
        ({}, False),
        (None, False),
    ],
)
def test_frigate_version_at_least(stats: Any, expected: bool) -> None:
    """Test comparing the Frigate server version from its stats."""
    assert _frigate_version_at_least(stats, "0.14") == expected


def _create_two_way_talk_client(
    stream: Any = None, version: str = "0.16.1-a1b2c3d"
) -> AsyncMock:
    """Create a mock client for a Frigate server with two-way talk."""
    stats: dict[str, Any] = copy.deepcopy(TEST_STATS)
    stats["service"]["version"] = version
    client = create_mock_frigate_client()
    client.async_get_stats = AsyncMock(return_value=stats)
    client.async_get_go2rtc_stream = AsyncMock(side_effect=stream)
    return client


@pytest.fixture(name="capabilities")
def capabilities_fixture(request: pytest.FixtureRequest) -> Generator[Any]:
    """Make two-way audio available, as on Home Assistant 2026.11+.

    Parametrize indirectly with None to test older Home Assistant versions.
    """
    capabilities = getattr(request, "param", CAPABILITIES)
    with patch(
        "custom_components.frigate.camera.CameraEntityCapabilities", capabilities
    ):
        yield capabilities


async def _setup_two_way_audio_camera(hass: HomeAssistant, client: AsyncMock) -> Camera:
    """Set up a Frigate WebRTC camera and wait for its two-way audio check."""
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_ENABLE_WEBRTC: True}
    )
    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    return get_camera_from_entity_id(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID)


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        (BACKCHANNEL_STREAM, True),
        ({"producers": [{"medias": ["audio, recvonly, AAC"]}]}, False),
    ],
)
@pytest.mark.parametrize("version", ["0.14.0-f0aea88", "0.16.1-a1b2c3d", "0.17"])
@pytest.mark.usefixtures("capabilities")
async def test_frigate_camera_webrtc_two_way_audio(
    hass: HomeAssistant, stream: dict[str, Any], expected: bool, version: str
) -> None:
    """Test a WebRTC camera declares two-way audio from its go2rtc stream."""
    client = _create_two_way_talk_client([stream], version=version)

    camera = await _setup_two_way_audio_camera(hass, client)

    client.async_get_go2rtc_stream.assert_called_once_with("front_door")
    assert getattr(camera, "_attr_camera_entity_capabilities") == CAPABILITIES(
        two_way_audio=expected
    )

    # A known answer isn't checked again.
    with patch(
        "custom_components.frigate.camera.monotonic",
        return_value=monotonic() + TWO_WAY_AUDIO_RETRY_SECONDS,
    ):
        async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL)
        await hass.async_block_till_done(wait_background_tasks=True)
    client.async_get_go2rtc_stream.assert_called_once()


@pytest.mark.usefixtures("capabilities")
async def test_frigate_camera_webrtc_two_way_audio_live_stream(
    hass: HomeAssistant,
) -> None:
    """Test two-way audio is checked on the live stream WebRTC offers use."""
    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["go2rtc"]["streams"] = {"front_door_hd": "rtsp://camera/hd"}
    config["cameras"]["front_door"]["live"] = {"streams": {"HD": "front_door_hd"}}
    client = _create_two_way_talk_client([BACKCHANNEL_STREAM])
    client.async_get_config = AsyncMock(return_value=config)

    camera = await _setup_two_way_audio_camera(hass, client)

    client.async_get_go2rtc_stream.assert_called_once_with("front_door_hd")
    assert getattr(camera, "_attr_camera_entity_capabilities") == CAPABILITIES(
        two_way_audio=True
    )


@pytest.mark.parametrize(
    "first_response",
    [FrigateApiClientError, {"producers": [{"url": "isapi://camera"}]}],
)
@pytest.mark.usefixtures("capabilities")
async def test_frigate_camera_webrtc_two_way_audio_retry(
    hass: HomeAssistant, first_response: Any
) -> None:
    """Test the two-way audio check is retried when its answer isn't known."""
    client = _create_two_way_talk_client([first_response, BACKCHANNEL_STREAM])

    with patch(
        "custom_components.frigate.camera.monotonic", return_value=1000.0
    ) as mock_monotonic:
        camera = await _setup_two_way_audio_camera(hass, client)
        assert client.async_get_go2rtc_stream.call_count == 1
        assert getattr(
            camera, "_attr_camera_entity_capabilities", None
        ) != CAPABILITIES(two_way_audio=True)

        # Too soon to check again.
        async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert client.async_get_go2rtc_stream.call_count == 1

        mock_monotonic.return_value = 1000.0 + TWO_WAY_AUDIO_RETRY_SECONDS
        async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL * 2)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert client.async_get_go2rtc_stream.call_count == 2
    assert getattr(camera, "_attr_camera_entity_capabilities") == CAPABILITIES(
        two_way_audio=True
    )


@pytest.mark.usefixtures("capabilities")
async def test_frigate_camera_webrtc_two_way_audio_cancelled_on_remove(
    hass: HomeAssistant,
) -> None:
    """Test a pending two-way audio check is cancelled when the camera goes."""
    cancelled = asyncio.Event()

    async def wait_forever(stream_name: str) -> dict[str, Any]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")  # pragma: no cover

    client = _create_two_way_talk_client(wait_forever)
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_ENABLE_WEBRTC: True}
    )

    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )
    client.async_get_go2rtc_stream.assert_called_once_with("front_door")

    # A running check isn't started again.
    with patch(
        "custom_components.frigate.camera.monotonic",
        return_value=monotonic() + TWO_WAY_AUDIO_RETRY_SECONDS,
    ):
        async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL)
        await hass.async_block_till_done()
    client.async_get_go2rtc_stream.assert_called_once()
    assert not cancelled.is_set()

    # Removing the camera, without unloading the integration, cancels it.
    er.async_get(hass).async_remove(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    await hass.async_block_till_done()
    assert cancelled.is_set()
    assert config_entry.state is ConfigEntryState.LOADED


@pytest.mark.usefixtures("capabilities")
async def test_frigate_camera_webrtc_two_way_audio_camera_off(
    hass: HomeAssistant,
) -> None:
    """Test the two-way audio check waits while the camera is turned off."""
    client = _create_two_way_talk_client([FrigateApiClientError, BACKCHANNEL_STREAM])
    await _setup_two_way_audio_camera(hass, client)
    async_fire_mqtt_message(hass, "frigate/front_door/enabled/state", "OFF")
    await hass.async_block_till_done()

    with patch(
        "custom_components.frigate.camera.monotonic",
        return_value=monotonic() + TWO_WAY_AUDIO_RETRY_SECONDS,
    ):
        async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL)
        await hass.async_block_till_done(wait_background_tasks=True)
        client.async_get_go2rtc_stream.assert_called_once()

        async_fire_mqtt_message(hass, "frigate/front_door/enabled/state", "ON")
        async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL * 2)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert client.async_get_go2rtc_stream.call_count == 2


@pytest.mark.parametrize(
    ("capabilities", "version", "streams", "camera_fps"),
    [
        # Home Assistant < 2026.11.
        (None, "0.16.1-a1b2c3d", None, 4.1),
        # Frigate < 0.14, or a version that can't be compared.
        (CAPABILITIES, "0.13.2-6476f8a", None, 4.1),
        (CAPABILITIES, "", None, 4.1),
        # No go2rtc stream at all.
        (CAPABILITIES, "0.16.1-a1b2c3d", {}, 4.1),
        # The camera is offline.
        (CAPABILITIES, "0.16.1-a1b2c3d", None, 0),
    ],
    indirect=["capabilities"],
)
async def test_frigate_camera_webrtc_two_way_audio_not_checked(
    hass: HomeAssistant,
    capabilities: Any,
    version: str,
    streams: dict[str, str] | None,
    camera_fps: float,
) -> None:
    """Test the go2rtc stream isn't checked when two-way audio can't work."""
    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    if streams is not None:
        config["go2rtc"]["streams"] = streams
        config["cameras"]["front_door"]["live"] = {
            "streams": {name: name for name in streams}
        }
    client = _create_two_way_talk_client(version=version)
    client.async_get_config = AsyncMock(return_value=config)
    client.async_get_stats.return_value["cameras"]["front_door"][
        "camera_fps"
    ] = camera_fps

    await _setup_two_way_audio_camera(hass, client)
    async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)

    client.async_get_go2rtc_stream.assert_not_called()


async def test_frigate_camera_setup_birdseye_webrtc(
    hass: HomeAssistant,
    aioclient_mock: Any,
    hass_ws_client: Any,
) -> None:
    """Set up birdseye camera."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["birdseye"] = {"restream": True}
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_ENABLE_WEBRTC: True}
    )

    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )

    entity_state = hass.states.get(TEST_CAMERA_BIRDSEYE_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2
    assert get_camera_from_entity_id(
        hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID
    ).camera_capabilities.frontend_stream_types == {StreamType.WEB_RTC}

    source = await async_get_stream_source(hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID)
    assert source
    assert source == "rtsp://example.com:8554/birdseye"

    aioclient_mock.get(
        "http://example.com/api/birdseye/latest.jpg?height=299",
        content=b"data-299",
    )

    image = await async_get_image(hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID, height=299)
    assert image
    assert image.content == b"data-299"

    client = await hass_ws_client(hass)

    aioclient_mock.post(
        "http://example.com/api/go2rtc/webrtc?src=birdseye",
        json={"type": "answer", "sdp": "return_sdp"},
    )

    await client.send_json(
        {
            "id": 5,
            "type": "camera/webrtc/offer",
            "entity_id": TEST_CAMERA_BIRDSEYE_ENTITY_ID,
            "offer": "send_sdp",
        }
    )

    response = await client.receive_json()
    assert response["id"] == 5
    assert response["type"] == TYPE_RESULT
    assert response["success"]

    # Session id
    response = await client.receive_json()
    assert response["id"] == 5
    assert response["type"] == "event"
    assert response["event"]["type"] == "session"

    # Answer
    response = await client.receive_json()
    assert response["id"] == 5
    assert response["type"] == "event"
    assert response["event"] == {
        "type": "answer",
        "answer": "return_sdp",
    }

    await client.send_json(
        {
            "id": 6,
            "type": "camera/webrtc/candidate",
            "entity_id": TEST_CAMERA_BIRDSEYE_ENTITY_ID,
            "session_id": "session_id",
            "candidate": {
                "candidate": "candidate",
            },
        }
    )

    response = await client.receive_json()
    assert response["id"] == 6
    assert response["type"] == TYPE_RESULT
    assert response["success"]


async def test_frigate_extra_attributes(hass: HomeAssistant) -> None:
    """Test that frigate extra attributes are correct."""
    await setup_mock_frigate_config_entry(hass)
    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.attributes["camera_name"] == "front_door"
    assert entity_state.attributes["client_id"] == TEST_FRIGATE_INSTANCE_ID


async def test_frigate_camera_image_height(
    hass: HomeAssistant,
    aioclient_mock: Any,
) -> None:
    """Ensure async_camera_image respects height parameter."""

    client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=client)

    aioclient_mock.get(
        "http://example.com/api/front_door/latest.jpg?height=1000",
        content=b"data-1000",
    )

    image = await async_get_image(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID, height=1000)
    assert image
    assert image.content == b"data-1000"

    # Don't specify the height (no argument should be passed).
    aioclient_mock.get(
        "http://example.com/api/front_door/latest.jpg",
        content=b"data-no-height",
    )

    image = await async_get_image(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert image
    assert image.content == b"data-no-height"


@pytest.mark.parametrize(
    "camera,entity_id",
    [
        ("front_door", TEST_CAMERA_FRONT_DOOR_ENTITY_ID),
        ("birdseye", TEST_CAMERA_BIRDSEYE_ENTITY_ID),
    ],
)
async def test_frigate_camera_image_height_before_0_15(
    hass: HomeAssistant,
    aioclient_mock: Any,
    camera: str,
    entity_id: str,
) -> None:
    """Ensure Frigate before 0.15 is sent the h parameter."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["version"] = "0.14.1"
    config["birdseye"] = {"restream": True}
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    aioclient_mock.get(
        f"http://example.com/api/{camera}/latest.jpg?h=1000",
        content=b"data-1000",
    )

    image = await async_get_image(hass, entity_id, height=1000)
    assert image
    assert image.content == b"data-1000"


async def test_frigate_camera_birdseye_image_height(
    hass: HomeAssistant,
    aioclient_mock: Any,
) -> None:
    """Ensure async_camera_image respects height parameter."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["birdseye"] = {"restream": True}
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    aioclient_mock.get(
        "http://example.com/api/birdseye/latest.jpg?height=1000",
        content=b"data-1000",
    )

    image = await async_get_image(hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID, height=1000)
    assert image
    assert image.content == b"data-1000"

    # Don't specify the height (no argument should be passed).
    aioclient_mock.get(
        "http://example.com/api/birdseye/latest.jpg",
        content=b"data-no-height",
    )

    image = await async_get_image(hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID)
    assert image
    assert image.content == b"data-no-height"


async def test_frigate_camera_setup_no_stream(hass: HomeAssistant) -> None:
    """Set up a camera without streaming."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["go2rtc"] = {}
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "idle"
    assert not entity_state.attributes["supported_features"]

    assert not await async_get_stream_source(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID)


async def test_frigate_camera_live_streams_matching_name(hass: HomeAssistant) -> None:
    """Test that live.streams prefers a stream matching the camera name."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["go2rtc"]["streams"]["front_door_hd"] = "rtsp://rtsp:password@cam/hd"
    config["cameras"]["front_door"]["live"] = {
        "streams": {"HD": "front_door_hd", "Default": "front_door"},
    }
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"

    stream_source = await async_get_stream_source(
        hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID
    )
    assert stream_source
    assert stream_source.endswith("/front_door")


async def test_frigate_camera_live_streams_no_matching_name(
    hass: HomeAssistant,
) -> None:
    """Test that live.streams falls back to first stream when no name matches."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["go2rtc"]["streams"]["front_door_hd"] = "rtsp://rtsp:password@cam/hd"
    config["cameras"]["front_door"]["live"] = {
        "streams": {"HD": "front_door_hd"},
    }
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"

    stream_source = await async_get_stream_source(
        hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID
    )
    assert stream_source
    assert stream_source.endswith("/front_door_hd")


async def test_frigate_camera_live_streams_first_not_in_go2rtc(
    hass: HomeAssistant,
) -> None:
    """Test that live.streams falls back to cam name when first stream not in go2rtc."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["cameras"]["front_door"]["live"] = {
        "streams": {"Some Label": "nonexistent_stream"},
    }
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"

    stream_source = await async_get_stream_source(
        hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID
    )
    assert stream_source
    assert stream_source.endswith("/front_door")


async def test_frigate_camera_live_streams_named_streams(hass: HomeAssistant) -> None:
    """Test live.streams shaped per Frigate's schema: {friendly_name: stream_name}.

    The camera name itself is not a go2rtc stream; only named variants are. The
    go2rtc stream name is the dict value, not the key.
    """

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["go2rtc"]["streams"] = {
        "front_door_main": "rtsp://rtsp:password@cam/main",
        "front_door_sub": "rtsp://rtsp:password@cam/sub",
    }
    config["cameras"]["front_door"]["live"] = {
        "streams": {
            "Main Stream": "front_door_main",
            "Sub Stream": "front_door_sub",
        },
    }
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"

    stream_source = await async_get_stream_source(
        hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID
    )
    assert stream_source
    assert stream_source.endswith("/front_door_main")


async def test_frigate_camera_recording_camera_state(
    hass: HomeAssistant,
    aioclient_mock: Any,
) -> None:
    """Set up an mqtt camera."""

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    await setup_mock_frigate_config_entry(hass, client=client)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2

    async_fire_mqtt_message(hass, "frigate/front_door/recordings/state", "ON")
    await hass.async_block_till_done()

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "recording"
    assert entity_state.attributes["supported_features"] == 2


async def test_camera_device_info(hass: HomeAssistant) -> None:
    """Verify camera device information."""
    config_entry = await setup_mock_frigate_config_entry(hass)

    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    device = device_registry.async_get_device(
        identifiers={(DOMAIN, f"{config_entry.entry_id}:front_door")}
    )
    assert device
    assert device.name == "Front Doorbell"
    assert device.manufacturer == NAME
    assert device.model
    assert device.model.endswith(f"/{TEST_SERVER_VERSION}")

    entities_from_device = [
        entry.entity_id
        for entry in er.async_entries_for_device(entity_registry, device.id)
    ]
    assert TEST_CAMERA_FRONT_DOOR_ENTITY_ID in entities_from_device


async def test_camera_enable_camera(hass: HomeAssistant, mqtt_mock: Any) -> None:
    """Test built in camera toggle."""

    await setup_mock_frigate_config_entry(hass)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2

    async_fire_mqtt_message(hass, "frigate/front_door/enabled/state", "ON")
    await hass.async_block_till_done()

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state

    await hass.services.async_call(
        CAMERA_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID},
        blocking=True,
    )
    mqtt_mock.async_publish.assert_called_once_with(
        "frigate/front_door/enabled/set", "ON", 0, False
    )


async def test_camera_disable_camera(hass: HomeAssistant, mqtt_mock: Any) -> None:
    """Test built in camera toggle."""

    await setup_mock_frigate_config_entry(hass)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2

    async_fire_mqtt_message(hass, "frigate/front_door/enabled/state", "OFF")
    await hass.async_block_till_done()

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state

    await hass.services.async_call(
        CAMERA_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID},
        blocking=True,
    )
    mqtt_mock.async_publish.assert_called_once_with(
        "frigate/front_door/enabled/set", "OFF", 0, False
    )


async def test_camera_enable_motion_detection(
    hass: HomeAssistant, mqtt_mock: Any
) -> None:
    """Test built in motion detection."""

    await setup_mock_frigate_config_entry(hass)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2

    async_fire_mqtt_message(hass, "frigate/front_door/motion/state", "ON")
    await hass.async_block_till_done()

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state

    await hass.services.async_call(
        CAMERA_DOMAIN,
        SERVICE_ENABLE_MOTION,
        {ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID},
        blocking=True,
    )
    mqtt_mock.async_publish.assert_called_once_with(
        "frigate/front_door/motion/set", "ON", 0, False
    )


async def test_camera_disable_motion_detection(
    hass: HomeAssistant, mqtt_mock: Any
) -> None:
    """Test built in motion detection."""

    await setup_mock_frigate_config_entry(hass)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"
    assert entity_state.attributes["supported_features"] == 2

    async_fire_mqtt_message(hass, "frigate/front_door/motion/state", "OFF")
    await hass.async_block_till_done()

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state

    await hass.services.async_call(
        CAMERA_DOMAIN,
        SERVICE_DISABLE_MOTION,
        {ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID},
        blocking=True,
    )
    mqtt_mock.async_publish.assert_called_once_with(
        "frigate/front_door/motion/set", "OFF", 0, False
    )


async def test_camera_unavailable(hass: HomeAssistant) -> None:
    """Test that camera is marked as unavailable."""
    client = create_mock_frigate_client()
    stats: dict[str, Any] = copy.deepcopy(TEST_STATS)
    client.async_get_stats = AsyncMock(return_value=stats)
    await setup_mock_frigate_config_entry(hass, client=client)

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "streaming"

    stats["cameras"]["front_door"]["camera_fps"] = 0.0

    async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL)
    await hass.async_block_till_done()

    entity_state = hass.states.get(TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert entity_state
    assert entity_state.state == "unavailable"


@pytest.mark.parametrize(
    "entityid_to_uniqueid",
    [
        (TEST_CAMERA_FRONT_DOOR_ENTITY_ID, f"{TEST_CONFIG_ENTRY_ID}:camera:front_door"),
    ],
)
async def test_camera_unique_id(
    entityid_to_uniqueid: tuple[str, str], hass: HomeAssistant
) -> None:
    """Verify entity unique_id(s)."""
    entity_id, unique_id = entityid_to_uniqueid

    await setup_mock_frigate_config_entry(hass)

    registry_entry = er.async_get(hass).async_get(entity_id)
    assert registry_entry
    assert registry_entry.unique_id == unique_id


async def test_camera_option_rtsp_stream_url_template(
    aiohttp_server: Any, hass: HomeAssistant
) -> None:
    """Verify camera with the RTSP URL template option."""
    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_RTSP_URL_TEMPLATE: ("rtsp://localhost/{{ name }}")}
    )

    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )

    source = await async_get_stream_source(hass, TEST_CAMERA_FRONT_DOOR_ENTITY_ID)
    assert source
    assert source == "rtsp://localhost/front_door"


async def test_birdseye_option_rtsp_stream_url_template(
    aiohttp_server: Any, hass: HomeAssistant
) -> None:
    """Verify birdseye cam with the RTSP URL template option."""
    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["birdseye"] = {"restream": True}
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    config_entry = create_mock_frigate_config_entry(
        hass, options={CONF_RTSP_URL_TEMPLATE: ("rtsp://localhost/{{ name }}")}
    )

    await setup_mock_frigate_config_entry(
        hass, client=client, config_entry=config_entry
    )

    source = await async_get_stream_source(hass, TEST_CAMERA_BIRDSEYE_ENTITY_ID)
    assert source
    assert source == "rtsp://localhost/birdseye"


async def test_cameras_setup_correctly_in_registry(
    aiohttp_server: Any, hass: HomeAssistant
) -> None:
    """Verify entities are enabled/visible as appropriate."""

    await setup_mock_frigate_config_entry(hass)
    await verify_entities_are_setup_correctly_in_registry(
        hass,
        entities_enabled={
            TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
        },
        entities_visible={
            TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
        },
    )


async def test_export_recording_service_call(
    hass: HomeAssistant,
) -> None:
    """Test export recording service call."""
    post_success = {"success": True, "message": "Post success"}

    client = create_mock_frigate_client()
    client.async_export_recording = AsyncMock(return_value=post_success)
    await setup_mock_frigate_config_entry(hass, client=client)

    playback_factor = "Realtime"
    start_time = "2023-09-23 13:33:44"
    end_time = "2023-09-23 18:11:22"
    await hass.services.async_call(
        DOMAIN,
        SERVICE_EXPORT_RECORDING,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_PLAYBACK_FACTOR: playback_factor,
            ATTR_START_TIME: start_time,
            ATTR_END_TIME: end_time,
        },
        blocking=True,
    )
    client.async_export_recording.assert_called_with(
        "front_door",
        playback_factor,
        datetime.datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S").timestamp(),
        datetime.datetime.strptime(end_time, "%Y-%m-%d %H:%M:%S").timestamp(),
        name=None,
    )


async def test_export_recording_service_call_error_handling(
    hass: HomeAssistant,
) -> None:
    """Test export recording service call with API error (e.g., no recordings found)."""
    client = create_mock_frigate_client()
    client.async_export_recording = AsyncMock(
        side_effect=FrigateApiClientError("No recordings found for time range")
    )
    await setup_mock_frigate_config_entry(hass, client=client)

    playback_factor = "Realtime"
    start_time = "2023-09-23 13:33:44"
    end_time = "2023-09-23 18:11:22"

    # Verify that the error is properly converted to a ServiceValidationError
    with pytest.raises(ServiceValidationError) as exc_info:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_EXPORT_RECORDING,
            {
                ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
                ATTR_PLAYBACK_FACTOR: playback_factor,
                ATTR_START_TIME: start_time,
                ATTR_END_TIME: end_time,
            },
            blocking=True,
        )

    # Verify the error message is user-friendly and mentions the possible cause
    assert "front_door" in str(exc_info.value)
    assert "no recordings exist" in str(exc_info.value).lower()

    # Verify the API was called with correct parameters
    client.async_export_recording.assert_called_with(
        "front_door",
        playback_factor,
        datetime.datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S").timestamp(),
        datetime.datetime.strptime(end_time, "%Y-%m-%d %H:%M:%S").timestamp(),
        name=None,
    )


async def test_retain_service_call(
    hass: HomeAssistant,
) -> None:
    """Test retain service call."""
    post_success = {"success": True, "message": "Post success"}

    client = create_mock_frigate_client()
    client.async_retain = AsyncMock(return_value=post_success)
    await setup_mock_frigate_config_entry(hass, client=client)

    event_id = "1656282822.206673-bovnfg"
    await hass.services.async_call(
        DOMAIN,
        SERVICE_FAVORITE_EVENT,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_EVENT_ID: event_id,
            ATTR_FAVORITE: True,
        },
        blocking=True,
    )
    client.async_retain.assert_called_with(event_id, True)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_FAVORITE_EVENT,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_EVENT_ID: event_id,
            ATTR_FAVORITE: False,
        },
        blocking=True,
    )
    client.async_retain.assert_called_with(event_id, False)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_FAVORITE_EVENT,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_EVENT_ID: event_id,
        },
        blocking=True,
    )
    client.async_retain.assert_called_with(event_id, True)


async def _setup_retain_entry(
    hass: HomeAssistant,
    aioclient_mock: Any,
    version: str,
    url: str = TEST_URL,
    client_id: str = TEST_FRIGATE_INSTANCE_ID,
) -> ConfigEntry:
    """Set up a real client with a server version independent of the config schema."""
    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config["mqtt"]["client_id"] = client_id
    config["face_recognition"] = {}
    config["classification"] = {}
    aioclient_mock.get(f"{url}/api/stats", json=TEST_STATS)
    aioclient_mock.get(f"{url}/api/version", text=version)
    aioclient_mock.get(f"{url}/api/config", json=config)
    entry: ConfigEntry = create_mock_frigate_config_entry(
        hass, data={CONF_URL: url}, entry_id=client_id, title=url
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.parametrize("favorite", [True, False])
async def test_retain_unsupported(
    hass: HomeAssistant, aioclient_mock: Any, hass_ws_client: Any, favorite: bool
) -> None:
    """Offer the action only while another server can still use it."""
    await _setup_retain_entry(hass, aioclient_mock, "0.19.0-beta1")
    assert not hass.services.has_service(DOMAIN, SERVICE_FAVORITE_EVENT)
    assert hass.services.has_service(DOMAIN, SERVICE_EXPORT_RECORDING)

    older = await _setup_retain_entry(
        hass, aioclient_mock, "0.18.4", "http://older.example.com", "older"
    )
    assert hass.services.has_service(DOMAIN, SERVICE_FAVORITE_EVENT)
    aioclient_mock.clear_requests()

    event_id = "1656282822.206673-bovnfg"
    with pytest.raises(ServiceValidationError, match=r"0\.19.*exports") as exc:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_FAVORITE_EVENT,
            {
                ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
                ATTR_EVENT_ID: event_id,
                ATTR_FAVORITE: favorite,
            },
            blocking=True,
        )

    assert await hass.config_entries.async_unload(older.entry_id)
    assert not hass.services.has_service(DOMAIN, SERVICE_FAVORITE_EVENT)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/event/retain",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
            "event_id": event_id,
            "retain": favorite,
        }
    )
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"] == {"code": "not_supported", "message": str(exc.value)}
    assert aioclient_mock.call_count == 0


async def test_retain_service_version_changes(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    """Recheck availability when a running instance changes version."""
    entry = await _setup_retain_entry(hass, aioclient_mock, "0.18.4")
    await _setup_retain_entry(
        hass, aioclient_mock, "0.19.0", "http://new.example.com", "new"
    )
    assert hass.services.has_service(DOMAIN, SERVICE_FAVORITE_EVENT)
    coordinator = hass.data[DOMAIN][entry.entry_id][ATTR_COORDINATOR]
    for version, available in (
        ("0.19.0", False),
        ("unknown", True),
        ("0.19.0", False),
        ("0.18.4", True),
    ):
        aioclient_mock.clear_requests()
        stats: dict[str, Any] = copy.deepcopy(TEST_STATS)
        stats["service"]["version"] = version
        aioclient_mock.get(f"{TEST_URL}/api/stats", json=stats)
        await coordinator.async_refresh()
        assert hass.services.has_service(DOMAIN, SERVICE_FAVORITE_EVENT) is available


async def test_ptz_move_service_call(
    hass: HomeAssistant,
    mqtt_mock: Any,
) -> None:
    """Test ptz service call."""
    client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=client)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_PTZ,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_PTZ_ACTION: "move",
            ATTR_PTZ_ARGUMENT: "up",
        },
        blocking=True,
    )
    mqtt_mock.async_publish.assert_called_once_with(
        "frigate/front_door/ptz", "move_up", 0, False
    )


async def test_ptz_preset_service_call(
    hass: HomeAssistant,
    mqtt_mock: Any,
) -> None:
    """Test ptz service call."""
    client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=client)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_PTZ,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_PTZ_ACTION: "preset",
            ATTR_PTZ_ARGUMENT: "main",
        },
        blocking=True,
    )
    mqtt_mock.async_publish.assert_called_once_with(
        "frigate/front_door/ptz", "preset_main", 0, False
    )


async def test_ptz_stop_service_call(
    hass: HomeAssistant,
    mqtt_mock: Any,
) -> None:
    """Test ptz service call."""
    client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=client)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_PTZ,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_PTZ_ACTION: "stop",
        },
        blocking=True,
    )
    mqtt_mock.async_publish.assert_called_once_with(
        "frigate/front_door/ptz", "stop", 0, False
    )


async def test_create_event_service_call(
    hass: HomeAssistant,
) -> None:
    """Test create event service call."""
    event_id = "1656282822.206673-bovnfg"
    create_success = {"success": True, "message": "Event created", "event_id": event_id}

    client = create_mock_frigate_client()
    client.async_create_event = AsyncMock(return_value=create_success)
    await setup_mock_frigate_config_entry(hass, client=client)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_CREATE_EVENT,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_LABEL: "doorbell_press",
        },
        blocking=True,
    )

    client.async_create_event.assert_called_with(
        "front_door",
        "doorbell_press",
        "",
        30,
        True,
    )


async def test_create_event_service_call_indefinite(
    hass: HomeAssistant,
) -> None:
    """Test create event service call with a indefinite duration."""
    event_id = "1656282822.206673-bovnfg"
    create_success = {"success": True, "message": "Event created", "event_id": event_id}

    client = create_mock_frigate_client()
    client.async_create_event = AsyncMock(return_value=create_success)
    await setup_mock_frigate_config_entry(hass, client=client)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_CREATE_EVENT,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_LABEL: "doorbell_press",
            ATTR_DURATION: 0,
        },
        blocking=True,
    )

    client.async_create_event.assert_called_with(
        "front_door",
        "doorbell_press",
        "",
        None,
        True,
    )


async def test_create_event_empty_label(
    hass: HomeAssistant,
) -> None:
    """Test create event service call with an empty label."""
    client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=client)

    with pytest.raises(ServiceValidationError, match="Label cannot be empty"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CREATE_EVENT,
            {
                ATTR_LABEL: "",
                ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            },
            blocking=True,
        )


async def test_end_event(
    hass: HomeAssistant,
) -> None:
    """Test end event service call."""
    event_id = "1656282822.206673-bovnfg"
    end_success = {"success": True, "message": "Event ended"}

    client = create_mock_frigate_client()
    client.async_end_event = AsyncMock(return_value=end_success)
    await setup_mock_frigate_config_entry(hass, client=client)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_END_EVENT,
        {
            ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            ATTR_EVENT_ID: event_id,
        },
        blocking=True,
    )

    client.async_end_event.assert_called_with(
        event_id,
    )


async def test_end_event_empty_event_id(
    hass: HomeAssistant,
) -> None:
    """Test end event service call with an empty event_id."""
    client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=client)

    with pytest.raises(ServiceValidationError, match="Event ID cannot be empty"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_END_EVENT,
            {
                ATTR_EVENT_ID: "",
                ATTR_ENTITY_ID: TEST_CAMERA_FRONT_DOOR_ENTITY_ID,
            },
            blocking=True,
        )
