"""Test the frigate views."""

from __future__ import annotations

import asyncio
from collections import namedtuple
import copy
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
import logging
import ssl
import time
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web
from hass_web_proxy_lib.tests.utils import response_handler, ws_response_handler
import jwt
import pytest
from yarl import URL

from custom_components.frigate.const import (
    ATTR_CLIENT_ID,
    ATTR_MQTT,
    CONF_NOTIFICATION_PROXY_ENABLE,
    CONF_NOTIFICATION_PROXY_EXPIRE_AFTER_SECONDS,
    CONF_VALIDATE_SSL,
    DOMAIN,
)
from custom_components.frigate.views import VodSegmentProxyView
from homeassistant.components.http.auth import DATA_SIGN_SECRET, async_sign_path
from homeassistant.components.http.const import KEY_HASS
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant

from . import (
    TEST_CONFIG,
    TEST_CONFIG_ENTRY_ID,
    TEST_FRIGATE_INSTANCE_ID,
    create_mock_frigate_client,
    create_mock_frigate_config_entry,
    setup_mock_frigate_config_entry,
    start_frigate_server,
)

_LOGGER = logging.getLogger(__name__)


def _get_fixed_datetime() -> datetime:
    """Get a fixed-in-time datetime."""
    datetime_today = Mock(wraps=datetime)
    datetime_today.now = Mock(
        return_value=datetime.fromtimestamp(1635807720, tz=timezone.utc)
    )
    return datetime_today


FIXED_TEST_DATETIME = _get_fixed_datetime()


@pytest.fixture
async def local_frigate(hass: HomeAssistant, aiohttp_server: Any) -> Any:
    """Point the integration at a local fake Frigate server."""

    server = await start_frigate_server(
        aiohttp_server,
        [
            web.get("/vod/present/manifest.m3u8", response_handler),
            web.get("/vod/present/segment.ts", response_handler),
            web.get("/api/events/event_id/thumbnail.jpg", response_handler),
            web.get("/api/events/event_id/snapshot.jpg", response_handler),
            web.get("/api/events/event_id/clip.mp4", response_handler),
            web.get("/vod/event/event_id/master.m3u8", response_handler),
            web.get("/vod/event/event_id/init-v1.mp4", response_handler),
            web.get("/vod/event/event_id/init-v1-a1.mp4", response_handler),
            web.get("/api/events/event_id/preview.gif", response_handler),
            web.get("/api/review/event_id/preview", response_handler),
            web.get("/clips/review/thumb-camera_name-event_id.webp", response_handler),
            web.get(
                "/api/events/1577854800.123456-random/snapshot.jpg", response_handler
            ),
            web.get(
                "/api/events/1635807600.123456-random/snapshot.jpg", response_handler
            ),
            web.get(
                "/api/events/1635807359.123456-random/snapshot.jpg", response_handler
            ),
            web.get("/live/jsmpeg/front_door", ws_response_handler),
            web.get("/live/jsmpeg/querystring", ws_response_handler),
            web.get("/live/mse/front_door", ws_response_handler),
            web.get("/live/mse/querystring", ws_response_handler),
            web.get("/live/webrtc/front_door", ws_response_handler),
            web.get("/live/webrtc/querystring", ws_response_handler),
            web.get("/api/go2rtc/streams", response_handler),
            web.get("/api/go2rtc/streams/front_door", response_handler),
            web.get("/live/mse/api/ws", ws_response_handler),
            web.get(
                "/api/front_door/start/1664067600.02/end/1664068200.03/clip.mp4",
                response_handler,
            ),
            web.get(
                "/api/front_door/start/1664067600.02/end/1664068200.03/preview.mp4",
                response_handler,
            ),
            web.get("/clips/review/thumb-abc123.webp", response_handler),
        ],
    )

    client = create_mock_frigate_client()
    client.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer token"})
    config_entry = create_mock_frigate_config_entry(
        hass, data={CONF_URL: str(server.make_url("/"))}
    )
    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )
    LocalFrigate = namedtuple("LocalFrigate", ["server", "client", "config_entry"])
    return LocalFrigate(server, client, config_entry)


