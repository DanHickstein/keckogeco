"""Filter-cavity lock workbench (server side of the GUI's Filter Cavity tab).

The 16 GHz Fabry-Perot filter cavity is locked to the pump laser with a
PDH loop. The pieces, and the config block that binds each one (a
missing block just leaves that section "not connected" — same pattern
as the VOAs and TECs):

==============  ======================  =================================
config key      instrument              role
==============  ======================  =================================
``fg_ramp``     Keysight 33512B         slow triangle ramp on the RIO
                                        laser's modulation input (find
                                        and center the resonance), or a
                                        DC hold at the ramp center
``fg_pdh``      Keysight 33512B         PDH pair: ch 1 = modulation to
                                        the cavity phase modulator,
                                        ch 2 = demodulation LO to the
                                        mixer (its phase is the PDH
                                        phase knob)
``scope``       Tektronix TDS2024C      transmission + error signal vs
                                        the ramp
``rio``         RIO ORION               coarse laser tuning (current,
                                        TEC setpoint)
``fc_tec``      LFI-3751                cavity temperature (coarse
                                        cavity tuning)
``fc_piezo``    Thorlabs MDT694         piezo DC offset (fine cavity
                                        tuning)
``srs``         SIM960, slot            the lock servo (old code's
                ``fc_slot`` (def. 1)    "Filter Cavity PDH Lock Servo")
==============  ======================  =================================

Workflow (Dan, 2026-12-21): ramp the laser from the function generator
and watch the cavity on the scope; walk the resonance to the middle of
the ramp with the cavity TEC and piezo offset; turn on the PDH
modulation and set the demod phase for a clean dispersive error signal;
switch the ramp to a DC hold; engage the SIM960. Locking is manual, like
the IM bias lock: nothing here searches or engages on its own.

Engineering-GUI surface only — none of this is a KTL keyword.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import ClassVar

from ..drivers.errors import InstrumentError

__all__ = ["FcRefused", "FcUnavailable", "FilterCavity"]

log = logging.getLogger(__name__)


class FcUnavailable(InstrumentError):
    """The instrument behind a section is not configured or offline."""


class FcRefused(Exception):
    """A safe-guard refused the request (e.g. ramping under the Pritel)."""


class FilterCavity:
    """Groups the filter-cavity instruments behind one small API.

    Parameters
    ----------
    controller : keckogeco.comb.controller.LFCController
        Supplies the devices; built by ``LFCController.start()`` after
        the devices are connected.
    """

    FG_RAMP: ClassVar[str] = "fg_ramp"
    FG_PDH: ClassVar[str] = "fg_pdh"
    SCOPE: ClassVar[str] = "scope"
    RIO: ClassVar[str] = "rio"
    TEC: ClassVar[str] = "fc_tec"
    PIEZO: ClassVar[str] = "fc_piezo"
    SRS: ClassVar[str] = "srs"

    #: ramp output must stay within ±this (offset ± amplitude/2). The old
    #: Rb procedure drove the RIO modulation input with 8 Vpp about 0 V.
    RAMP_MAX_ABS_V: ClassVar[float] = 5.0
    RAMP_FREQ_HZ: ClassVar[tuple[float, float]] = (0.1, 1000.0)
    #: triangle, so the laser never sees a sawtooth's fast flyback
    RAMP_SYMMETRY_PCT: ClassVar[float] = 50.0

    PDH_MOD_CHANNEL: ClassVar[int] = 1
    PDH_LO_CHANNEL: ClassVar[int] = 2
    PDH_FREQ_HZ: ClassVar[tuple[float, float]] = (1e3, 20e6)  # 33512B tops out at 20 MHz
    PDH_MOD_MAX_VPP: ClassVar[float] = 5.0
    PDH_LO_MAX_VPP: ClassVar[float] = 3.0  # ~ +13.5 dBm into 50 ohm

    #: coarse RIO tuning window. 170 mA is just above the highest diode
    #: current in the old commissioning notebooks (145-165 mA); the TEC
    #: window brackets their 22.8-23.1 °C operating points generously.
    RIO_MAX_MA: ClassVar[float] = 170.0
    RIO_TEC_C: ClassVar[tuple[float, float]] = (15.0, 35.0)
    #: diode current moves in small steps (the manual warns of mode hops
    #: when the current is swept fast)
    RIO_STEP_MA: ClassVar[float] = 0.5
    RIO_STEP_S: ClassVar[float] = 0.05

    #: servo output window when the config gives none: the SIM960 drives
    #: the piezo controller's 0-10 V external input; 0..7.5 V is the
    #: commissioned 2023 window (-0.5..7.5) without the negative part
    SERVO_OUT_V: ClassVar[tuple[float, float]] = (0.0, 7.5)
    SERVO_RAIL_TOL_V: ClassVar[float] = 0.05

    def __init__(self, controller):
        self.controller = controller
        # one native-VISA call at a time from this module: the function
        # generators and the scope share the NI-VISA/ni4882 stack with
        # the access-violation history (AGENTS.md)
        self._visa_lock = threading.RLock()
        self.servo = None
        self.servo_slot: int | None = None
        self._limit_hit = False
        if self.SRS in controller.devices:
            options = controller.config.devices[self.SRS].options
            self.servo_slot = int(options.get("fc_slot", 1))
            # building the module object is I/O-free: nothing is written
            # to the slot until the operator asks for it
            self.servo = controller.device(self.SRS).sim960(self.servo_slot, "filter cavity servo")
            self.servo.manual_output_min = float(options.get("fc_out_min_V", self.SERVO_OUT_V[0]))
            self.servo.manual_output_max = float(options.get("fc_out_max_V", self.SERVO_OUT_V[1]))

    # ------------------------------------------------------------- plumbing

    def _device(self, key: str):
        try:
            return self.controller.device(key)
        except InstrumentError as exc:
            raise FcUnavailable(str(exc)) from exc

    def _channel(self, key: str) -> int:
        return self.controller.psu_channel(key)  # the block's `channel` option, default 1

    def _section(self, key: str, read) -> dict:
        """One status section: the readouts, or why they are missing."""
        if key not in self.controller.devices:
            reason = self.controller.offline.get(key) or f"no enabled [devices.{key}] block"
            return {"available": False, "reason": str(reason)}
        try:
            return {"available": True, **read()}
        except (InstrumentError, ValueError) as exc:
            return {"available": False, "reason": str(exc)}

    def _pritel_on(self) -> bool:
        try:
            return bool(self.controller.device("ptamp").pump_on)
        except InstrumentError as exc:  # not configured / offline: can't verify
            log.warning("filter cavity: cannot verify the Pritel is off (%s)", exc)
            return False

    @staticmethod
    def _check(name: str, value: float, low: float, high: float, units: str) -> float:
        value = float(value)
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{name} {value:g} {units} outside {low:g}..{high:g} {units}")
        return value

    # --------------------------------------------------------------- status

    def status(self) -> dict:
        """Everything the GUI tab shows, section by section."""
        return {
            "ramp": self._section(self.FG_RAMP, self.ramp_status),
            "pdh": self._section(self.FG_PDH, self.pdh_status),
            "rio": self._section(self.RIO, self.rio_status),
            "tec": self._section(self.TEC, self.tec_status),
            "piezo": self._section(self.PIEZO, self.piezo_status),
            "servo": self._section(self.SRS, self.servo_status),
            "scope": self._section(self.SCOPE, dict),  # traces come from grab()
        }

    # ----------------------------------------------------------- laser ramp

    def ramp_status(self) -> dict:
        fg, channel = self._device(self.FG_RAMP), self._channel(self.FG_RAMP)
        with self._visa_lock:
            function = fg.function(channel).strip().upper()
            output = fg.output(channel)
            readout = {
                "channel": channel,
                "frequency_Hz": fg.frequency_Hz(channel),
                "amplitude_Vpp": fg.amplitude_V(channel),
                "offset_V": fg.offset_V(channel),
                "function": function,
                # the settings above are volts across the load the
                # generator assumes: with its 50 ohm setting (the rack
                # units' state, 2026-12-21) a high-impedance input sees
                # twice these numbers. Reported, never changed here.
                "load_high_z": math.isinf(fg.output_load_ohm(channel)),
            }
        if not output:
            mode = "off"
        elif function == "DC":
            mode = "dc"
        elif function.startswith("RAMP"):
            mode = "ramp"
        else:
            mode = "other"  # someone set a different waveform at the front panel
        return {**readout, "mode": mode, "max_abs_V": self.RAMP_MAX_ABS_V}

    def set_ramp(
        self,
        mode: str | None = None,
        frequency_Hz: float | None = None,
        amplitude_Vpp: float | None = None,
        offset_V: float | None = None,
    ) -> dict:
        """Configure the laser ramp. ``mode``: ``"ramp"`` (triangle about
        the offset), ``"dc"`` (hold the laser at the offset — the state
        to lock in), or ``"off"`` (output off). Omitted values keep the
        generator's present setting."""
        fg, channel = self._device(self.FG_RAMP), self._channel(self.FG_RAMP)
        if mode is not None and mode not in ("ramp", "dc", "off"):
            raise ValueError(f"ramp mode must be 'ramp', 'dc' or 'off', got {mode!r}")
        if frequency_Hz is not None:
            self._check("ramp frequency", frequency_Hz, *self.RAMP_FREQ_HZ, "Hz")
        with self._visa_lock:
            amplitude = fg.amplitude_V(channel) if amplitude_Vpp is None else float(amplitude_Vpp)
            offset = fg.offset_V(channel) if offset_V is None else float(offset_V)
            if amplitude < 0 or not math.isfinite(amplitude) or not math.isfinite(offset):
                raise ValueError("ramp amplitude must be >= 0 and the offset finite")
            ramping = mode == "ramp" or (
                mode is None and fg.function(channel).strip().upper().startswith("RAMP")
            )
            reach = abs(offset) + (amplitude / 2 if ramping else 0.0)
            if reach > self.RAMP_MAX_ABS_V + 1e-9:
                raise ValueError(
                    f"ramp would reach ±{reach:.2f} V; the limit is ±{self.RAMP_MAX_ABS_V:g} V "
                    "(offset ± amplitude/2)"
                )
            if mode == "ramp" and self._pritel_on():
                # with the cavity upstream of the Pritel, sweeping across
                # the resonance modulates the amplifier's seed power
                # (same hazard as the IM bias scan, issue #43)
                raise FcRefused(
                    "the Pritel amplifier is ON; turn it off before ramping the laser "
                    "(the sweep moves the cavity transmission that seeds it)"
                )
            if mode == "off":
                fg.set_output(channel, False)
            if mode == "ramp":
                fg.set_function(channel, "ramp")
                fg.set_ramp_symmetry_pct(channel, self.RAMP_SYMMETRY_PCT)
            elif mode == "dc":
                fg.set_function(channel, "dc")
            # frequency/amplitude are waveform settings: only written while
            # the generator is on the ramp (a DC output has neither, and
            # the instrument may reject them as a settings conflict)
            if frequency_Hz is not None and ramping:
                fg.set_frequency_Hz(channel, frequency_Hz)
            if amplitude_Vpp is not None and ramping:
                fg.set_amplitude_V(channel, amplitude)
            if offset_V is not None:
                fg.set_offset_V(channel, offset)
            if mode in ("ramp", "dc"):
                fg.set_output(channel, True)
            if mode is not None:
                log.info(
                    "filter cavity: laser ramp -> %s (%.3f Vpp about %+.3f V)",
                    mode,
                    amplitude,
                    offset,
                )
            return self.ramp_status()

    # ------------------------------------------------------- PDH modulation

    def pdh_status(self) -> dict:
        fg = self._device(self.FG_PDH)
        mod, lo = self.PDH_MOD_CHANNEL, self.PDH_LO_CHANNEL
        with self._visa_lock:
            return {
                "on": fg.output(mod) and fg.output(lo),
                "mod_output": fg.output(mod),
                "lo_output": fg.output(lo),
                "frequency_Hz": fg.frequency_Hz(mod),
                "lo_frequency_Hz": fg.frequency_Hz(lo),
                "mod_amplitude_Vpp": fg.amplitude_V(mod),
                "lo_amplitude_Vpp": fg.amplitude_V(lo),
                "phase_deg": fg.phase_deg(lo),
            }

    def set_pdh(
        self,
        on: bool | None = None,
        frequency_Hz: float | None = None,
        mod_amplitude_Vpp: float | None = None,
        lo_amplitude_Vpp: float | None = None,
        phase_deg: float | None = None,
    ) -> dict:
        """Configure the PDH pair. Both channels always share one
        frequency; ``phase_deg`` is the LO's phase relative to the
        modulation (the demodulation phase)."""
        fg = self._device(self.FG_PDH)
        mod, lo = self.PDH_MOD_CHANNEL, self.PDH_LO_CHANNEL
        if frequency_Hz is not None:
            self._check("PDH frequency", frequency_Hz, *self.PDH_FREQ_HZ, "Hz")
        if mod_amplitude_Vpp is not None:
            self._check("modulation amplitude", mod_amplitude_Vpp, 0.001, self.PDH_MOD_MAX_VPP, "V")
        if lo_amplitude_Vpp is not None:
            self._check("LO amplitude", lo_amplitude_Vpp, 0.001, self.PDH_LO_MAX_VPP, "V")
        if phase_deg is not None:
            self._check("demod phase", phase_deg, -360.0, 360.0, "deg")
        with self._visa_lock:
            if on is False:
                fg.set_output(mod, False)
                fg.set_output(lo, False)
            if on:
                # refuse to switch on amplitudes left over from another
                # use of this generator (it also made the Rb-lock tones)
                for label, channel, limit in (
                    ("modulation", mod, self.PDH_MOD_MAX_VPP),
                    ("LO", lo, self.PDH_LO_MAX_VPP),
                ):
                    requested = mod_amplitude_Vpp if channel == mod else lo_amplitude_Vpp
                    present = fg.amplitude_V(channel) if requested is None else requested
                    if present > limit + 1e-9:
                        raise ValueError(
                            f"{label} amplitude is {present:g} Vpp (limit {limit:g}); "
                            "set it before turning the PDH tones on"
                        )
                for channel in (mod, lo):
                    fg.set_function(channel, "sin")
                    fg.set_offset_V(channel, 0.0)
            if frequency_Hz is not None:
                fg.set_frequency_Hz(mod, frequency_Hz)
                fg.set_frequency_Hz(lo, frequency_Hz)
            elif on:
                fg.set_frequency_Hz(lo, fg.frequency_Hz(mod))
            if mod_amplitude_Vpp is not None:
                fg.set_amplitude_V(mod, mod_amplitude_Vpp)
            if lo_amplitude_Vpp is not None:
                fg.set_amplitude_V(lo, lo_amplitude_Vpp)
            if phase_deg is not None:
                fg.set_phase_deg(lo, phase_deg)
            if on or frequency_Hz is not None or phase_deg is not None:
                fg.set_phase_deg(mod, 0.0)
                fg.sync_phase()  # the LO phase is only relative after a re-sync
            if on:
                fg.set_output(mod, True)
                fg.set_output(lo, True)
                log.info("filter cavity: PDH tones ON")
            return self.pdh_status()

    # ------------------------------------------------------------ RIO laser

    def rio_status(self) -> dict:
        rio = self._device(self.RIO)
        return {
            "current_mA": rio.diode_current_mA(volatile=True),
            "tec_setpoint_C": rio.tec_setpoint_C(volatile=True),
            "temperature_C": rio.thermistor_temperature_C,
            "photomonitor_V": rio.photomonitor_V,
            "current_max_mA": self.RIO_MAX_MA,
            "tec_min_C": self.RIO_TEC_C[0],
            "tec_max_C": self.RIO_TEC_C[1],
        }

    def set_rio(self, current_mA: float | None = None, tec_setpoint_C: float | None = None) -> dict:
        """Coarse laser tuning. Writes are volatile (a power cycle of the
        module restores its stored operating point); the diode current
        is walked to its target in small steps."""
        rio = self._device(self.RIO)
        if current_mA is not None:
            self._check("RIO current", current_mA, 0.0, self.RIO_MAX_MA, "mA")
        if tec_setpoint_C is not None:
            self._check("RIO TEC setpoint", tec_setpoint_C, *self.RIO_TEC_C, "°C")
        if tec_setpoint_C is not None:
            rio.set_tec_setpoint_C(float(tec_setpoint_C))
            log.info("filter cavity: RIO TEC setpoint -> %.3f °C", tec_setpoint_C)
        if current_mA is not None:
            target = round(float(current_mA), 1)  # the module's resolution is 0.1 mA
            now = rio.diode_current_mA(volatile=True)
            steps = max(int(math.ceil(abs(target - now) / self.RIO_STEP_MA)), 1)
            for index in range(1, steps + 1):
                rio.set_diode_current_mA(round(now + (target - now) * index / steps, 1))
                if not self.controller.sim:
                    time.sleep(self.RIO_STEP_S)
            log.info("filter cavity: RIO current %.1f -> %.1f mA", now, target)
        return self.rio_status()

    # ----------------------------------------------------------- cavity TEC

    def tec_status(self) -> dict:
        tec = self._device(self.TEC)
        low, high = tec.temperature_limits_C()
        return {
            **tec.status(),
            "limit_low_C": max(low, tec.SETPOINT_MIN_C),
            "limit_high_C": min(high, tec.SETPOINT_MAX_C),
        }

    def set_tec(self, setpoint_C: float | None = None, output: bool | None = None) -> dict:
        tec = self._device(self.TEC)
        if setpoint_C is not None:
            tec.set_setpoint_C(setpoint_C)  # checks the unit's own limits
        if output is not None:
            tec.set_output(bool(output))
        return self.tec_status()

    # ---------------------------------------------------------------- piezo

    def piezo_status(self) -> dict:
        return self._device(self.PIEZO).status()

    def set_piezo(self, voltage_V: float) -> dict:
        piezo = self._device(self.PIEZO)
        piezo.set_voltage_V(voltage_V)
        return piezo.status()

    # ---------------------------------------------------------------- servo

    def _servo(self):
        if self.servo is None:
            self._device(self.SRS)  # raises FcUnavailable with the reason
            raise FcUnavailable("SRS SIM900 came online after startup; restart the server")
        return self.servo

    def _note_limit_hit(self, output_V: float) -> None:
        servo = self.servo
        if self._limit_hit or not math.isfinite(output_V):
            return
        if (
            output_V >= servo.manual_output_max - self.SERVO_RAIL_TOL_V
            or output_V <= servo.manual_output_min + self.SERVO_RAIL_TOL_V
        ):
            self._limit_hit = True
            log.error(
                "filter cavity lock hit its output limit (%.3f V of %.1f..%.1f V); "
                "re-center with the piezo offset / cavity TEC and re-lock",
                output_V,
                servo.manual_output_min,
                servo.manual_output_max,
            )

    def servo_status(self) -> dict:
        servo = self._servo()
        mode = servo.output_mode
        output_V = servo.output_V
        if mode == "PID":
            self._note_limit_hit(output_V)
        return {
            "slot": self.servo_slot,
            "mode": mode,
            "output_V": output_V,
            "input_V": servo.measure_input_V,
            "manual_V": servo.manual_output_V,
            "setpoint_V": servo.setpoint_V,
            "prop_gain": servo.proportional_gain,
            "intg_gain": servo.integral_gain,
            "out_min_V": servo.manual_output_min,
            "out_max_V": servo.manual_output_max,
            "limit_hit": self._limit_hit,
        }

    def set_servo(
        self,
        setpoint_V: float | None = None,
        prop_gain: float | None = None,
        intg_gain: float | None = None,
        manual_V: float | None = None,
    ) -> dict:
        servo = self._servo()
        if manual_V is not None:
            if servo.output_mode == "PID":
                raise FcRefused(
                    "the cavity lock is engaged; unlock before moving the manual output"
                )
            servo.manual_output_V = manual_V  # checks the software window
        if setpoint_V is not None:
            servo.setpoint_V = setpoint_V
        if prop_gain is not None:
            servo.proportional_gain = prop_gain
        if intg_gain is not None:
            servo.integral_gain = intg_gain
        return self.servo_status()

    def set_lock(self, engage: bool) -> dict:
        """Engage / release the lock at the operator's panel settings.

        Engaging copies the manual output into the output offset so the
        PID takes over where the operator parked the piezo (bumpless),
        pins the SIM960's hardware output limits to the configured
        window, and enables P + I + offset (D off) — the old 2022
        recipe. Releasing parks the live PID output into the manual
        output first, so the piezo holds where the lock left it.
        """
        servo = self._servo()
        if engage:
            servo.setpoint_ramping_on = False  # else setpoint edits crawl (see the IM lock)
            servo.output_upper_limit_V = servo.manual_output_max
            servo.output_lower_limit_V = servo.manual_output_min
            servo.output_offset_V = servo.manual_output_V
            servo.offset_on = True
            servo.proportional_on = True
            servo.integral_on = True
            servo.derivative_on = False
            servo.output_mode = "PID"
            self._limit_hit = False  # a fresh engage starts a new lock period
            log.info("filter cavity: lock ENGAGED (slot %s)", self.servo_slot)
        else:
            output_V = servo.output_V
            output_V = min(max(output_V, servo.manual_output_min), servo.manual_output_max)
            servo.manual_output_V = output_V
            servo.output_mode = "MAN"
            log.info("filter cavity: lock released, output parked at %.3f V", output_V)
        return self.servo_status()

    # ---------------------------------------------------------------- scope

    def scope_setup(self, trigger_source: str | int = "EXT") -> dict:
        """Frame one rising half of the laser ramp on the scope: trigger
        on the function generator's sync output (rising edge — the ramp
        crossing its offset on the way up), trigger point mid-screen,
        ten divisions spanning half a ramp period. The scope coerces the
        time base to its 1-2.5-5 steps; the read-back says what it took.
        """
        scope = self._device(self.SCOPE)
        ramp = self.ramp_status()
        period_s = 1.0 / ramp["frequency_Hz"]
        source = str(trigger_source).strip().upper()
        with self._visa_lock:
            scope.set_trigger_source("EXT" if source == "EXT" else int(source.removeprefix("CH")))
            scope.set_trigger_slope(rising=True)
            scope.time_scale_s = period_s / 20.0
            scope.time_position_s = 0.0
            return {"time_scale_s": scope.time_scale_s, "trigger_source": scope.trigger_source()}

    #: Live-view frames that may reuse one capture's scope scaling.
    LIVE_SCALING_FRAMES = 4

    def scope_grab(self, channels=(1, 2), live: bool = False) -> dict:
        """One coherent capture of the given scope channels.

        ``live`` marks a frame of a continuous view: the scope's
        volts/time scaling is then re-read only every fifth frame
        (2 channels: 1.2 s instead of 1.9 s), so a front-panel knob turn
        can leave a few frames mis-scaled. A single grab always reads it.

        ``x_ramp_V`` maps each sample onto the ramp voltage, for plotting
        the cavity against laser tuning instead of time. It assumes the
        :meth:`scope_setup` trigger arrangement (t = 0 at the ramp's
        rising offset crossing) and is null outside that rising half —
        and absent entirely unless the ramp generator is ramping.
        """
        scope = self._device(self.SCOPE)
        with self._visa_lock:
            time_s, traces = scope.capture(
                channels, reuse_scaling_frames=self.LIVE_SCALING_FRAMES if live else 0
            )
        payload = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "t_s": time_s.tolist(),
            "traces": {str(channel): volts.tolist() for channel, volts in traces.items()},
        }
        try:
            ramp = self.ramp_status()
        except InstrumentError:
            ramp = None
        if ramp and ramp["mode"] == "ramp" and ramp["frequency_Hz"] > 0:
            period_s = 1.0 / ramp["frequency_Hz"]
            slope = 2.0 * ramp["amplitude_Vpp"] / period_s  # V/s on the rising half
            payload["x_ramp_V"] = [
                ramp["offset_V"] + slope * t if abs(t) <= period_s / 4 else None for t in time_s
            ]
        return payload
