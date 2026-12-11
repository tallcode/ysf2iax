import asyncio
import os
import socket
import struct
import unittest
from unittest.mock import patch

import iax2

from test_ysf import COMMUNICATIONS, HEADER, TERMINATOR, make_packet
from ysf2iax.config import YsfConfig
from ysf2iax.gateway import REFLECTOR_POLL, SILENCE, YsfGateway
from ysf2iax.iaxrpt import IaxRptClient
from ysf2iax.vocoder import MbeDecoder, MbeEncoder
from ysf2iax.ysf import VoiceFrame, parse_packet


KEY = iax2.ControlType.RADIO_KEY
UNKEY = iax2.ControlType.RADIO_UNKEY


class TestDecoder:
    def reset(self):
        pass

    def decode(self, bits):
        return b"\x00\x18" * 160


class TestEncoder:
    def reset(self):
        pass

    def encode(self, pcm):
        return bytes([pcm != SILENCE]) * 49


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.hub = await self.enterAsyncContext(iax2.Endpoint(
            "127.0.0.1", 0, users={"client": iax2.Credentials(secret="test-only-secret")}
        ))
        self.iax = IaxRptClient(
            "127.0.0.1", self.hub.port, "1999", "client", "test-only-secret", "N0CALL",
            on_remote_ptt=lambda keyed: self.gateway.hub_ptt(keyed),
            on_remote_audio=lambda pcm: self.gateway.hub_audio(pcm),
        )
        library = os.environ.get("YSF2IAX_TEST_MBELIB")
        decoder = MbeDecoder(library) if library else TestDecoder()
        encoder_library = os.environ.get("YSF2IAX_TEST_ENCODER")
        encoder = MbeEncoder(encoder_library) if encoder_library else TestEncoder()
        config = YsfConfig(rx_timeout=0.35, ptt_lead=0.02, ptt_tail=0, bidirectional=True, dg_id=17)
        self.gateway = YsfGateway(config, self.iax, decoder, encoder, callsign="N0HUB")
        self.start_task(self.iax.run())
        self.hub_call = await self.hub.accept_call(timeout=2)
        self.assertIsNotNone(self.hub_call)
        self.assertEqual(self.hub_call.info.called_number, "1999")
        self.assertEqual(self.hub_call.info.calling_number, "0N0CALL")
        self.assertEqual(self.hub_call.info.calling_name, "0N0CALL")

        self.controls = []
        self.audio = []
        self.ptt_negotiated = False
        self.hub_call.on_event = self.on_call_event
        self.hub_call.on_audio = self.audio.append
        await self.hub_call.answer()
        await self.wait_until(lambda: self.iax.connected and self.ptt_negotiated)

        transport, _ = await self.loop.create_datagram_endpoint(
            lambda: self.gateway, local_addr=("127.0.0.1", 0)
        )
        self.addCleanup(transport.close)
        self.address = transport.get_extra_info("sockname")
        self.start_task(self.gateway.play())

    def start_task(self, coroutine):
        task = asyncio.create_task(coroutine)

        async def cancel():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self.addAsyncCleanup(cancel)

    async def wait_until(self, condition):
        async with asyncio.timeout(2):
            while not condition():
                await asyncio.sleep(0.005)

    def on_call_event(self, event):
        if isinstance(event, iax2.ControlEvent) and event.control in (KEY, UNKEY):
            self.controls.append(event.control)
        elif isinstance(event, iax2.TextEvent) and event.text == "!NEWKEY!":
            self.ptt_negotiated = True

    async def hotspot(self):
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(client.close)
        client.bind(("127.0.0.1", 0))
        client.setblocking(False)
        await self.loop.sock_sendto(client, b"YSFPGATEWAY   ", self.address)
        reply, _ = await asyncio.wait_for(self.loop.sock_recvfrom(client, 64), timeout=2)
        self.assertEqual(reply, REFLECTOR_POLL)
        return client

    async def send(self, client, fich, sequence):
        await self.loop.sock_sendto(client, make_packet(fich, sequence=sequence), self.address)

    async def test_one_hotspot_owns_the_entire_transmission(self):
        first, second = await self.hotspot(), await self.hotspot()
        await self.send(first, HEADER, 127)
        await self.send(first, COMMUNICATIONS, 0)
        await self.wait_until(lambda: self.controls == [KEY])

        await self.send(second, HEADER, 0)
        await self.send(second, COMMUNICATIONS, 1)
        await self.send(second, TERMINATOR, 2)
        await self.send(first, COMMUNICATIONS, 0)  # Duplicate after wrap.
        await self.send(first, TERMINATOR, 1)
        await self.wait_until(lambda: self.controls == [KEY, UNKEY])
        self.assertEqual(len(self.audio), 5)
        self.assertTrue(any(frame.pcm != SILENCE for frame in self.audio))

        await self.send(second, COMMUNICATIONS, 3)  # A rejected burst cannot join late.
        await asyncio.sleep(0.05)
        self.assertEqual(self.controls, [KEY, UNKEY])

        await self.send(second, HEADER, 0)
        await self.send(second, COMMUNICATIONS, 1)
        await self.send(second, TERMINATOR, 2)
        await self.wait_until(lambda: self.controls == [KEY, UNKEY, KEY, UNKEY])
        self.assertEqual(len(self.audio), 10)

    async def test_remote_key_blocks_and_interrupts_local_audio(self):
        hotspot = await self.hotspot()
        self.hub_call.radio_key()
        await self.wait_until(lambda: self.iax.remote_busy)
        await self.send(hotspot, HEADER, 0)
        await self.send(hotspot, COMMUNICATIONS, 1)
        await asyncio.sleep(0.03)
        self.assertIsNone(self.gateway.active)
        self.assertEqual(self.controls, [])

        self.hub_call.radio_unkey()
        await self.wait_until(lambda: not self.iax.remote_busy)
        await self.send(hotspot, HEADER, 0)
        await self.send(hotspot, COMMUNICATIONS, 1)
        await self.wait_until(lambda: self.controls == [KEY])
        self.hub_call.radio_key()
        await self.wait_until(lambda: self.controls == [KEY, UNKEY] and self.gateway.active is None)

        self.hub_call.radio_unkey()
        await self.wait_until(lambda: not self.iax.remote_busy)
        await self.send(hotspot, COMMUNICATIONS, 2)
        await asyncio.sleep(0.05)
        self.assertEqual(self.controls, [KEY, UNKEY])

    async def test_missing_terminator_releases_ptt(self):
        hotspot = await self.hotspot()
        await self.send(hotspot, HEADER, 0)
        await self.send(hotspot, COMMUNICATIONS, 1)
        await self.wait_until(lambda: self.controls == [KEY, UNKEY])
        self.assertIsNone(self.gateway.active)

    async def test_uplink_refreshes_app_rpt_ptt_while_sending_audio(self):
        hotspot = await self.hotspot()
        with patch("ysf2iax.iaxrpt._KEY_REFRESH_SECONDS", 0.04):
            await self.send(hotspot, HEADER, 0)
            await self.send(hotspot, COMMUNICATIONS, 1)
            await self.wait_until(lambda: self.controls.count(KEY) >= 2)
            await self.send(hotspot, TERMINATOR, 2)
            await self.wait_until(lambda: self.controls[-1] == UNKEY)
        self.assertEqual(self.controls.count(UNKEY), 1)

    async def hub_send_audio(self, *, unkey=True):
        quadrature = struct.pack("<4h", 0, 6000, 0, -6000)
        self.hub_call.radio_key()
        for _ in range(6):
            self.hub_call.send_pcm(quadrature * 40)
            await asyncio.sleep(0.02)
        if unkey:
            self.hub_call.radio_unkey()

    async def receive_ysf_burst(self, hotspot):
        packets = []
        frames = []
        async with asyncio.timeout(2):
            while True:
                raw, _ = await self.loop.sock_recvfrom(hotspot, 200)
                frame = parse_packet(raw)
                if not isinstance(frame, VoiceFrame):
                    continue
                packets.append(raw)
                frames.append(frame)
                if frame.end:
                    break
        self.assertTrue(frames[0].start)
        self.assertTrue(frames[-1].end)
        self.assertEqual([frame.sequence for frame in frames], list(range(len(frames))))
        self.assertTrue(any(frame.ambe for frame in frames[1:-1]))
        return packets, frames

    async def test_hub_audio_reaches_multiple_hotspots_without_network_echo(self):
        first, second = await self.hotspot(), await self.hotspot()
        await self.hub_send_audio()
        first_packets, frames = await self.receive_ysf_burst(first)
        second_packets, _ = await self.receive_ysf_burst(second)
        self.assertEqual(first_packets, second_packets)
        self.assertEqual({frame.source for frame in frames}, {"N0HUB"})
        self.assertEqual({frame.tag for frame in frames}, {self.gateway.downlink_tag})
        if os.environ.get("YSF2IAX_TEST_ENCODER") and os.environ.get("YSF2IAX_TEST_MBELIB"):
            decoder = MbeDecoder(os.environ["YSF2IAX_TEST_MBELIB"])
            self.assertTrue(any(decoder.decode(bits) != SILENCE for frame in frames for bits in frame.ambe))

        for packet in first_packets:
            await self.loop.sock_sendto(first, packet, self.address)
        await asyncio.sleep(0.05)
        self.assertEqual(self.controls, [])
        self.assertIsNone(self.gateway.active)

    async def test_downlink_skips_transmitting_hotspot(self):
        tx_hotspot, rx_hotspot = await self.hotspot(), await self.hotspot()
        await self.send(tx_hotspot, HEADER, 0)
        await self.send(tx_hotspot, COMMUNICATIONS, 1)
        await self.wait_until(lambda: self.controls == [KEY])
        await self.hub_send_audio()
        await self.receive_ysf_burst(rx_hotspot)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.loop.sock_recvfrom(tx_hotspot, 200), timeout=0.10)
        self.assertEqual(self.controls, [KEY, UNKEY])

    async def test_missing_hub_unkey_terminates_ysf(self):
        hotspot = await self.hotspot()
        await self.hub_send_audio(unkey=False)
        await self.receive_ysf_burst(hotspot)
        self.assertTrue(self.iax.remote_busy)

    async def test_hub_hangup_ends_the_current_ysf_burst(self):
        hotspot = await self.hotspot()
        await self.hub_send_audio(unkey=False)
        header, _ = await asyncio.wait_for(self.loop.sock_recvfrom(hotspot, 200), timeout=1)
        self.assertTrue(parse_packet(header).start)
        await self.hub_call.hangup()
        await self.wait_until(lambda: not self.iax.connected)
        async with asyncio.timeout(0.20):
            while True:
                packet, _ = await self.loop.sock_recvfrom(hotspot, 200)
                if parse_packet(packet).end:
                    break