async def test_vod_manifest_proxy(
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test vod manifest."""
    authenticated_hass_client = await hass_client()
    resp = await authenticated_hass_client.get(
        "/api/frigate/vod/present/manifest.m3u8",
    )
    assert resp.status == HTTPStatus.OK


async def test_vod_segment_proxy(
    hass: HomeAssistant,
    hass_access_token: Any,
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test vod segment."""

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token

    signed_path = async_sign_path(
        hass,
        "/api/frigate/vod/present/segment.ts",
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )

    authenticated_hass_client = await hass_client()
    resp = await authenticated_hass_client.get(signed_path)
    assert resp.status == HTTPStatus.OK


async def test_vod_segment_proxy_authenticated_without_signature(
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test that a normally-authenticated request needs no signed authSig.

    A client that authenticates the same way as every other Frigate proxy view
    here (e.g. a Bearer token as a header) shouldn't also need a signed URL —
    that mechanism exists for Home Assistant's own frontend media browser,
    which plays this through a plain <video> tag that can't attach an
    Authorization header at all.
    """

    authenticated_hass_client = await hass_client()
    resp = await authenticated_hass_client.get("/api/frigate/vod/present/segment.ts")
    assert resp.status == HTTPStatus.OK


async def test_vod_segment_proxy_unauthorized(
    hass: HomeAssistant,
    hass_access_token: Any,
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test vod segment."""

    unauthenticated_hass_client = await hass_client_no_auth()

    # No secret set
    resp = await unauthenticated_hass_client.get("/api/frigate/vod/present/segment.ts")
    assert resp.status == HTTPStatus.UNAUTHORIZED

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token

    signed_path = async_sign_path(
        hass,
        "/api/frigate/vod/present/segment.ts",
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )

    # No signature
    resp = await unauthenticated_hass_client.get("/api/frigate/vod/present/segment.ts")
    assert resp.status == HTTPStatus.UNAUTHORIZED

    # Wrong signature
    resp = await unauthenticated_hass_client.get(
        "/api/frigate/vod/present/segment.ts?authSig=invalid"
    )
    assert resp.status == HTTPStatus.UNAUTHORIZED

    # Modified path
    resp = await unauthenticated_hass_client.get(
        signed_path.replace("/api/frigate/", "/api/frigate/mod/")
    )
    assert resp.status == HTTPStatus.UNAUTHORIZED


async def test_vod_segment_proxy_unauthenticated_with_valid_signature(
    hass: HomeAssistant,
    hass_access_token: Any,
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test that an unauthenticated request with a valid signature succeeds.

    This particular signature happens to be signed for the exact segment
    path being requested, which Home Assistant's own generic signed-request
    middleware (async_validate_signed_request) already authenticates via an
    exact path match, ahead of this view ever running — see the dedicated
    test below for the case that actually depends on
    VodSegmentProxyView's own same-directory signature check.
    """

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token

    signed_path = async_sign_path(
        hass,
        "/api/frigate/vod/present/segment.ts",
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )

    unauthenticated_hass_client = await hass_client_no_auth()
    resp = await unauthenticated_hass_client.get(signed_path)
    assert resp.status == HTTPStatus.OK


async def test_vod_segment_proxy_unauthenticated_with_valid_manifest_signature(
    hass: HomeAssistant,
    hass_access_token: Any,
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test a segment authorized by a signature scoped to its manifest.

    Only the VOD manifest URL is ever actually signed and handed to a
    client — each segment it references is then fetched from a sibling
    path using that same signature. Home Assistant's own generic signed-
    request validation requires an exact path match, so it can't
    authenticate this (the signed path is the manifest's, not the
    segment's): this is exactly why VodSegmentProxyView keeps its own
    same-directory _async_validate_signed_manifest() check rather than
    relying solely on core auth.
    """

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token

    signed_manifest_path = async_sign_path(
        hass,
        "/api/frigate/vod/present/manifest.m3u8",
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )
    signature = URL(signed_manifest_path).query["authSig"]

    unauthenticated_hass_client = await hass_client_no_auth()
    resp = await unauthenticated_hass_client.get(
        f"/api/frigate/vod/present/segment.ts?authSig={signature}"
    )
    assert resp.status == HTTPStatus.OK


async def test_vod_segment_proxy_rejects_signature_before_secret_exists(
    hass: HomeAssistant,
    hass_access_token: Any,
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test a segment signature is rejected while no signing secret exists.

    Home Assistant only creates its signing secret the first time it signs a
    path, so until then no genuine signature can exist. A token signed with a
    placeholder key (here the string "None") must not be accepted.
    """

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token
    hass.data.pop(DATA_SIGN_SECRET, None)

    now = int(time.time())
    signature = jwt.encode(
        {
            "iss": refresh_token.id,
            "path": "/api/frigate/vod/present/manifest.m3u8",
            "params": [],
            "iat": now,
            "exp": now + 60,
        },
        "None",
        algorithm="HS256",
    )

    unauthenticated_hass_client = await hass_client_no_auth()
    resp = await unauthenticated_hass_client.get(
        f"/api/frigate/vod/present/segment.ts?authSig={signature}"
    )
    assert resp.status == HTTPStatus.UNAUTHORIZED


@pytest.mark.parametrize(
    "signed_manifest",
    [
        # A sibling directory whose name shares a prefix with the segment's.
        "/api/frigate/vod/present10/manifest.m3u8",
        # A subdirectory of the segment's directory.
        "/api/frigate/vod/present/nested/manifest.m3u8",
    ],
)
async def test_vod_segment_proxy_rejects_manifest_signature_for_other_directory(
    hass: HomeAssistant,
    hass_access_token: Any,
    local_frigate: Any,
    hass_client_no_auth: Any,
    signed_manifest: str,
) -> None:
    """Test a manifest signature only authorizes segments in its own directory."""

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token

    signed_manifest_path = async_sign_path(
        hass,
        signed_manifest,
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )
    signature = URL(signed_manifest_path).query["authSig"]

    unauthenticated_hass_client = await hass_client_no_auth()
    resp = await unauthenticated_hass_client.get(
        f"/api/frigate/vod/present/segment.ts?authSig={signature}"
    )
    assert resp.status == HTTPStatus.UNAUTHORIZED


@pytest.mark.parametrize("missing_claim", [None, "exp", "iat", "iss", "path"])
async def test_vod_segment_signature_requires_claims(
    hass: HomeAssistant,
    hass_access_token: Any,
    missing_claim: str | None,
) -> None:
    """Test a segment signature must carry every claim Home Assistant signs.

    Home Assistant's own signed-request middleware fails such a token before
    this view runs, so the validator is called directly here.
    """

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token

    now = int(time.time())
    claims = {
        "iss": refresh_token.id,
        "path": "/api/frigate/vod/present/manifest.m3u8",
        "params": [],
        "iat": now,
        "exp": now + 60,
    }
    if missing_claim:
        del claims[missing_claim]
    hass.data[DATA_SIGN_SECRET] = "secret"

    request = Mock()
    request.app = {KEY_HASS: hass}
    request.path = "/api/frigate/vod/present/segment.ts"
    request.query = {"authSig": jwt.encode(claims, "secret", algorithm="HS256")}

    view = object.__new__(VodSegmentProxyView)
    assert view._async_validate_signed_manifest(request) is (missing_claim is None)


async def test_vod_segment_proxy_rejects_signature_for_revoked_refresh_token(
    hass: HomeAssistant,
    hass_access_token: Any,
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test a manifest signature stops working once its issuer is revoked."""

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token

    signed_manifest_path = async_sign_path(
        hass,
        "/api/frigate/vod/present/manifest.m3u8",
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )
    signature = URL(signed_manifest_path).query["authSig"]
    hass.auth.async_remove_refresh_token(refresh_token)

    unauthenticated_hass_client = await hass_client_no_auth()
    resp = await unauthenticated_hass_client.get(
        f"/api/frigate/vod/present/segment.ts?authSig={signature}"
    )
    assert resp.status == HTTPStatus.UNAUTHORIZED


async def test_snapshot_proxy_view(
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test straightforward snapshot requests."""

    authenticated_hass_client = await hass_client()

    resp = await authenticated_hass_client.get("/api/frigate/snapshot/event_id")
    assert resp.status == HTTPStatus.OK

    resp = await authenticated_hass_client.get("/api/frigate/snapshot/not_present")
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_recordings_proxy_view(
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test recordings proxy."""

    authenticated_hass_client = await hass_client()

    resp = await authenticated_hass_client.get(
        "/api/frigate/recording/front_door/start/1664067600.02/end/1664068200.03"
    )
    assert resp.status == HTTPStatus.OK


async def test_preview_proxy_view(
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test preview proxy."""

    authenticated_hass_client = await hass_client()

    resp = await authenticated_hass_client.get(
        "/api/frigate/preview/front_door/start/1664067600.02/end/1664068200.03"
    )
    assert resp.status == HTTPStatus.OK


async def test_notifications_proxy_view_thumbnail(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification thumbnail."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/thumbnail.jpg"
    )
    assert resp.status == HTTPStatus.OK


async def test_notifications_proxy_view_snapshot(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification snapshot."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/snapshot.jpg"
    )
    assert resp.status == HTTPStatus.OK


async def test_notifications_proxy_view_event_preview(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification clip."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/event_preview.gif"
    )
    assert resp.status == HTTPStatus.OK


async def test_notifications_proxy_view_review_preview(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification clip."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/review_preview.gif"
    )
    assert resp.status == HTTPStatus.OK


async def test_notifications_proxy_view_review_thumbnail(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification review thumbnail."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/camera_name/review_thumbnail.webp"
    )
    assert resp.status == HTTPStatus.OK


async def test_notifications_proxy_view_hls(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification HLS."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/camera/master.m3u8"
    )
    assert resp.status == HTTPStatus.OK


@pytest.mark.parametrize("segment_name", ["init-v1.mp4", "init-v1-a1.mp4"])
async def test_notifications_proxy_view_hls_init_segment(
    local_frigate: Any,
    hass_client_no_auth: Any,
    segment_name: str,
) -> None:
    """Test notification HLS init segments."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        f"/api/frigate/notifications/event_id/camera/{segment_name}"
    )
    assert resp.status == HTTPStatus.OK


async def test_notifications_proxy_view_rejects_non_init_mp4(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification proxy rejects arbitrary mp4 files."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/camera/not-init.mp4"
    )
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_notifications_proxy_view_clip(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification clip."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/camera/clip.mp4"
    )
    assert resp.status == HTTPStatus.OK


async def test_notifications_proxy_view_clip_outlasts_default_total_timeout(
    hass: HomeAssistant,
    aiohttp_server: Any,
    hass_client_no_auth: Any,
) -> None:
    """A clip that takes longer than aiohttp's total timeout is proxied whole.

    Long clips over a slow link take minutes to download, longer than the
    default total timeout of a Home Assistant client session.
    """
    chunk = b"x" * 1024
    chunk_count = 8

    async def slow_clip_handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        for _ in range(chunk_count):
            await response.write(chunk)
            await asyncio.sleep(0.1)
        await response.write_eof()
        return response

    server = await start_frigate_server(
        aiohttp_server,
        [web.get("/api/events/event_id/clip.mp4", slow_clip_handler)],
    )
    client = create_mock_frigate_client()
    client.get_auth_headers = AsyncMock(return_value={})
    with patch(
        "aiohttp.client.DEFAULT_TIMEOUT",
        aiohttp.ClientTimeout(total=0.3, sock_connect=30),
    ):
        await setup_mock_frigate_config_entry(
            hass,
            config_entry=create_mock_frigate_config_entry(
                hass, data={CONF_URL: str(server.make_url("/"))}
            ),
            client=client,
        )

    unauthenticated_hass_client = await hass_client_no_auth()
    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/camera/clip.mp4"
    )
    assert resp.status == HTTPStatus.OK
    assert len(await resp.read()) == len(chunk) * chunk_count


async def test_notifications_proxy_other(
    local_frigate: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notification clip."""

    unauthenticated_hass_client = await hass_client_no_auth()

    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/camera/not_present"
    )
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_snapshots_with_frigate_instance_id(
    local_frigate: Any,
    hass_client: Any,
    hass: Any,
) -> None:
    """Test snapshot with config entry ids."""

    frigate_entries = hass.config_entries.async_entries(DOMAIN)
    assert frigate_entries

    authenticated_hass_client = await hass_client()

    # A Frigate instance id is specified.
    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/snapshot/event_id"
    )
    assert resp.status == HTTPStatus.OK

    # An invalid instance id is specified.
    resp = await authenticated_hass_client.get(
        "/api/frigate/NOT_A_REAL_ID/snapshot/event_id"
    )
    assert resp.status == HTTPStatus.NOT_FOUND

    # There is no default when there are multiple entries.
    create_mock_frigate_config_entry(hass, entry_id="another_id")
    resp = await authenticated_hass_client.get("/api/frigate/snapshot/event_id")
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_thumbnails_with_frigate_instance_id(
    local_frigate: Any,
    hass_client: Any,
    hass: Any,
) -> None:
    """Test snapshot with config entry ids."""

    frigate_entries = hass.config_entries.async_entries(DOMAIN)
    assert frigate_entries

    authenticated_hass_client = await hass_client()

    # A Frigate instance id is specified.
    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/thumbnail/event_id"
    )
    assert resp.status == HTTPStatus.OK

    # An invalid instance id is specified.
    resp = await authenticated_hass_client.get(
        "/api/frigate/NOT_A_REAL_ID/thumbnail/event_id"
    )
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_vod_with_frigate_instance_id(
    local_frigate: Any,
    hass_client: Any,
    hass: Any,
) -> None:
    """Test vod with config entry ids."""

    frigate_entries = hass.config_entries.async_entries(DOMAIN)
    assert frigate_entries

    authenticated_hass_client = await hass_client()

    # A Frigate instance id is specified.
    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/vod/present/manifest.m3u8"
    )
    assert resp.status == HTTPStatus.OK

    # An invalid instance id is specified.
    resp = await authenticated_hass_client.get(
        "/api/frigate/NOT_A_REAL_ID/vod/present/manifest.m3u8"
    )
    assert resp.status == HTTPStatus.NOT_FOUND

    # There is no default when there are multiple entries.
    create_mock_frigate_config_entry(hass, entry_id="another_id")
    resp = await authenticated_hass_client.get("/api/frigate/vod/present/manifest.m3u8")
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_vod_segment_with_frigate_instance_id(
    hass: HomeAssistant,
    hass_access_token: Any,
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test vod with config entry ids."""

    frigate_entries = hass.config_entries.async_entries(DOMAIN)
    assert frigate_entries

    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token

    signed_path = async_sign_path(
        hass,
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/vod/present/segment.ts",
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )

    authenticated_hass_client = await hass_client()

    # A Frigate instance id is specified.
    resp = await authenticated_hass_client.get(signed_path)
    assert resp.status == HTTPStatus.OK

    # An invalid instance id is specified.
    signed_path = async_sign_path(
        hass,
        "/api/frigate/NOT_A_REAL_ID/vod/present/segment.ts",
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )
    resp = await authenticated_hass_client.get(signed_path)
    assert resp.status == HTTPStatus.NOT_FOUND

    # There is no default when there are multiple entries.
    create_mock_frigate_config_entry(hass, entry_id="another_id")
    signed_path = async_sign_path(
        hass,
        "/api/frigate/vod/present/segment.ts",
        timedelta(seconds=5),
        refresh_token_id=refresh_token.id,
    )
    resp = await authenticated_hass_client.get(signed_path)
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_notifications_with_frigate_instance_id(
    local_frigate: Any,
    hass: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notifications with config entry ids."""

    frigate_entries = hass.config_entries.async_entries(DOMAIN)
    assert frigate_entries

    unauthenticated_hass_client = await hass_client_no_auth()

    # A Frigate instance id is specified.
    resp = await unauthenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}"
        "/notifications/event_id/snapshot.jpg"
    )
    assert resp.status == HTTPStatus.OK

    # An invalid instance id is specified.
    resp = await unauthenticated_hass_client.get(
        "/api/frigate/NOT_A_REAL_ID/notifications/event_id/snapshot.jpg"
    )
    assert resp.status == HTTPStatus.NOT_FOUND

    # There is no default when there are multiple entries.
    create_mock_frigate_config_entry(hass, entry_id="another_id")
    resp = await unauthenticated_hass_client.get(
        "/api/frigate/notifications/event_id/snapshot.jpg"
    )
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_notifications_with_disabled_option(
    local_frigate: Any,
    hass: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test notifications with config entry ids."""

    # Make another config entry with the same data but with
    # CONF_NOTIFICATION_PROXY_ENABLE disabled.
    config_entry = create_mock_frigate_config_entry(
        hass,
        entry_id="private_id",
        options={CONF_NOTIFICATION_PROXY_ENABLE: False},
        data=hass.config_entries.async_get_entry(TEST_CONFIG_ENTRY_ID).data,
    )

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config[ATTR_MQTT][ATTR_CLIENT_ID] = "private_id"
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    client.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer token"})

    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )

    unauthenticated_hass_client = await hass_client_no_auth()

    # Default Frigate instance should continue serving fine.
    resp = await unauthenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/notifications/event_id/snapshot.jpg"
    )
    assert resp.status == HTTPStatus.OK

    # Private instance will not proxy notification data.
    resp = await unauthenticated_hass_client.get(
        "/api/frigate/private_id/notifications/event_id/snapshot.jpg"
    )
    assert resp.status == HTTPStatus.FORBIDDEN


async def test_notifications_with_no_expiration(
    local_frigate: Any,
    hass: Any,
    hass_client_no_auth: Any,
) -> None:
    """Test that notification events are served if they are set to not expire."""

    # Make another config entry with the same data but with
    # CONF_NOTIFICATION_PROXY_ENABLE disabled.
    config_entry = create_mock_frigate_config_entry(
        hass,
        entry_id="private_id",
        options={CONF_NOTIFICATION_PROXY_EXPIRE_AFTER_SECONDS: 0},
        data=hass.config_entries.async_get_entry(TEST_CONFIG_ENTRY_ID).data,
    )

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config[ATTR_MQTT][ATTR_CLIENT_ID] = "private_id"
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    client.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer token"})

    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )

    unauthenticated_hass_client = await hass_client_no_auth()

    # Fake time is 2021-11-01T19:02:00
    with patch(
        "custom_components.frigate.views.datetime.datetime", new=FIXED_TEST_DATETIME
    ):
        # Old event id should be served
        # Test event timestamp is 2020-01-01 00:00:00
        resp = await unauthenticated_hass_client.get(
            "/api/frigate/private_id/notifications/1577854800.123456-random/snapshot.jpg"
        )
        assert resp.status == HTTPStatus.OK


async def test_expired_notifications_are_forbidden(
    local_frigate: Any,
    hass_client_no_auth: Any,
    hass: Any,
) -> None:
    """Test that notification events are not served if older than expiration config."""
    config_entry = create_mock_frigate_config_entry(
        hass,
        entry_id="private_id",
        # for this test, notifications expire after 5 minutes from the event
        options={CONF_NOTIFICATION_PROXY_EXPIRE_AFTER_SECONDS: 5 * 60},
        data=hass.config_entries.async_get_entry(TEST_CONFIG_ENTRY_ID).data,
    )

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config[ATTR_MQTT][ATTR_CLIENT_ID] = "private_id"
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    client.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer token"})

    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )

    unauthenticated_hass_client = await hass_client_no_auth()

    # Fake time is 2021-11-01T19:02:00
    with patch(
        "custom_components.frigate.views.datetime.datetime", new=FIXED_TEST_DATETIME
    ):
        # Well-formed, not expired events should be served
        # Test event timestamp is 2021-11-01T19:00:00 - 2 minutes prior test (fake) time
        resp = await unauthenticated_hass_client.get(
            "/api/frigate/private_id/notifications/1635807600.123456-random/snapshot.jpg"
        )
        assert resp.status == HTTPStatus.OK

        # Expired event ids should not be served.
        # Test event timestamp is 2021-11-01T18:55:59 - 6:01 minutes prior test (fake) time
        resp = await unauthenticated_hass_client.get(
            "/api/frigate/private_id/notifications/1635807359.123456-random/snapshot.jpg"
        )
        assert resp.status == HTTPStatus.FORBIDDEN

        # Invalid event ids should not be served.
        resp = await unauthenticated_hass_client.get(
            "/api/frigate/private_id/notifications/invalid.123456-random/snapshot.jpg"
        )
        assert resp.status == HTTPStatus.FORBIDDEN


async def test_expired_notifications_are_served_when_authenticated(
    local_frigate: Any,
    hass_client: Any,
    hass: Any,
) -> None:
    """Test that notification events are always served if the request is authenticated."""
    config_entry = create_mock_frigate_config_entry(
        hass,
        entry_id="private_id",
        # for this test, notifications expire after 5 minutes from the event
        options={CONF_NOTIFICATION_PROXY_EXPIRE_AFTER_SECONDS: 5 * 60},
        data=hass.config_entries.async_get_entry(TEST_CONFIG_ENTRY_ID).data,
    )

    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config[ATTR_MQTT][ATTR_CLIENT_ID] = "private_id"
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    client.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer token"})

    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )

    authenticated_hass_client = await hass_client()

    # Fake time is 2021-11-01T19:02:00
    with patch(
        "custom_components.frigate.views.datetime.datetime", new=FIXED_TEST_DATETIME
    ):
        # Expired event ids SHOULD be served since the request is authenticated.
        # Test event timestamp is 2021-11-01T18:55:59 - 6:01 minutes prior test (fake) time
        resp = await authenticated_hass_client.get(
            "/api/frigate/private_id/notifications/1635807359.123456-random/snapshot.jpg"
        )
        assert resp.status == HTTPStatus.OK


async def test_jsmpeg_ws_proxy_view(
    hass: Any,
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test JSMPEG proxying."""

    authenticated_hass_client = await hass_client()

    async with authenticated_hass_client.ws_connect(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/jsmpeg/front_door"
    ) as ws:
        # First message from the fixture will be the URL and headers.
        request = await ws.receive_json()
        assert request["url"].endswith("/live/jsmpeg/front_door")

        # Subsequent messages will echo back.
        await ws.send_str("Hello!")
        assert (await ws.receive_str()) == "Hello!"


async def test_mse_ws_proxy_view(
    hass: Any,
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test MSE proxying."""

    authenticated_hass_client = await hass_client()

    async with authenticated_hass_client.ws_connect(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/mse/front_door"
    ) as ws:
        # First message from the fixture will be the URL and headers.
        request = await ws.receive_json()
        assert request["url"].endswith("/live/mse/front_door")

        # Subsequent messages will echo back.
        await ws.send_str("Hello!")
        assert (await ws.receive_str()) == "Hello!"


async def test_webrtc_ws_proxy_view(
    hass: Any,
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test WebRTC proxying."""

    authenticated_hass_client = await hass_client()

    async with authenticated_hass_client.ws_connect(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/webrtc/front_door"
    ) as ws:
        # First message from the fixture will be the URL and headers.
        request = await ws.receive_json()
        assert request["url"].endswith("/live/webrtc/front_door")

        # Subsequent messages will echo back.
        await ws.send_str("Hello!")
        assert (await ws.receive_str()) == "Hello!"


async def test_auth_headers_are_sent_to_frigate_server(
    local_frigate: Any,
    hass_client: Any,
    hass: Any,
) -> None:
    authenticated_hass_client = await hass_client()
    """Test default config entry's auth headers are sent"""
    resp = await authenticated_hass_client.get("/api/frigate/snapshot/event_id")
    assert resp.status == 200

    frigate_client = local_frigate.client
    frigate_client.get_auth_headers.assert_called_once()

    data = await resp.json()
    assert data["headers"]["Authorization"] == "Bearer token"

    """Test second config entry's auth headers are sent"""
    config_entry = create_mock_frigate_config_entry(
        hass,
        entry_id="private_id",
        data={CONF_URL: str(local_frigate.server.make_url("/"))},
    )
    config: dict[str, Any] = copy.deepcopy(TEST_CONFIG)
    config[ATTR_MQTT][ATTR_CLIENT_ID] = "private_id"
    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config)
    client.get_auth_headers = AsyncMock(
        return_value={"Authorization": "Bearer token 2"}
    )

    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )

    resp = await authenticated_hass_client.get(
        "/api/frigate/private_id/snapshot/event_id"
    )
    assert resp.status == 200
    client.get_auth_headers.assert_called_once()

    data = await resp.json()
    assert data["headers"]["Authorization"] == "Bearer token 2"


async def test_go2rtc_api_ws_proxy_view(
    hass: Any,
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test Go2RTC API websocket proxying."""

    authenticated_hass_client = await hass_client()

    async with authenticated_hass_client.ws_connect(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/go2rtc/ws/api/ws"
    ) as ws:
        # First message from the fixture will be the URL and headers.
        request = await ws.receive_json()
        assert request["url"].endswith("/live/mse/api/ws")

        # Subsequent messages will echo back.
        await ws.send_str("Hello!")
        assert (await ws.receive_str()) == "Hello!"


async def test_go2rtc_api_proxy_view(
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test Go2RTC API HTTP proxying."""

    authenticated_hass_client = await hass_client()

    # Test streams endpoint routes to Frigate's safe API (credentials masked)
    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/go2rtc/api/streams"
    )
    assert resp.status == HTTPStatus.OK

    # Test streams endpoint with src query param routes to per-stream API
    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/go2rtc/api/streams",
        params={"src": "front_door"},
    )
    assert resp.status == HTTPStatus.OK

    # Test with default Frigate instance (no instance ID specified)
    resp = await authenticated_hass_client.get("/api/frigate/go2rtc/api/streams")
    assert resp.status == HTTPStatus.OK

    # Test with invalid instance ID
    resp = await authenticated_hass_client.get(
        "/api/frigate/NOT_A_REAL_ID/go2rtc/api/streams"
    )
    assert resp.status == HTTPStatus.NOT_FOUND


