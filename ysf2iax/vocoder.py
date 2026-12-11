"""Convert 20 ms AMBE+2 half-rate speech and PCM frames with native libraries."""

from __future__ import annotations

import ctypes
from ctypes.util import find_library
import struct
import sys
from weakref import finalize


# This layout matches mbe_parms in upstream mbelib 1.3.0's mbelib.h.
class _MbeParameters(ctypes.Structure):
    _fields_ = [
        ("w0", ctypes.c_float),
        ("L", ctypes.c_int),
        ("K", ctypes.c_int),
        ("Vl", ctypes.c_int * 57),
        ("Ml", ctypes.c_float * 57),
        ("log2Ml", ctypes.c_float * 57),
        ("PHIl", ctypes.c_float * 57),
        ("PSIl", ctypes.c_float * 57),
        ("gamma", ctypes.c_float),
        ("un", ctypes.c_int),
        ("repeat", ctypes.c_int),
    ]


_AMBE_BITS = 49
_PCM_SAMPLES = 160
_PCM = struct.Struct(f"<{_PCM_SAMPLES}h")
_UNVOICED_QUALITY = 3  # Upstream mbelib's default synthesis quality.
_ENCODER_VERSION = b"2.6.15"


def _load_library(
    library: str | None, *, name: str, major: int, description: str, setting: str
) -> ctypes.CDLL:
    if library:
        try:
            return ctypes.CDLL(library)
        except OSError as exc:
            raise RuntimeError(f"Cannot load {description} from {library!r}: {exc}") from exc

    if sys.platform == "darwin":
        default_names = (f"lib{name}.{major}.dylib", f"lib{name}.dylib")
    else:
        default_names = (f"lib{name}.so.{major}", f"lib{name}.so")
    for candidate in (find_library(name), *default_names):
        if candidate:
            try:
                return ctypes.CDLL(candidate)
            except OSError:
                continue
    raise RuntimeError(
        f"Cannot locate {description}. Install its shared library "
        f"and configure the full path as {setting}."
    )


class MbeDecoder:
    """Keep vocoder history for one stream and reset it between transmissions."""

    def __init__(self, library: str | None = None) -> None:
        native = _load_library(
            library, name="mbe", major=1, description="mbelib 1.3.0", setting="vocoder.library"
        )
        if hasattr(native, "mbe_versionString"):
            raise RuntimeError(
                "The decoder requires original mbelib 1.3.0. "
                "Set vocoder.library to libmbe and vocoder.encoder_library to libmbe-neo."
            )
        try:
            self._initialize = native.mbe_initMbeParms
            self._decode = native.mbe_processAmbe2450Data
        except AttributeError as exc:
            raise RuntimeError(
                "The loaded library lacks mbelib's AMBE 2450 decoder API. "
                "Set vocoder.library to a shared library built from upstream mbelib 1.3.0."
            ) from exc

        state = ctypes.POINTER(_MbeParameters)
        self._initialize.argtypes = (state, state, state)
        self._initialize.restype = None
        self._decode.argtypes = (
            ctypes.POINTER(ctypes.c_short),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_char),
            ctypes.POINTER(ctypes.c_char),
            state,
            state,
            state,
            ctypes.c_int,
        )
        self._decode.restype = None
        self.reset()

    def reset(self) -> None:
        """Discard synthesis history from the previous transmission."""
        self._current = _MbeParameters()
        self._previous = _MbeParameters()
        self._enhanced = _MbeParameters()
        self._initialize(self._current, self._previous, self._enhanced)

    def decode(self, bits: bytes) -> bytes:
        """Turn 49 unpacked bits in mbelib order into 20 ms of 8 kHz PCM16LE."""
        if len(bits) != _AMBE_BITS or any(bit not in (0, 1) for bit in bits):
            raise ValueError("An AMBE 2450 frame must contain 49 bytes with values 0 or 1")

        ambe = (ctypes.c_char * _AMBE_BITS).from_buffer_copy(bits)
        pcm = (ctypes.c_short * _PCM_SAMPLES)()
        # Channel decoding has already removed FEC bits. mbelib uses these counts as inputs.
        errors = ctypes.c_int()
        total_errors = ctypes.c_int()
        error_text = ctypes.create_string_buffer(64)
        self._decode(
            pcm,
            ctypes.byref(errors),
            ctypes.byref(total_errors),
            error_text,
            ambe,
            self._current,
            self._previous,
            self._enhanced,
            _UNVOICED_QUALITY,
        )
        return _PCM.pack(*pcm)


