"""Persistent outbound IAXRpt link to an AllStarLink node."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Callable
from typing import TypeVar

import iax2


_LOG = logging.getLogger(__name__)
_PCM_FRAME_SIZE = 320  # 20 ms of signed 16-bit little-endian, mono 8 kHz PCM.
_FORMATS = (iax2.Format.ULAW, iax2.Format.ALAW, iax2.Format.SLIN)
_EXPLICIT_PTT = "!NEWKEY!"
_KEY_REFRESH_SECONDS = 2.0  # app_rpt's REDUNDANT_TX_TIME.
_REORDER_SECONDS = 0.04
_PREKEY_SECONDS = 0.06
_MAX_PENDING_PACKETS = 12
_MAX_PCM_PACKET_SIZE = _PCM_FRAME_SIZE * 6
_CallbackValue = TypeVar("_CallbackValue")


def _notify(callback: Callable[[_CallbackValue], None], value: _CallbackValue) -> None:
    try:
        callback(value)
    except Exception as exc:
        _LOG.warning("IAXRpt receive callback failed (%s)", type(exc).__name__)


class IaxRptClient:
    """Send and receive keyed audio on the gateway's event loop."""

    def __init__(
        self,
        host: str,
        port: int,
        node: str,
        username: str,
        password: str,
        callsign: str,
        reconnect_seconds: float = 2.0,
        *,
        on_remote_ptt: Callable[[bool], None] | None = None,
        on_remote_audio: Callable[[bytes], None] | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._node = node
        self._username = username
        self._password = password
        self._callsign = callsign
        self._reconnect_seconds = reconnect_seconds
        self._on_remote_ptt = on_remote_ptt
        self._on_remote_audio = on_remote_audio
        self._call: iax2.Call | None = None
        self._receive_audio: _ReceiveAudio | None = None
        self._local_keyed = False
        self._key_refresh_at = 0.0
        self._remote_busy = False
        self._prekey_suppressed_until = 0.0

    @property
    def connected(self) -> bool:
        call = self._call
        return call is not None and call.state is iax2.CallState.ANSWERED and call.format in _FORMATS

    @property
    def remote_busy(self) -> bool:
        return self.connected and self._remote_busy

    def key(self) -> bool:
        call = self._call
        if call is None or not self.connected or self._remote_busy or call.quelched:
            return False
        if self._local_keyed:
            return True
        try:
            call.radio_key()
        except (iax2.IAX2Error, OSError):
            _LOG.warning("Unable to send IAXRpt RADIO_KEY")
            return False
        self._local_keyed = True
        self._key_refresh_at = asyncio.get_running_loop().time() + _KEY_REFRESH_SECONDS
        if self._receive_audio is not None:
            self._receive_audio.stop(flush=False)
        return True

    def send_pcm(self, pcm: bytes) -> bool:
        """Send one 20 ms frame while the link is keyed by this gateway."""
        if len(pcm) != _PCM_FRAME_SIZE:
            raise ValueError(f"IAXRpt expects {_PCM_FRAME_SIZE} PCM bytes per frame")
        call = self._call
        if (
            call is None
            or not self.connected
            or not self._local_keyed
            or self._remote_busy
            or call.quelched
        ):
            return False
        try:
            now = asyncio.get_running_loop().time()
            if now >= self._key_refresh_at:
                call.radio_key()
                self._key_refresh_at = now + _KEY_REFRESH_SECONDS
            call.send_pcm(pcm)
        except (iax2.IAX2Error, OSError):
            _LOG.warning("Unable to send IAXRpt audio")
            self.unkey()
            return False
        return True

    def unkey(self) -> None:
        if not self._local_keyed:
            return
        self._local_keyed = False
        self._prekey_suppressed_until = asyncio.get_running_loop().time() + _PREKEY_SECONDS
        call = self._call
        if call is not None and not call.is_ended:
            try:
                call.radio_unkey()
            except (iax2.IAX2Error, OSError):
                _LOG.warning("Unable to send IAXRpt RADIO_UNKEY")

    def _receive_frame(self, frame: iax2.AudioFrame) -> None:
        if self._receive_audio is None or not self.connected or self._local_keyed:
            return
        now = asyncio.get_running_loop().time()
        # Recently sent audio can return through a peer's audio path. Only keep
        # pre-key audio outside that tail. An explicit remote key takes priority.
        if self._remote_busy or now >= self._prekey_suppressed_until:
            self._receive_audio.push(frame, now)

    def _receive_event(self, event: iax2.CallEvent) -> None:
        if isinstance(event, iax2.HangupEvent):
            self._release_remote(flush=False)
            return
        if isinstance(event, iax2.TextEvent) and event.text == _EXPLICIT_PTT:
            _LOG.debug("IAXRpt peer acknowledged explicit PTT")
        if not self.connected or not isinstance(event, iax2.ControlEvent):
            return
        if event.control == iax2.ControlType.RADIO_KEY and not self._remote_busy:
            self._remote_busy = True
            self.unkey()
            if self._on_remote_ptt is not None:
                _notify(self._on_remote_ptt, True)
            if self._receive_audio is not None:
                self._receive_audio.start()
        elif event.control == iax2.ControlType.RADIO_UNKEY and self._remote_busy:
            self._release_remote(flush=True)

    def _release_remote(self, *, flush: bool) -> None:
        if self._receive_audio is not None:
            self._receive_audio.stop(flush=flush)
        if self._remote_busy:
            self._remote_busy = False
            if self._on_remote_ptt is not None:
                _notify(self._on_remote_ptt, False)

    async def run(self) -> None:
        """Maintain the call until cancellation, then release PTT and close it."""
        # The dependency's packet trace can include authentication fields.
        logging.getLogger("iax2.wire").setLevel(logging.WARNING)
        while True:
            try:
                await self._connect()
            except (iax2.IAX2Error, OSError, TimeoutError) as exc:
                # The peer's error text is arbitrary. Log only the exception type.
                _LOG.warning("IAXRpt connection failed (%s)", type(exc).__name__)
            await asyncio.sleep(self._reconnect_seconds)

    async def _connect(self) -> None:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            self._host, self._port, type=socket.SOCK_DGRAM
        )
        # Asterisk defaults to IPv4, including when the hostname is localhost.
        family, _, _, _, address = next(
            (info for info in addresses if info[0] == socket.AF_INET), addresses[0]
        )
        bind_host = "::" if family == socket.AF_INET6 else "0.0.0.0"
        # app_rpt may use the Caller ID name as the link name when the number
        # starts with 0. Both forms must retain that prefix for explicit PTT.
        client_id = f"0{self._callsign}"
        async with iax2.Endpoint(host=bind_host, port=0, allow_guest=False) as endpoint:
            call = await endpoint.dial(
                address[0],
                self._node,
                port=self._port,
                username=self._username,
                secret=self._password,
                caller_number=client_id,
                caller_name=client_id,
                formats=_FORMATS,
                wait=None,
            )
            self._call = call
            if self._on_remote_audio is not None:
                self._receive_audio = _ReceiveAudio(endpoint.loop, self._on_remote_audio)
            # Install both before ANSWER so control and audio are processed in
            # UDP arrival order, even when the peer starts talking immediately.
            call.on_audio = self._receive_frame
            call.on_event = self._receive_event
            try:
                await call.wait_answered(timeout=10.0)
                if call.format not in _FORMATS:
                    _LOG.warning("IAXRpt peer selected an unsupported codec (%#x)", call.format)
                    return
                # app_rpt can otherwise infer PTT from audio for named IAX clients.
                # !NEWKEY! selects explicit RADIO_KEY/UNKEY in both directions.
                call.send_text(_EXPLICIT_PTT)
                _LOG.info("IAXRpt connected to node %s", self._node)
                # py-iax2 also queues every event delivered to on_event.
                async for _ in call.events():
                    pass
            finally:
                self.unkey()
                self._call = None
                self._release_remote(flush=False)
                self._receive_audio = None
                self._prekey_suppressed_until = 0.0
                call.on_event = None
                call.on_audio = None
                _LOG.info("IAXRpt disconnected from node %s", self._node)


