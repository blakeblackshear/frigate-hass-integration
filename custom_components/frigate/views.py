"""Frigate HTTP views."""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import datetime
import logging
import os
from typing import Any, Optional, cast

import aiohttp
from aiohttp import web
from hass_web_proxy_lib import (
    HASSWebProxyLibForbiddenRequestError,
    HASSWebProxyLibNotFoundRequestError,
    HASSWebProxyLibUnauthorizedRequestError,
    ProxiedURL,
    ProxyView,
    WebsocketProxyView,
)
import jwt
from yarl import URL

from custom_components.frigate.api import FrigateApiClient
from custom_components.frigate.const import (
    ATTR_CLIENT,
    ATTR_CLIENT_ID,
    ATTR_CONFIG,
    ATTR_MQTT,
    CONF_NOTIFICATION_PROXY_ENABLE,
    CONF_NOTIFICATION_PROXY_EXPIRE_AFTER_SECONDS,
    CONF_VALIDATE_SSL,
    DOMAIN,
)
from homeassistant.components.http import KEY_AUTHENTICATED
from homeassistant.components.http.auth import DATA_SIGN_SECRET, SIGN_QUERY_PARAM
from homeassistant.components.http.const import KEY_HASS
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.util.ssl import get_default_no_verify_context

_LOGGER: logging.Logger = logging.getLogger(__name__)

PROXY_SOCK_CONNECT_TIMEOUT = 30
# Frigate assembles an export clip before sending its first byte, which can
# take minutes for a long clip.
PROXY_SOCK_READ_TIMEOUT = 300


