"""Test the Frigate HA websocket API."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import logging
from typing import Any
from unittest.mock import AsyncMock

import async_timeout
import pytest
from pytest_homeassistant_custom_component.common import async_fire_mqtt_message

from custom_components.frigate.api import FrigateApiClientError
from homeassistant.core import HomeAssistant

from tests import (
    TEST_CONFIG,
    TEST_FRIGATE_INSTANCE_ID,
    create_mock_frigate_client,
    setup_mock_frigate_config_entry,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

TEST_CAMERA = "front_door"
TEST_EVENT_ID = "1656282822.206673-bovnfg"
TEST_LABEL = "person"
TEST_SUB_LABEL = "mr-frigate"
TEST_ZONE = "steps"
TEST_EVENT_DATA = "EVENT_DATA"
CAMERA_LABELS_REQUEST = {
    "id": 1,
    "type": "frigate/camera/labels",
    "instance_id": TEST_FRIGATE_INSTANCE_ID,
    "camera": TEST_CAMERA,
}


@pytest.mark.parametrize(
    ("model_config", "expected_logos"),
    [
        (
            {
                "detectors": {
                    "cpu": {
                        "model": {"labelmap": {"0": "face", "1": "dhl", "2": "amazon"}}
                    }
                }
            },
            ["amazon", "dhl"],
        ),
        (
            {
                "models": [
                    {
                        "scene": "all",
                        "all_attributes": ["dhl"],
                        "labelmap": {"0": "dhl"},
                    },
                    {
                        "scene": "driveway",
                        "all_attributes": ["custom", "plate"],
                        "non_logo_attributes": ["plate"],
                        "labelmap": {"0": "custom", "1": "plate", "2": "car"},
                    },
                ]
            },
            ["custom"],
        ),
        ({}, []),
    ],
)
async def test_get_camera_labels(
    hass: HomeAssistant,
    hass_ws_client: Any,
    model_config: dict[str, Any],
    expected_logos: list[str],
) -> None:
    """Only return supported logos and tracked objects from the cached config."""
    client = create_mock_frigate_client()
    config: dict[str, Any] = deepcopy(TEST_CONFIG)
    config.update(model_config)
    config["cameras"][TEST_CAMERA]["detect"]["scene"] = "driveway"
    client.async_get_config.return_value = config
    await setup_mock_frigate_config_entry(hass, client=client)
    client.reset_mock()

    ws_client = await hass_ws_client()
    await ws_client.send_json(CAMERA_LABELS_REQUEST)
    response = await ws_client.receive_json()
    assert response["success"]
    assert response["result"] == {
        "logo_attributes": expected_logos,
        "tracked_objects": ["amazon", "face", "person"],
    }
    client.async_get_config.assert_not_called()
    client.async_get_events.assert_not_called()


@pytest.mark.parametrize(
    ("instance_id", "camera"),
    [("missing", TEST_CAMERA), (TEST_FRIGATE_INSTANCE_ID, "missing")],
)
async def test_get_camera_labels_not_found(
    hass: HomeAssistant, hass_ws_client: Any, instance_id: str, camera: str
) -> None:
    """Reject unknown instances and cameras."""
    await setup_mock_frigate_config_entry(hass)
    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {**CAMERA_LABELS_REQUEST, "instance_id": instance_id, "camera": camera}
    )
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_get_camera_labels_requires_admin(
    hass: HomeAssistant, hass_ws_client: Any, hass_read_only_access_token: str
) -> None:
    """Keep camera configuration restricted to admins."""
    await setup_mock_frigate_config_entry(hass)
    ws_client = await hass_ws_client(access_token=hass_read_only_access_token)
    await ws_client.send_json(CAMERA_LABELS_REQUEST)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "unauthorized"


async def test_retain_success(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test un/retaining an event."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    retain_json: dict[str, Any] = {
        "id": 1,
        "type": "frigate/event/retain",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "event_id": TEST_EVENT_ID,
        "retain": True,
    }

    retain_success = {"retain": "success"}
    mock_client.async_retain = AsyncMock(return_value=retain_success)
    await ws_client.send_json(retain_json)

    response = await ws_client.receive_json()
    mock_client.async_retain.assert_called_with(TEST_EVENT_ID, True, decode_json=False)
    assert response["success"]
    assert response["result"] == retain_success

    unretain_success = {"unretain": "success"}
    mock_client.async_retain = AsyncMock(return_value=unretain_success)
    await ws_client.send_json(
        {
            **retain_json,
            "id": 2,
            "retain": False,
        }
    )

    response = await ws_client.receive_json()
    mock_client.async_retain.assert_called_with(TEST_EVENT_ID, False, decode_json=False)
    assert response["success"]
    assert response["result"] == unretain_success


async def test_retain_missing_args(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test retaining an event with missing arguments."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    retain_json = {
        "id": 1,
        "type": "frigate/event/retain",
    }

    await ws_client.send_json(retain_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "invalid_format"


async def test_retain_instance_not_found(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retaining an event with an instance that is not found."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    retain_json = {
        "id": 1,
        "type": "frigate/event/retain",
        "instance_id": "THIS-IS-NOT-A-REAL-INSTANCE-ID",
        "event_id": TEST_EVENT_ID,
        "retain": True,
    }

    await ws_client.send_json(retain_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_retain_api_error(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test retaining an event when the API has an error."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    retain_json = {
        "id": 1,
        "type": "frigate/event/retain",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "event_id": TEST_EVENT_ID,
        "retain": True,
    }

    mock_client.async_retain = AsyncMock(side_effect=FrigateApiClientError)

    await ws_client.send_json(retain_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "frigate_error"


async def test_get_recordings_success(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test retrieving recordings successfully."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    recording_json: dict[str, Any] = {
        "id": 1,
        "type": "frigate/recordings/summary",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "camera": TEST_CAMERA,
    }

    recording_success = {"recording": "summary"}
    mock_client.async_get_recordings_summary = AsyncMock(return_value=recording_success)
    await ws_client.send_json({**recording_json, "timezone": "Europe/Dublin"})

    response = await ws_client.receive_json()
    mock_client.async_get_recordings_summary.assert_called_with(
        TEST_CAMERA, "Europe/Dublin", decode_json=False
    )
    assert response["success"]
    assert response["result"] == recording_success

    recording_success = {"recording": "get"}
    after = 1
    before = 2
    mock_client.async_get_recordings = AsyncMock(return_value=recording_success)
    await ws_client.send_json(
        {
            **recording_json,
            "id": 2,
            "type": "frigate/recordings/get",
            "after": after,
            "before": before,
        }
    )

    response = await ws_client.receive_json()
    mock_client.async_get_recordings.assert_called_with(
        TEST_CAMERA, after, before, decode_json=False
    )
    assert response["success"]
    assert response["result"] == recording_success


async def test_get_recordings_instance_not_found(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving recordings from a non-existent instance."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    recording_json = {
        "id": 1,
        "type": "frigate/recordings/summary",
        "instance_id": "THIS-IS-NOT-A-REAL-INSTANCE-ID",
        "camera": TEST_CAMERA,
    }

    await ws_client.send_json(recording_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"

    await ws_client.send_json(
        {
            **recording_json,
            "id": 2,
            "type": "frigate/recordings/get",
        }
    )
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_get_recordings_api_error(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving recordings when the API has an error."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    recording_json = {
        "id": 1,
        "type": "frigate/recordings/summary",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "camera": TEST_CAMERA,
    }

    mock_client.async_get_recordings_summary = AsyncMock(
        side_effect=FrigateApiClientError
    )

    await ws_client.send_json(recording_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "frigate_error"

    mock_client.async_get_recordings = AsyncMock(side_effect=FrigateApiClientError)

    await ws_client.send_json(
        {
            **recording_json,
            "id": 2,
            "type": "frigate/recordings/get",
        }
    )
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "frigate_error"


async def test_get_events_success(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test retrieving events successfully."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    events_json = {
        "id": 1,
        "type": "frigate/events/get",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "cameras": [TEST_CAMERA],
        "labels": [TEST_LABEL],
        "sub_labels": [TEST_SUB_LABEL],
        "zones": [TEST_ZONE],
        "after": 1,
        "before": 2,
        "limit": 3,
        "has_clip": True,
        "has_snapshot": True,
        "favorites": True,
        "sort": "date_asc",
    }

    events_success = {"events": "summary"}
    mock_client.async_get_events = AsyncMock(return_value=events_success)
    await ws_client.send_json(events_json)

    response = await ws_client.receive_json()
    mock_client.async_get_events.assert_called_with(
        [TEST_CAMERA],
        [TEST_LABEL],
        [TEST_SUB_LABEL],
        [TEST_ZONE],
        1,
        2,
        3,
        True,
        True,
        True,
        "date_asc",
        decode_json=False,
    )
    assert response["success"]
    assert response["result"] == events_success


async def test_get_events_instance_not_found(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving events from a non-existent instance."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    events_json = {
        "id": 1,
        "type": "frigate/events/get",
        "instance_id": "THIS-IS-NOT-A-REAL-INSTANCE-ID",
        "cameras": [TEST_CAMERA],
    }

    await ws_client.send_json(events_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_get_events_api_error(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test retrieving events when the API has an error."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    recording_json = {
        "id": 1,
        "type": "frigate/events/get",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "cameras": [TEST_CAMERA],
    }

    mock_client.async_get_events = AsyncMock(side_effect=FrigateApiClientError)

    await ws_client.send_json(recording_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "frigate_error"


async def test_get_events_summary_success(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving events summary successfully."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    events_summary_json = {
        "id": 1,
        "type": "frigate/events/summary",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "has_clip": True,
        "has_snapshot": True,
        "timezone": "US/Pacific",
    }

    events_summary_success = {"events": "summary"}
    mock_client.async_get_event_summary = AsyncMock(return_value=events_summary_success)
    await ws_client.send_json(events_summary_json)

    response = await ws_client.receive_json()
    mock_client.async_get_event_summary.assert_called_with(
        True, True, "US/Pacific", decode_json=False
    )
    assert response["success"]
    assert response["result"] == events_summary_success


async def test_get_events_summary_instance_not_found(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving events summary from a non-existent instance."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    events_summary_json = {
        "id": 1,
        "type": "frigate/events/summary",
        "instance_id": "THIS-IS-NOT-A-REAL-INSTANCE-ID",
    }

    await ws_client.send_json(events_summary_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_get_events_summary_api_error(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving events summary when the API has an error."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    events_summary_json = {
        "id": 1,
        "type": "frigate/events/summary",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
    }

    mock_client.async_get_event_summary = AsyncMock(side_effect=FrigateApiClientError)

    await ws_client.send_json(events_summary_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "frigate_error"


async def test_get_ptz_info_success(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test retrieving PTZ info successfully."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    ptz_info_json = {
        "id": 1,
        "type": "frigate/ptz/info",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "camera": "master_bedroom",
    }
    ptz_info_success = {
        "features": ["pt", "zoom", "pt-r", "zoom-r"],
        "name": "master_bedroom",
        "presets": [
            "preset01",
            "preset02",
        ],
    }
    mock_client.async_get_ptz_info = AsyncMock(return_value=ptz_info_success)
    await ws_client.send_json(ptz_info_json)

    response = await ws_client.receive_json()
    mock_client.async_get_ptz_info.assert_called_with(
        "master_bedroom", decode_json=False
    )
    assert response["success"]
    assert response["result"] == ptz_info_success


async def test_get_ptz_info_instance_not_found(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving PTZ info from a non-existent instance."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    ptz_info_json = {
        "id": 1,
        "type": "frigate/ptz/info",
        "instance_id": "THIS-IS-NOT-A-REAL-INSTANCE-ID",
        "camera": "master_bedroom",
    }

    await ws_client.send_json(ptz_info_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_get_ptz_info_api_error(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test retrieving PTZ info when the API has an error."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    ptz_info_json = {
        "id": 1,
        "type": "frigate/ptz/info",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "camera": "master_bedroom",
    }

    mock_client.async_get_ptz_info = AsyncMock(side_effect=FrigateApiClientError)

    await ws_client.send_json(ptz_info_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "frigate_error"


async def test_subscribe_events(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test subscribing to events."""

    await setup_mock_frigate_config_entry(hass)

    ws_client_1 = await hass_ws_client()
    await ws_client_1.send_json(
        {
            "id": 1,
            "type": "frigate/events/subscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
        }
    )

    response = await ws_client_1.receive_json()
    assert response["success"]
    assert response["result"] == 1

    ws_client_2 = await hass_ws_client()
    await ws_client_2.send_json(
        {
            "id": 2,
            "type": "frigate/events/subscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
        }
    )

    response = await ws_client_2.receive_json()
    assert response["success"]
    assert response["result"] == 2

    async_fire_mqtt_message(hass, "frigate/events", TEST_EVENT_DATA)
    await hass.async_block_till_done()

    response = await ws_client_1.receive_json()
    assert response["event"] == TEST_EVENT_DATA

    response = await ws_client_2.receive_json()
    assert response["event"] == TEST_EVENT_DATA


