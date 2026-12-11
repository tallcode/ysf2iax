import asyncio
from collections import deque
from dataclasses import dataclass, field
import logging
from time import monotonic

from .config import YsfConfig
from .iaxrpt import IaxRptClient
from .vocoder import MbeDecoder, MbeEncoder
from .ysf import Poll, Unlink, VoiceFrame, YsfTransmission, parse_packet


LOG = logging.getLogger(__name__)
Address = tuple[str, int] | tuple[str, int, int, int]
PEER_TIMEOUT = 60.0
MAX_PEERS = 256
REFLECTOR_POLL = b"YSFPREFLECTOR "
VD_MODE_2 = 2
FRAME_SECONDS = 0.020
FRAMES_PER_PACKET = 5
PACKET_SECONDS = FRAMES_PER_PACKET * FRAME_SECONDS
SILENCE = bytes(320)
MAX_QUEUED_FRAMES = 25
MAX_DOWNLINKS = 2


@dataclass
class Peer:
    callsign: str
    last_poll: float
    last_uplink: float | None = None


@dataclass
class Transmission:
    peer: Address
    tag: str
    source: str
    last_sequence: int
    started_at: float
    last_packet_at: float
    audio: deque[bytes] = field(default_factory=deque)
    next_frame_at: float | None = None
    release_at: float | None = None
    ended: bool = False


@dataclass
class Downlink:
    started_at: float
    last_audio_at: float
    audio: deque[bytes] = field(default_factory=deque)
    receivers: dict[Address, Peer] = field(default_factory=dict)
    muted: set[Address] = field(default_factory=set)
    stream: YsfTransmission | None = None
    next_packet_at: float = 0.0
    ended: bool = False


