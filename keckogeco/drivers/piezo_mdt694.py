"""Thorlabs MDT694 single-axis piezo controller.

Sets the DC voltage on the filter cavity's piezo — the offset that
centers a cavity resonance, on top of which the lock servo (a SIM960
driving the controller's external input) makes its small corrections.
Ported from ``Hardware/Pizeo_MDT694A.py``, which only ever used two
commands: ``XV<volts>`` (set) and ``XR?`` (read back).

**Unverified on the rack** (the unit was unpowered when this was
written, 2026-12): the reply format is taken from the old driver's
slicing, so the read-back parser accepts a bracketed number
(``[ 12.34]``) with any echo/prompt text around it. Confirm on first
connection — in particular whether the external input ADDS to this
offset and at what gain.

Not probed by discovery; the block is added by hand once the port is
known.
"""

from __future__ import annotations

import re
from typing import ClassVar

from .base import Instrument
from .errors import ResponseError
from .transports import Transport

__all__ = ["MDT694"]

_BRACKETED = re.compile(r"\[\s*([-+]?\d+(?:\.\d+)?)\s*\]")
_ANY_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")


class MDT694(Instrument):
    """MDT694 on a VISA serial port. Voltages in V.

    Parameters
    ----------
    max_V : float
        Software ceiling on the commanded voltage. Defaults to 75 V —
        the lowest of the controller's selectable output ranges — so an
        unknown piezo is never driven past the most conservative
        rating; raise it in the config block once the piezo's rating is
        confirmed.
    """

    TRANSPORT_DEFAULTS: ClassVar[dict] = {
        "timeout_ms": 3_000,
        "baud_rate": 115_200,
        "read_termination": "\r\n",
        "write_termination": "\r\n",
    }
    DRIVER_OPTIONS: ClassVar[tuple[str, ...]] = ("max_V",)

    def __init__(self, transport: Transport, name: str = "", max_V: float = 75.0):
        super().__init__(transport, name)
        self.max_V = float(max_V)

    @property
    def voltage_V(self) -> float:
        """The commanded output voltage, as the unit reports it."""

        def op() -> str:
            self.transport.clear()  # drop any echo left by an earlier set
            return self.transport.query("XR?")

        reply = self._io(op, what="query 'XR?'")
        match = _BRACKETED.search(reply) or _ANY_NUMBER.search(reply.replace("XR?", ""))
        if match is None:
            raise ResponseError(f"{self.name}: bad voltage reply {reply!r}")
        return float(match.group(1) if match.re is _BRACKETED else match.group(0))

    def set_voltage_V(self, volts: float) -> None:
        volts = float(volts)
        if not 0.0 <= volts <= self.max_V:
            raise ValueError(f"{self.name}: {volts:.2f} V outside 0..{self.max_V:.0f} V")
        self.write(f"XV{volts:.2f}")
        self.log.info("%s: output -> %.2f V", self.name, volts)

    def status(self) -> dict:
        return {"voltage_V": self.voltage_V, "max_V": self.max_V}

    @classmethod
    def sim_responses(cls) -> dict:
        state = {"volts": 0.0}

        def set_volts(match: re.Match) -> str:
            state["volts"] = float(match.group(1))
            return ""

        return {
            "XR?": lambda _: f"[ {state['volts']:.2f}]",
            re.compile(r"XV([\d.]+)$"): set_volts,
        }