async def test_subscribe_events_invalid_instance_id(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test subscribing to events with an invalid instance id"""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/events/subscribe",
            "instance_id": "DOES_NOT_EXIST",
        }
    )

    response = await ws_client.receive_json()
    assert response["error"]["code"] == "not_found"


async def test_unsubscribe_events(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test unsubscribing from events."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/events/subscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
        }
    )

    response = await ws_client.receive_json()
    assert response["success"]
    assert response["result"] == 1

    await ws_client.send_json(
        {
            "id": 2,
            "type": "frigate/events/unsubscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
            "subscription_id": 1,
        }
    )

    response = await ws_client.receive_json()
    assert response["success"]

    async_fire_mqtt_message(hass, "frigate/events", TEST_EVENT_DATA)
    await hass.async_block_till_done()

    with pytest.raises(asyncio.exceptions.TimeoutError):
        async with async_timeout.timeout(0):
            response = await ws_client.receive_json()


async def test_unsubscribe_events_invalid_instance_id(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test unsubscribing events from an invalid instance id."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/events/unsubscribe",
            "instance_id": "DOES_NOT_EXIST",
            "subscription_id": 1,
        }
    )

    response = await ws_client.receive_json()
    assert response["error"]["code"] == "not_found"


async def test_unsubscribe_events_from_invalid_subscription(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test unsubscribing events from a subscription that does not exist."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/events/unsubscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
            "subscription_id": 20000,
        }
    )

    response = await ws_client.receive_json()
    assert response["error"]["code"] == "not_found"


async def test_unload_unsubscribes_from_events(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test to verify unload unsubscribes from events."""

    config_entry = await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/events/subscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
        }
    )

    response = await ws_client.receive_json()
    assert response["success"]
    assert response["result"] == 1

    await hass.config_entries.async_unload(config_entry.entry_id)

    async_fire_mqtt_message(hass, "frigate/events", TEST_EVENT_DATA)
    await hass.async_block_till_done()

    with pytest.raises(asyncio.exceptions.TimeoutError):
        async with async_timeout.timeout(0):
            response = await ws_client.receive_json()


