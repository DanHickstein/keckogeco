"""The engineering GUI's **Filter Cavity** tab.

A workbench for locking the 16 GHz filter cavity to the pump laser
(server side: ``comb/filter_cavity.py``, REST: ``/api/v1/fc/...``).
Top to bottom it follows the locking procedure:

1. **Laser ramp** — ramp the RIO from a function generator; **Scope**
   (bottom) shows the cavity transmission and the PDH error signal
   against that ramp.
2. **RIO laser**, **Cavity TEC**, **Piezo offset** — the coarse and
   fine knobs that walk a resonance to the middle of the ramp.
3. **PDH modulation** — tone frequency, amplitudes, and the
   demodulation phase that shapes the error signal.
4. **Cavity servo** — switch the ramp to *DC hold*, then Lock.

Locking is manual, like the IM bias lock: nothing here searches or
engages on its own.

The tab is self-contained (its own polling and write threads, started
the first time the tab is shown) so the main window only has to add it.
Every section works with its instrument absent: it greys out and says
why. Edits apply on Enter / focus-out and on every arrow step; a box
being edited is never overwritten by a poll.
"""

from __future__ import annotations

import csv
import time
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import prefs
from .theme import ACCENT, MUTED, PLOT_BG
from .widgets import SelectAllSpinBox, StatusLamp

__all__ = ["FilterCavityTab"]

#: scope trace colors, by channel (the instrument's own front-panel colors)
_CHANNEL_COLORS = {1: "#e6c84c", 2: "#4fd1c5", 3: "#c678dd", 4: "#35d07f"}

#: servo lamp turns yellow once the locked output is this close to a limit
SERVO_WARN_MARGIN_V = 1.0


class _Jobs(QThread):
    """Runs queued client calls off the GUI thread, plus an optional
    periodic call while ``active`` (the status poll, the live scope).

    ``done(label, result)`` / ``failed(label, error)`` report each call;
    the periodic call reports under ``periodic_label``.
    """

    done = pyqtSignal(str, object)
    failed = pyqtSignal(str, str)

    def __init__(self, client, periodic=None, periodic_label: str = "", period_ms: int = 2000):
        super().__init__()
        self.client = client
        self.periodic = periodic
        self.periodic_label = periodic_label
        self.period_ms = period_ms
        self.active = False
        self._queue: list[tuple[str, object]] = []
        self._running = True

    def submit(self, label: str, func) -> None:
        self._queue.append((label, func))

    def _call(self, label: str, func) -> None:
        try:
            self.done.emit(label, func(self.client))
        except Exception as exc:  # noqa: BLE001 - reported, keep the thread alive
            self.failed.emit(label, str(exc))

    def run(self) -> None:
        waited_ms = self.period_ms  # first periodic call fires immediately
        while self._running:
            if self._queue:
                self._call(*self._queue.pop(0))
                continue
            if self.periodic is not None and self.active and waited_ms >= self.period_ms:
                self._call(self.periodic_label, self.periodic)
                waited_ms = 0
                continue
            self.msleep(50)
            waited_ms += 50

    def stop(self) -> None:
        self._running = False
        self.wait(3000)


class _Setting(SelectAllSpinBox):
    """A spin box that writes its value when the user commits it (Enter,
    focus-out, or an arrow step) and otherwise mirrors the instrument.

    ``scale`` converts instrument units to displayed units (MHz boxes
    over a Hz setting). While the box has focus, polls leave it alone.
    """

    def __init__(
        self,
        apply,
        low: float,
        high: float,
        step: float,
        decimals: int,
        units: str,
        tooltip: str = "",
        scale: float = 1.0,
    ):
        super().__init__()
        self._apply = apply
        self._scale = scale
        self.setKeyboardTracking(False)  # no write per keystroke
        # the default minimum is sized for the widest value in range
        # (e.g. "500000.00 1/s"), which made five panels in a row wider
        # than every other tab; real values are much shorter
        self.setMinimumWidth(80)
        self.setRange(low, high)
        self.setSingleStep(step)
        self.setDecimals(decimals)
        self.setSuffix(f" {units}" if units else "")
        if tooltip:
            self.setToolTip(tooltip)
        self.valueChanged.connect(lambda value: self._apply(value / self._scale))

    def show_value(self, value) -> None:
        if value is None or self.hasFocus():
            return
        self.blockSignals(True)
        self.setValue(float(value) * self._scale)
        self.blockSignals(False)

    def set_limits(self, low, high) -> None:
        if low is None or high is None:
            return
        self.blockSignals(True)
        self.setRange(float(low) * self._scale, float(high) * self._scale)
        self.blockSignals(False)


