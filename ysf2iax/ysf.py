"""Parse and construct YSF reflector datagrams with DN voice parameters.

The wire format is cross-checked against MMDVMHost's YSFNetwork and
YSFFICH implementations and DSDcc's YSF VD2 receive path. The FEC routines
below derive their tables from the wire code rather than embedding tables
from those projects.
"""

from binascii import crc_hqx
from dataclasses import dataclass
from itertools import combinations, repeat

_SYNC = bytes.fromhex("d4 71 c9 63 4d")
_VD2 = 2
_HEADER = 0
_COMMUNICATIONS = 1
_TERMINATOR = 2

# The FICH interleaves 100 dibits in a 20-by-5 matrix. Each VCH interleaves
# 104 individual bits in a 4-by-26 matrix and uses the same whitening mask.
_FICH_OFFSETS = tuple(2 * (row + 20 * column) for row in range(20) for column in range(5))
_FULL_RATE_DATA_OFFSETS = tuple(
    2 * (row + 20 * column) for row in range(20) for column in range(9)
)
_VCH_OFFSETS = tuple(row + 4 * column for row in range(4) for column in range(26))
_WHITENING = bytes.fromhex("93 d7 51 21 9c 2f 6c d0 ef 0f f8 3d f1 73 20 94 ed 1e 7c d8")
_GROUP_DESTINATION = b"**********"
_NO_CALLSIGN = b"          "


@dataclass(frozen=True, slots=True)
class Poll:
    callsign: str


@dataclass(frozen=True, slots=True)
class Unlink:
    callsign: str


@dataclass(frozen=True, slots=True)
class VoiceFrame:
    tag: str
    source: str
    destination: str
    sequence: int
    end: bool
    start: bool
    data_type: int | None
    ambe: tuple[bytes, ...]