def get_default_config_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Get the default Frigate config entry.

    This is for backwards compatibility for when only a single instance was
    supported. If there's more than one instance configured, then there is no
    default and the user must specify explicitly which instance they want.
    """
    frigate_entries = hass.config_entries.async_entries(DOMAIN)
    if len(frigate_entries) == 1:
        return frigate_entries[0]
    return None


def get_frigate_instance_id(config: dict[str, Any]) -> str | None:
    """Get the Frigate instance id from a Frigate configuration."""

    # Use the MQTT client_id as a way to separate the frigate instances, rather
    # than just using the config_entry_id, in order to make URLs maximally
    # relatable/findable by the user. The MQTT client_id value is configured by
    # the user in their Frigate configuration and will be unique per Frigate
    # instance (enforced in practice on the Frigate/MQTT side).
    return cast(Optional[str], config.get(ATTR_MQTT, {}).get(ATTR_CLIENT_ID))


def get_config_entry_for_frigate_instance_id(
    hass: HomeAssistant, frigate_instance_id: str
) -> ConfigEntry | None:
    """Get a ConfigEntry for a given frigate_instance_id."""

    for config_entry in hass.config_entries.async_entries(DOMAIN):
        config = hass.data[DOMAIN].get(config_entry.entry_id, {}).get(ATTR_CONFIG, {})
        if config and get_frigate_instance_id(config) == frigate_instance_id:
            return config_entry
    return None


def get_client_for_frigate_instance_id(
    hass: HomeAssistant, frigate_instance_id: str
) -> FrigateApiClient | None:
    """Get a client for a given frigate_instance_id."""

    config_entry = get_config_entry_for_frigate_instance_id(hass, frigate_instance_id)
    if config_entry:
        return cast(
            FrigateApiClient,
            hass.data[DOMAIN].get(config_entry.entry_id, {}).get(ATTR_CLIENT),
        )
    return None


def get_client_for_config_entry(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> FrigateApiClient | None:
    """Get a client for a given ConfigEntry."""
    if config_entry:
        return cast(
            Optional[FrigateApiClient],
            hass.data[DOMAIN].get(config_entry.entry_id, {}).get(ATTR_CLIENT),
        )
    # We don't expect a config entry to ever not have a client, but just in case:
    return None  # pragma: no cover


def get_frigate_instance_id_for_config_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> str | None:
    """Get a frigate_instance_id for a ConfigEntry."""

    config = hass.data[DOMAIN].get(config_entry.entry_id, {}).get(ATTR_CONFIG, {})
    return get_frigate_instance_id(config) if config else None


def async_setup(hass: HomeAssistant) -> None:
    """Set up the views."""
    # Clips and recordings can take many minutes to stream over a slow link, so
    # the proxy session has no total timeout. A stalled upstream still fails
    # once no data arrives for PROXY_SOCK_READ_TIMEOUT seconds.
    session = async_create_clientsession(
        hass,
        timeout=aiohttp.ClientTimeout(
            total=None,
            sock_connect=PROXY_SOCK_CONNECT_TIMEOUT,
            sock_read=PROXY_SOCK_READ_TIMEOUT,
        ),
    )
    hass.http.register_view(JSMPEGProxyView(session))
    hass.http.register_view(MSEProxyView(session))
    hass.http.register_view(WebRTCProxyView(session))
    hass.http.register_view(Go2RTCAPIWebsocketProxyView(session))
    hass.http.register_view(Go2RTCAPIProxyView(session))
    hass.http.register_view(NotificationsProxyView(session))
    hass.http.register_view(SnapshotsProxyView(session))
    hass.http.register_view(RecordingProxyView(session))
    hass.http.register_view(PreviewProxyView(session))
    hass.http.register_view(ThumbnailsProxyView(session))
    hass.http.register_view(ReviewClipsProxyView(session))
    hass.http.register_view(VodProxyView(session))
    hass.http.register_view(VodSegmentProxyView(session))


class FrigateProxyViewMixin:
    """A mixin for proxying Frigate."""

    def _get_proxied_url(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Get proxied URL with SSL context applied."""
        result: ProxiedURL = self._get_proxied_url_impl(request, **kwargs)
        if result.ssl_context is not None:
            return result
        config_entry = self._get_config_entry_for_request(
            request, kwargs.get("frigate_instance_id")
        )
        if config_entry and not config_entry.data.get(CONF_VALIDATE_SSL, True):
            return dataclasses.replace(
                result, ssl_context=get_default_no_verify_context()
            )
        return result

    def _get_proxied_url_impl(
        self, request: web.Request, **kwargs: Any
    ) -> ProxiedURL:  # pragma: no cover
        raise NotImplementedError

    def _get_query_params(self, request: web.Request) -> Mapping[str, str]:
        """Get the query params to send upstream."""
        return {k: v for k, v in request.query.items() if k != "authSig"}

    def _get_config_entry_for_request(
        self, request: web.Request, frigate_instance_id: str | None = None
    ) -> ConfigEntry | None:
        """Get a ConfigEntry for a given request."""
        hass = request.app[KEY_HASS]

        if frigate_instance_id:
            return get_config_entry_for_frigate_instance_id(hass, frigate_instance_id)
        return get_default_config_entry(hass)

    def _get_fqdn_path(
        self, request: web.Request, path: str, frigate_instance_id: str | None = None
    ) -> str:
        """Get the fully qualified domain name path."""
        config_entry = self._get_config_entry_for_request(
            request, frigate_instance_id=frigate_instance_id
        )
        if not config_entry:
            raise HASSWebProxyLibNotFoundRequestError()
        return str(URL(config_entry.data[CONF_URL]) / path)

    async def _get_frigate_auth_for_request(
        self, request: web.Request, frigate_instance_id: str | None = None
    ) -> dict[str, str]:
        hass = request.app[KEY_HASS]
        client = None
        if frigate_instance_id:
            client = get_client_for_frigate_instance_id(
                hass, frigate_instance_id=frigate_instance_id
            )
        else:
            config_entry = self._get_config_entry_for_request(request)
            if config_entry:
                client = get_client_for_config_entry(hass, config_entry)

        if client is None:
            _LOGGER.warning("No Frigate client found for request '%s'. ", request.path)
            return {}
        return await client.get_auth_headers()

    # Override the get method to inject Frigate auth headers for authenticated requests.
    async def get(self, request: web.Request, **kwargs: Any) -> Any:
        auth_headers = await self._get_frigate_auth_for_request(
            request, kwargs.get("frigate_instance_id")
        )

        existing_headers = kwargs.get("headers", {})
        kwargs["headers"] = {**existing_headers, **auth_headers}

        # This mixin is only used with ProxyView or WebsocketProxyView, which define a `get` method, so we can safely ignore the check.
        return await super().get(request, **kwargs)  # type: ignore[misc]


class FrigateProxyView(FrigateProxyViewMixin, ProxyView):
    """A proxy for Frigate."""


class FrigateWebsocketProxyView(FrigateProxyViewMixin, WebsocketProxyView):
    """A websocket proxy for Frigate."""