@pytest.fixture
async def local_frigate_017(hass: HomeAssistant, aiohttp_server: Any) -> Any:
    """Point the integration at a local fake Frigate server running pre-0.18."""

    server = await start_frigate_server(
        aiohttp_server,
        [
            web.get("/api/go2rtc/api/streams", response_handler),
            web.get("/api/go2rtc/api/ws", ws_response_handler),
        ],
    )

    config_017 = copy.deepcopy(TEST_CONFIG)
    config_017["version"] = "0.17-0"

    client = create_mock_frigate_client()
    client.async_get_config = AsyncMock(return_value=config_017)
    client.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer token"})
    config_entry = create_mock_frigate_config_entry(
        hass, data={CONF_URL: str(server.make_url("/"))}
    )
    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )
    LocalFrigate = namedtuple("LocalFrigate", ["server", "client", "config_entry"])
    return LocalFrigate(server, client, config_entry)


async def test_go2rtc_api_ws_proxy_view_pre_018(
    hass: Any,
    local_frigate_017: Any,
    hass_client: Any,
) -> None:
    """Test Go2RTC API websocket uses old path on pre-0.18 Frigate."""

    authenticated_hass_client = await hass_client()

    async with authenticated_hass_client.ws_connect(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/go2rtc/ws/api/ws"
    ) as ws:
        request = await ws.receive_json()
        assert request["url"].endswith("/api/go2rtc/api/ws")

        await ws.send_str("Hello!")
        assert (await ws.receive_str()) == "Hello!"