def _read_bit(data: bytes, position: int) -> int:
    return (data[position // 8] >> (7 - position % 8)) & 1


def _conv_output(register: int) -> int:
    # The low bit is the newest input. The two polynomials yield a dibit.
    first = (register & 0b11001).bit_count() & 1
    second = (register & 0b10111).bit_count() & 1
    return (first << 1) | second


_BRANCH_COSTS = tuple(
    tuple((observed ^ _conv_output(register)).bit_count() for register in range(32))
    for observed in range(4)
)


def _decode_fich_convolution(data: bytes) -> bytes:
    # The encoder starts at zero and sends four zero bits to end at zero.
    current_costs = [0] + [201] * 15
    paths = []
    for offset in _FICH_OFFSETS:
        received = (_read_bit(data, offset) << 1) | _read_bit(data, offset + 1)
        branch_costs = _BRANCH_COSTS[received]
        next_costs = [0] * 16
        predecessors = 0
        for state in range(16):
            prior = state >> 1
            low_cost = current_costs[prior] + branch_costs[state]
            high_cost = current_costs[prior + 8] + branch_costs[state + 16]
            if high_cost < low_cost:
                next_costs[state] = high_cost
                predecessors |= 1 << state
            else:
                next_costs[state] = low_cost
        paths.append(predecessors)
        current_costs = next_costs

    state = 0
    codewords = bytearray(12)
    for index in range(99, -1, -1):
        if index < 96 and state & 1:
            codewords[index // 8] |= 0x80 >> (index % 8)
        older_bit = (paths[index] >> state) & 1
        state = (state >> 1) | (older_bit << 3)
    return bytes(codewords)


def _golay_syndrome(word: int) -> int:
    # The low bit extends Golay(23,12) to Golay(24,12) with even parity.
    remainder = word >> 1
    for shift in range(11, -1, -1):
        if remainder & (1 << (11 + shift)):
            remainder ^= 0xC75 << shift
    return (remainder << 1) | (word.bit_count() & 1)


def _golay_corrections() -> dict[int, int]:
    corrections = {0: 0}
    for weight in range(1, 4):
        for positions in combinations(range(24), weight):
            mask = sum(1 << bit for bit in positions)
            corrections[_golay_syndrome(mask)] = mask
    return corrections


_GOLAY_CORRECTIONS = _golay_corrections()


def _parse_fich(data: bytes) -> tuple[int, int] | None:
    codewords = _decode_fich_convolution(data)
    packed = 0
    for offset in range(0, 12, 3):
        word = int.from_bytes(codewords[offset : offset + 3], "big")
        correction = _GOLAY_CORRECTIONS.get(_golay_syndrome(word))
        if correction is None:
            return None
        packed = (packed << 12) | ((word ^ correction) >> 12)

    fich = packed.to_bytes(6, "big")
    crc = crc_hqx(fich[:4], 0) ^ 0xFFFF
    if crc != int.from_bytes(fich[4:], "big"):
        return None
    return fich[0] >> 6, fich[2] & 0x03


def _extract_ambe(block: bytes) -> bytes:
    bits = [
        _read_bit(block, offset) ^ _read_bit(_WHITENING, index)
        for index, offset in enumerate(_VCH_OFFSETS)
    ]
    # The first 27 parameters are each transmitted three times, followed by
    # 22 uncoded parameters and a padding bit. Use the majority of each triplet.
    protected = [int(sum(bits[index : index + 3]) >= 2) for index in range(0, 81, 3)]
    return bytes(protected + bits[81:103])


def _callsign(data: bytes) -> str | None:
    if any(byte < 32 or byte > 126 for byte in data):
        return None
    return data.decode("ascii").strip()


def parse_packet(data: bytes) -> Poll | Unlink | VoiceFrame | None:
    """Return the parsed message or None for malformed or unhandled datagrams.

    The AMBE bits are stored as 49 individual bytes per 20 ms frame in the
    order expected by mbe_processAmbe2450Data. An outer EOT remains usable to
    close an existing owned stream when the FICH fails validation.
    """
    magic = data[:4]
    if magic in (b"YSFP", b"YSFU") and len(data) == 14:
        callsign = _callsign(data[4:14])
        if callsign:
            return Poll(callsign) if magic == b"YSFP" else Unlink(callsign)
        return None

    if magic != b"YSFD" or len(data) != 155 or data[35:40] != _SYNC:
        return None

    tag = _callsign(data[4:14])
    source = _callsign(data[14:24])
    destination = _callsign(data[24:34])
    if not tag or source is None or destination is None:
        return None

    sequence = data[34] >> 1
    end = bool(data[34] & 1)
    fich = _parse_fich(data[40:65])
    if fich is None:
        if end:
            return VoiceFrame(tag, source, destination, sequence, True, False, None, ())
        return None

    frame_type, data_type = fich
    end = end or frame_type == _TERMINATOR
    ambe = ()
    if frame_type == _COMMUNICATIONS and data_type == _VD2:
        # A voice/data section has five data bytes followed by 13 voice bytes.
        ambe = tuple(_extract_ambe(data[offset : offset + 13]) for offset in range(70, 155, 18))
    return VoiceFrame(tag, source, destination, sequence, end, frame_type == _HEADER, data_type, ambe)


def _write_bit(data: bytearray, position: int, bit: int) -> None:
    data[position // 8] |= bit << (7 - position % 8)


def _encode_convolution(data: bytes, offsets: tuple[int, ...]) -> bytes:
    """Encode the payload with four zero tail bits, interleaving its dibits."""
    interleaved = bytearray(len(offsets) // 4)
    terminated = data + b"\x00"
    register = 0
    for index, offset in enumerate(offsets):
        register = ((register << 1) | _read_bit(terminated, index)) & 0x1F
        dibit = _conv_output(register)
        _write_bit(interleaved, offset, dibit >> 1)
        _write_bit(interleaved, offset + 1, dibit & 1)
    return bytes(interleaved)


def _append_crc(data: bytes) -> bytes:
    return data + (crc_hqx(data, 0) ^ 0xFFFF).to_bytes(2, "big")


def _encode_fich(frame_type: int, fn: int, dg_id: int) -> bytes:
    # CS=2 (callsign present), CM=0 (group), FT=6 (seven entries), DT=VD2.
    fields = bytes([(frame_type << 6) | 0x20, (fn << 3) | 6, _VD2, dg_id])
    message = int.from_bytes(_append_crc(fields), "big")
    codewords = bytearray()
    for shift in (36, 24, 12, 0):
        word = ((message >> shift) & 0xFFF) << 12
        word |= _golay_syndrome(word) & 0xFFE
        word |= word.bit_count() & 1
        codewords.extend(word.to_bytes(3, "big"))
    return _encode_convolution(bytes(codewords), _FICH_OFFSETS)


def _encode_data_channel(data: bytes, offsets: tuple[int, ...]) -> bytes:
    whitened = bytes(value ^ mask for value, mask in zip(data, _WHITENING))
    return _encode_convolution(_append_crc(whitened), offsets)


def _encode_ambe(ambe: bytes) -> bytes:
    bits = [bit for value in ambe[:27] for bit in repeat(value, 3)]
    bits.extend(ambe[27:])
    bits.append(0)

    block = bytearray(13)
    for index, offset in enumerate(_VCH_OFFSETS):
        _write_bit(block, offset, bits[index] ^ _read_bit(_WHITENING, index))
    return bytes(block)


def _padded_callsign(value: str) -> bytes:
    value = value.strip()
    if not 1 <= len(value) <= 10 or not value.isascii() or not value.isprintable():
        raise ValueError("YSF callsign must contain 1 to 10 printable ASCII characters")
    return value.encode("ascii").ljust(10)


class YsfTransmission:
    """Construct one downlink group transmission for a YSF hotspot."""

    def __init__(self, callsign: str, dg_id: int = 0, *, tag: str | None = None):
        if type(dg_id) is not int or not 0 <= dg_id <= 99:
            raise ValueError("YSF DG-ID must be an integer from 0 to 99")

        call = _padded_callsign(callsign)
        gateway = call if tag is None else _padded_callsign(tag)
        self._prefix = b"YSFD" + gateway + call + b"ALL       "
        self._dg_id = dg_id
        self._next_packet: int | None = 0

        csd1 = _encode_data_channel(_GROUP_DESTINATION + call, _FULL_RATE_DATA_OFFSETS)
        csd2 = _encode_data_channel(call + call, _FULL_RATE_DATA_OFFSETS)
        self._boundary_payload = b"".join(
            csd1[offset : offset + 9] + csd2[offset : offset + 9] for offset in range(0, 45, 9)
        )

        # Each communication frame carries one CSD field. There is no extra
        # radio-specific information to send in the last three fields.
        self._dch = tuple(
            _encode_data_channel(data, _FICH_OFFSETS)
            for data in (_GROUP_DESTINATION, call, call, call, _NO_CALLSIGN, _NO_CALLSIGN, bytes(10))
        )

    def _packet(self, packet_number: int, frame_type: int, fn: int, payload: bytes) -> bytes:
        control = ((packet_number & 0x7F) << 1) | int(frame_type == _TERMINATOR)
        fich = _encode_fich(frame_type, fn, self._dg_id)
        return self._prefix + bytes([control]) + _SYNC + fich + payload

    def header(self) -> bytes:
        if self._next_packet != 0:
            raise ValueError("YSF header can only be sent once per transmission")
        self._next_packet = 1
        return self._packet(0, _HEADER, 0, self._boundary_payload)

    def voice(self, ambe: tuple[bytes, ...]) -> bytes:
        packet_number = self._next_packet
        if not packet_number:
            raise ValueError("YSF voice requires an active transmission")
        if len(ambe) != 5 or any(len(frame) != 49 or any(bit > 1 for bit in frame) for frame in ambe):
            raise ValueError("YSF voice requires five unpacked 49-bit AMBE frames")

        fn = (packet_number - 1) % len(self._dch)
        dch = self._dch[fn]
        payload = b"".join(
            dch[index * 5 : (index + 1) * 5] + _encode_ambe(frame)
            for index, frame in enumerate(ambe)
        )
        self._next_packet = packet_number + 1
        return self._packet(packet_number, _COMMUNICATIONS, fn, payload)

    def terminator(self) -> bytes:
        packet_number = self._next_packet
        if not packet_number:
            raise ValueError("YSF terminator requires an active transmission")
        self._next_packet = None
        return self._packet(packet_number, _TERMINATOR, 0, self._boundary_payload)