class SnapshotsProxyView(FrigateProxyView):
    """A proxy for snapshots."""

    url = "/api/frigate/{frigate_instance_id:.+}/snapshot/{eventid:.*}"
    extra_urls = ["/api/frigate/snapshot/{eventid:.*}"]

    name = "api:frigate:snapshots"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"api/events/{kwargs['eventid']}/snapshot.jpg",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class RecordingProxyView(FrigateProxyView):
    """A proxy for recordings."""

    url = "/api/frigate/{frigate_instance_id:.+}/recording/{camera:.+}/start/{start:[.0-9]+}/end/{end:[.0-9]*}"
    extra_urls = [
        "/api/frigate/recording/{camera:.+}/start/{start:[.0-9]+}/end/{end:[.0-9]*}"
    ]

    name = "api:frigate:recording"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"api/{kwargs['camera']}/start/{kwargs['start']}"
                + f"/end/{kwargs['end']}/clip.mp4",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class PreviewProxyView(FrigateProxyView):
    """A proxy for recordings-based time-range previews.

    Distinct from RecordingProxyView's own clip.mp4: preview.mp4 is Frigate's lighter,
    faster-to-generate scrub preview for a camera/time-range window (the same one
    Frigate's own web UI timeline uses), not a full-quality clip export.
    """

    url = "/api/frigate/{frigate_instance_id:.+}/preview/{camera:.+}/start/{start:[.0-9]+}/end/{end:[.0-9]*}"
    extra_urls = [
        "/api/frigate/preview/{camera:.+}/start/{start:[.0-9]+}/end/{end:[.0-9]*}"
    ]

    name = "api:frigate:preview"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"api/{kwargs['camera']}/start/{kwargs['start']}"
                + f"/end/{kwargs['end']}/preview.mp4",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class ThumbnailsProxyView(FrigateProxyView):
    """A proxy for event thumbnails."""

    url = "/api/frigate/{frigate_instance_id:.+}/thumbnail/{eventid:.*}"

    name = "api:frigate:thumbnails"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"api/events/{kwargs['eventid']}/thumbnail.jpg",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class ReviewClipsProxyView(FrigateProxyView):
    """A proxy for review thumbnails and clips.

    Frigate stores review thumbnails as static files at /media/frigate/clips/.
    This proxy serves those files through Home Assistant.
    """

    url = "/api/frigate/{frigate_instance_id:.+}/clips/{path:.*}"

    name = "api:frigate:clips"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"clips/{kwargs['path']}",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class NotificationsProxyView(FrigateProxyView):
    """A proxy for notifications."""

    url = "/api/frigate/{frigate_instance_id:.+}/notifications/{event_id}/{path:.*}"
    extra_urls = ["/api/frigate/notifications/{event_id}/{path:.*}"]

    name = "api:frigate:notification"

    def _get_proxied_url_impl(
        self,
        request: web.Request,
        **kwargs: Any,
    ) -> ProxiedURL:
        """Create proxied URL."""
        path: str = kwargs["path"]
        event_id: str = kwargs["event_id"]

        config_entry = self._get_config_entry_for_request(
            request, kwargs.get("frigate_instance_id")
        )
        if not config_entry:
            raise HASSWebProxyLibNotFoundRequestError("No Frigate instance found.")
        if not self._permit_request(request, config_entry, event_id=event_id):
            raise HASSWebProxyLibForbiddenRequestError("Request not permitted.")

        url_path: str | None = None
        if path == "thumbnail.jpg":
            url_path = f"api/events/{event_id}/thumbnail.jpg"
        elif path == "snapshot.jpg":
            url_path = f"api/events/{event_id}/snapshot.jpg"
        elif path.endswith("clip.mp4"):
            url_path = f"api/events/{event_id}/clip.mp4"
        elif path.endswith("event_preview.gif"):
            url_path = f"api/events/{event_id}/preview.gif"
        elif path.endswith("review_preview.gif"):
            url_path = f"api/review/{event_id}/preview"
        elif path.endswith("review_thumbnail.webp"):
            path_parts = path.split("/")
            if len(path_parts) == 2 and path_parts[1] == "review_thumbnail.webp":
                camera_name = path_parts[0]
                url_path = f"clips/review/thumb-{camera_name}-{event_id}.webp"
        else:
            file_name = os.path.basename(path)
            is_hls_init_segment = file_name.startswith(
                "init-v1"
            ) and file_name.endswith(".mp4")

            if (
                path.endswith(".m3u8")
                or path.endswith(".ts")
                or path.endswith(".m4s")
                or is_hls_init_segment
            ):
                # Proxy event HLS requests to the vod module
                url_path = f"vod/event/{event_id}/{file_name}"

        if not url_path:
            raise HASSWebProxyLibNotFoundRequestError

        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                url_path,
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            allow_unauthenticated=True,
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )

    def _permit_request(
        self, request: web.Request, config_entry: ConfigEntry, event_id: str
    ) -> bool:
        """Determine whether to permit a request."""

        is_notification_proxy_enabled = bool(
            config_entry.options.get(CONF_NOTIFICATION_PROXY_ENABLE, True)
        )

        # If proxy is disabled, immediately reject
        if not is_notification_proxy_enabled:
            return False

        # Authenticated requests are always allowed.
        if request[KEY_AUTHENTICATED]:
            return True

        # If request is not authenticated, check whether it is expired.
        notification_expiration_seconds = int(
            config_entry.options.get(CONF_NOTIFICATION_PROXY_EXPIRE_AFTER_SECONDS, 0)
        )

        # If notification events never expire, immediately permit.
        if notification_expiration_seconds == 0:
            return True

        try:
            event_id_timestamp = int(event_id.partition(".")[0])
            event_datetime = datetime.datetime.fromtimestamp(
                event_id_timestamp, tz=datetime.timezone.utc
            )
            now_datetime = datetime.datetime.now(tz=datetime.timezone.utc)
            expiration_datetime = event_datetime + datetime.timedelta(
                seconds=notification_expiration_seconds
            )

            # Otherwise, permit only if notification event is not expired
            return now_datetime.timestamp() <= expiration_datetime.timestamp()
        except ValueError:
            _LOGGER.warning("The event id %s does not have a valid format.", event_id)
            return False