class _ReceiveAudio:
    """Bounded per-call reorder window and 20 ms PCM framing."""

    def __init__(self, loop: asyncio.AbstractEventLoop, callback: Callable[[bytes], None]) -> None:
        self._loop = loop
        self._callback = callback
        self._keyed = False
        self._timer: asyncio.TimerHandle | None = None
        self._pending: dict[int, tuple[float, bytes]] = {}
        self._latest_timestamp: int | None = None
        self._last_delivered: int | None = None
        self._pcm = bytearray()

    def push(self, frame: iax2.AudioFrame, now: float) -> None:
        if frame.format not in _FORMATS or not frame.payload or len(frame.payload) > _MAX_PCM_PACKET_SIZE:
            return
        try:
            pcm = frame.pcm
        except iax2.CodecError:
            return
        if not pcm or len(pcm) > _MAX_PCM_PACKET_SIZE or len(pcm) % 2:
            return

        timestamp = frame.timestamp
        if self._latest_timestamp is not None:
            # py-iax2 unwraps Mini Frames to 32 bits. Extend that timestamp for
            # calls which stay up across the 32-bit millisecond rollover.
            delta = (timestamp - self._latest_timestamp + 0x80000000) % 0x100000000
            timestamp = self._latest_timestamp + delta - 0x80000000
        if self._last_delivered is not None and timestamp <= self._last_delivered:
            return
        if self._latest_timestamp is None or timestamp > self._latest_timestamp:
            self._latest_timestamp = timestamp

        self._pending.setdefault(timestamp, (now, pcm))
        if len(self._pending) > _MAX_PENDING_PACKETS:
            del self._pending[min(self._pending)]
        self._schedule()

    def start(self) -> None:
        cutoff = self._loop.time() - _PREKEY_SECONDS
        self._pending = {ts: entry for ts, entry in self._pending.items() if entry[0] >= cutoff}
        self._keyed = True
        self._schedule()

    def stop(self, *, flush: bool) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if flush and self._keyed:
            self._flush()
            if self._pcm:
                _notify(self._callback, bytes(self._pcm).ljust(_PCM_FRAME_SIZE, b"\0"))
        self._keyed = False
        self._pending.clear()
        self._pcm.clear()

    def _schedule(self) -> None:
        if self._keyed and self._pending and self._timer is None:
            first_arrival = min(arrival for arrival, _ in self._pending.values())
            self._timer = self._loop.call_at(first_arrival + _REORDER_SECONDS, self._flush)

    def _flush(self) -> None:
        self._timer = None
        for timestamp in sorted(self._pending):
            _, pcm = self._pending[timestamp]
            self._last_delivered = timestamp
            self._pcm.extend(pcm)
        self._pending.clear()
        while len(self._pcm) >= _PCM_FRAME_SIZE:
            pcm = bytes(self._pcm[:_PCM_FRAME_SIZE])
            del self._pcm[:_PCM_FRAME_SIZE]
            _notify(self._callback, pcm)