class _Section(QGroupBox):
    """A group box that greys out with a reason while its instrument is
    unavailable. Subclasses fill ``self.form`` and implement ``refresh``."""

    def __init__(self, title: str):
        super().__init__(title)
        outer = QVBoxLayout(self)
        self._reason = QLabel("(waiting for the server …)")
        self._reason.setWordWrap(True)
        self._reason.setStyleSheet(f"color: {MUTED}; font-style: italic;")
        outer.addWidget(self._reason)
        self.body = QWidget()
        self.form = QFormLayout(self.body)
        self.form.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.body)
        outer.addStretch(1)
        self.body.setEnabled(False)

    def update_section(self, payload: dict) -> None:
        """Feed one section of ``GET /fc`` (or a write's read-back)."""
        available = payload.get("available", True)
        self.body.setEnabled(bool(available))
        if not available:
            self._reason.setText(f"(not connected: {payload.get('reason', 'unknown')})")
            self._reason.show()
            return
        self._reason.hide()
        self.refresh(payload)

    def refresh(self, payload: dict) -> None:
        """Show one available section's readouts (subclass hook)."""
        raise NotImplementedError


def _readout(tooltip: str = "") -> QLabel:
    label = QLabel("—")
    if tooltip:
        label.setToolTip(tooltip)
    return label


def _mode_buttons(names: list[tuple[str, str, str]], clicked) -> tuple[QHBoxLayout, dict]:
    """A row of mutually exclusive mode buttons: (key, text, tooltip)."""
    row = QHBoxLayout()
    buttons: dict[str, QPushButton] = {}
    for key, text, tooltip in names:
        button = QPushButton(text)
        button.setToolTip(tooltip)
        button.clicked.connect(lambda _checked, k=key: clicked(k))
        buttons[key] = button
        row.addWidget(button)
    return row, buttons


def _highlight(buttons: dict, active) -> None:
    for key, button in buttons.items():
        button.setStyleSheet(f"color: {ACCENT}; font-weight: bold;" if key == active else "")


class RampPanel(_Section):
    """Laser ramp from the ``fg_ramp`` function generator."""

    def __init__(self, write):
        super().__init__("Laser ramp")
        self.setToolTip("function generator (fg_ramp) driving the RIO laser's modulation input")
        row, self.mode_buttons = _mode_buttons(
            [
                ("ramp", "Ramp", "triangle ramp about the offset (refused while the Pritel is on)"),
                ("dc", "DC hold", "hold the laser at the offset — the state to lock in"),
                ("off", "Off", "generator output off (the laser sees 0 V)"),
            ],
            lambda mode: write(mode=mode),
        )
        self.form.addRow(row)
        self.frequency = _Setting(
            lambda v: write(frequency_Hz=v), 0.1, 1000, 1, 1, "Hz", "ramp repetition rate"
        )
        self.amplitude = _Setting(
            lambda v: write(amplitude_Vpp=v),
            0,
            10,
            0.1,
            3,
            "Vpp",
            "ramp range, peak to peak; offset ± range/2 must stay within ±5 V",
        )
        self.offset = _Setting(
            lambda v: write(offset_V=v),
            -5,
            5,
            0.01,
            3,
            "V",
            "ramp center, and the DC-hold voltage",
        )
        self.form.addRow("Rate", self.frequency)
        self.form.addRow("Range", self.amplitude)
        self.form.addRow("Offset", self.offset)
        self.note = QLabel("")
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"color: {MUTED};")
        self.form.addRow(self.note)

    def refresh(self, payload: dict) -> None:
        mode = payload.get("mode")
        _highlight(self.mode_buttons, mode)
        self.frequency.show_value(payload.get("frequency_Hz"))
        self.amplitude.show_value(payload.get("amplitude_Vpp"))
        self.offset.show_value(payload.get("offset_V"))
        if mode == "other":
            note = f"generator is set to {payload.get('function')} — press a mode to take it over"
        elif payload.get("load_high_z") is False:
            # the usual surprise with these generators: say it on the panel
            note = "volts into 50 Ω — a high-impedance input sees 2× these"
        else:
            note = f"output channel {payload.get('channel', 1)}"
        self.note.setText(note)