async def test_go2rtc_api_proxy_view_pre_018(
    local_frigate_017: Any,
    hass_client: Any,
) -> None:
    """Test Go2RTC API HTTP uses old path on pre-0.18 Frigate."""

    authenticated_hass_client = await hass_client()

    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/go2rtc/api/streams"
    )
    assert resp.status == HTTPStatus.OK


async def test_review_clips_proxy_view(
    local_frigate: Any,
    hass_client: Any,
) -> None:
    """Test review clips proxy."""

    authenticated_hass_client = await hass_client()

    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/clips/review/thumb-abc123.webp"
    )
    assert resp.status == HTTPStatus.OK

    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/clips/not_present.webp"
    )
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_review_clips_with_frigate_instance_id(
    local_frigate: Any,
    hass_client: Any,
    hass: Any,
) -> None:
    """Test review clips with config entry ids."""

    frigate_entries = hass.config_entries.async_entries(DOMAIN)
    assert frigate_entries

    authenticated_hass_client = await hass_client()

    # A Frigate instance id is specified.
    resp = await authenticated_hass_client.get(
        f"/api/frigate/{TEST_FRIGATE_INSTANCE_ID}/clips/review/thumb-abc123.webp"
    )
    assert resp.status == HTTPStatus.OK

    # An invalid instance id is specified.
    resp = await authenticated_hass_client.get(
        "/api/frigate/NOT_A_REAL_ID/clips/review/thumb-abc123.webp"
    )
    assert resp.status == HTTPStatus.NOT_FOUND


