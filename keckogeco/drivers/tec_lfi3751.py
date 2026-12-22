"""Wavelength Electronics LFI-3751 temperature controller.

Holds the filter cavity's temperature — the cavity's coarse tuning knob
(the piezo and the lock servo do the fine work; see
``comb/filter_cavity.py``). Ported from ``Hardware/TEC_LFC3751.py``.

Protocol: fixed-format ASCII packets over RS-232 (19200 baud)::

    command   !<unit 1><address 2><type 1><code 2><data 8><FCS 2>
    response  @<unit 1><address 2><type 1><code 2><end 2><data 8><FCS 2>

``type`` is ``1`` = read, ``2`` = write; ``data`` is a signed
``+000.000`` field; the FCS is the XOR of every preceding character,
as two hex digits. A response can belong to an earlier command (the
old driver saw that regularly), so replies are matched on the command
code and stale ones are skipped.

The driver deliberately writes only the temperature setpoint and the
output enable. Current limits, temperature limits, PID terms and the
thermistor calibration stay whatever the front panel holds: the old
code's warning — a non-zero positive current limit lets this cavity
heat fast — is a reason to leave them to a person at the unit.

Never probed by discovery (a packet protocol with no harmless generic
query); the block is added by hand once the port is known.
"""

from __future__ import annotations

import re
from typing import ClassVar

from .base import Instrument
from .errors import ResponseError
from .transports import Transport

__all__ = ["LFI3751"]

# command codes (LFI-3751 manual, as used by the old driver)
_CMD_ACT_T = 1
_CMD_SET_T = 3
_CMD_TE_I = 5
_CMD_LIM_I_POS = 7
_CMD_LIM_I_NEG = 8
_CMD_T_LIM_HIGH = 31
_CMD_T_LIM_LOW = 32
_CMD_OUTPUT = 51
_CMD_SERIAL = 55
_CMD_MODEL = 57

_UNIT_TYPE = "1"  # 1 = temperature controller


def _fcs(text: str) -> str:
    """Frame check sequence: XOR of all characters, two hex digits."""
    value = 0
    for char in text:
        value ^= ord(char)
    return f"{value:02X}"


def _packet(address: str, code: int, data: float = 0.0, read: bool = True) -> str:
    """Build one command packet."""
    if not 0 <= int(code) <= 99:
        raise ValueError(f"command code {code} outside 0..99")
    magnitude = f"{abs(float(data)):07.3f}"
    if len(magnitude) != 7:
        raise ValueError(f"data {data} does not fit the +000.000 field")
    body = (
        f"!{_UNIT_TYPE}{address}{'1' if read else '2'}{int(code):02d}"
        f"{'-' if data < 0 else '+'}{magnitude}"
    )
    return body + _fcs(body)