class _NeoMbeParameters(ctypes.Structure):
    # Prediction state allocated by the caller using mbelib-neo 2.6.15's public header.
    _fields_ = [
        ("w0", ctypes.c_float),
        ("L", ctypes.c_int),
        ("K", ctypes.c_int),
        ("Vl", ctypes.c_int * 57),
        ("Ml", ctypes.c_float * 57),
        ("log2Ml", ctypes.c_float * 57),
        ("PHIl", ctypes.c_float * 57),
        ("PSIl", ctypes.c_float * 57),
        ("gamma", ctypes.c_float),
        ("tonePhase", ctypes.c_uint32),
        ("swn", ctypes.c_int),
        ("localEnergy", ctypes.c_float),
        ("amplitudeThreshold", ctypes.c_int),
        ("errorRate", ctypes.c_float),
        ("errorCountTotal", ctypes.c_int),
        ("errorCount4", ctypes.c_int),
        ("repeatCount", ctypes.c_int),
        ("mutingThreshold", ctypes.c_float),
        ("previousUw", ctypes.c_float * 256),
        ("noiseSeed", ctypes.c_float),
        ("noiseOverlap", ctypes.c_float * 96),
    ]


class MbeEncoder:
    """Encode one PCM stream as AMBE+2 2450 parameter bits for YSF V/D Type 2."""

    def __init__(self, library: str | None = None) -> None:
        description = f"mbelib-neo {_ENCODER_VERSION.decode('ascii')}"
        setting = "vocoder.encoder_library"
        native = _load_library(
            library, name="mbe-neo", major=2, description=description, setting=setting
        )
        # Exact version protects the caller-allocated prediction state from an ABI mismatch.
        try:
            version = native.mbe_versionString
            version.argtypes = ()
            version.restype = ctypes.c_char_p
            if version() != _ENCODER_VERSION:
                raise RuntimeError(f"The encoder requires {description}. Check {setting}.")
            allocate = native.mbe_ambe2450EncoderAlloc
            release = native.mbe_ambe2450EncoderFree
            self._reset = native.mbe_ambe2450EncoderReset
            self._initialize = native.mbe_initMbeParms
            self._advance = native.mbe_moveMbeParms
            self._encode = native.mbe_encodeAmbe2450ParmsShort
        except AttributeError as exc:
            raise RuntimeError(
                f"The loaded library lacks the {description} AMBE 2450 encoder API. Check {setting}."
            ) from exc

        allocate.argtypes = ()
        allocate.restype = ctypes.c_void_p
        release.argtypes = (ctypes.c_void_p,)
        release.restype = None
        self._reset.argtypes = (ctypes.c_void_p,)
        self._reset.restype = None
        state = ctypes.POINTER(_NeoMbeParameters)
        self._initialize.argtypes = (state, state, state)
        self._initialize.restype = None
        self._advance.argtypes = (state, state)
        self._advance.restype = None
        self._encode.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_short),
            ctypes.POINTER(ctypes.c_char),
            state,
            state,
        )
        self._encode.restype = ctypes.c_int

        self._context = allocate()
        if not self._context:
            raise RuntimeError(f"Could not allocate the {description} encoder context")
        finalize(self, release, self._context)
        self.reset()

    def reset(self) -> None:
        """Discard analysis and prediction history from the previous transmission."""
        self._reset(self._context)
        self._current = _NeoMbeParameters()
        self._previous = _NeoMbeParameters()
        enhanced = _NeoMbeParameters()
        self._initialize(self._current, self._previous, enhanced)

    def encode(self, pcm: bytes) -> bytes:
        """Turn 320 bytes of 8 kHz PCM16LE into 49 unpacked AMBE bits."""
        if len(pcm) != _PCM.size:
            raise ValueError("A PCM frame must contain 320 bytes of 8 kHz PCM16LE")

        samples = (ctypes.c_short * _PCM_SAMPLES)(*_PCM.unpack(pcm))
        ambe = (ctypes.c_char * _AMBE_BITS)()
        status = self._encode(self._context, samples, ambe, self._current, self._previous)
        if status < 0:
            raise RuntimeError(f"mbelib-neo rejected an AMBE 2450 frame (status {status})")
        self._advance(self._current, self._previous)
        return bytes(ambe)