async def test_snapshot_proxy_with_ssl_validation_disabled(
    hass: Any,
    aiohttp_server: Any,
    hass_client: Any,
) -> None:
    """Test proxy view creates SSL context when SSL validation is disabled."""
    server = await start_frigate_server(
        aiohttp_server,
        [web.get("/api/events/event_id/snapshot.jpg", response_handler)],
    )

    client = create_mock_frigate_client()
    client.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer token"})
    config_entry = create_mock_frigate_config_entry(
        hass,
        data={CONF_URL: str(server.make_url("/")), CONF_VALIDATE_SSL: False},
    )
    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )

    authenticated_hass_client = await hass_client()

    mock_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with patch(
        "custom_components.frigate.views.get_default_no_verify_context",
        return_value=mock_ctx,
    ) as mock_get_ctx:
        resp = await authenticated_hass_client.get("/api/frigate/snapshot/event_id")
        assert resp.status == HTTPStatus.OK
        mock_get_ctx.assert_called_once()


async def test_snapshot_proxy_with_ssl_validation_enabled(
    hass: Any,
    aiohttp_server: Any,
    hass_client: Any,
) -> None:
    """Test proxy view does not modify SSL context when SSL validation is enabled."""
    server = await start_frigate_server(
        aiohttp_server,
        [web.get("/api/events/event_id/snapshot.jpg", response_handler)],
    )

    client = create_mock_frigate_client()
    client.get_auth_headers = AsyncMock(return_value={"Authorization": "Bearer token"})
    config_entry = create_mock_frigate_config_entry(
        hass,
        data={CONF_URL: str(server.make_url("/")), CONF_VALIDATE_SSL: True},
    )
    await setup_mock_frigate_config_entry(
        hass, config_entry=config_entry, client=client
    )

    authenticated_hass_client = await hass_client()

    with patch(
        "custom_components.frigate.views.get_default_no_verify_context",
    ) as mock_get_ctx:
        resp = await authenticated_hass_client.get("/api/frigate/snapshot/event_id")
        assert resp.status == HTTPStatus.OK
        mock_get_ctx.assert_not_called()


