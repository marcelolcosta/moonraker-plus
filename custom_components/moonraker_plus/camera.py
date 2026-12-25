"""Cameras.

Sources, in order:
1. A native stream source (user option, or Creality's WebRTC camera): served by HA's go2rtc.
2. Moonraker's webcam list, one camera per enabled webcam:
   - MJPEG services -> MJPEG.
   - Others (e.g. `webrtc-camerastreamer`, whose stream URL is a player page):
     a) RTSP when the camera service offers it (paxx v4l2-mpp on the Snapmaker U1:
        rtsp://<host>:8554/stream for /webcam/, :8555 for /webcam2/). Timestamped H.264,
        so both go2rtc (WebRTC) and HA's stream component (HLS) can play it.
     b) An MJPEG stream next to the configured URL.
     c) Snapshot-only.
   Raw H.264 over HTTP (`stream.h264`) is never used: it has no timestamps, which breaks
   HA's stream component ("No dts in N consecutive packets").

The webcam entity always exists; its source is chosen at setup and chosen again after a
reconnect, every minute while degraded to snapshot-only, and when an RTSP stream stops
answering. The camera is unavailable while the printer is unreachable.

Relative URLs are resolved against the web interface URL (option `web_url`, default
http://<host>).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp import web

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_aiohttp_proxy_web
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import MoonrakerConfigEntry, MoonrakerCoordinator
from .entity import slug

_LOGGER = logging.getLogger(__name__)

MJPEG_SERVICES = ("mjpegstreamer", "mjpegstreamer-adaptive", "ipstream", "uv4l-mjpeg")

# Candidate MJPEG endpoints relative to the webcam's base path, best first.
# stream.mjpg: paxx v4l2-mpp (Snapmaker U1); stream: camera-streamer; ?action=stream: ustreamer/mjpg-streamer.
MJPEG_CANDIDATES = ("stream.mjpg?fps=10", "stream", "?action=stream")
# paxx v4l2-mpp RTSP server port per webcam base path (optional, `[camera] rtsp: true`).
RTSP_PORTS = {"webcam": 8554, "webcam2": 8555}
RTSP_PATH = "/stream"
RETRY_DEGRADED = timedelta(seconds=60)


def resolve(base: str, url: str | None) -> str | None:
    if not url:
        return None
    return url if "://" in url else urljoin(base + "/", url.lstrip("/"))


@dataclass(frozen=True)
class CameraSource:
    kind: str  # rtsp | mjpeg | snapshot
    stream: str | None
    snapshot: str | None


async def _peek(session: aiohttp.ClientSession, url: str) -> str | None:
    """Content type of a URL, without downloading a whole stream."""
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=4, sock_read=3)) as resp:
            return resp.headers.get("Content-Type", "") if resp.status == 200 else None
    except (aiohttp.ClientError, TimeoutError):
        return None


def rtsp_url(*urls: str | None) -> str | None:
    """RTSP URL the paxx camera service would offer for this webcam, if the path matches."""
    for url in urls:
        if not url:
            continue
        parts = urlsplit(url)
        segment = parts.path.strip("/").split("/", 1)[0]
        if parts.hostname and segment in RTSP_PORTS:
            return f"rtsp://{parts.hostname}:{RTSP_PORTS[segment]}{RTSP_PATH}"
    return None


async def rtsp_ok(url: str, timeout: float = 3.0) -> bool:
    """True if an RTSP server answers OPTIONS with 200 (a cheap, read-only request)."""
    parts = urlsplit(url)
    writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection(parts.hostname, parts.port or 554)
            writer.write(f"OPTIONS {url} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: HomeAssistant\r\n\r\n".encode())
            await writer.drain()
            status = await reader.readline()
            return status.startswith(b"RTSP/1.0 200")
    except (OSError, TimeoutError):
        return False
    finally:
        if writer is not None:
            writer.close()


async def resolve_source(session: aiohttp.ClientSession, cam: dict[str, Any], web_url: str) -> CameraSource:
    stream = resolve(web_url, cam.get("stream_url"))
    snapshot = resolve(web_url, cam.get("snapshot_url"))
    if cam.get("service") in MJPEG_SERVICES:
        if stream:
            return CameraSource("mjpeg", stream, snapshot)
    elif (rtsp := rtsp_url(stream, snapshot)) and await rtsp_ok(rtsp):
        return CameraSource("rtsp", rtsp, snapshot)
    base = (stream or snapshot or "").rsplit("/", 1)[0] + "/"
    if base != "/":
        for path in MJPEG_CANDIDATES:
            url = urljoin(base, path)
            if (ctype := await _peek(session, url)) and ctype.startswith("multipart/x-mixed-replace"):
                return CameraSource("mjpeg", url, snapshot)
    return CameraSource("snapshot", None, snapshot)


async def async_setup_entry(
    hass: HomeAssistant, entry: MoonrakerConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    c = entry.runtime_data
    base_uid = entry.unique_id or entry.entry_id
    if c.native_stream_source:
        # Replaces Moonraker's webcam list (on Creality stock firmware those URLs don't work).
        async_add_entities([StreamSourceCamera(c, "Camera", c.native_stream_source, f"{base_uid}_webcam_native")])
        return
    entities: list[Camera] = []
    for cam in c.state.webcams:
        if cam.get("enabled") is False or not (cam.get("stream_url") or cam.get("snapshot_url")):
            continue
        name = cam.get("name") or "Webcam"
        uid = f"{base_uid}_webcam_{slug(cam.get('uid') or name)}"
        src = await resolve_source(c.session, cam, c.web_url)
        _LOGGER.debug("%s webcam %s -> %s", entry.title, name, src)
        entities.append(MoonrakerWebcam(c, name, uid, cam, src))
    async_add_entities(entities)


def _attrs(cam: dict[str, Any], **extra: Any) -> dict[str, Any]:
    attrs = {k: cam.get(k) for k in ("service", "rotation", "flip_horizontal", "flip_vertical", "aspect_ratio") if k in cam}
    return attrs | {k: v for k, v in extra.items() if v is not None}


async def _fetch(session: aiohttp.ClientSession, url: str) -> bytes | None:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            resp.raise_for_status()
            return await resp.read()
    except (aiohttp.ClientError, TimeoutError):
        return None


class _PrinterCamera(CoordinatorEntity[MoonrakerCoordinator], Camera):
    """Camera tied to the printer connection: unavailable while the printer is unreachable."""

    _attr_has_entity_name = True

    def __init__(self, c: MoonrakerCoordinator, name: str, uid: str) -> None:
        CoordinatorEntity.__init__(self, c)
        Camera.__init__(self)
        self._attr_name = name
        self._attr_unique_id = uid
        self._attr_device_info = c.device_info

        self._was_connected = c.state.connected

    @property
    def available(self) -> bool:
        return self.coordinator.state.connected

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write state only when reachability changes, not on every printer update."""
        connected = self.coordinator.state.connected
        if connected != self._was_connected:
            self._was_connected = connected
            self._connection_changed(connected)
            self.async_write_ha_state()

    @callback
    def _connection_changed(self, connected: bool) -> None:
        pass