class VodProxyView(FrigateProxyView):
    """A proxy for vod playlists."""

    url = "/api/frigate/{frigate_instance_id:.+}/vod/{path:.+}/{manifest:.+}.m3u8"
    extra_urls = ["/api/frigate/vod/{path:.+}/{manifest:.+}.m3u8"]

    name = "api:frigate:vod:manifest"

    def _get_query_params(self, request: web.Request) -> Mapping[str, str]:
        """Get the query params to send upstream."""
        return request.query

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"vod/{kwargs['path']}/{kwargs['manifest']}.m3u8",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class VodSegmentProxyView(FrigateProxyView):
    """A proxy for vod segments."""

    url = "/api/frigate/{frigate_instance_id:.+}/vod/{path:.+}/{segment:.+}.{extension:(ts|m4s|mp4)}"
    extra_urls = ["/api/frigate/vod/{path:.+}/{segment:.+}.{extension:(ts|m4s|mp4)}"]

    name = "api:frigate:vod:segment"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        # A normally-authenticated request (e.g. a Bearer token sent as a header, the
        # same way every other Frigate proxy view here already accepts it) is allowed
        # through without also needing a signed authSig. The signature exists for a
        # different problem: Home Assistant's own frontend media browser plays this
        # through a plain <video> tag, which can't attach an Authorization header, so
        # it embeds a scoped, time-limited signature in the URL instead (see
        # async_sign_path). That's not a reason to *require* a signature from a client
        # that's already authenticated the normal way — every other proxy view here
        # (RecordingProxyView included, which also serves a full clip) accepts plain
        # authentication with no extra signature step; VOD segments were the one
        # exception, with no fallback for a client that can't/doesn't sign its URLs.
        if not request[KEY_AUTHENTICATED] and not self._async_validate_signed_manifest(
            request
        ):
            raise HASSWebProxyLibUnauthorizedRequestError()

        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"vod/{kwargs['path']}/{kwargs['segment']}.{kwargs['extension']}",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            allow_unauthenticated=True,
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )

    def _async_validate_signed_manifest(self, request: web.Request) -> bool:
        """Validate the signature for the manifest of this segment.

        Mirrors Home Assistant's own async_validate_signed_request, except that
        the signed path may be any file in the same directory as the segment
        (i.e. its manifest) rather than the segment itself.
        """
        hass = request.app[KEY_HASS]

        # Home Assistant only creates the signing secret the first time it signs
        # a path, so until then no genuine signature can exist.
        if (secret := hass.data.get(DATA_SIGN_SECRET)) is None:
            _LOGGER.warning("No signing secret exists to validate VOD segment request.")
            return False

        signature = request.query.get(SIGN_QUERY_PARAM)

        if signature is None:
            _LOGGER.warning("Missing authSig query parameter on VOD segment request.")
            return False

        try:
            claims = jwt.decode(
                signature,
                secret,
                algorithms=["HS256"],
                options={
                    "verify_iss": False,
                    "require": ["exp", "iat", "iss", "path"],
                },
            )
        except jwt.InvalidTokenError:
            _LOGGER.warning("Invalid JWT token for VOD segment request.")
            return False

        # Segments are served from the same directory as the signed manifest.
        # Compare whole directories: a string prefix check would let a signature
        # for /vod/cam10/... authorize /vod/cam1/..., or authorize any directory
        # above the manifest's.
        signed_dir = claims["path"].rpartition("/")[0]
        request_dir = request.path.rpartition("/")[0]
        if signed_dir != request_dir:
            _LOGGER.warning(
                "Signed path %s is not in segment directory %s",
                claims["path"],
                request_dir,
            )
            return False

        # Stop honoring the signature once its issuing session is revoked.
        if hass.auth.async_get_refresh_token(claims["iss"]) is None:
            _LOGGER.warning("Signature for VOD segment request has an unknown issuer.")
            return False

        return True