class YsfGateway(asyncio.DatagramProtocol):
    def __init__(
        self,
        config: YsfConfig,
        iax: IaxRptClient,
        decoder: MbeDecoder,
        encoder: MbeEncoder | None = None,
        *,
        callsign: str = "N0CALL",
    ):
        self.config = config
        self.iax = iax
        self.decoder = decoder
        self.encoder = encoder
        self.callsign = callsign
        self.downlink_tag = f"{callsign[:8]}-I" if encoder is not None else None
        self.peers: dict[Address, Peer] = {}
        self.active: Transmission | None = None
        self._downlinks: deque[Downlink] = deque()
        self._hub_input: Downlink | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._playout_ready = asyncio.Event()

    def connection_made(self, transport):
        self._transport = transport

    def connection_lost(self, exc):
        self._transport = None
        self.shutdown()

    def error_received(self, exc):
        LOG.warning("YSF UDP 错误：%s", exc)

    def datagram_received(self, data: bytes, addr: Address):
        now = monotonic()
        peer = self.peers.get(addr)
        if peer is not None and now - peer.last_poll >= PEER_TIMEOUT:
            self._remove_peer(addr, "YSF 保活超时")
            peer = None

        if data.startswith(b"YSFD") and peer is None:
            return
        packet = parse_packet(data)
        if isinstance(packet, Poll):
            self._poll(addr, peer, packet.callsign, now)
        elif isinstance(packet, Unlink) and peer is not None and peer.callsign == packet.callsign:
            self._remove_peer(addr, "YSF 端点断开")
        elif isinstance(packet, VoiceFrame) and peer is not None:
            if packet.tag == self.downlink_tag:
                return
            if packet.end:
                peer.last_uplink = None
            elif packet.start or packet.ambe:
                peer.last_uplink = now
                if self._downlinks and addr in self._downlinks[0].receivers:
                    self._downlinks[0].muted.add(addr)
            self._voice(addr, packet, now)

    def _poll(self, addr: Address, peer: Peer | None, callsign: str, now: float):
        if peer is not None and peer.callsign != callsign:
            self._remove_peer(addr, "YSF 端点呼号变化")
            peer = None
        if peer is None:
            for address, existing in list(self.peers.items()):
                if now - existing.last_poll >= PEER_TIMEOUT:
                    self._remove_peer(address, "YSF 保活超时")
            if len(self.peers) >= MAX_PEERS:
                return
            LOG.info("YSF 热点 %s 已连接（%s:%s）", callsign, addr[0], addr[1])
            self.peers[addr] = Peer(callsign, now)
        else:
            peer.last_poll = now
        if self._transport is not None:
            self._transport.sendto(REFLECTOR_POLL, addr)

    def _remove_peer(self, addr: Address, reason: str):
        self.peers.pop(addr, None)
        if self.active is not None and self.active.peer == addr:
            self.release(reason)

    def _voice(self, addr: Address, frame: VoiceFrame, now: float):
        tx = self.active
        if frame.start:
            if frame.end or frame.data_type != VD_MODE_2:
                return
            if tx is not None or self._downlinks or not self.iax.connected or self.iax.remote_busy:
                LOG.debug("YSF 忙时拒绝本次发射（%s %s）", frame.tag, frame.source)
                return
            self.decoder.reset()
            self.active = Transmission(addr, frame.tag, frame.source, frame.sequence, now, now)
            self._playout_ready.set()
            return

        if tx is None or tx.ended or (addr, frame.tag, frame.source) != (tx.peer, tx.tag, tx.source):
            return
        if not frame.ambe and not frame.end:
            return

        distance = (frame.sequence - tx.last_sequence) % 128
        if not 0 < distance < 64:
            return
        tx.last_sequence = frame.sequence
        tx.last_packet_at = now
        if frame.ambe and len(tx.audio) + len(frame.ambe) <= MAX_QUEUED_FRAMES:
            try:
                pcm = [self.decoder.decode(bits) for bits in frame.ambe]
            except (ValueError, RuntimeError):
                LOG.exception("YSF 语音解码失败")
                self.release("声码器错误")
                return
            if tx.next_frame_at is None:
                if not self.iax.key():
                    self.release("IAXRpt 链路忙或暂不可用")
                    return
                tx.next_frame_at = now + self.config.ptt_lead
                LOG.info("开始转发 %s（经过 %s）", tx.source, tx.tag)
            tx.audio.extend(pcm)

        if frame.end:
            tx.ended = True
            if tx.next_frame_at is None:
                self.release("YSF 发射结束")

    def release(self, reason: str):
        tx, self.active = self.active, None
        if tx is not None and tx.next_frame_at is not None:
            self.iax.unkey()
            LOG.info("停止转发 %s（%s）", tx.source, reason)

    def hub_ptt(self, keyed: bool):
        """Receive the Hub's PTT state on the IAXRpt event loop."""
        if keyed:
            self.release("Hub 正在发话")
            if (
                self.encoder is not None
                and self._hub_input is None
                and len(self._downlinks) < MAX_DOWNLINKS
            ):
                now = monotonic()
                self._hub_input = Downlink(now, now)
                self._downlinks.append(self._hub_input)
                self._playout_ready.set()
            return

        downlink, self._hub_input = self._hub_input, None
        if downlink is not None:
            if downlink.stream is None and not downlink.audio:
                self._downlinks.remove(downlink)
                return
            downlink.ended = True
            # Finish the encoder's analysis window before the YSF terminator.
            downlink.audio.append(SILENCE)

    def hub_audio(self, pcm: bytes):
        downlink = self._hub_input
        if downlink is not None and len(pcm) == len(SILENCE):
            downlink.last_audio_at = monotonic()
            if len(downlink.audio) < MAX_QUEUED_FRAMES:
                downlink.audio.append(pcm)

    def _send_to_receivers(self, downlink: Downlink, packet: bytes, now: float, *, terminator: bool = False):
        transport = self._transport
        if transport is None:
            return
        for addr, peer in downlink.receivers.items():
            if (
                self.peers.get(addr) is peer
                and now - peer.last_poll < PEER_TIMEOUT
                and (terminator or addr not in downlink.muted)
            ):
                transport.sendto(packet, addr)

    def _end_downlink(self, now: float, reason: str):
        downlink = self._downlinks.popleft()
        if self._hub_input is downlink:
            self._hub_input = None
        if downlink.stream is not None:
            self._send_to_receivers(downlink, downlink.stream.terminator(), now, terminator=True)
            LOG.info("停止 Hub → YSF 回传（%s）", reason)

    def _play_downlink(self, now: float):
        encoder = self.encoder
        if encoder is None or not self._downlinks:
            return
        if not self.iax.connected:
            while self._downlinks:
                self._end_downlink(now, "IAXRpt 链路中断")
            return
        downlink = self._downlinks[0]
        if now - downlink.started_at >= self.config.max_tx:
            self._end_downlink(now, "达到最大发射时长")
            return
        if not downlink.ended and now - downlink.last_audio_at >= self.config.rx_timeout:
            self._end_downlink(now, "未收到 Hub 后续语音")
            return

        if downlink.stream is None:
            if not downlink.audio:
                if downlink.ended:
                    self._end_downlink(now, "Hub 松键")
                return
            # A hotspot joins a downlink only at its header, and only if it is idle.
            downlink.receivers = {
                addr: peer for addr, peer in self.peers.items()
                if now - peer.last_poll < PEER_TIMEOUT
                and (peer.last_uplink is None or now - peer.last_uplink >= self.config.rx_timeout)
            }
            if not downlink.receivers:
                self._end_downlink(now, "没有空闲的 YSF 热点")
                return
            encoder.reset()
            downlink.stream = YsfTransmission(self.callsign, self.config.dg_id, tag=self.downlink_tag)
            self._send_to_receivers(downlink, downlink.stream.header(), now)
            downlink.next_packet_at = now + PACKET_SECONDS
            LOG.info("开始 Hub → YSF 回传（%d 个热点）", len(downlink.receivers))
            return

        if now < downlink.next_packet_at:
            return
        if downlink.ended and not downlink.audio:
            self._end_downlink(now, "Hub 松键")
            return

        try:
            ambe = tuple(
                encoder.encode(downlink.audio.popleft() if downlink.audio else SILENCE)
                for _ in range(FRAMES_PER_PACKET)
            )
            packet = downlink.stream.voice(ambe)
        except (ValueError, RuntimeError):
            LOG.exception("Hub → YSF 语音编码失败")
            self._end_downlink(now, "声码器错误")
            return
        self._send_to_receivers(downlink, packet, now)
        downlink.next_packet_at += PACKET_SECONDS
        if downlink.next_packet_at <= now:
            downlink.next_packet_at = now + PACKET_SECONDS

    def shutdown(self):
        self.release("服务退出")
        now = monotonic()
        while self._downlinks:
            self._end_downlink(now, "服务退出")

    def _play_frame(self, now: float):
        tx = self.active
        if tx is None:
            return
        if not self.iax.connected or self.iax.remote_busy:
            self.release("Hub 正忙或 IAXRpt 链路中断")
            return
        if now - tx.started_at >= self.config.max_tx:
            self.release("达到最大发射时长")
            return
        if not tx.ended and now - tx.last_packet_at >= self.config.rx_timeout:
            self.release("未收到 YSF 后续数据")
            return
        if tx.next_frame_at is None or now < tx.next_frame_at:
            return

        if tx.ended and not tx.audio:
            if tx.release_at is None:
                tx.release_at = now + self.config.ptt_tail
            if now >= tx.release_at:
                self.release("YSF 发射结束")
                return

        pcm = tx.audio.popleft() if tx.audio else SILENCE
        if not self.iax.send_pcm(pcm):
            self.release("IAXRpt 无法发送语音")
            return
        tx.next_frame_at += FRAME_SECONDS
        if tx.next_frame_at <= now:
            tx.next_frame_at = now + FRAME_SECONDS

    async def play(self):
        while True:
            if self.active is None and not self._downlinks:
                self._playout_ready.clear()
                await self._playout_ready.wait()
            now = monotonic()
            self._play_frame(now)
            self._play_downlink(now)
            await asyncio.sleep(FRAME_SECONDS / 4)