class PdhPanel(_Section):
    """PDH modulation + demodulation tones from ``fg_pdh``."""

    def __init__(self, write):
        super().__init__("PDH modulation")
        self.setToolTip("function generator (fg_pdh): ch 1 modulation, ch 2 demodulation LO")
        row, self.onoff_buttons = _mode_buttons(
            [
                ("on", "On", "both tones on: ch 1 → cavity phase modulator, ch 2 → mixer LO"),
                ("off", "Off", "both tones off"),
            ],
            lambda key: write(on=key == "on"),
        )
        self.form.addRow(row)
        self.frequency = _Setting(
            lambda v: write(frequency_Hz=v),
            0.001,
            20,
            0.1,
            3,
            "MHz",
            "modulation frequency (both channels follow)",
            scale=1e-6,
        )
        self.mod_amplitude = _Setting(
            lambda v: write(mod_amplitude_Vpp=v),
            0.001,
            5,
            0.01,
            3,
            "Vpp",
            "ch 1: drive to the cavity phase modulator (sets the sideband depth)",
        )
        self.lo_amplitude = _Setting(
            lambda v: write(lo_amplitude_Vpp=v), 0.001, 3, 0.01, 3, "Vpp", "ch 2: mixer LO level"
        )
        self.phase = _Setting(
            lambda v: write(phase_deg=v),
            -360,
            360,
            5,
            1,
            "°",
            "demodulation phase (ch 2 relative to ch 1): adjust for a clean, "
            "symmetric dispersive error signal",
        )
        self.form.addRow("Frequency", self.frequency)
        self.form.addRow("Modulation", self.mod_amplitude)
        self.form.addRow("LO", self.lo_amplitude)
        self.form.addRow("Demod phase", self.phase)

    def refresh(self, payload: dict) -> None:
        _highlight(self.onoff_buttons, "on" if payload.get("on") else "off")
        self.frequency.show_value(payload.get("frequency_Hz"))
        self.mod_amplitude.show_value(payload.get("mod_amplitude_Vpp"))
        self.lo_amplitude.show_value(payload.get("lo_amplitude_Vpp"))
        self.phase.show_value(payload.get("phase_deg"))


class RioPanel(_Section):
    """Coarse laser tuning: diode current and TEC setpoint."""

    def __init__(self, write):
        super().__init__("RIO laser")
        self.current = _Setting(
            lambda v: write(current_mA=v),
            0,
            170,
            0.1,
            1,
            "mA",
            "diode current (volatile; walked in small steps to avoid mode hops)",
        )
        self.tec = _Setting(
            lambda v: write(tec_setpoint_C=v),
            15,
            35,
            0.01,
            3,
            "°C",
            "laser TEC setpoint (volatile) — the widest tuning knob",
        )
        self.temperature = _readout("measured laser thermistor temperature")
        self.photomonitor = _readout("laser photodiode monitor")
        self.form.addRow("Current", self.current)
        self.form.addRow("TEC setpoint", self.tec)
        self.form.addRow("Temperature", self.temperature)
        self.form.addRow("Photomonitor", self.photomonitor)

    def refresh(self, payload: dict) -> None:
        if payload.get("current_max_mA") is not None:
            self.current.set_limits(0, payload["current_max_mA"])
        self.tec.set_limits(payload.get("tec_min_C"), payload.get("tec_max_C"))
        self.current.show_value(payload.get("current_mA"))
        self.tec.show_value(payload.get("tec_setpoint_C"))
        if payload.get("temperature_C") is not None:
            self.temperature.setText(f"{payload['temperature_C']:.3f} °C")
        if payload.get("photomonitor_V") is not None:
            self.photomonitor.setText(f"{payload['photomonitor_V']:.3f} V")