async def test_snapshot_proxy_with_ssl_context_already_set() -> None:
    """Test proxy view returns early when ssl_context is already provided."""
    from unittest.mock import Mock

    from hass_web_proxy_lib import ProxiedURL, ProxyView

    from custom_components.frigate.views import FrigateProxyViewMixin

    class TestView(FrigateProxyViewMixin, ProxyView):
        def _get_proxied_url_impl(
            self, request: web.Request, **kwargs: Any
        ) -> ProxiedURL:
            return ProxiedURL(
                url="https://example.com",
                headers={},
                query_params={},
                ssl_context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
            )

    view = object.__new__(TestView)
    request = Mock()
    request.app = {}

    with patch(
        "custom_components.frigate.views.get_default_no_verify_context",
    ) as mock_get_ctx:
        result = view._get_proxied_url(request)

    assert result.ssl_context is not None
    mock_get_ctx.assert_not_called()


async def test_missing_frigate_client_warning_omits_query_string(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the missing client warning does not log the signed URL query."""
    from hass_web_proxy_lib import ProxiedURL, ProxyView

    from custom_components.frigate.views import FrigateProxyViewMixin

    class TestView(FrigateProxyViewMixin, ProxyView):
        def _get_proxied_url_impl(
            self, request: web.Request, **kwargs: Any
        ) -> ProxiedURL:
            return ProxiedURL(url="https://example.com", headers={}, query_params={})

    view = object.__new__(TestView)
    request = Mock()
    request.app = {KEY_HASS: Mock()}
    request.url = URL("https://ha.example/api/frigate/go2rtc/api/ws?authSig=secret-jwt")
    request.path = "/api/frigate/go2rtc/api/ws"

    with (
        patch(
            "custom_components.frigate.views.get_client_for_frigate_instance_id",
            return_value=None,
        ),
        caplog.at_level(logging.WARNING),
    ):
        result = await view._get_frigate_auth_for_request(
            request, frigate_instance_id="frigate"
        )

    assert result == {}
    assert "No Frigate client found for request '/api/frigate/go2rtc/api/ws'" in (
        caplog.text
    )
    assert "authSig" not in caplog.text
    assert "secret-jwt" not in caplog.text
