"""Support for Frigate cameras."""

from __future__ import annotations

import asyncio
import datetime
import logging
from time import monotonic
from typing import Any

import aiohttp
import async_timeout
from awesomeversion import AwesomeVersion, AwesomeVersionCompareException
from jinja2 import Template
import voluptuous as vol
from yarl import URL

from custom_components.frigate.api import (
    FrigateApiClient,
    FrigateApiClientError,
    FrigateEventRetentionUnsupported,
)
from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
    WebRTCAnswer,
    WebRTCSendMessage,
)
from homeassistant.components.mqtt import async_publish
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_platform
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.hass_dict import HassKey

from . import (
    FrigateDataUpdateCoordinator,
    FrigateEntity,
    FrigateMQTTEntity,
    ReceiveMessage,
    decode_if_necessary,
    get_frigate_device_identifier,
    get_frigate_entity_unique_id,
    get_frigate_friendly_name,
    get_frigate_via_device,
    verify_frigate_version,
)
from .const import (
    ATTR_CLIENT,
    ATTR_CONFIG,
    ATTR_COORDINATOR,
    ATTR_DURATION,
    ATTR_END_TIME,
    ATTR_EVENT_ID,
    ATTR_FAVORITE,
    ATTR_INCLUDE_RECORDING,
    ATTR_LABEL,
    ATTR_NAME,
    ATTR_PLAYBACK_FACTOR,
    ATTR_PTZ_ACTION,
    ATTR_PTZ_ARGUMENT,
    ATTR_START_TIME,
    ATTR_SUB_LABEL,
    CONF_ENABLE_WEBRTC,
    CONF_RTSP_URL_TEMPLATE,
    DEVICE_CLASS_CAMERA,
    DOMAIN,
    NAME,
    SERVICE_CREATE_EVENT,
    SERVICE_END_EVENT,
    SERVICE_EXPORT_RECORDING,
    SERVICE_FAVORITE_EVENT,
    SERVICE_PTZ,
)
from .views import get_frigate_instance_id_for_config_entry

try:
    from homeassistant.components.camera import (  # type: ignore[attr-defined,unused-ignore]
        CameraEntityCapabilities,
    )
except (
    ImportError
):  # pragma: no cover  # Home Assistant < 2026.11 has no two-way audio.
    CameraEntityCapabilities = None  # type: ignore[assignment,misc,unused-ignore]

_LOGGER: logging.Logger = logging.getLogger(__name__)

_FAVORITE_EVENT_ENTRIES: HassKey[set[str]] = HassKey("frigate.favorite_event_entries")