class CavityPanel(QGroupBox):
    """Cavity tuning: the TEC (coarse) and the piezo DC offset (fine).
    Two independent instruments sharing one box."""

    def __init__(self, write_tec, write_piezo):
        super().__init__("Cavity tuning")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.tec = _TecPanel(write_tec)
        self.piezo = _PiezoPanel(write_piezo)
        for panel in (self.tec, self.piezo):
            panel.setFlat(True)
            layout.addWidget(panel)


class _TecPanel(_Section):
    def __init__(self, write):
        super().__init__("TEC — coarse")
        self.setToolTip("Wavelength Electronics LFI-3751 on the cavity (fc_tec)")
        row, self.onoff_buttons = _mode_buttons(
            [
                ("on", "On", "enable the TEC output"),
                ("off", "Off", "disable the TEC output (the cavity drifts to ambient)"),
            ],
            lambda key: write(output=key == "on"),
        )
        self.form.addRow(row)
        self.setpoint = _Setting(
            lambda v: write(setpoint_C=v), 10, 40, 0.01, 3, "°C", "cavity temperature setpoint"
        )
        self.temperature = _readout("measured cavity temperature")
        self.current = _readout("TE current")
        self.form.addRow("Setpoint", self.setpoint)
        self.form.addRow("Temperature", self.temperature)
        self.form.addRow("TE current", self.current)

    def refresh(self, payload: dict) -> None:
        _highlight(self.onoff_buttons, "on" if payload.get("output") else "off")
        self.setpoint.set_limits(payload.get("limit_low_C"), payload.get("limit_high_C"))
        self.setpoint.show_value(payload.get("setpoint_C"))
        if payload.get("temperature_C") is not None:
            self.temperature.setText(f"{payload['temperature_C']:.3f} °C")
        if payload.get("te_current_A") is not None:
            self.current.setText(f"{payload['te_current_A']:+.3f} A")


class _PiezoPanel(_Section):
    def __init__(self, write):
        super().__init__("Piezo — fine")
        self.setToolTip("Thorlabs MDT694 piezo controller DC offset (fc_piezo)")
        self.voltage = _Setting(
            lambda v: write(voltage_V=v),
            0,
            75,
            0.1,
            2,
            "V",
            "piezo DC offset; the servo's output adds to it through the "
            "controller's external input",
        )
        self.form.addRow("Offset", self.voltage)

    def refresh(self, payload: dict) -> None:
        if payload.get("max_V") is not None:
            self.voltage.set_limits(0, payload["max_V"])
        self.voltage.show_value(payload.get("voltage_V"))


def servo_lamp_state(payload: dict) -> tuple[bool | str, str | None]:
    """Lamp state + rollover text for the cavity servo: off while
    unlocked, red once the engaged lock has hit an output limit (the
    server latches it for the lock period), yellow within 1 V of one."""
    if payload.get("mode") != "PID":
        return False, None
    if payload.get("limit_hit"):
        return "fault", "The cavity lock hit its output limit — re-center and re-lock."
    output, low, high = (payload.get(k) for k in ("output_V", "out_min_V", "out_max_V"))
    if None not in (output, low, high) and min(output - low, high - output) <= SERVO_WARN_MARGIN_V:
        return (
            "warn",
            "The cavity lock is within 1 V of its output limit — re-center "
            "with the piezo offset or the cavity TEC.",
        )
    return True, None


