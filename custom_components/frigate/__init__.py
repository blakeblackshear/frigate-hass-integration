"""
Custom integration to integrate frigate with Home Assistant.

For more details about this integration, please refer to
https://github.com/blakeblackshear/frigate-hass-integration
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import datetime
from datetime import timedelta
import json
import functools
import logging
from pathlib import Path
import re
from typing import Any, Final, cast

from awesomeversion import AwesomeVersion
from titlecase import titlecase
import voluptuous as vol

from custom_components.frigate.config_flow import get_config_entry_title
from homeassistant.components import mqtt
from homeassistant.components.mqtt.models import ReceiveMessage
from homeassistant.components.mqtt.subscription import (
    EntitySubscription,
    async_prepare_subscribe_topics,
    async_subscribe_topics,
    async_unsubscribe_topics,
)
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_URL, CONF_USERNAME
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
    valid_entity_id,
)
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
    llm,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.util import slugify

from .api import AUTH_MODE_LOGIN, FrigateApiClient, FrigateApiClientError
from .const import (
    ATTR_CLIENT,
    ATTR_CONFIG,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_COORDINATOR,
    ATTR_END_TIME,
    ATTR_LLM_UNREGISTER,
    ATTR_MODEL,
    ATTR_OBJECT_TRANSLATIONS,
    ATTR_START_TIME,
    ATTR_WS_EVENT_PROXY,
    ATTR_WS_REVIEW_PROXY,
    CONF_AUTH_MODE,
    CONF_CAMERA_STATIC_IMAGE_HEIGHT,
    CONF_RTMP_URL_TEMPLATE,
    CONF_VALIDATE_SSL,
    DOMAIN,
    FRIGATE_RELEASES_URL,
    FRIGATE_VERSION_ERROR_CUTOFF,
    NAME,
    PLATFORMS,
    SERVICE_REVIEW_SUMMARIZE,
    STARTUP_MESSAGE,
    STATUS_ERROR,
    STATUS_RUNNING,
    STATUS_STARTING,
)
from .llm_functions import FrigateServiceAPI
from .views import async_setup as views_async_setup
from .ws_api import async_setup as ws_api_async_setup
from .ws_proxy import WSEventProxy, WSReviewProxy

SCAN_INTERVAL = timedelta(seconds=5)

_LOGGER: logging.Logger = logging.getLogger(__name__)


# Typing notes:
# - The HomeAssistant library does not provide usable type hints for custom
#   components. Certain type checks (e.g. decorators and class inheritance) need
#   to be marked as ignored or casted, when using the default Home Assistant
#   mypy settings. Using the same settings is preferable, to smoothen a future
#   migration to Home Assistant Core.


def verify_frigate_version(config: dict[str, Any], check_version: str) -> bool:
    """Checks if Frigate is at least the check version."""
    return str(config.get("version", "0.14")) >= check_version


def get_frigate_device_identifier(
    entry: ConfigEntry, camera_name: str | None = None
) -> tuple[str, str]:
    """Get a device identifier."""
    if camera_name:
        return (DOMAIN, f"{entry.entry_id}:{slugify(camera_name)}")
    return (DOMAIN, entry.entry_id)


def get_frigate_via_device(hass: HomeAssistant, entry: ConfigEntry) -> DeviceInfo:
    """Get the parent Frigate device link for this Home Assistant version."""
    identifier = get_frigate_device_identifier(entry)
    if "via_device_id" in DeviceInfo.__annotations__:
        device_registry = dr.async_get(hass)
        if hasattr(device_registry, "async_get_device_by_identifier"):
            device = device_registry.async_get_device_by_identifier(
                identifier, entry.entry_id
            )
        else:
            device = device_registry.async_get_device({identifier})
        if not device:
            return {}
        device_info: DeviceInfo = {}
        device_info["via_device_id"] = device.id  # type: ignore[typeddict-unknown-key]
        return device_info
    return {"via_device": identifier}


def get_frigate_entity_unique_id(
    config_entry_id: str, type_name: str, name: str
) -> str:
    """Get the unique_id for a Frigate entity."""
    return f"{config_entry_id}:{type_name}:{name}"


@functools.lru_cache(maxsize=1024)
def get_friendly_name(name: str) -> str:
    """Get a friendly version of a name."""
    result: str = titlecase(name.replace("_", " "))
    return result


def get_frigate_friendly_name(frigate_config: dict[str, Any], name: str) -> str:
    """Get the display name for a Frigate camera or zone.

    Frigate lets cameras and zones configure a `friendly_name`, which should be
    used for display purposes instead of the internal name. Falls back to a
    title-cased version of the internal name.
    """
    cameras: dict[str, Any] = frigate_config.get("cameras", {})

    device_config: dict[str, Any] | None = cameras.get(name)
    if device_config is None:
        for camera_config in cameras.values():
            zones: dict[str, Any] = camera_config.get("zones", {})
            if name in zones:
                device_config = zones[name]
                break

    friendly_name = (device_config or {}).get("friendly_name")
    if isinstance(friendly_name, str) and friendly_name.strip():
        return friendly_name.strip()

    return get_friendly_name(name)


OBJECT_TRANSLATIONS_DIR: Final = Path(__file__).parent / "translations" / "objects"


def get_object_name(object_translations: Mapping[str, str], object_name: str) -> str:
    """Get the display name of a tracked object."""
    return object_translations.get(object_name) or get_friendly_name(object_name)


def _load_object_translations(language: str) -> dict[str, str]:
    """Load the translations of tracked object names for a language.

    Frigate's objects are configurable, so their display names cannot be
    translated with Home Assistant's translation system. They are stored in
    separate translation files instead. This runs in the executor and falls back
    to the base language (e.g. `zh` for `zh-Hans`) and finally to English.
    """
    translations: dict[str, str] = {}

    languages = [language]
    if "-" in language:
        languages.append(language.split("-", maxsplit=1)[0])
    if "en" not in languages:
        languages.append("en")

    for language_code in languages:
        path = OBJECT_TRANSLATIONS_DIR / f"{language_code}.json"
        if not path.is_file():
            continue

        try:
            with path.open(encoding="utf-8") as translation_file:
                data = json.load(translation_file)
        except (OSError, json.JSONDecodeError):
            _LOGGER.warning(
                "Unable to load object translations for '%s'", language_code
            )
            continue

        if not isinstance(data, dict):
            continue

        for object_name, translated_name in data.items():
            if isinstance(translated_name, str):
                translations.setdefault(object_name, translated_name)

    return translations


def get_cameras(config: dict[str, Any]) -> set[str]:
    """Get cameras."""
    cameras = set()

    for cam_name, _ in config["cameras"].items():
        cameras.add(cam_name)

    return cameras


def get_camera_model_config(
    config: dict[str, Any], cam_config: dict[str, Any]
) -> dict[str, Any]:
    """Get the detector model config that applies to a camera.

    Frigate 0.19+ supports multiple models, each identified by a scene, with the
    camera selecting one via `detect.scene`. Earlier versions have a single
    global `model` config.
    """
    models = config.get("models")

    if isinstance(models, list) and models:
        scene = (cam_config.get("detect") or {}).get("scene") or "all"

        for model in models:
            if model.get("scene") == scene:
                return cast(dict[str, Any], model)

        # fall back to the default scene, else the first configured model
        for model in models:
            if model.get("scene") == "all":
                return cast(dict[str, Any], model)

        return cast(dict[str, Any], models[0])

    return cast(dict[str, Any], config.get("model") or {})


def get_cameras_and_objects(
    config: dict[str, Any], include_all: bool = True
) -> set[tuple[str, str]]:
    """Get cameras and tracking object tuples."""
    camera_objects = set()
    for cam_name, cam_config in config["cameras"].items():
        model_config = get_camera_model_config(config, cam_config)

        for obj in cam_config["objects"]["track"]:
            if obj in model_config.get(
                "non_logo_attributes", ["face", "license_plate"]
            ):
                # don't create sensors for attributes that are not logos
                continue

            if not verify_frigate_version(config, "0.16") and obj in model_config.get(
                "all_attributes", ["amazon", "fedex", "ups"]
            ):
                # Logo attributes are only supported in Frigate 0.16+
                continue

            camera_objects.add((cam_name, obj))

        # add an artificial all label to track
        # all objects for this camera
        if include_all:
            camera_objects.add((cam_name, "all"))

    return camera_objects


def get_cameras_and_audio(config: dict[str, Any]) -> set[tuple[str, str]]:
    """Get cameras and audio tuples."""
    camera_audio = set()
    for cam_name, cam_config in config["cameras"].items():
        if cam_config.get("audio", {}).get("enabled_in_config", False):
            for audio in cam_config.get("audio", {}).get("listen", []):
                camera_audio.add((cam_name, audio))

    return camera_audio


def get_classification_models_and_cameras(
    config: dict[str, Any],
) -> set[tuple[str, str]]:
    """Get classification models and cameras tuples."""
    model_cameras = set()
    classification_config = config.get("classification", {}).get("custom", {})

    for model_key, model_config in classification_config.items():
        state_config = model_config.get("state_config")

        if state_config:
            cameras = state_config.get("cameras", {})

            for camera_name in cameras.keys():
                model_cameras.add((camera_name, model_key))

    return model_cameras


def get_object_classification_models_and_cameras(
    config: dict[str, Any],
) -> set[tuple[str, str]]:
    """Get object classification models and cameras tuples."""
    model_cameras = set()
    classification_config = config.get("classification", {}).get("custom", {})

    for model_key, model_config in classification_config.items():
        object_config = model_config.get("object_config")

        if object_config:
            # Get the objects this model classifies
            objects_to_classify = object_config.get("objects", [])

            # Find cameras that track these objects
            for cam_name, cam_config in config.get("cameras", {}).items():
                tracked_objects = cam_config.get("objects", {}).get("track", [])

                # If any of the objects to classify are tracked by this camera, add it
                if any(obj in tracked_objects for obj in objects_to_classify):
                    model_cameras.add((cam_name, model_key))

    return model_cameras


def get_known_plates(config: dict[str, Any]) -> set[str]:
    """Get known license plates from configuration."""
    known_plates: set[str] = set()
    lpr_config = config.get("lpr", {})

    known_plates_config = lpr_config.get("known_plates", {})

    if isinstance(known_plates_config, dict):
        known_plates.update(known_plates_config.keys())

    return known_plates


def get_cameras_zones_and_objects(config: dict[str, Any]) -> set[tuple[str, str]]:
    """Get cameras/zones and tracking object tuples."""
    camera_objects = get_cameras_and_objects(config)

    zone_objects = set()
    for cam_name, obj in camera_objects:
        for zone_name in config["cameras"][cam_name]["zones"]:
            zone_name_objects = config["cameras"][cam_name]["zones"][zone_name].get(
                "objects"
            )
            if not zone_name_objects or obj in zone_name_objects:
                zone_objects.add((zone_name, obj))

            # add an artificial all label to track
            # all objects for this zone
            zone_objects.add((zone_name, "all"))
    return camera_objects.union(zone_objects)


def get_cameras_and_zones(config: dict[str, Any]) -> set[str]:
    """Get cameras and zones."""
    cameras_zones = set()
    for camera in config.get("cameras", {}).keys():
        cameras_zones.add(camera)
        for zone in config["cameras"][camera].get("zones", {}).keys():
            cameras_zones.add(zone)
    return cameras_zones


def get_zones(config: dict[str, Any]) -> set[str]:
    """Get zones."""
    cameras_zones = set()
    for camera in config.get("cameras", {}).keys():
        for zone in config["cameras"][camera].get("zones", {}).keys():
            cameras_zones.add(zone)
    return cameras_zones


def decode_if_necessary(data: str | bytes | bytearray) -> str:
    """Decode a string if necessary."""
    return data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else data


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up this integration using YAML is not supported."""
    integration = await async_get_integration(hass, DOMAIN)
    _LOGGER.info(
        STARTUP_MESSAGE,
        NAME,
        integration.version,
    )

    hass.data.setdefault(DOMAIN, {})

    ws_api_async_setup(hass)
    views_async_setup(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up this integration using UI."""
    if not await mqtt.async_wait_for_mqtt_client(hass):
        ir.async_create_issue(
            hass,
            DOMAIN,
            "mqtt_not_available",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="mqtt_not_available",
            learn_more_url="https://www.home-assistant.io/integrations/mqtt/",
        )
        raise ConfigEntryNotReady("The MQTT integration is not set up")
    ir.async_delete_issue(hass, DOMAIN, "mqtt_not_available")

    client = FrigateApiClient(
        str(entry.data.get(CONF_URL)),
        async_get_clientsession(hass),
        entry.data.get(CONF_USERNAME),
        entry.data.get(CONF_PASSWORD),
        entry.data.get(CONF_VALIDATE_SSL, True),
        entry.data.get(CONF_AUTH_MODE, AUTH_MODE_LOGIN),
    )
    coordinator = FrigateDataUpdateCoordinator(hass, client=client)
    await coordinator.async_config_entry_first_refresh()

    try:
        server_version = await client.async_get_version()
        config = await client.async_get_config()
    except FrigateApiClientError as exc:
        raise ConfigEntryNotReady from exc

    if AwesomeVersion(server_version.split("-")[0]) < AwesomeVersion(
        FRIGATE_VERSION_ERROR_CUTOFF
    ):
        _LOGGER.error(
            "Using a Frigate server (%s) with version %s < %s which is not "
            "compatible -- you must upgrade: %s",
            entry.data[CONF_URL],
            server_version,
            FRIGATE_VERSION_ERROR_CUTOFF,
            FRIGATE_RELEASES_URL,
        )
        return False

    model = f"{(await async_get_integration(hass, DOMAIN)).version}/{server_version}"

    ws_event_proxy = WSEventProxy(hass, config["mqtt"]["topic_prefix"])
    entry.async_on_unload(lambda: ws_event_proxy.unsubscribe_all(hass))

    ws_review_proxy = WSReviewProxy(hass, config["mqtt"]["topic_prefix"])
    entry.async_on_unload(lambda: ws_review_proxy.unsubscribe_all(hass))

    object_translations = await hass.async_add_executor_job(
        _load_object_translations, hass.config.language
    )

    hass.data[DOMAIN][entry.entry_id] = {
        ATTR_COORDINATOR: coordinator,
        ATTR_CLIENT: client,
        ATTR_CONFIG: config,
        ATTR_MODEL: model,
        ATTR_OBJECT_TRANSLATIONS: object_translations,
        ATTR_WS_EVENT_PROXY: ws_event_proxy,
        ATTR_WS_REVIEW_PROXY: ws_review_proxy,
    }

    # Remove old devices associated with cameras that have since been removed
    # from the Frigate server, keeping the 'master' device for this config
    # entry.
    current_devices: set[tuple[str, str]] = set({get_frigate_device_identifier(entry)})
    for item in get_cameras_and_zones(config):
        current_devices.add(get_frigate_device_identifier(entry, item))

    if config.get("birdseye", {}).get("restream", False):
        current_devices.add(get_frigate_device_identifier(entry, "birdseye"))

    device_registry = dr.async_get(hass)
    for device_entry in dr.async_entries_for_config_entry(
        device_registry, entry.entry_id
    ):
        for identifier in device_entry.identifiers:
            if identifier in current_devices:
                break
        else:
            device_registry.async_remove_device(device_entry.id)

    # Cleanup old clips switch (<v0.9.0) if it exists.
    entity_registry = er.async_get(hass)
    for camera in config["cameras"].keys():
        unique_id = get_frigate_entity_unique_id(
            entry.entry_id, SWITCH_DOMAIN, f"{camera}_clips"
        )
        entity_id = entity_registry.async_get_entity_id(
            SWITCH_DOMAIN, DOMAIN, unique_id
        )
        if entity_id:
            entity_registry.async_remove(entity_id)

    # Remove old options.
    OLD_OPTIONS = [
        CONF_CAMERA_STATIC_IMAGE_HEIGHT,
        CONF_RTMP_URL_TEMPLATE,
    ]
    if any(option in entry.options for option in OLD_OPTIONS):
        new_options = entry.options.copy()
        for option in OLD_OPTIONS:
            new_options.pop(option, None)
        hass.config_entries.async_update_entry(entry, options=new_options)

    # Cleanup object_motion sensors (replaced with occupancy sensors).
    for cam_name, obj_name in get_cameras_zones_and_objects(config):
        unique_id = get_frigate_entity_unique_id(
            entry.entry_id,
            "motion_sensor",
            f"{cam_name}_{obj_name}",
        )
        entity_id = entity_registry.async_get_entity_id(
            "binary_sensor", DOMAIN, unique_id
        )
        if entity_id:
            entity_registry.async_remove(entity_id)

    # Cleanup camera snapshot entities (replaced with image entities).
    for cam_name, obj_name in get_cameras_and_objects(config, False):
        unique_id = get_frigate_entity_unique_id(
            entry.entry_id,
            "camera_snapshots",
            f"{cam_name}_{obj_name}",
        )
        entity_id = entity_registry.async_get_entity_id("camera", DOMAIN, unique_id)
        if entity_id:
            entity_registry.async_remove(entity_id)

    # Rename / change ID of object count sensors.
    for cam_name, obj_name in get_cameras_zones_and_objects(config):
        unique_id = get_frigate_entity_unique_id(
            entry.entry_id,
            "sensor_object_count",
            f"{cam_name}_{obj_name}",
        )
        entity_id = entity_registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        new_id = f"sensor.{slugify(cam_name)}_{slugify(obj_name)}_count"

        if (
            entity_id
            and entity_id != new_id
            and valid_entity_id(new_id)
            and not entity_registry.async_get(new_id)
        ):
            new_name = titlecase(
                f"{get_frigate_friendly_name(config, cam_name)} {obj_name} Count"
            )
            entity_registry.async_update_entity(
                entity_id=entity_id,
                new_entity_id=new_id,
                name=new_name,
            )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))

    # Register LLM API if Frigate 0.18+ and not already registered
    if (
        verify_frigate_version(config, "0.18")
        and ATTR_LLM_UNREGISTER not in hass.data[DOMAIN]
    ):
        hass.data[DOMAIN][ATTR_LLM_UNREGISTER] = llm.async_register_api(
            hass, FrigateServiceAPI(hass=hass)
        )

    # Register review summarize service if Frigate version is 0.17+
    if verify_frigate_version(config, "0.17"):
        hass.services.async_register(
            DOMAIN,
            SERVICE_REVIEW_SUMMARIZE,
            async_review_summarize_service,
            vol.Schema(
                {
                    vol.Required(ATTR_START_TIME): str,
                    vol.Required(ATTR_END_TIME): str,
                    vol.Optional(ATTR_CONFIG_ENTRY_ID): str,
                }
            ),
            supports_response=SupportsResponse.OPTIONAL,
        )

    return True


def get_loaded_client_for_service_call(
    hass: HomeAssistant, call: ServiceCall
) -> FrigateApiClient:
    """Get the client for the Frigate instance a service call is targeting.

    The instance may be specified explicitly with a config entry id. If it is
    not, and there's only a single Frigate instance loaded, that instance is
    used, otherwise the caller must say which instance they mean.
    """
    entry_ids = [
        entry.entry_id
        for entry in hass.config_entries.async_entries(DOMAIN)
        if ATTR_CLIENT in hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    ]

    config_entry_id: str | None = call.data.get(ATTR_CONFIG_ENTRY_ID)

    if config_entry_id is not None:
        if config_entry_id not in entry_ids:
            raise ServiceValidationError(
                f"Frigate instance '{config_entry_id}' is not loaded. "
                f"{get_frigate_instances_description(hass, entry_ids)}"
            )
    elif len(entry_ids) == 1:
        config_entry_id = entry_ids[0]
    elif not entry_ids:
        raise ServiceValidationError("No Frigate instance is loaded.")
    else:
        raise ServiceValidationError(
            f"There is more than one Frigate instance loaded, so "
            f"'{ATTR_CONFIG_ENTRY_ID}' must be specified. "
            f"{get_frigate_instances_description(hass, entry_ids)}"
        )

    return cast(FrigateApiClient, hass.data[DOMAIN][config_entry_id][ATTR_CLIENT])


def get_frigate_instances_description(hass: HomeAssistant, entry_ids: list[str]) -> str:
    """Describe the loaded Frigate instances for use in an error message."""
    entries = hass.config_entries.async_entries(DOMAIN)
    instances = ", ".join(
        f"{entry.title} ({entry.entry_id})"
        for entry in entries
        if entry.entry_id in entry_ids
    )
    return f"Loaded instances: {instances}" if instances else "No instances are loaded."


async def async_review_summarize_service(call: ServiceCall) -> Any:
    """Handle review summarize service call."""
    hass = call.hass

    client = get_loaded_client_for_service_call(hass, call)

    # Get the service data from the call
    start_time = call.data[ATTR_START_TIME]
    end_time = call.data[ATTR_END_TIME]

    # Validate datetime format and convert to timestamps
    try:
        start_timestamp = datetime.datetime.strptime(
            start_time, "%Y-%m-%d %H:%M:%S"
        ).timestamp()
        end_timestamp = datetime.datetime.strptime(
            end_time, "%Y-%m-%d %H:%M:%S"
        ).timestamp()
    except ValueError as exc:
        raise ServiceValidationError(
            f"Invalid datetime format. Expected 'YYYY-MM-DD HH:MM:SS': {exc}"
        )

    try:
        result = await client.async_review_summarize(start_timestamp, end_timestamp)
        return result
    except Exception as exc:
        _LOGGER.error("Review summarize failed: %s", exc)
        raise ServiceValidationError(f"Review summarize failed: {exc}") from exc


class FrigateDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(self, hass: HomeAssistant, client: FrigateApiClient):
        """Initialize."""
        self._api = client
        self.server_status: str = STATUS_STARTING
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=SCAN_INTERVAL)

    async def _async_update_data(self) -> dict[str, Any]:
        """Update data via library."""
        try:
            stats = await self._api.async_get_stats()
            self.server_status = STATUS_RUNNING
            return stats
        except FrigateApiClientError as exc:
            self.server_status = STATUS_ERROR
            raise UpdateFailed from exc


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Handle removal of an entry."""
    unload_ok = bool(
        await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)
    )
    if unload_ok:
        await (
            hass.data[DOMAIN][config_entry.entry_id]
            .get(ATTR_COORDINATOR)
            .async_shutdown()
        )
        hass.data[DOMAIN].pop(config_entry.entry_id)

        # Unregister LLM API if no more Frigate entries remain
        remaining = {
            k
            for k, v in hass.data[DOMAIN].items()
            if isinstance(v, dict) and ATTR_CLIENT in v
        }
        if not remaining and ATTR_LLM_UNREGISTER in hass.data[DOMAIN]:
            hass.data[DOMAIN].pop(ATTR_LLM_UNREGISTER)()

    return unload_ok