async def test_get_reviews_unreviewed_success(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving unreviewed reviews (reviewed=False)."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    reviews_json = {
        "id": 1,
        "type": "frigate/reviews/get",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "cameras": [TEST_CAMERA],
        "labels": [TEST_LABEL],
        "zones": [TEST_ZONE],
        "severity": "alert",
        "after": 1735000000.0,
        "before": 1735100000.0,
        "limit": 10,
        "reviewed": False,
        "sort": "date_asc",
    }

    reviews_success = {"reviews": "data"}
    mock_client.async_get_reviews = AsyncMock(return_value=reviews_success)
    await ws_client.send_json(reviews_json)

    response = await ws_client.receive_json()
    mock_client.async_get_reviews.assert_called_with(
        [TEST_CAMERA],
        [TEST_LABEL],
        [TEST_ZONE],
        "alert",
        1735000000.0,
        1735100000.0,
        10,
        False,
        "date_asc",
        decode_json=False,
    )
    assert response["success"]
    assert response["result"] == reviews_success


async def test_get_reviews_reviewed_success(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving reviewed reviews (reviewed=True)."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    reviews_json = {
        "id": 1,
        "type": "frigate/reviews/get",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "cameras": [TEST_CAMERA],
        "reviewed": True,
    }

    reviews_success = {"reviews": "data"}
    mock_client.async_get_reviews = AsyncMock(return_value=reviews_success)
    await ws_client.send_json(reviews_json)

    response = await ws_client.receive_json()
    mock_client.async_get_reviews.assert_called_with(
        [TEST_CAMERA],
        None,
        None,
        None,
        None,
        None,
        None,
        True,
        None,
        decode_json=False,
    )
    assert response["success"]
    assert response["result"] == reviews_success