class ServoPanel(_Section):
    """The cavity lock servo (SIM960): manual output, setpoint, PI gains,
    and the Lock button."""

    def __init__(self, write, set_lock):
        super().__init__("Cavity servo")
        self._set_lock = set_lock
        self._locked = False
        status_row = QHBoxLayout()
        self.lamp = StatusLamp("cavity lock")
        self.status = QLabel("—")
        self.lock_button = QPushButton("Lock")
        self.lock_button.clicked.connect(lambda: self._set_lock(not self._locked))
        status_row.addWidget(self.lamp)
        status_row.addWidget(self.status)
        status_row.addWidget(self.lock_button, stretch=1)
        self.form.addRow(status_row)
        self.output = _Setting(
            lambda v: write(manual_V=v),
            -10,
            10,
            0.01,
            3,
            "V",
            "servo output to the piezo controller: manual while unlocked "
            "(the lock starts from here), live PID output while locked",
        )
        self.input_v = _readout("servo measure input — the PDH error signal")
        self.setpoint = _Setting(
            lambda v: write(setpoint_V=v),
            -10,
            10,
            0.001,
            3,
            "V",
            "error-signal level the PID holds (0 = the center of the resonance)",
        )
        self.prop = _Setting(
            lambda v: write(prop_gain=v),
            -1000,
            1000,
            0.1,
            1,
            "",
            "proportional gain; its sign must match the error-signal slope",
        )
        self.intg = _Setting(
            lambda v: write(intg_gain=v), 0.01, 5e5, 100, 2, "1/s", "integral gain"
        )
        self.form.addRow("Output", self.output)
        self.form.addRow("Error signal", self.input_v)
        self.form.addRow("Setpoint", self.setpoint)
        self.form.addRow("P gain", self.prop)
        self.form.addRow("I gain", self.intg)

    def refresh(self, payload: dict) -> None:
        self._locked = payload.get("mode") == "PID"
        self.lamp.set_state(*servo_lamp_state(payload))
        self.status.setText("Locked" if self._locked else "Unlocked")
        self.lock_button.setText("Unlock" if self._locked else "Lock")
        self.lock_button.setToolTip(
            "release the lock; the output holds where the lock left it"
            if self._locked
            else "engage the PID from the present Output value (set the laser ramp "
            "to DC hold first)"
        )
        self.output.setEnabled(not self._locked)
        self.output.set_limits(payload.get("out_min_V"), payload.get("out_max_V"))
        if self._locked:
            # show the live PID output even if the (disabled) box kept focus
            self.output.clearFocus()
        self.output.show_value(payload.get("output_V"))
        self.setpoint.show_value(payload.get("setpoint_V"))
        self.prop.show_value(payload.get("prop_gain"))
        self.intg.show_value(payload.get("intg_gain"))
        if payload.get("input_V") is not None:
            self.input_v.setText(f"{payload['input_V']:+.4f} V")
        if payload.get("slot") is not None:
            self.setTitle(f"Cavity servo (slot {payload['slot']})")