class LFI3751(Instrument):
    """LFI-3751 on a VISA serial port. Temperatures in °C, current in A.

    Parameters
    ----------
    rs232_address : str
        The unit's two-digit RS-232 address (front-panel setting;
        factory default ``"01"``).
    """

    TRANSPORT_DEFAULTS: ClassVar[dict] = {
        "timeout_ms": 3_000,
        "baud_rate": 19_200,
        "read_termination": "\r\n",
        "write_termination": "\r\n",
    }
    DRIVER_OPTIONS: ClassVar[tuple[str, ...]] = ("rs232_address",)

    #: replies to skip while waiting for the one matching our command
    MAX_STALE_REPLIES: ClassVar[int] = 5
    #: absolute setpoint window, on top of the unit's own T limits
    SETPOINT_MIN_C: ClassVar[float] = 10.0
    SETPOINT_MAX_C: ClassVar[float] = 40.0

    def __init__(self, transport: Transport, name: str = "", rs232_address: str | int = "01"):
        super().__init__(transport, name)
        self.rs232_address = f"{int(rs232_address):02d}"

    # ------------------------------------------------------------- protocol

    def _decode(self, reply: str) -> tuple[int, str, str]:
        """Split a response packet into (command code, end code, data)."""
        reply = reply.strip()
        if len(reply) < 19 or reply[0] != "@":
            raise ResponseError(f"{self.name}: malformed reply {reply!r}")
        if _fcs(reply[:-2]).casefold() != reply[-2:].casefold():
            raise ResponseError(f"{self.name}: checksum error in {reply!r}")
        return int(reply[5:7]), reply[7:9], reply[9:17]

    def _transact(self, code: int, data: float = 0.0, read: bool = True) -> str:
        """Send one command and return the data field of its reply."""
        packet = _packet(self.rs232_address, code, data, read)

        def op() -> str:
            reply = self.transport.query(packet)
            for _ in range(self.MAX_STALE_REPLIES):
                reply_code, end_code, field = self._decode(reply)
                if reply_code == code:
                    if end_code != "00":
                        raise ResponseError(
                            f"{self.name}: command {code:02d} refused (end code {end_code})"
                        )
                    return field
                reply = self.transport.read()  # stale reply to an earlier command
            raise ResponseError(
                f"{self.name}: no reply to command {code:02d} within "
                f"{self.MAX_STALE_REPLIES} packets"
            )

        return self._io(op, what=f"command {code:02d}")

    def _read_float(self, code: int) -> float:
        field = self._transact(code)
        try:
            return float(field)
        except ValueError as exc:
            raise ResponseError(f"{self.name}: non-numeric data {field!r}") from exc

    # ------------------------------------------------------------- identity

    @property
    def model(self) -> str:
        return self._transact(_CMD_MODEL).strip()

    @property
    def serial_number(self) -> str:
        return self._transact(_CMD_SERIAL).strip()

    # ---------------------------------------------------------- temperature

    @property
    def temperature_C(self) -> float:
        """Measured (thermistor) temperature."""
        return self._read_float(_CMD_ACT_T)

    @property
    def setpoint_C(self) -> float:
        return self._read_float(_CMD_SET_T)

    def temperature_limits_C(self) -> tuple[float, float]:
        """The unit's own (low, high) temperature limits."""
        return self._read_float(_CMD_T_LIM_LOW), self._read_float(_CMD_T_LIM_HIGH)

    def set_setpoint_C(self, temp_C: float) -> None:
        """Set the temperature setpoint, refused outside both the driver's
        absolute window and the unit's own temperature limits."""
        temp_C = float(temp_C)
        low, high = self.temperature_limits_C()
        low, high = max(low, self.SETPOINT_MIN_C), min(high, self.SETPOINT_MAX_C)
        if not low <= temp_C <= high:
            raise ValueError(
                f"{self.name}: setpoint {temp_C:.3f} °C outside the allowed "
                f"{low:.2f}..{high:.2f} °C"
            )
        self._transact(_CMD_SET_T, temp_C, read=False)
        self.log.info("%s: setpoint -> %.3f °C", self.name, temp_C)

    # --------------------------------------------------------------- output

    @property
    def te_current_A(self) -> float:
        return self._read_float(_CMD_TE_I)

    def current_limits_A(self) -> tuple[float, float]:
        """(negative, positive) TE current limits — read-only here."""
        return self._read_float(_CMD_LIM_I_NEG), self._read_float(_CMD_LIM_I_POS)

    @property
    def output(self) -> bool:
        """Output enabled? The status field's last digit carries it (the
        other digits are integrator / limit / autotune flags)."""
        field = self._transact(_CMD_OUTPUT)
        digits = re.sub(r"[^0-9]", "", field)
        if not digits:
            raise ResponseError(f"{self.name}: bad output status {field!r}")
        return digits[-1] == "1"

    def set_output(self, on: bool) -> None:
        self._transact(_CMD_OUTPUT, 0.001 if on else 0.0, read=False)
        self.log.info("%s: output -> %s", self.name, "ON" if on else "OFF")

    # ------------------------------------------------------------- summary

    def status(self) -> dict:
        return {
            "temperature_C": self.temperature_C,
            "setpoint_C": self.setpoint_C,
            "te_current_A": self.te_current_A,
            "output": self.output,
        }

    # ----------------------------------------------------------------- sim

    @classmethod
    def sim_responses(cls) -> dict:
        state = {
            _CMD_SET_T: 25.0,
            _CMD_TE_I: -0.12,
            _CMD_LIM_I_POS: 0.0,
            _CMD_LIM_I_NEG: -0.6,
            _CMD_T_LIM_HIGH: 35.1,
            _CMD_T_LIM_LOW: 10.0,
            _CMD_OUTPUT: 0.0,
        }
        text = {_CMD_MODEL: "LFI-3751", _CMD_SERIAL: "21380415"}

        def respond(match: re.Match) -> str:
            address, kind, code = match.group(1), match.group(2), int(match.group(3))
            if kind == "2":
                state[code] = float(match.group(4))
            if code in text:
                field = text[code].rjust(8)[:8]
            else:
                # the measured temperature follows the setpoint in sim
                value = state[_CMD_SET_T] if code == _CMD_ACT_T else state.get(code, 0.0)
                field = f"{'-' if value < 0 else '+'}{abs(value):07.3f}"
            body = f"@{_UNIT_TYPE}{address}{kind}{code:02d}00{field}"
            return body + _fcs(body)

        return {re.compile(r"!1(\d\d)([12])(\d\d)([+-]\d{3}\.\d{3})[0-9A-Fa-f]{2}$"): respond}