# How long to wait before checking a go2rtc stream for two-way audio again
# when the last check failed or go2rtc couldn't probe every source.
TWO_WAY_AUDIO_RETRY_SECONDS = 300


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Camera entry setup."""

    frigate_config = hass.data[DOMAIN][entry.entry_id][ATTR_CONFIG]
    frigate_client = hass.data[DOMAIN][entry.entry_id][ATTR_CLIENT]
    client_id = get_frigate_instance_id_for_config_entry(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id][ATTR_COORDINATOR]

    frigate_webrtc = entry.options.get(CONF_ENABLE_WEBRTC, False)
    camera_type = FrigateCameraWebRTC if frigate_webrtc else FrigateCamera
    birdseye_type = BirdseyeCameraWebRTC if frigate_webrtc else BirdseyeCamera

    async_add_entities(
        [
            camera_type(
                entry,
                cam_name,
                frigate_client,
                client_id,
                coordinator,
                frigate_config,
                camera_config,
            )
            for cam_name, camera_config in frigate_config["cameras"].items()
        ]
        + (
            [birdseye_type(entry, frigate_client, frigate_config)]
            if frigate_config.get("birdseye", {}).get("restream", False)
            else []
        )
    )

    # setup services
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_EXPORT_RECORDING,
        {
            vol.Required(ATTR_PLAYBACK_FACTOR, default="realtime"): str,
            vol.Required(ATTR_START_TIME): str,
            vol.Required(ATTR_END_TIME): str,
            vol.Optional(ATTR_NAME, default=None): vol.Any(str, None),
        },
        SERVICE_EXPORT_RECORDING,
    )
    platform.async_register_entity_service(
        SERVICE_PTZ,
        {
            vol.Required(ATTR_PTZ_ACTION): str,
            vol.Optional(ATTR_PTZ_ARGUMENT, default=""): str,
        },
        SERVICE_PTZ,
    )
    platform.async_register_entity_service(
        SERVICE_CREATE_EVENT,
        {
            vol.Required(ATTR_LABEL): str,
            vol.Optional(ATTR_SUB_LABEL, default=""): str,
            vol.Optional(ATTR_DURATION, default=30): int,
            vol.Optional(ATTR_INCLUDE_RECORDING, default=True): bool,
        },
        SERVICE_CREATE_EVENT,
        supports_response=SupportsResponse.OPTIONAL,
    )
    platform.async_register_entity_service(
        SERVICE_END_EVENT,
        {
            vol.Required(ATTR_EVENT_ID): str,
        },
        SERVICE_END_EVENT,
        supports_response=SupportsResponse.OPTIONAL,
    )

    # Home Assistant shares the action across all Frigate camera platforms.
    favorite_entries = hass.data.setdefault(_FAVORITE_EVENT_ENTRIES, set())

    @callback
    def async_update_favorite_service(*, unloading: bool = False) -> None:
        """Offer the action while at least one loaded instance can use it."""
        was_available = bool(favorite_entries)
        if not unloading and frigate_client.supports_event_retention:
            favorite_entries.add(entry.entry_id)
        else:
            favorite_entries.discard(entry.entry_id)

        if was_available == bool(favorite_entries):
            return
        if not favorite_entries:
            hass.services.async_remove(DOMAIN, SERVICE_FAVORITE_EVENT)
            return
        platform.async_register_entity_service(
            SERVICE_FAVORITE_EVENT,
            {
                vol.Required(ATTR_EVENT_ID): str,
                vol.Optional(ATTR_FAVORITE, default=True): bool,
            },
            SERVICE_FAVORITE_EVENT,
        )

    async_update_favorite_service()
    entry.async_on_unload(lambda: async_update_favorite_service(unloading=True))
    entry.async_on_unload(coordinator.async_add_listener(async_update_favorite_service))


def _latest_frame_query(
    frigate_config: dict[str, Any], height: int | None
) -> dict[str, int]:
    """Get the query parameters to request latest.jpg at the given height."""
    if height is None or height <= 0:
        return {}
    # Frigate 0.15 renamed the "h" parameter to "height".
    if verify_frigate_version(frigate_config, "0.15"):
        return {"height": height}
    return {"h": height}


def _two_way_audio_from_stream(stream: Any) -> bool | None:
    """Return whether a go2rtc stream can send audio to the camera.

    A producer with an "audio, sendonly" media is a backchannel, such as an
    isapi:// or onvif:// source. The Frigate UI uses the same check for its
    two-way talk button. Returns None when go2rtc couldn't probe every
    source, so the answer isn't known yet.
    """
    if not isinstance(stream, dict) or not isinstance(
        producers := stream.get("producers", []), list
    ):
        return None
    probed = True
    for producer in producers:
        medias = producer.get("medias") if isinstance(producer, dict) else None
        if not isinstance(medias, list):
            probed = False
            continue
        if any(
            isinstance(media, str) and "audio, sendonly" in media for media in medias
        ):
            return True
    return False if probed else None


def _frigate_version_at_least(stats: dict[str, Any] | None, version: str) -> bool:
    """Return whether the Frigate server in the stats is at least a version."""
    server_version = str(((stats or {}).get("service") or {}).get("version", ""))
    try:
        # Not >=, which is False for "0.14.0" and "0.14".
        return not AwesomeVersion(server_version.split("-")[0]) < AwesomeVersion(
            version
        )
    except AwesomeVersionCompareException:
        return False


class FrigateCamera(
    FrigateMQTTEntity, CoordinatorEntity[FrigateDataUpdateCoordinator], Camera
):
    """A Frigate camera."""

    # sets the entity name to same as device name ex: camera.front_doorbell
    _attr_name = None

    def __init__(
        self,
        config_entry: ConfigEntry,
        cam_name: str,
        frigate_client: FrigateApiClient,
        frigate_client_id: Any | None,
        coordinator: FrigateDataUpdateCoordinator,
        frigate_config: dict[str, Any],
        camera_config: dict[str, Any],
    ) -> None:
        """Initialize a Frigate camera."""
        self._set_entity_id("camera", cam_name)
        self._client = frigate_client
        self._client_id = frigate_client_id
        self._frigate_config = frigate_config
        self._camera_config = camera_config
        self._cam_name = cam_name
        super().__init__(
            config_entry,
            frigate_config,
            {
                "state_topic": {
                    "msg_callback": self._state_message_received,
                    "qos": 0,
                    "topic": (
                        f"{self._frigate_config['mqtt']['topic_prefix']}"
                        f"/{self._cam_name}/recordings/state"
                    ),
                    "encoding": None,
                },
                "motion_topic": {
                    "msg_callback": self._motion_message_received,
                    "qos": 0,
                    "topic": (
                        f"{self._frigate_config['mqtt']['topic_prefix']}"
                        f"/{self._cam_name}/motion/state"
                    ),
                    "encoding": None,
                },
                "enabled_topic": {
                    "msg_callback": self._enabled_message_received,
                    "qos": 0,
                    "topic": (
                        f"{self._frigate_config['mqtt']['topic_prefix']}"
                        f"/{self._cam_name}/enabled/state"
                    ),
                    "encoding": None,
                },
            },
        )
        FrigateEntity.__init__(self, config_entry)
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._url = config_entry.data[CONF_URL]
        self._attr_is_on = True
        # The device_class is used to filter out regular camera entities
        # from motion camera entities on selectors
        self._attr_device_class = DEVICE_CLASS_CAMERA
        self._stream_source: str | None = None
        self._stream_name = self._get_stream_name()
        self._attr_is_streaming = self._stream_name is not None
        self._attr_is_recording = self._camera_config.get("record", {}).get("enabled")
        self._attr_motion_detection_enabled = self._camera_config.get("motion", {}).get(
            "enabled"
        )
        self._turn_on_off_topic = (
            f"{frigate_config['mqtt']['topic_prefix']}" f"/{self._cam_name}/enabled/set"
        )
        self._ptz_topic = (
            f"{frigate_config['mqtt']['topic_prefix']}" f"/{self._cam_name}/ptz"
        )
        self._set_motion_topic = (
            f"{frigate_config['mqtt']['topic_prefix']}" f"/{self._cam_name}/motion/set"
        )

        if self._attr_is_streaming:
            streaming_template = config_entry.options.get(
                CONF_RTSP_URL_TEMPLATE, ""
            ).strip()

            if streaming_template:
                # Can't use homeassistant.helpers.template as it requires hass which
                # is not available in the constructor, so use direct jinja2
                # template instead. This means templates cannot access HomeAssistant
                # state, but rather only the camera config.
                self._stream_source = Template(streaming_template).render(
                    **self._camera_config
                )
            else:
                self._stream_source = (
                    f"rtsp://{URL(self._url).host}:8554/{self._stream_name}"
                )

    def _get_stream_name(self) -> str | None:
        """Get the go2rtc stream name for this camera.

        Checks live.streams from camera config first (prefer matching name,
        fallback to first entry), then checks go2rtc.streams for camera name.
        live.streams maps {friendly_name: go2rtc_stream_name}, so the stream
        name is the dict value.
        """
        go2rtc_streams: dict[str, list[str]] = self._frigate_config.get(
            "go2rtc", {}
        ).get("streams", {})
        live_streams: dict[str, str] = self._camera_config.get("live", {}).get(
            "streams", {}
        )

        if live_streams:
            stream_names = list(live_streams.values())
            # Prefer a stream matching the camera name
            for stream in stream_names:
                if stream in go2rtc_streams and stream == self._cam_name:
                    return stream
            # Otherwise use the first stream in the dict
            first_stream = stream_names[0]
            if first_stream in go2rtc_streams:
                return first_stream

        # Fallback: check if camera name exists in go2rtc streams
        if self._cam_name in go2rtc_streams:
            return self._cam_name

        return None

    @callback
    def _state_message_received(self, msg: ReceiveMessage) -> None:
        """Handle a new received MQTT state message."""
        self._attr_is_recording = decode_if_necessary(msg.payload) == "ON"
        self.async_write_ha_state()

    @callback
    def _motion_message_received(self, msg: ReceiveMessage) -> None:
        """Handle a new received MQTT extra message."""
        self._attr_motion_detection_enabled = decode_if_necessary(msg.payload) == "ON"
        self.async_write_ha_state()

    @callback
    def _enabled_message_received(self, msg: ReceiveMessage) -> None:
        """Handle a new received MQTT extra message."""
        self._attr_is_on = decode_if_necessary(msg.payload) == "ON"

        if self._attr_is_on:
            self._stream_name = self._get_stream_name()
            self._attr_is_streaming = self._stream_name is not None
            self._attr_is_recording = self._camera_config.get("record", {}).get(
                "enabled"
            )
        else:
            self._attr_is_streaming = False
            self._attr_is_recording = False

        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Signal when frigate loses connection to camera."""
        if not self._attr_is_on:
            # if the camera is off it may appear unavailable
            # but it should be available for service calls
            return True

        if self.coordinator.data:
            if (
                self.coordinator.data.get("cameras", {})
                .get(self._cam_name, {})
                .get("camera_fps", 0)
                == 0
            ):
                return False
        return super().available

    @property
    def unique_id(self) -> str:
        """Return a unique ID to use for this entity."""
        return get_frigate_entity_unique_id(
            self._config_entry.entry_id,
            "camera",
            self._cam_name,
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information."""
        return {
            "identifiers": {
                get_frigate_device_identifier(self._config_entry, self._cam_name)
            },
            **get_frigate_via_device(self.hass, self._config_entry),
            "name": get_frigate_friendly_name(self.frigate_config, self._cam_name),
            "model": self._get_model(),
            "configuration_url": f"{self._url}/#{self._cam_name}",
            "manufacturer": NAME,
        }

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Return entity specific state attributes."""
        return {
            "client_id": str(self._client_id),
            "camera_name": self._cam_name,
        }

    @property
    def supported_features(self) -> CameraEntityFeature:
        """Return supported features of this camera."""
        if not self._attr_is_streaming:
            return CameraEntityFeature(0)
        return CameraEntityFeature.STREAM

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return bytes of camera image."""
        websession = async_get_clientsession(
            self.hass, verify_ssl=self._client.validate_ssl
        )

        image_url = str(
            URL(self._url)
            / f"api/{self._cam_name}/latest.jpg"
            % _latest_frame_query(self._frigate_config, height)
        )

        headers = await self._client.get_auth_headers()
        async with async_timeout.timeout(10):
            response = await websession.get(image_url, headers=headers)
            return await response.read()

    async def stream_source(self) -> str | None:
        """Return the source of the stream."""
        return self._stream_source

    async def async_turn_on(self) -> None:
        """Turn on the camera."""
        if verify_frigate_version(self._frigate_config, "0.16"):
            await async_publish(
                self.hass,
                self._turn_on_off_topic,
                "ON",
                0,
                False,
            )

    async def async_turn_off(self) -> None:
        """Turn off the camera."""
        if verify_frigate_version(self._frigate_config, "0.16"):
            await async_publish(
                self.hass,
                self._turn_on_off_topic,
                "OFF",
                0,
                False,
            )

    async def async_enable_motion_detection(self) -> None:
        """Enable motion detection for this camera."""
        await async_publish(
            self.hass,
            self._set_motion_topic,
            "ON",
            0,
            False,
        )

    async def async_disable_motion_detection(self) -> None:
        """Disable motion detection for this camera."""
        await async_publish(
            self.hass,
            self._set_motion_topic,
            "OFF",
            0,
            False,
        )

    async def export_recording(
        self,
        playback_factor: str,
        start_time: str,
        end_time: str,
        name: str | None = None,
    ) -> None:
        """Export recording."""
        try:
            await self._client.async_export_recording(
                self._cam_name,
                playback_factor,
                datetime.datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S").timestamp(),
                datetime.datetime.strptime(end_time, "%Y-%m-%d %H:%M:%S").timestamp(),
                name=name,
            )
        except FrigateApiClientError as err:
            raise ServiceValidationError(
                f"Failed to export recording for {self._cam_name}: {err}. "
                "This may occur if no recordings exist for the specified time range."
            ) from err

    async def favorite_event(self, event_id: str, favorite: bool) -> None:
        """Favorite an event."""
        try:
            await self._client.async_retain(event_id, favorite)
        except FrigateEventRetentionUnsupported as err:
            raise ServiceValidationError(str(err)) from err

    async def ptz(self, action: str, argument: str) -> None:
        """Run PTZ command."""
        await async_publish(
            self.hass,
            self._ptz_topic,
            f"{action}{f'_{argument}' if argument else ''}",
            0,
            False,
        )

    async def create_event(
        self, label: str, sub_label: str, duration: int, include_recording: bool
    ) -> dict[str, Any]:
        """Create an event."""
        if label == "":
            raise ServiceValidationError("Label cannot be empty")

        return await self._client.async_create_event(
            self._cam_name,
            label,
            sub_label,
            duration if duration > 0 else None,
            include_recording,
        )

    async def end_event(self, event_id: str) -> dict[str, Any]:
        """End an event."""
        if event_id == "":
            raise ServiceValidationError("Event ID cannot be empty")

        return await self._client.async_end_event(event_id)


class BirdseyeCamera(FrigateEntity, Camera):
    """A Frigate birdseye camera."""

    # sets the entity name to same as device name ex: camera.front_doorbell
    _attr_name = None

    def __init__(
        self,
        config_entry: ConfigEntry,
        frigate_client: FrigateApiClient,
        frigate_config: dict[str, Any],
    ) -> None:
        """Initialize the birdseye camera."""
        self._client = frigate_client
        self._frigate_config = frigate_config
        self._cam_name = "birdseye"
        FrigateEntity.__init__(self, config_entry)
        Camera.__init__(self)
        self._url = config_entry.data[CONF_URL]
        self._attr_is_on = True
        # The device_class is used to filter out regular camera entities
        # from motion camera entities on selectors
        self._attr_device_class = DEVICE_CLASS_CAMERA
        self._attr_is_streaming = True
        self._attr_is_recording = False

        streaming_template = config_entry.options.get(
            CONF_RTSP_URL_TEMPLATE, ""
        ).strip()

        self._stream_source: str | None = None
        if streaming_template:
            # Can't use homeassistant.helpers.template as it requires hass which
            # is not available in the constructor, so use direct jinja2
            # template instead. This means templates cannot access HomeAssistant
            # state, but rather only the camera config.
            self._stream_source = Template(streaming_template).render(
                {"name": self._cam_name}
            )
        else:
            self._stream_source = f"rtsp://{URL(self._url).host}:8554/{self._cam_name}"

    @property
    def unique_id(self) -> str:
        """Return a unique ID to use for this entity."""
        return get_frigate_entity_unique_id(
            self._config_entry.entry_id,
            "camera",
            "birdseye",
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information."""
        return {
            "identifiers": {
                get_frigate_device_identifier(self._config_entry, "birdseye")
            },
            **get_frigate_via_device(self.hass, self._config_entry),
            "name": "Birdseye",
            "model": self._get_model(),
            "configuration_url": f"{self._url}/cameras/birdseye",
            "manufacturer": NAME,
        }

    @property
    def supported_features(self) -> CameraEntityFeature:
        """Return supported features of this camera."""
        return CameraEntityFeature.STREAM

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return bytes of camera image."""
        websession = async_get_clientsession(
            self.hass, verify_ssl=self._client.validate_ssl
        )

        image_url = str(
            URL(self._url)
            / f"api/{self._cam_name}/latest.jpg"
            % _latest_frame_query(self._frigate_config, height)
        )

        headers = await self._client.get_auth_headers()
        async with async_timeout.timeout(10):
            response = await websession.get(image_url, headers=headers)
            return await response.read()

    async def stream_source(self) -> str | None:
        """Return the source of the stream."""
        return self._stream_source


async def _async_handle_webrtc_offer(
    hass: HomeAssistant,
    client: FrigateApiClient,
    base_url: str,
    stream_name: str,
    offer_sdp: str,
    send_message: WebRTCSendMessage,
) -> None:
    """Negotiate a WebRTC offer with Frigate's go2rtc endpoint."""
    websession = async_get_clientsession(hass, verify_ssl=client.validate_ssl)
    url = str(URL(base_url) / "api/go2rtc/webrtc" % {"src": stream_name})
    payload = {"type": "offer", "sdp": offer_sdp}
    try:
        headers = await client.get_auth_headers()
        async with async_timeout.timeout(30):
            async with websession.post(url, json=payload, headers=headers) as resp:
                if resp.status != 200:
                    detail = (await resp.text()).strip()[:200]
                    _LOGGER.debug(
                        "WebRTC offer for %s failed (HTTP %s): %s",
                        stream_name,
                        resp.status,
                        detail,
                    )
                    raise HomeAssistantError(
                        f"WebRTC offer for {stream_name} failed (HTTP {resp.status})"
                    )
                answer = await resp.json(content_type=None)
    except TimeoutError as err:
        raise HomeAssistantError(f"WebRTC offer for {stream_name} timed out") from err
    except FrigateApiClientError as err:
        raise HomeAssistantError(
            f"WebRTC offer for {stream_name} failed to authenticate"
        ) from err
    except aiohttp.ClientError as err:
        raise HomeAssistantError(
            f"WebRTC offer for {stream_name} failed: {err}"
        ) from err
    except ValueError as err:
        raise HomeAssistantError(
            f"WebRTC offer for {stream_name} returned an invalid answer"
        ) from err

    if not isinstance(answer, dict) or not isinstance(answer.get("sdp"), str):
        raise HomeAssistantError(
            f"WebRTC offer for {stream_name} returned an invalid answer"
        )
    send_message(WebRTCAnswer(answer["sdp"]))


class FrigateCameraWebRTC(FrigateCamera):
    """A Frigate camera with WebRTC support."""

    _two_way_audio_known = False
    _two_way_audio_checked_at: float | None = None
    _two_way_audio_task: asyncio.Task[None] | None = None

    async def async_added_to_hass(self) -> None:
        """Check for two-way audio once the camera is added."""
        await super().async_added_to_hass()
        self._async_check_two_way_audio()

    async def async_will_remove_from_hass(self) -> None:
        """Stop checking for two-way audio."""
        if self._two_way_audio_task:
            self._two_way_audio_task.cancel()
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Retry the two-way audio check, such as once the camera is online."""
        self._async_check_two_way_audio()
        super()._handle_coordinator_update()

    @callback
    def _async_check_two_way_audio(self) -> None:
        """Start a two-way audio check unless it is known, running or not due."""
        if (
            CameraEntityCapabilities is None
            or self._two_way_audio_known
            or (self._two_way_audio_task and not self._two_way_audio_task.done())
            or (
                self._two_way_audio_checked_at is not None
                and monotonic() - self._two_way_audio_checked_at
                < TWO_WAY_AUDIO_RETRY_SECONDS
            )
            # go2rtc can't probe a camera that is off or offline.
            or not self._attr_is_streaming
            or not self.available
            # The go2rtc stream that WebRTC offers use.
            or not (stream_name := self._stream_name)
            # Frigate 0.14 added two-way talk and the go2rtc stream API it uses.
            or not _frigate_version_at_least(self.coordinator.data, "0.14")
        ):
            return
        self._two_way_audio_checked_at = monotonic()
        # go2rtc can take up to 35 seconds to probe, so don't block setup.
        self._two_way_audio_task = self._config_entry.async_create_background_task(
            self.hass,
            self._async_update_two_way_audio(stream_name),
            f"frigate_two_way_audio_{self._cam_name}",
        )

    async def _async_update_two_way_audio(self, stream_name: str) -> None:
        """Declare two-way audio when the go2rtc stream has a backchannel.

        WebRTC offers go to Frigate's go2rtc, which sends talkback audio to
        the camera itself, so the stream is the only thing to check.
        """
        try:
            stream = await self._client.async_get_go2rtc_stream(stream_name)
        except FrigateApiClientError:
            return
        if (two_way_audio := _two_way_audio_from_stream(stream)) is None:
            return
        self._two_way_audio_known = True
        self._attr_camera_entity_capabilities = CameraEntityCapabilities(
            two_way_audio=two_way_audio
        )

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        """Handle the WebRTC offer and return an answer."""
        if not self._stream_name:
            raise HomeAssistantError(
                f"Camera {self._cam_name} has no go2rtc stream configured"
            )
        await _async_handle_webrtc_offer(
            self.hass,
            self._client,
            self._url,
            self._stream_name,
            offer_sdp,
            send_message,
        )

    async def async_on_webrtc_candidate(self, session_id: str, candidate: Any) -> None:
        """Ignore WebRTC candidates for Frigate cameras."""
        return


class BirdseyeCameraWebRTC(BirdseyeCamera):
    """A Frigate birdseye camera with WebRTC support."""

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        """Handle the WebRTC offer and return an answer."""
        await _async_handle_webrtc_offer(
            self.hass,
            self._client,
            self._url,
            self._cam_name,
            offer_sdp,
            send_message,
        )

    async def async_on_webrtc_candidate(self, session_id: str, candidate: Any) -> None:
        """Ignore WebRTC candidates for Frigate cameras."""
        return