class MoonrakerWebcam(_PrinterCamera):
    """A webcam from Moonraker's list; RTSP (stream), MJPEG or snapshot-only, re-resolved as needed."""

    def __init__(self, c: MoonrakerCoordinator, name: str, uid: str, cam: dict[str, Any], src: CameraSource) -> None:
        super().__init__(c, name, uid)
        self._cam = cam
        self._src = src
        self._resolving: asyncio.Task | None = None

    # --------------------------------------------------------- capabilities
    @property
    def source(self) -> CameraSource:
        return self._src

    @property
    def supported_features(self) -> CameraEntityFeature:
        return CameraEntityFeature.STREAM if self._src.kind == "rtsp" else CameraEntityFeature(0)

    @property
    def use_stream_for_stills(self) -> bool:
        return self._src.kind == "rtsp" and not self._src.snapshot

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return _attrs(self._cam, source=self._src.kind, stream_url=self._src.stream)

    # --------------------------------------------------------- lifecycle
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_interval(self.hass, self._retry_degraded, RETRY_DEGRADED))

    async def async_will_remove_from_hass(self) -> None:
        if self._resolving is not None:
            self._resolving.cancel()
        await super().async_will_remove_from_hass()

    @callback
    def _connection_changed(self, connected: bool) -> None:
        if connected:
            self._schedule_resolve()  # printer (and maybe its camera service) came back

    @callback
    def _retry_degraded(self, _now: Any) -> None:
        if self._src.kind == "snapshot" and self.coordinator.state.connected:
            self._schedule_resolve()

    @callback
    def _schedule_resolve(self) -> None:
        if self._resolving is None or self._resolving.done():
            self._resolving = self.hass.async_create_background_task(self._resolve(), f"{self.entity_id} resolve")

    async def _resolve(self) -> None:
        src = await resolve_source(self.coordinator.session, self._cam, self.coordinator.web_url)
        if src != self._src:
            _LOGGER.debug("%s: camera source %s -> %s", self.entity_id, self._src, src)
            self._src = src
            self.async_write_ha_state()  # HA refreshes stream providers when STREAM support changes

    # --------------------------------------------------------- media
    async def stream_source(self) -> str | None:
        src = self._src
        if src.kind != "rtsp" or not src.stream:
            return None
        if not await rtsp_ok(src.stream):
            self._schedule_resolve()  # RTSP turned off or service restarting: fall back
            return None
        return src.stream

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        if not self._src.snapshot:
            return None  # RTSP: use_stream_for_stills
        return await _fetch(self.coordinator.session, self._src.snapshot)

    async def handle_async_mjpeg_stream(self, request: web.Request) -> web.StreamResponse | None:
        if self._src.kind == "mjpeg" and self._src.stream:
            stream = self.coordinator.session.get(
                self._src.stream, timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30)
            )
            return await async_aiohttp_proxy_web(self.hass, request, stream)
        return await super().handle_async_mjpeg_stream(request)


class StreamSourceCamera(_PrinterCamera):
    """Native camera whose live view and stills are served by HA's go2rtc."""

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, c: MoonrakerCoordinator, name: str, source: str, uid: str) -> None:
        super().__init__(c, name, uid)
        self._source = source
        self._attr_extra_state_attributes = {"stream_source": source.split("#", 1)[0], "service": source.split(":", 1)[0]}

    @property
    def use_stream_for_stills(self) -> bool:
        return True  # must be a property: Camera has no _attr_ counterpart for it

    async def stream_source(self) -> str | None:
        return self._source

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        return None  # use_stream_for_stills -> go2rtc