async def _async_entry_updated(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Handle entry updates."""
    await hass.config_entries.async_reload(config_entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate from v1 entry."""

    if config_entry.version == 1:
        _LOGGER.debug("Migrating config entry from version '%s'", config_entry.version)

        data = {**config_entry.data}
        data[CONF_URL] = data.pop(CONF_HOST)
        hass.config_entries.async_update_entry(
            config_entry,
            data=data,
            title=get_config_entry_title(data[CONF_URL]),
            version=2,
        )

        @callback
        def update_unique_id(entity_entry: er.RegistryEntry) -> dict[str, str] | None:
            """Update unique ID of entity entry."""

            converters: Final[dict[re.Pattern, Callable[[re.Match], list[str]]]] = {
                re.compile(rf"^{DOMAIN}_(?P<cam_obj>\S+)_binary_sensor$"): lambda m: [
                    "occupancy_sensor",
                    m.group("cam_obj"),
                ],
                re.compile(rf"^{DOMAIN}_(?P<cam>\S+)_camera$"): lambda m: [
                    "camera",
                    m.group("cam"),
                ],
                re.compile(rf"^{DOMAIN}_(?P<cam_obj>\S+)_snapshot$"): lambda m: [
                    "camera_snapshots",
                    m.group("cam_obj"),
                ],
                re.compile(rf"^{DOMAIN}_detection_fps$"): lambda m: [
                    "sensor_fps",
                    "detection",
                ],
                re.compile(
                    rf"^{DOMAIN}_(?P<detector>\S+)_inference_speed$"
                ): lambda m: ["sensor_detector_speed", m.group("detector")],
                re.compile(rf"^{DOMAIN}_(?P<cam_fps>\S+)_fps$"): lambda m: [
                    "sensor_fps",
                    m.group("cam_fps"),
                ],
                re.compile(rf"^{DOMAIN}_(?P<cam_switch>\S+)_switch$"): lambda m: [
                    "switch",
                    m.group("cam_switch"),
                ],
                # Caution: This is a broad but necessary match (keep until last).
                re.compile(rf"^{DOMAIN}_(?P<cam_obj>\S+)$"): lambda m: [
                    "sensor_object_count",
                    m.group("cam_obj"),
                ],
            }

            for regexp, func in converters.items():
                match = regexp.match(entity_entry.unique_id)
                if match:
                    args = [config_entry.entry_id] + func(match)
                    return {"new_unique_id": get_frigate_entity_unique_id(*args)}
            return None

        await er.async_migrate_entries(hass, config_entry.entry_id, update_unique_id)
        _LOGGER.debug(
            "Migrating config entry to version '%s' successful", config_entry.version
        )

    return True


class FrigateEntity(Entity):
    """Base class for Frigate entities."""

    _attr_has_entity_name = True

    def __init__(self, config_entry: ConfigEntry):
        """Construct a FrigateEntity."""
        Entity.__init__(self)

        self._config_entry = config_entry
        self._available = True

    def _set_entity_id(self, platform: str, *parts: str) -> None:
        """Set the entity ID from the raw Frigate names.

        Entity names can be friendly or translated for display purposes, but an
        entity ID is part of the interface. Deriving it explicitly from the raw
        Frigate names keeps it stable when the display name changes.
        """
        self.entity_id = f"{platform}.{slugify(' '.join(parts))}"

    @property
    def frigate_config(self) -> dict[str, Any]:
        """Return the config of the Frigate instance this entity belongs to."""
        return cast(
            dict[str, Any],
            self.hass.data[DOMAIN][self._config_entry.entry_id][ATTR_CONFIG],
        )

    @property
    def available(self) -> bool:
        """Return the availability of the entity."""
        return self._available and super().available

    def _get_model(self) -> str:
        """Get the Frigate device model string."""
        return str(self.hass.data[DOMAIN][self._config_entry.entry_id][ATTR_MODEL])


class FrigateMQTTEntity(FrigateEntity):
    """Base class for MQTT-based Frigate entities."""

    def __init__(
        self,
        config_entry: ConfigEntry,
        frigate_config: dict[str, Any],
        topic_map: dict[str, Any],
    ) -> None:
        """Construct a FrigateMQTTEntity."""
        super().__init__(config_entry)
        self._frigate_config = frigate_config
        self._sub_state: dict[str, EntitySubscription] | None = None
        self._available = False
        self._topic_map = topic_map

    async def async_added_to_hass(self) -> None:
        """Subscribe mqtt events."""
        self._topic_map["availability_topic"] = {
            "topic": f"{self._frigate_config['mqtt']['topic_prefix']}/available",
            "msg_callback": self._availability_message_received,
            "qos": 0,
        }

        self._sub_state = async_prepare_subscribe_topics(
            self.hass,
            self._sub_state,
            self._topic_map,
        )
        await async_subscribe_topics(self.hass, self._sub_state)
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        """Cleanup prior to hass removal."""
        self._sub_state = async_unsubscribe_topics(self.hass, self._sub_state)
        await super().async_will_remove_from_hass()

    @callback
    def _availability_message_received(self, msg: ReceiveMessage) -> None:
        """Handle a new received MQTT availability message."""
        self._available = decode_if_necessary(msg.payload) == "online"
        self.async_write_ha_state()
