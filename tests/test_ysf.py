import unittest

from ysf2iax.ysf import Poll, Unlink, VoiceFrame, YsfTransmission, parse_packet


# Generated with MMDVMHost's CYSFFICH encoder for FN=3, FT=6 and DG-ID=17.
HEADER = bytes.fromhex("01dd406eff0c22fec7f30a5017d5310303f6ba470e1f88c170")
COMMUNICATIONS = bytes.fromhex("312d408780cfb2feb00d4ba014d1ab4fc3f4246c84df883438")
TERMINATOR = bytes.fromhex("c27d40b2004dc2fdf768466015a3188943f63b0ccddf886c80")
WIDE_VOICE = bytes.fromhex("312e44baafcfb06254f54ba0d4aefd4fc0472e6284de7aa143")

# Generated with DroidStar's generate_vch_vd2 for five distinct AMBE inputs.
VCH_FIXTURES = (
    ("7ff69edfe3b16b83950d4dd301", "1101010101011010101010110101010101111010101010110"),
    ("3bba52130d0bd0383d85c55a99", "1010101010101010101001010101010101010101101010101"),
    ("6ecd25710d0bd121b50d5cc123", "1010110101001010100101010010100101010010101001010"),
    ("2aab52130c5e1cf4e14d4449ab", "1010010010100100101001010010010100100101001011010"),
    ("4ccd36dab6a17ba92c90911c67", "1001001001001011010010010010010010010010010100100"),
)


def make_packet(fich: bytes, *, sequence: int = 127, eot: bool = False) -> bytes:
    address = b"YSFD" + b"GATEWAY".ljust(10) + b"N0CALL".ljust(10) + b"ALL".ljust(10)
    body = b"".join(bytes(5) + bytes.fromhex(vch) for vch, _ in VCH_FIXTURES)
    return address + bytes([sequence * 2 + eot]) + bytes.fromhex("d471c9634d") + fich + body


class YsfPacketTests(unittest.TestCase):
    def test_poll_and_unlink_require_exact_length_and_callsign(self):
        poll = b"YSFP" + b"N0CALL".ljust(10)
        self.assertEqual(parse_packet(poll), Poll("N0CALL"))
        self.assertEqual(parse_packet(b"YSFU" + poll[4:]), Unlink("N0CALL"))
        self.assertIsNone(parse_packet(poll + b" "))
        self.assertIsNone(parse_packet(poll[:-1] + b"\x00"))

    def test_fich_marks_header_and_terminator_without_audio(self):
        expected = VoiceFrame("GATEWAY", "N0CALL", "ALL", 127, False, True, 2, ())
        self.assertEqual(parse_packet(make_packet(HEADER)), expected)
        expected = VoiceFrame("GATEWAY", "N0CALL", "ALL", 127, True, False, 2, ())
        self.assertEqual(parse_packet(make_packet(TERMINATOR)), expected)
        expected = VoiceFrame("GATEWAY", "N0CALL", "ALL", 127, False, False, 3, ())
        self.assertEqual(parse_packet(make_packet(WIDE_VOICE)), expected)

    def test_corrects_fich_and_voice_bits_and_preserves_subframe_order(self):
        packet = bytearray(make_packet(COMMUNICATIONS))
        packet[40] ^= 0x80  # One corrupt FICH bit.
        packet[70] ^= 0x08  # Middle bit of the first protected voice triplet.
        expected = tuple(bytes(map(int, bits)) for _, bits in VCH_FIXTURES)
        frame = VoiceFrame("GATEWAY", "N0CALL", "ALL", 127, False, False, 2, expected)
        self.assertEqual(parse_packet(bytes(packet)), frame)

    def test_corrupt_fich_needs_outer_eot_to_report_end(self):
        corrupt_fich = bytes(25)  # A valid zero Golay message with an invalid FICH CRC.
        self.assertIsNone(parse_packet(make_packet(corrupt_fich)))
        end = VoiceFrame("GATEWAY", "N0CALL", "ALL", 127, True, False, None, ())
        self.assertEqual(parse_packet(make_packet(corrupt_fich, eot=True)), end)
        self.assertIsNone(parse_packet(make_packet(corrupt_fich, eot=True)[:-1]))


class YsfTransmissionTests(unittest.TestCase):
    def test_encodes_callsign_and_voice_for_hotspot(self):
        tx = YsfTransmission("N0CALL", 17, tag="GATEWAY")
        header = tx.header()
        ambe = tuple(bytes(map(int, bits)) for _, bits in VCH_FIXTURES)
        voice = tx.voice(ambe)
        terminator = tx.terminator()

        self.assertEqual(parse_packet(header), VoiceFrame("GATEWAY", "N0CALL", "ALL", 0, False, True, 2, ()))
        self.assertEqual(parse_packet(voice), VoiceFrame("GATEWAY", "N0CALL", "ALL", 1, False, False, 2, ambe))
        self.assertEqual(parse_packet(terminator), VoiceFrame("GATEWAY", "N0CALL", "ALL", 2, True, False, 2, ()))

        # Independently verified by MMDVMHost's FICH and header payload codecs.
        self.assertEqual(header[40:65].hex(), "213d38b2df3121f1f462cf8285a2284bb30639a54fdc286cd7")
        self.assertEqual(
            header[65:].hex(),
            "f3f8ff3c12531183f4c4135f3c18938f33f4b0a5e07fb29226ffbabf15aabfb29907c4baa9a82cd342"
            "511b9c75a9ace40f8251111bc6714f0d3ee8be499f8f314f09b6a53e499ae425bc3604570e1231a4137c"
            "3633c4d59231b8",
        )
        self.assertEqual(terminator[65:], header[65:])
        self.assertEqual(
            tuple(voice[offset : offset + 13].hex() for offset in range(70, 155, 18)),
            tuple(vch for vch, _ in VCH_FIXTURES),
        )

    def test_wraps_network_sequence_and_superframe_independently(self):
        tx = YsfTransmission("N0CALL")
        tx.header()
        voice = [tx.voice((bytes(49),) * 5) for _ in range(129)]
        self.assertEqual([frame[34] >> 1 for frame in voice[-3:]], [127, 0, 1])
        self.assertEqual(voice[127][40:65], voice[1][40:65])  # Both use FN=1.
        self.assertNotEqual(voice[127][40:65], voice[0][40:65])
        self.assertEqual(tx.terminator()[34], 5)  # Sequence 2, EOT asserted.

    def test_rejects_invalid_voice_without_advancing_sequence(self):
        tx = YsfTransmission("N0CALL")
        ambe = (bytes(49),) * 5
        with self.assertRaises(ValueError):
            tx.voice(ambe)
        tx.header()
        with self.assertRaises(ValueError):
            tx.voice(ambe[:4])
        with self.assertRaises(ValueError):
            tx.voice(ambe[:4] + (b"\x02" * 49,))
        self.assertEqual(tx.voice(ambe)[34], 2)
        tx.terminator()
        with self.assertRaises(ValueError):
            tx.voice(ambe)


if __name__ == "__main__":
    unittest.main()
