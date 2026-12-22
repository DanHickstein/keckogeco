"""Tektronix TDS 2024C oscilloscope (USB-TMC).

Diagnostics only (tier 3): the scope watches the autocorrelator and RF
monitor points, and shows the filter-cavity transmission / PDH error
signal while the pump laser is ramped (``comb/filter_cavity.py``). Ported from ``Hardware/TDS2024C.py`` without the
matplotlib plotting and file saving — the driver returns arrays and the
GUIs do the drawing. The Lorentzian autocorrelation fit stayed behind
too; that is analysis, not instrument I/O.

Protocol notes (rack-verified in the old driver): reads end ``\\n``,
writes end ``\\r\\n``, and a full 2500-point ASCII curve transfer takes
seconds, hence the long timeout.
"""

from __future__ import annotations

from typing import ClassVar

import numpy as np

from .base import Instrument
from .errors import ResponseError

__all__ = ["TDS2024C"]

CHANNELS = (1, 2, 3, 4)

#: WFMPre? preamble fields, in reply order (semicolon-separated).
_PREAMBLE_FIELDS = (
    "BYT_Nr",
    "BIT_Nr",
    "ENCdg",
    "BN_Fmt",
    "BYT_Or",
    "NR_Pt",
    "WFID",
    "PT_FMT",
    "XINcr",
    "PT_Off",
    "XZEro",
    "XUNit",
    "YMUlt",
    "YZEro",
    "YOFF",
    "YUNit",
)


def _check_channel(channel: int) -> int:
    if channel not in CHANNELS:
        raise ValueError(f"channel must be one of {CHANNELS}, got {channel!r}")
    return channel