class ScopePanel(QGroupBox):
    """Scope traces — the cavity seen through the laser ramp."""

    def __init__(self, grab, set_live, setup, save):
        super().__init__("Scope (Tektronix TDS2024C)")
        self._last: dict | None = None
        self._curves: dict[int, object] = {}
        layout = QHBoxLayout(self)

        self.plot = None
        try:
            import pyqtgraph as pg
        except ImportError:
            layout.addWidget(QLabel("(pyqtgraph not installed; traces hidden)"), stretch=1)
        else:
            self.plot = pg.PlotWidget()
            self.plot.setBackground(PLOT_BG)
            self.plot.showGrid(x=True, y=True, alpha=0.25)
            self.plot.addLegend(offset=(-10, 10), labelTextColor="#8b96a5")
            layout.addWidget(self.plot, stretch=1)

        controls = QGridLayout()
        self.channel_boxes: dict[int, QCheckBox] = {}
        for index, channel in enumerate((1, 2, 3, 4)):
            box = QCheckBox(f"CH{channel}")
            box.setChecked(channel in (1, 2))
            box.setStyleSheet(f"color: {_CHANNEL_COLORS[channel]};")
            self.channel_boxes[channel] = box
            controls.addWidget(box, index // 2, index % 2)

        self.grab_button = QPushButton("Grab")
        self.grab_button.setToolTip("capture the selected channels once (about 1 s per channel)")
        self.grab_button.clicked.connect(lambda: grab())
        self.live_box = QCheckBox("Live")
        self.live_box.setToolTip(
            "keep grabbing back-to-back while this tab is open (stops when the "
            "tab is hidden or the GUI closes). The scope's scaling is re-read "
            "every fifth frame: after turning a scope knob the plot can be "
            "mis-scaled for a few frames"
        )
        self.live_box.toggled.connect(lambda on: set_live(bool(on)))
        controls.addWidget(self.grab_button, 2, 0)
        controls.addWidget(self.live_box, 2, 1)

        self.x_axis = QComboBox()
        self.x_axis.addItems(["time", "ramp voltage"])
        self.x_axis.setToolTip(
            "plot against time, or against the laser-ramp voltage (needs the ramp "
            "running and the scope triggered on the generator's sync — see Set up)"
        )
        self.x_axis.currentIndexChanged.connect(lambda _i: self.redraw())
        controls.addWidget(QLabel("X axis"), 3, 0)
        controls.addWidget(self.x_axis, 3, 1)

        self.normalize = QCheckBox("Normalize")
        self.normalize.setToolTip(
            "scale every trace to its own peak-to-peak, to compare shapes of "
            "signals with very different sizes"
        )
        self.normalize.toggled.connect(lambda _on: self.redraw())
        controls.addWidget(self.normalize, 4, 0)

        self.trigger = QComboBox()
        self.trigger.addItems(["EXT", "CH1", "CH2", "CH3", "CH4"])
        self.trigger.setToolTip("where the generator's sync output is connected")
        setup_button = QPushButton("Set up")
        setup_button.setToolTip(
            "frame one rising half of the ramp: trigger on this input (rising), "
            "trigger at mid-screen, ten divisions = half a ramp period"
        )
        setup_button.clicked.connect(lambda: setup(self.trigger.currentText()))
        controls.addWidget(self.trigger, 5, 0)
        controls.addWidget(setup_button, 5, 1)

        save_button = QPushButton("Save")
        save_button.setToolTip("save the displayed capture to a CSV file")
        save_button.clicked.connect(lambda: save())
        controls.addWidget(save_button, 6, 0, 1, 2)

        self.info = QLabel("no capture yet")
        self.info.setWordWrap(True)
        self.info.setStyleSheet(f"color: {MUTED};")
        controls.addWidget(self.info, 7, 0, 1, 2)
        controls.setRowStretch(8, 1)

        side = QWidget()
        side.setLayout(controls)
        side.setMaximumWidth(210)
        layout.addWidget(side)

    def channels(self) -> list[int]:
        return [channel for channel, box in self.channel_boxes.items() if box.isChecked()]

    def set_available(self, payload: dict) -> None:
        available = bool(payload.get("available", True))
        self.grab_button.setEnabled(available)
        self.live_box.setEnabled(available)
        if not available:
            self.info.setText(f"(not connected: {payload.get('reason', 'unknown')})")

    def show_capture(self, payload: dict) -> None:
        self._last = payload
        self.redraw()

    @property
    def last_capture(self) -> dict | None:
        return self._last

    def redraw(self) -> None:
        payload = self._last
        if payload is None or self.plot is None:
            return
        import pyqtgraph as pg

        ramp = payload.get("x_ramp_V")
        by_ramp = self.x_axis.currentText() == "ramp voltage" and ramp is not None
        times = payload.get("t_s", [])
        self.plot.setLabel("bottom", "laser ramp (V)" if by_ramp else "time (ms)")
        self.plot.setLabel("left", "normalized" if self.normalize.isChecked() else "signal (V)")
        shown = set()
        for key, volts in payload.get("traces", {}).items():
            channel = int(key)
            shown.add(channel)
            if by_ramp:
                points = [(x, y) for x, y in zip(ramp, volts, strict=False) if x is not None]
            else:
                points = [(t * 1e3, y) for t, y in zip(times, volts, strict=False)]
            xs = [x for x, _ in points]
            ys = [y for _, y in points]
            if self.normalize.isChecked() and ys:
                low, high = min(ys), max(ys)
                span = (high - low) or 1.0
                ys = [(y - low) / span for y in ys]
            curve = self._curves.get(channel)
            if curve is None:
                curve = self.plot.plot(
                    pen=pg.mkPen(_CHANNEL_COLORS[channel], width=1), name=f"CH{channel}"
                )
                self._curves[channel] = curve
            curve.setData(xs, ys)
        for channel, curve in self._curves.items():
            if channel not in shown:
                curve.setData([], [])
        note = payload.get("time", "")
        if self.x_axis.currentText() == "ramp voltage" and ramp is None:
            note += " — no ramp-voltage axis (the ramp generator is not ramping)"
        self.info.setText(note)


class FilterCavityTab(QWidget):
    """The whole tab. ``message`` carries status-bar text for the main
    window; :meth:`stop` must be called when the window closes."""

    message = pyqtSignal(str)

    #: status poll period while the tab is visible
    POLL_MS = 2000

    def __init__(self, client, spectra_dir: Path | None = None):
        super().__init__()
        self._client = client
        self._spectra_dir = spectra_dir
        self._worker: _Jobs | None = None
        self._scope_worker: _Jobs | None = None

        outer = QVBoxLayout(self)
        self.ramp = RampPanel(lambda **s: self._write("ramp", **s))
        self.rio = RioPanel(lambda **s: self._write("rio", **s))
        self.cavity = CavityPanel(
            lambda **s: self._write("tec", **s), lambda **s: self._write("piezo", **s)
        )
        self.pdh = PdhPanel(lambda **s: self._write("pdh", **s))
        self.servo = ServoPanel(lambda **s: self._write("servo", **s), self._set_lock)
        self.scope = ScopePanel(self._grab, self._set_live, self._scope_setup, self._save)
        self._sections = {
            "ramp": self.ramp,
            "rio": self.rio,
            "tec": self.cavity.tec,
            "piezo": self.cavity.piezo,
            "pdh": self.pdh,
            "servo": self.servo,
        }

        top = QHBoxLayout()
        for panel in (self.ramp, self.rio, self.cavity, self.pdh, self.servo):
            top.addWidget(panel, stretch=1)
        outer.addLayout(top)
        outer.addWidget(self.scope, stretch=1)

        self.error = QLabel("")
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #e05252;")
        outer.addWidget(self.error)

    # ------------------------------------------------------------ threading

    def _start_workers(self) -> None:
        if self._worker is not None:
            return
        clone = getattr(self._client, "clone", lambda: self._client)
        self._worker = _Jobs(
            clone(),
            periodic=lambda c: c.fc_status(),
            periodic_label="status",
            period_ms=self.POLL_MS,
        )
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()
        # the scope transfer takes seconds: its own thread + connection,
        # so settings writes never queue behind a capture
        self._scope_worker = _Jobs(
            clone(),
            periodic=lambda c: c.fc_scope_grab(self.scope.channels() or [1], live=True),
            periodic_label="grab",
            period_ms=200,
        )
        self._scope_worker.done.connect(self._on_done)
        self._scope_worker.failed.connect(self._on_failed)
        self._scope_worker.start()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().showEvent(event)
        self._start_workers()
        self._worker.active = True
        self._scope_worker.active = self.scope.live_box.isChecked()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().hideEvent(event)
        # nothing polls (and no live grabs run) behind a hidden tab
        if self._worker is not None:
            self._worker.active = False
            self._scope_worker.active = False

    def stop(self) -> None:
        for worker in (self._worker, self._scope_worker):
            if worker is not None:
                worker.stop()

    def _submit(self, label: str, func, scope: bool = False) -> None:
        self._start_workers()
        (self._scope_worker if scope else self._worker).submit(label, func)

    # -------------------------------------------------------------- actions

    def _write(self, section: str, **settings) -> None:
        self.message.emit(f"filter cavity: setting {section} {settings} …")
        self._submit(section, lambda c: c.fc_set(section, **settings))

    def _set_lock(self, engage: bool) -> None:
        self.message.emit("filter cavity: engaging the lock …" if engage else "unlocking …")
        self._submit("servo", lambda c: c.fc_lock(engage))

    def _grab(self) -> None:
        channels = self.scope.channels()
        if not channels:
            self.error.setText("select at least one scope channel")
            return
        self.scope.info.setText("capturing …")
        self._submit("grab", lambda c: c.fc_scope_grab(channels), scope=True)

    def _set_live(self, on: bool) -> None:
        self._start_workers()
        self._scope_worker.active = on and self.isVisible()

    def _scope_setup(self, trigger_source: str) -> None:
        self._submit("scope setup", lambda c: c.fc_scope_setup(trigger_source), scope=True)

    def _save(self) -> None:
        capture = self.scope.last_capture
        if capture is None:
            self.error.setText("nothing to save: grab a scope capture first")
            return
        directory = self._spectra_dir or prefs.GUI_CONFIG_PATH.parent.parent / "spectra"
        directory.mkdir(parents=True, exist_ok=True)
        default = directory / time.strftime("fc_scope_%Y-%m-%d_%H%M%S.csv")
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save scope capture", str(default), "CSV files (*.csv)"
        )
        if path:
            self.save_capture(Path(path), capture)
            self.message.emit(f"scope capture saved to {path}")

    @staticmethod
    def save_capture(path: Path, capture: dict) -> None:
        """Write one capture as CSV: time, the ramp-voltage axis when the
        capture has one, then a column per channel."""
        channels = sorted(capture.get("traces", {}), key=int)
        ramp = capture.get("x_ramp_V")
        header = ["t_s"] + (["ramp_V"] if ramp is not None else []) + [f"ch{c}_V" for c in channels]
        with open(path, "w", newline="", encoding="utf-8") as f:
            f.write(f"# filter cavity scope capture, {capture.get('time', '')}\n")
            writer = csv.writer(f)
            writer.writerow(header)
            for index, t in enumerate(capture.get("t_s", [])):
                row = [t]
                if ramp is not None:
                    row.append("" if ramp[index] is None else ramp[index])
                row += [capture["traces"][c][index] for c in channels]
                writer.writerow(row)

    # -------------------------------------------------------------- results

    def _on_done(self, label: str, result) -> None:
        if not isinstance(result, dict):
            return
        self.error.setText("")
        if label == "status":
            self.update_status(result)
        elif label == "grab":
            self.scope.show_capture(result)
        elif label == "scope setup":
            scale = result.get("time_scale_s")
            self.message.emit(
                f"scope set up: {scale * 1e3:g} ms/div, trigger {result.get('trigger_source')}"
                if scale
                else "scope set up"
            )
        elif label in self._sections:
            self._sections[label].update_section(result)  # a write's read-back
            self.message.emit(f"filter cavity: {label} updated")

    def _on_failed(self, label: str, error: str) -> None:
        if label == "status":
            self.error.setText(f"filter cavity status unavailable: {error}")
            return
        if label == "grab":
            # a failed live grab must not hammer the scope in a tight loop
            self.scope.live_box.setChecked(False)
            self.scope.info.setText("capture failed")
        self.error.setText(f"{label}: {error}")
        self.message.emit(f"filter cavity {label} FAILED: {error}")

    def update_status(self, status: dict) -> None:
        """Feed a ``GET /fc`` payload to every section."""
        for key, panel in self._sections.items():
            if key in status:
                panel.update_section(status[key])
        if "scope" in status:
            self.scope.set_available(status["scope"])