class JSMPEGProxyView(FrigateWebsocketProxyView):
    """A proxy for JSMPEG websocket."""

    url = "/api/frigate/{frigate_instance_id:.+}/jsmpeg/{path:.+}"
    extra_urls = ["/api/frigate/jsmpeg/{path:.+}"]

    name = "api:frigate:jsmpeg"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"live/jsmpeg/{kwargs['path']}",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class MSEProxyView(FrigateWebsocketProxyView):
    """A proxy for MSE websocket.

    Note: This path is deprecated and may be removed in future versions. Please use
    Go2RTCAPIWebsocketProxyView instead
    """

    url = "/api/frigate/{frigate_instance_id:.+}/mse/{path:.+}"
    extra_urls = ["/api/frigate/mse/{path:.+}"]

    name = "api:frigate:mse"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"live/mse/{kwargs['path']}",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class WebRTCProxyView(FrigateWebsocketProxyView):
    """A proxy for WebRTC websocket."""

    url = "/api/frigate/{frigate_instance_id:.+}/webrtc/{path:.+}"
    extra_urls = ["/api/frigate/webrtc/{path:.+}"]

    name = "api:frigate:webrtc"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                f"live/webrtc/{kwargs['path']}",
                frigate_instance_id=kwargs.get("frigate_instance_id"),
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class Go2RTCAPIBaseProxyView(FrigateProxyViewMixin):
    """A base class for go2rtc proxy views."""

    def _is_frigate_018_or_later(
        self, request: web.Request, frigate_instance_id: str | None = None
    ) -> bool:
        """Check if the Frigate instance is version 0.18+."""
        # Import here to avoid circular import (views is imported by __init__)
        from custom_components.frigate import verify_frigate_version

        hass = request.app[KEY_HASS]
        config_entry = self._get_config_entry_for_request(
            request, frigate_instance_id=frigate_instance_id
        )
        if not config_entry:
            return False
        config = hass.data[DOMAIN].get(config_entry.entry_id, {}).get(ATTR_CONFIG, {})
        return verify_frigate_version(config, "0.18") if config else False


class Go2RTCAPIWebsocketProxyView(Go2RTCAPIBaseProxyView, FrigateWebsocketProxyView):
    """A proxy for go2rtc API (websocket)."""

    url = "/api/frigate/{frigate_instance_id:.+}/go2rtc/ws/{path:.*}"
    extra_urls = ["/api/frigate/go2rtc/ws/{path:.*}"]

    name = "api:frigate:go2rtc:ws"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        frigate_instance_id = kwargs.get("frigate_instance_id")

        # Frigate 0.18+ removed the /api/go2rtc/api nginx block;
        # route through the existing /live/mse nginx path instead.
        if self._is_frigate_018_or_later(request, frigate_instance_id):
            upstream_path = f"live/mse/{kwargs['path']}"
        else:
            upstream_path = f"api/go2rtc/{kwargs['path']}"

        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                upstream_path,
                frigate_instance_id=frigate_instance_id,
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )


class Go2RTCAPIProxyView(Go2RTCAPIBaseProxyView, FrigateProxyView):
    """A proxy for go2rtc API (http)."""

    url = "/api/frigate/{frigate_instance_id:.+}/go2rtc/{path:.*}"
    extra_urls = ["/api/frigate/go2rtc/{path:.*}"]

    name = "api:frigate:go2rtc"

    def _get_proxied_url_impl(self, request: web.Request, **kwargs: Any) -> ProxiedURL:
        """Create proxied URL."""
        path = kwargs["path"]
        frigate_instance_id = kwargs.get("frigate_instance_id")

        # Frigate 0.18+ removed the /api/go2rtc/api nginx block;
        # route streams through Frigate's Python API which masks credentials.
        if (
            self._is_frigate_018_or_later(request, frigate_instance_id)
            and path.rstrip("/") == "api/streams"
        ):
            src = request.query.get("src", "")
            if src:
                upstream_path = f"api/go2rtc/streams/{src}"
            else:
                upstream_path = "api/go2rtc/streams"
        else:
            upstream_path = f"api/go2rtc/{path}"

        return ProxiedURL(
            url=self._get_fqdn_path(
                request,
                upstream_path,
                frigate_instance_id=frigate_instance_id,
            ),
            headers=kwargs["headers"],
            query_params=self._get_query_params(request),
        )