class TDS2024C(Instrument):
    """TDS 2024C four-channel scope. Times in s, voltages in V."""

    TRANSPORT_DEFAULTS: ClassVar[dict] = {
        "timeout_ms": 25_000,
        "read_termination": "\n",
        "write_termination": "\r\n",
    }

    # ------------------------------------------------------------- vertical

    def vertical_scale_V(self, channel: int) -> float:
        """Volts per division for one channel."""
        return float(self.query(f"CH{_check_channel(channel)}:SCA?"))

    def set_vertical_scale_V(self, channel: int, volts_per_div: float) -> None:
        self.write(f"CH{_check_channel(channel)}:SCA {float(volts_per_div):g}")

    def vertical_position_div(self, channel: int) -> float:
        return float(self.query(f"CH{_check_channel(channel)}:POS?"))

    def set_vertical_position_div(self, channel: int, divisions: float) -> None:
        self.write(f"CH{_check_channel(channel)}:POS {float(divisions):g}")

    def display(self, channel: int) -> bool:
        return self.query(f"SEL:CH{_check_channel(channel)}?").strip() in ("1", "ON")

    def set_display(self, channel: int, on: bool) -> None:
        self.write(f"SEL:CH{_check_channel(channel)} {'ON' if on else 'OFF'}")

    # ----------------------------------------------------------- horizontal

    @property
    def time_scale_s(self) -> float:
        """Seconds per division."""
        return float(self.query("HOR:SCA?"))

    @time_scale_s.setter
    def time_scale_s(self, seconds_per_div: float) -> None:
        self.write(f"HOR:SCA {float(seconds_per_div):g}")

    @property
    def time_position_s(self) -> float:
        return float(self.query("HOR:POS?"))

    @time_position_s.setter
    def time_position_s(self, seconds: float) -> None:
        self.write(f"HOR:POS {float(seconds):g}")

    # -------------------------------------------------------------- trigger

    def set_trigger_source(self, source: int | str) -> None:
        """Edge-trigger source: a channel number, or ``"EXT"`` for the
        rear/front EXT TRIG input (e.g. a function generator's sync)."""
        if isinstance(source, str) and source.strip().upper() == "EXT":
            self.write("TRIG:MAI:EDGE:SOU EXT")
            return
        self.write(f"TRIG:MAI:EDGE:SOU CH{_check_channel(int(source))}")

    def trigger_source(self) -> str:
        """``"CH1"``..``"CH4"``, ``"EXT"``, ... as the scope reports it."""
        return self.query("TRIG:MAI:EDGE:SOU?").strip()

    def set_trigger_slope(self, rising: bool = True) -> None:
        self.write(f"TRIG:MAI:EDGE:SLO {'RIS' if rising else 'FALL'}")

    def set_trigger_level_V(self, level: float) -> None:
        self.write(f"TRIG:MAI:LEV {float(level):g}")

    # --------------------------------------------------------------- traces

    def get_trace(self, channel: int = 2, binary: bool = False) -> tuple[np.ndarray, np.ndarray]:
        """(time_s, voltage_V) for one channel, full 2500-point record.

        ``binary`` transfers the curve as a 16-bit block instead of
        ASCII: 0.5 s instead of 3.9 s on the rack scope (2026-12-21).
        """
        self.write(f"DAT:SOU CH{_check_channel(channel)}")
        self.write("DAT:ENC RIB" if binary else "DAT:ENC ASCI")
        self.write("WFMPre:PT_Fmt Y")
        self.write("DAT:WID 2")
        self.write("DAT:STAR 1")
        self.write("DAT:STOP 2500")

        preamble = self.preamble()
        if binary:
            curve = self._read_curve_block()
        else:
            raw = self.query("CURV?")
            try:
                curve = np.array(raw.split(","), dtype=float)
            except ValueError as exc:
                raise ResponseError(f"{self.name}: unparseable CURV? data {raw[:80]!r}") from exc
        n = int(preamble["NR_Pt"])
        if len(curve) != n:
            raise ResponseError(f"{self.name}: expected {n} points, got {len(curve)}")

        voltage = float(preamble["YZEro"]) + float(preamble["YMUlt"]) * (
            curve - float(preamble["YOFF"])
        )
        time = float(preamble["XZEro"]) + float(preamble["XINcr"]) * (
            np.arange(n) - float(preamble["PT_Off"])
        )
        return time, voltage

    def _read_curve_block(self) -> np.ndarray:
        """``CURV?`` as an IEEE definite-length block of big-endian signed
        16-bit samples (``DAT:ENC RIB``, ``DAT:WID 2``)."""

        def op() -> bytes:
            self.transport.write("CURV?")
            head = self.transport.read_bytes(2)
            if head[:1] != b"#" or not head[1:2].isdigit():
                return head  # not a block: reported below, outside the retry
            size = self.transport.read_bytes(int(head[1:2]))
            if not size.isdigit():
                return head + size
            # +1: the block is followed by a newline that must leave the buffer
            return b"#" + self.transport.read_bytes(int(size) + 1)[: int(size)]

        raw = self._io(op, what="query 'CURV?' (binary)")
        if raw[:1] != b"#" or len(raw) < 3 or len(raw) % 2 == 0:
            raise ResponseError(f"{self.name}: unparseable CURV? block {raw[:20]!r}")
        return np.frombuffer(raw[1:], dtype=">i2").astype(float)

    def capture(self, channels=(1, 2)) -> tuple[np.ndarray, dict[int, np.ndarray]]:
        """One coherent multi-channel grab: freeze the acquisition, read
        every requested channel from that same record, then set the
        scope running again (so the front panel is never left frozen —
        also when a transfer fails). Returns ``(time_s, {channel: V})``.
        """
        channels = [_check_channel(int(ch)) for ch in channels]
        if not channels:
            raise ValueError("capture needs at least one channel")
        with self.lock:
            self.write("ACQ:STATE STOP")
            try:
                time = None
                traces: dict[int, np.ndarray] = {}
                for channel in channels:
                    time, traces[channel] = self.get_trace(channel, binary=True)
            finally:
                self.write("ACQ:STATE RUN")
        return time, traces

    def preamble(self) -> dict:
        """The WFMPre? waveform preamble as a field dict (strings)."""
        reply = self.query("WFMP?")
        parts = reply.split(";")
        if len(parts) < len(_PREAMBLE_FIELDS):
            raise ResponseError(f"{self.name}: short WFMP? reply {reply[:80]!r}")
        return dict(zip(_PREAMBLE_FIELDS, parts, strict=False))

    def status(self) -> dict:
        return {
            "time_scale_s": self.time_scale_s,
            "displayed": [ch for ch in CHANNELS if self.display(ch)],
        }

    # ------------------------------------------------------------------ sim

    @classmethod
    def sim_responses(cls) -> dict:
        import re

        state = {
            "time_scale": "2.5e-4",
            "displayed": {1: False, 2: True, 3: False, 4: False},
            "trigger": "CH1",
            "encoding": "ASCI",
        }
        n = 2500
        # preamble matching the synthetic curve below: 16-bit signed counts,
        # 25 mV/count, centered record
        pre = f'2;16;ASC;RI;MSB;{n};"sim";Y;1.0e-6;{n / 2};0.0;"s";2.5e-2;0.0;0.0;"V"'

        def curve(_):
            # an autocorrelation-ish peak in raw ADC counts
            x = np.arange(n) - n / 2
            counts = np.round(100 / (1 + (x / 40.0) ** 2)).astype(int)
            if state["encoding"].startswith("RI"):
                # binary block; latin-1 carries the bytes through the
                # sim transport's text reply
                payload = counts.astype(">i2").tobytes()
                header = f"#{len(str(len(payload)))}{len(payload)}".encode()
                return (header + payload + b"\n").decode("latin-1")
            return ",".join(str(c) for c in counts)

        def set_encoding(m):
            state["encoding"] = m.group(1)
            return ""

        def set_display(m):
            state["displayed"][int(m.group(1))] = m.group(2) == "ON"
            return ""

        def set_time_scale(m):
            state["time_scale"] = m.group(1)
            return ""

        def set_trigger(m):
            state["trigger"] = m.group(1)
            return ""

        return {
            re.compile(r"DAT:ENC (\S+)$"): set_encoding,
            "TRIG:MAI:EDGE:SOU?": lambda _: state["trigger"],
            re.compile(r"TRIG:MAI:EDGE:SOU (\S+)$"): set_trigger,
            "WFMP?": pre,
            "CURV?": curve,
            "HOR:SCA?": lambda _: state["time_scale"],
            re.compile(r"HOR:SCA (\S+)$"): set_time_scale,
            "HOR:POS?": "0.0",
            re.compile(r"SEL:CH([1-4])\?$"): lambda m: (
                "1" if state["displayed"][int(m.group(1))] else "0"
            ),
            re.compile(r"SEL:CH([1-4]) (ON|OFF)$"): set_display,
            re.compile(r"CH[1-4]:SCA\?$"): "1.0",
            re.compile(r"CH[1-4]:POS\?$"): "0.0",
        }