async def test_get_reviews_no_filter_success(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving all reviews (no reviewed filter)."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    reviews_json = {
        "id": 1,
        "type": "frigate/reviews/get",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "cameras": [TEST_CAMERA],
        # No "reviewed" field - should pass None to the API
    }

    reviews_success = {"reviews": "data"}
    mock_client.async_get_reviews = AsyncMock(return_value=reviews_success)
    await ws_client.send_json(reviews_json)

    response = await ws_client.receive_json()
    mock_client.async_get_reviews.assert_called_with(
        [TEST_CAMERA],
        None,
        None,
        None,
        None,
        None,
        None,
        None,  # No reviewed filter
        None,
        decode_json=False,
    )
    assert response["success"]
    assert response["result"] == reviews_success


async def test_get_reviews_instance_not_found(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test retrieving reviews from a non-existent instance."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    reviews_json = {
        "id": 1,
        "type": "frigate/reviews/get",
        "instance_id": "THIS-IS-NOT-A-REAL-INSTANCE-ID",
    }

    await ws_client.send_json(reviews_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_get_reviews_api_error(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test retrieving reviews when the API has an error."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    reviews_json = {
        "id": 1,
        "type": "frigate/reviews/get",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
    }

    mock_client.async_get_reviews = AsyncMock(side_effect=FrigateApiClientError)

    await ws_client.send_json(reviews_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "frigate_error"


async def test_set_reviews_viewed_success(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test marking reviews as viewed successfully."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    reviews_viewed_json = {
        "id": 1,
        "type": "frigate/reviews/viewed",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "ids": ["review_id_1", "review_id_2"],
        "viewed": True,
    }

    viewed_success = {"success": True, "message": "Reviews updated"}
    mock_client.async_set_reviews_viewed = AsyncMock(return_value=viewed_success)
    await ws_client.send_json(reviews_viewed_json)

    response = await ws_client.receive_json()
    mock_client.async_set_reviews_viewed.assert_called_with(
        ["review_id_1", "review_id_2"], True
    )
    assert response["success"]
    assert response["result"] == viewed_success


async def test_set_reviews_viewed_instance_not_found(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test marking reviews as viewed from a non-existent instance."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    reviews_viewed_json = {
        "id": 1,
        "type": "frigate/reviews/viewed",
        "instance_id": "THIS-IS-NOT-A-REAL-INSTANCE-ID",
        "ids": ["review_id_1"],
    }

    await ws_client.send_json(reviews_viewed_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_set_reviews_viewed_api_error(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test marking reviews as viewed when the API has an error."""

    mock_client = create_mock_frigate_client()
    await setup_mock_frigate_config_entry(hass, client=mock_client)

    ws_client = await hass_ws_client()
    reviews_viewed_json = {
        "id": 1,
        "type": "frigate/reviews/viewed",
        "instance_id": TEST_FRIGATE_INSTANCE_ID,
        "ids": ["review_id_1"],
    }

    mock_client.async_set_reviews_viewed = AsyncMock(side_effect=FrigateApiClientError)

    await ws_client.send_json(reviews_viewed_json)
    response = await ws_client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "frigate_error"


TEST_REVIEW_DATA = "REVIEW_DATA"


async def test_subscribe_reviews(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test subscribing to reviews."""

    await setup_mock_frigate_config_entry(hass)

    ws_client_1 = await hass_ws_client()
    await ws_client_1.send_json(
        {
            "id": 1,
            "type": "frigate/reviews/subscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
        }
    )

    response = await ws_client_1.receive_json()
    assert response["success"]
    assert response["result"] == 1

    ws_client_2 = await hass_ws_client()
    await ws_client_2.send_json(
        {
            "id": 2,
            "type": "frigate/reviews/subscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
        }
    )

    response = await ws_client_2.receive_json()
    assert response["success"]
    assert response["result"] == 2

    async_fire_mqtt_message(hass, "frigate/reviews", TEST_REVIEW_DATA)
    await hass.async_block_till_done()

    response = await ws_client_1.receive_json()
    assert response["event"] == TEST_REVIEW_DATA

    response = await ws_client_2.receive_json()
    assert response["event"] == TEST_REVIEW_DATA


async def test_subscribe_reviews_invalid_instance_id(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test subscribing to reviews with an invalid instance id"""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/reviews/subscribe",
            "instance_id": "DOES_NOT_EXIST",
        }
    )

    response = await ws_client.receive_json()
    assert response["error"]["code"] == "not_found"


async def test_unsubscribe_reviews(hass: HomeAssistant, hass_ws_client: Any) -> None:
    """Test unsubscribing from reviews."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/reviews/subscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
        }
    )

    response = await ws_client.receive_json()
    assert response["success"]
    assert response["result"] == 1

    await ws_client.send_json(
        {
            "id": 2,
            "type": "frigate/reviews/unsubscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
            "subscription_id": 1,
        }
    )

    response = await ws_client.receive_json()
    assert response["success"]

    async_fire_mqtt_message(hass, "frigate/reviews", TEST_REVIEW_DATA)
    await hass.async_block_till_done()

    with pytest.raises(asyncio.exceptions.TimeoutError):
        async with async_timeout.timeout(0):
            response = await ws_client.receive_json()


async def test_unsubscribe_reviews_invalid_instance_id(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test unsubscribing reviews from an invalid instance id."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/reviews/unsubscribe",
            "instance_id": "DOES_NOT_EXIST",
            "subscription_id": 1,
        }
    )

    response = await ws_client.receive_json()
    assert response["error"]["code"] == "not_found"


async def test_unsubscribe_reviews_from_invalid_subscription(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test unsubscribing reviews from a subscription that does not exist."""

    await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/reviews/unsubscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
            "subscription_id": 20000,
        }
    )

    response = await ws_client.receive_json()
    assert response["error"]["code"] == "not_found"


async def test_unload_unsubscribes_from_reviews(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Test to verify unload unsubscribes from reviews."""

    config_entry = await setup_mock_frigate_config_entry(hass)

    ws_client = await hass_ws_client()
    await ws_client.send_json(
        {
            "id": 1,
            "type": "frigate/reviews/subscribe",
            "instance_id": TEST_FRIGATE_INSTANCE_ID,
        }
    )

    response = await ws_client.receive_json()
    assert response["success"]
    assert response["result"] == 1

    await hass.config_entries.async_unload(config_entry.entry_id)

    async_fire_mqtt_message(hass, "frigate/reviews", TEST_REVIEW_DATA)
    await hass.async_block_till_done()

    with pytest.raises(asyncio.exceptions.TimeoutError):
        async with async_timeout.timeout(0):
            response = await ws_client.receive_json()
