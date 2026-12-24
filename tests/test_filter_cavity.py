"""Filter-cavity lock workbench: the two new drivers, the driver
additions it needs, the REST surface (against a --sim controller), and
the GUI tab (offscreen, fake client)."""

import importlib.util
import pathlib

import numpy as np
import pytest
from fastapi.testclient import TestClient

from keckogeco.config import DeviceConfig, load_config
from keckogeco.drivers.errors import InstrumentError, ResponseError
from keckogeco.drivers.keysight_fg33500 import KeysightFG33500
from keckogeco.drivers.piezo_mdt694 import MDT694
from keckogeco.drivers.tds2024c import TDS2024C
from keckogeco.drivers.tec_lfi3751 import LFI3751, _fcs, _packet
from keckogeco.server.app import create_app

EXAMPLE = pathlib.Path(__file__).parent.parent / "config" / "instruments.example.toml"
FC = "/api/v1/fc"


def make(cls, key, driver, **options):
    cfg = DeviceConfig(key=key, driver=driver, address="ASRL1::INSTR", options=options)
    inst = cls.from_config(cfg, sim=True)
    inst.connect()
    return inst


# ------------------------------------------------------------------ drivers


def test_lfi3751_packet_format():
    """Fixed-width packet: !, unit, address, type, code, signed data, FCS."""
    packet = _packet("01", 3, 20.5, read=False)
    assert packet[:-2] == "!101203+020.500"
    assert packet[-2:] == _fcs(packet[:-2])
    assert _packet("01", 8, -0.6)[7:15] == "-000.600"
    assert len(_fcs("\x01")) == 2  # always two hex digits (the old code dropped a leading 0)
    with pytest.raises(ValueError, match="fit"):
        _packet("01", 3, 1000.0)


def test_lfi3751_setpoint_output_and_limits():
    tec = make(LFI3751, "fc_tec", "tec_lfi3751")
    assert tec.model == "LFI-3751"
    assert tec.output is False
    tec.set_setpoint_C(20.5)
    tec.set_output(True)
    status = tec.status()
    assert status["setpoint_C"] == pytest.approx(20.5)
    assert status["temperature_C"] == pytest.approx(20.5)  # sim follows the setpoint
    assert status["output"] is True
    assert tec.current_limits_A() == pytest.approx((-0.6, 0.0))
    # the sim unit's own high limit is 35.1 C: tighter than the driver's 40
    with pytest.raises(ValueError, match="outside"):
        tec.set_setpoint_C(36.0)
    with pytest.raises(ValueError, match="outside"):
        tec.set_setpoint_C(5.0)
    assert tec.setpoint_C == pytest.approx(20.5)  # refused writes never reached the unit


def test_lfi3751_skips_stale_reply_and_checks_checksum():
    tec = make(LFI3751, "fc_tec", "tec_lfi3751")
    good = tec.transport.query(_packet("01", 1))
    stale = tec.transport.query(_packet("01", 5))
    replies = iter([stale, good])
    tec.transport.query = lambda _cmd: next(replies)
    tec.transport.read = lambda: next(replies)
    assert tec.temperature_C == pytest.approx(25.0)  # the code-05 reply was skipped

    # a corrupted packet is retried once over a fresh connection (the base
    # class's reconnect-once), then reported
    tec.transport.query = lambda _cmd: good[:-2] + "00"
    with pytest.raises(InstrumentError, match="checksum"):
        _ = tec.temperature_C


def test_lfi3751_rs232_address_option():
    tec = make(LFI3751, "fc_tec", "tec_lfi3751", rs232_address=7)
    _ = tec.setpoint_C
    assert tec.transport.sent[-1].startswith("!1071")


def test_mdt694_voltage_roundtrip_and_ceiling():
    piezo = make(MDT694, "fc_piezo", "piezo_mdt694")
    piezo.set_voltage_V(35.6)
    assert "XV35.60" in piezo.transport.sent
    assert piezo.voltage_V == pytest.approx(35.6)
    with pytest.raises(ValueError, match="outside"):
        piezo.set_voltage_V(80.0)  # default software ceiling is 75 V
    with pytest.raises(ValueError, match="outside"):
        piezo.set_voltage_V(-1.0)
    assert make(MDT694, "fc_piezo", "piezo_mdt694", max_V=150).max_V == 150.0


@pytest.mark.parametrize(
    ("reply", "volts"),
    [("[ 12.34]", 12.34), ("XR?\r*[12.34]", 12.34), ("> 12.34", 12.34), ("*[  0.00]", 0.0)],
)
def test_mdt694_reply_parsing_tolerates_echo_and_prompt(reply, volts):
    """The real reply format is unverified: accept a bracketed number
    with echo/prompt text around it, or a bare number."""
    piezo = make(MDT694, "fc_piezo", "piezo_mdt694")
    piezo.transport.responses["XR?"] = reply
    assert piezo.voltage_V == pytest.approx(volts)
    piezo.transport.responses["XR?"] = "*"
    with pytest.raises(ResponseError):
        _ = piezo.voltage_V


def test_keysight_ramp_symmetry_and_phase_sync():
    fg = make(KeysightFG33500, "fg_ramp", "keysight_fg33500")
    fg.set_function(1, "ramp")
    fg.set_ramp_symmetry_pct(1, 50)
    assert fg.ramp_symmetry_pct(1) == pytest.approx(50.0)
    assert fg.function(1) == "RAMP"  # the symmetry command did not clobber FUNC
    with pytest.raises(ValueError, match="symmetry"):
        fg.set_ramp_symmetry_pct(1, 120)
    fg.sync_phase()
    assert "SOUR1:PHAS:SYNC" in fg.transport.sent
    assert fg.phase_deg(1) == pytest.approx(0.0)  # ...nor the phase offset


def test_scope_capture_freezes_then_resumes():
    scope = make(TDS2024C, "scope", "tds2024c")
    time_s, traces = scope.capture([1, 2])
    assert sorted(traces) == [1, 2]
    assert len(time_s) == len(traces[1]) == 2500
    sent = scope.transport.sent
    stop, run = sent.index("ACQ:STATE STOP"), sent.index("ACQ:STATE RUN")
    assert any(cmd.startswith("DAT:ENC RIB") for cmd in sent)  # binary, not ASCII
    assert "WFMP?" not in sent  # the 1 s full preamble is never asked for
    # binary and ASCII transfers decode to the same volts
    assert np.allclose(traces[2], scope.get_trace(2)[1])
    assert traces[2].max() == pytest.approx(2.5)
    sent = scope.transport.sent
    # both channels were read from the one frozen record
    first = [i for i, cmd in enumerate(sent) if cmd.startswith("DAT:SOU CH1")][0]
    second = [i for i, cmd in enumerate(sent) if cmd.startswith("DAT:SOU CH2")][0]
    assert stop < first < second < run
    scope.set_trigger_source("EXT")
    assert scope.trigger_source() == "EXT"
    scope.set_trigger_source(3)
    assert scope.trigger_source() == "CH3"


def test_scope_live_capture_reuses_scaling_for_a_few_frames():
    scope = make(TDS2024C, "scope", "tds2024c")
    asks = lambda: sum("WFMP:" in cmd for cmd in scope.transport.sent)  # noqa: E731

    _, fresh = scope.capture([1, 2], reuse_scaling_frames=2)
    assert asks() == 3  # two channels' vertical scaling + the time axis
    for _ in range(2):
        time_s, reused = scope.capture([1, 2], reuse_scaling_frames=2)
        assert np.allclose(reused[1], fresh[1]) and len(time_s) == 2500
    assert asks() == 3  # ...reused twice
    scope.capture([1, 2], reuse_scaling_frames=2)
    assert asks() == 6  # ...then read again

    # a single grab, a channel not yet read, and a settings change all re-read
    scope.capture([1, 2])
    assert asks() == 9
    scope.capture([1, 3], reuse_scaling_frames=2)
    assert asks() == 12
    scope.set_vertical_scale_V(1, 0.5)
    scope.capture([1, 3], reuse_scaling_frames=2)
    assert asks() == 15
    assert scope.transport.sent[-1] == "ACQ:STATE RUN"


def test_scope_resumes_after_failed_transfer():
    scope = make(TDS2024C, "scope", "tds2024c")
    scope.transport.responses["CURV?"] = "garbage"
    with pytest.raises(ResponseError, match="CURV"):
        scope.capture([1])
    assert scope.transport.sent[-1] == "ACQ:STATE RUN"  # never left frozen


# --------------------------------------------------------------- REST surface


@pytest.fixture
def client():
    app = create_app(load_config(EXAMPLE), sim=True, poll_s=0)
    with TestClient(app) as test_client:
        yield test_client


def test_status_reports_every_section(client):
    status = client.get(FC).json()
    assert set(status) == {"ramp", "pdh", "rio", "tec", "piezo", "servo", "scope"}
    assert all(section["available"] for section in status.values())
    assert status["ramp"]["mode"] == "off"
    assert status["servo"]["slot"] == 1
    assert status["servo"]["mode"] == "MAN"


def test_missing_device_is_a_reason_not_an_error(tmp_path):
    """A rack without the piezo controller still serves the tab: that
    section says why, and writes to it answer 503."""
    text = EXAMPLE.read_text(encoding="utf-8").replace(
        'name = "Filter cavity piezo controller (MDT694)"',
        'name = "Filter cavity piezo controller (MDT694)"\nenabled = false',
    )
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    app = create_app(load_config(path), sim=True, poll_s=0)
    with TestClient(app) as c:
        piezo = c.get(FC).json()["piezo"]
        assert piezo["available"] is False
        assert "fc_piezo" in piezo["reason"]
        assert c.put(f"{FC}/piezo", json={"voltage_V": 10}).status_code == 503
        assert c.get(FC).json()["tec"]["available"] is True  # the rest is unaffected


def test_ramp_modes_and_voltage_limit(client):
    body = client.put(
        f"{FC}/ramp", json={"mode": "ramp", "frequency_Hz": 10, "amplitude_Vpp": 8, "offset_V": 0}
    ).json()
    assert body["mode"] == "ramp"
    assert body["function"] == "RAMP"
    assert body["amplitude_Vpp"] == pytest.approx(8.0)
    fg = client.app.state.controller.device("fg_ramp")
    assert fg.ramp_symmetry_pct(1) == pytest.approx(50.0)  # triangle, no flyback
    # the generator's assumed load is surfaced (50 ohm setting: a high-Z
    # input sees twice the programmed volts)
    assert body["load_high_z"] is False

    # offset + amplitude/2 would reach 6 V: refused, nothing written
    response = client.put(f"{FC}/ramp", json={"offset_V": 2.0})
    assert response.status_code == 400
    assert "±6.00 V" in response.json()["detail"]
    assert fg.offset_V(1) == pytest.approx(0.0)

    # DC hold only parks the offset: 4.5 V is fine without the ramp swing
    body = client.put(f"{FC}/ramp", json={"mode": "dc", "offset_V": 4.5}).json()
    assert (body["mode"], body["function"]) == ("dc", "DC")
    assert fg.output(1) is True
    # ...but going back to the ramp from there would exceed the limit
    assert client.put(f"{FC}/ramp", json={"mode": "ramp"}).status_code == 400

    assert client.put(f"{FC}/ramp", json={"mode": "off"}).json()["mode"] == "off"
    assert fg.output(1) is False
    assert client.put(f"{FC}/ramp", json={"frequency_Hz": 5000}).status_code == 400
    assert client.put(f"{FC}/ramp", json={"mode": "sawtooth"}).status_code == 422


def test_ramp_refused_while_pritel_on(client):
    """Sweeping across the cavity resonance modulates the Pritel's seed
    (the cavity sits upstream of it) — same guard as the IM bias scan."""
    assert client.put("/api/v1/keywords/LFC_PTAMP_ONOFF", json={"value": 1}).status_code == 200
    response = client.put(f"{FC}/ramp", json={"mode": "ramp", "amplitude_Vpp": 2})
    assert response.status_code == 409
    assert "Pritel" in response.json()["detail"]
    assert client.app.state.controller.device("fg_ramp").output(1) is False
    # holding or switching off is never refused
    assert client.put(f"{FC}/ramp", json={"mode": "dc"}).status_code == 200
    assert client.put(f"{FC}/ramp", json={"mode": "off"}).status_code == 200


def test_pdh_tones(client):
    body = client.put(
        f"{FC}/pdh",
        json={
            "on": True,
            "frequency_Hz": 10e6,
            "mod_amplitude_Vpp": 0.1,
            "lo_amplitude_Vpp": 1.0,
            "phase_deg": 45,
        },
    ).json()
    assert body["on"] is True
    assert body["frequency_Hz"] == body["lo_frequency_Hz"] == pytest.approx(10e6)
    assert body["phase_deg"] == pytest.approx(45.0)
    fg = client.app.state.controller.device("fg_pdh")
    assert fg.function(1) == fg.function(2) == "SIN"
    assert fg.phase_deg(1) == pytest.approx(0.0)  # the phase knob is the LO only
    assert "SOUR1:PHAS:SYNC" in fg.transport.sent

    # a frequency change moves both channels and re-syncs the phase
    fg.transport.sent.clear()
    body = client.put(f"{FC}/pdh", json={"frequency_Hz": 4e6}).json()
    assert body["frequency_Hz"] == body["lo_frequency_Hz"] == pytest.approx(4e6)
    assert "SOUR1:PHAS:SYNC" in fg.transport.sent

    assert client.put(f"{FC}/pdh", json={"mod_amplitude_Vpp": 9}).status_code == 400
    assert client.put(f"{FC}/pdh", json={"frequency_Hz": 50e6}).status_code == 400
    assert client.put(f"{FC}/pdh", json={"on": False}).json()["on"] is False


def test_pdh_refuses_to_switch_on_a_leftover_amplitude(client):
    fg = client.app.state.controller.device("fg_pdh")
    fg.set_amplitude_V(2, 8.0)  # left over from another use of the generator
    response = client.put(f"{FC}/pdh", json={"on": True})
    assert response.status_code == 400
    assert "LO amplitude" in response.json()["detail"]
    assert fg.output(1) is False and fg.output(2) is False


def test_rio_coarse_tuning(client):
    body = client.put(f"{FC}/rio", json={"current_mA": 150.0}).json()
    assert body["current_mA"] == pytest.approx(150.0)
    # walked there in 0.5 mA steps from the sim's 145 mA, not jumped
    rio = client.app.state.controller.device("rio")
    current_writes = [frame for frame in rio.transport.sent if frame[12:14] == "1e"]
    assert len(current_writes) == 10
    body = client.put(f"{FC}/rio", json={"tec_setpoint_C": 23.0}).json()
    assert body["tec_setpoint_C"] == pytest.approx(23.0, abs=0.02)
    assert client.put(f"{FC}/rio", json={"current_mA": 250}).status_code == 400
    assert client.put(f"{FC}/rio", json={"tec_setpoint_C": 50}).status_code == 400


def test_cavity_tec_and_piezo(client):
    body = client.put(f"{FC}/tec", json={"setpoint_C": 20.5, "output": True}).json()
    assert body["setpoint_C"] == pytest.approx(20.5)
    assert body["output"] is True
    assert client.put(f"{FC}/tec", json={"setpoint_C": 36}).status_code == 400
    assert client.put(f"{FC}/piezo", json={"voltage_V": 35.6}).json()["voltage_V"] == 35.6
    assert client.put(f"{FC}/piezo", json={"voltage_V": 100}).status_code == 400


def test_servo_lock_is_manual_and_bumpless(client):
    body = client.put(
        f"{FC}/servo",
        json={"manual_V": 2.0, "setpoint_V": 0.0, "prop_gain": -0.2, "intg_gain": 2.5e4},
    ).json()
    assert body["manual_V"] == pytest.approx(2.0)
    assert body["prop_gain"] == pytest.approx(-0.2)
    # outside the 0..7.5 V window into the piezo controller: refused
    assert client.put(f"{FC}/servo", json={"manual_V": 9.0}).status_code == 400

    body = client.post(f"{FC}/lock", json={"engage": True}).json()
    assert body["mode"] == "PID"
    assert body["output_V"] == pytest.approx(2.0)  # started from the manual output
    servo = client.app.state.controller.filter_cavity.servo
    assert servo.output_offset_V == pytest.approx(2.0)
    assert servo.output_upper_limit_V == pytest.approx(7.5)
    assert servo.output_lower_limit_V == pytest.approx(0.0)
    assert servo.proportional_on and servo.integral_on and servo.offset_on
    assert not servo.derivative_on

    # the manual output can't be moved under an engaged lock
    assert client.put(f"{FC}/servo", json={"manual_V": 1.0}).status_code == 409
    # ...but the setpoint stays adjustable
    assert client.put(f"{FC}/servo", json={"setpoint_V": -0.02}).status_code == 200

    body = client.post(f"{FC}/lock", json={"engage": False}).json()
    assert body["mode"] == "MAN"
    assert body["manual_V"] == pytest.approx(2.0)  # parked where the lock left it


def test_servo_limit_hit_latches_until_next_engage(client):
    fc = client.app.state.controller.filter_cavity
    client.put(f"{FC}/servo", json={"manual_V": 7.48})  # within 0.05 V of the rail
    client.post(f"{FC}/lock", json={"engage": True})
    assert client.get(FC).json()["servo"]["limit_hit"] is True
    client.post(f"{FC}/lock", json={"engage": False})
    assert client.get(FC).json()["servo"]["limit_hit"] is True  # still shown after unlock
    client.put(f"{FC}/servo", json={"manual_V": 3.0})
    client.post(f"{FC}/lock", json={"engage": True})
    assert fc._limit_hit is False  # a fresh engage starts a new lock period


def test_servo_never_touches_the_im_slot(client):
    """Slot 1 is the cavity servo, slot 3 the IM bias servo: engaging one
    must leave the other alone."""
    before = client.get("/api/v1/im").json()
    client.put(f"{FC}/servo", json={"manual_V": 2.0, "prop_gain": -0.2})
    client.post(f"{FC}/lock", json={"engage": True})
    assert client.get("/api/v1/im").json() == before


def test_scope_setup_and_grab(client):
    client.put(
        f"{FC}/ramp", json={"mode": "ramp", "frequency_Hz": 10, "amplitude_Vpp": 8, "offset_V": 0.5}
    )
    setup = client.post(f"{FC}/scope/setup", json={"trigger_source": "EXT"}).json()
    assert setup["trigger_source"] == "EXT"
    assert setup["time_scale_s"] == pytest.approx(0.005)  # 10 div = half of the 100 ms period

    body = client.post(f"{FC}/scope/grab", json={"channels": [1, 2]}).json()
    assert sorted(body["traces"]) == ["1", "2"]
    assert len(body["t_s"]) == len(body["traces"]["1"]) == len(body["x_ramp_V"]) == 2500
    # t = 0 is the ramp crossing its offset on the way up; 8 Vpp over half
    # of 100 ms is 160 V/s
    center = body["t_s"].index(min(body["t_s"], key=abs))
    assert body["x_ramp_V"][center] == pytest.approx(0.5)
    assert body["x_ramp_V"][-1] - body["x_ramp_V"][0] == pytest.approx(
        160.0 * (body["t_s"][-1] - body["t_s"][0])
    )

    # no ramp running -> a time axis only
    client.put(f"{FC}/ramp", json={"mode": "dc"})
    assert "x_ramp_V" not in client.post(f"{FC}/scope/grab", json={"channels": [1]}).json()
    assert client.post(f"{FC}/scope/grab", json={"channels": [5]}).status_code == 400
    assert client.post(f"{FC}/scope/grab", json={"channels": []}).status_code == 422


def test_ramp_axis_is_null_outside_the_rising_half():
    """Samples beyond a quarter period from the trigger are on the
    falling half: they carry no ramp voltage."""
    from keckogeco.comb.filter_cavity import FilterCavity

    app = create_app(load_config(EXAMPLE), sim=True, poll_s=0)
    with TestClient(app) as c:
        # 1 kHz ramp: quarter period 0.25 ms, the sim record spans +/-1.25 ms
        c.put(f"{FC}/ramp", json={"mode": "ramp", "frequency_Hz": 1000, "amplitude_Vpp": 2})
        body = c.post(f"{FC}/scope/grab", json={"channels": [1]}).json()
    inside = [x for t, x in zip(body["t_s"], body["x_ramp_V"], strict=True) if abs(t) <= 2.4e-4]
    outside = [x for t, x in zip(body["t_s"], body["x_ramp_V"], strict=True) if abs(t) > 2.6e-4]
    assert inside and all(x is not None for x in inside)
    assert outside and all(x is None for x in outside)
    assert max(inside) <= 1.0 + 1e-6  # never past the ramp's own peak
    assert FilterCavity.RAMP_SYMMETRY_PCT == 50.0  # the mapping assumes a triangle


def test_writes_locked_during_an_action_but_unlock_is_not(client, monkeypatch):
    """Like keyword writes, settings are refused while a comb transition
    runs — except releasing the lock, which is never refused."""
    from keckogeco.comb.actions import ActionExecutor

    client.post(f"{FC}/lock", json={"engage": True})
    monkeypatch.setattr(ActionExecutor, "running", property(lambda self: True))
    for section, body in (
        ("ramp", {"mode": "dc"}),
        ("pdh", {"on": False}),
        ("rio", {"current_mA": 150}),
        ("tec", {"output": False}),
        ("piezo", {"voltage_V": 1}),
        ("servo", {"setpoint_V": 0.1}),
    ):
        assert client.put(f"{FC}/{section}", json=body).status_code == 409, section
    assert client.post(f"{FC}/lock", json={"engage": True}).status_code == 409
    assert client.post(f"{FC}/lock", json={"engage": False}).json()["mode"] == "MAN"


# ------------------------------------------------------------------------ GUI


class FakeFcClient:
    """Records the tab's calls; answers like the server's read-backs."""

    def __init__(self):
        self.calls: list[tuple] = []

    def clone(self):
        return self

    def fc_set(self, section, **settings):
        self.calls.append((section, settings))
        return {"available": True, **settings}

    def fc_lock(self, engage):
        self.calls.append(("lock", engage))
        return {"mode": "PID" if engage else "MAN", "output_V": 2.0, "slot": 1}


STATUS = {
    "ramp": {
        "available": True,
        "mode": "ramp",
        "function": "RAMP",
        "channel": 1,
        "frequency_Hz": 10.0,
        "amplitude_Vpp": 8.0,
        "offset_V": 0.25,
    },
    "pdh": {
        "available": True,
        "on": True,
        "frequency_Hz": 10e6,
        "mod_amplitude_Vpp": 0.1,
        "lo_amplitude_Vpp": 1.0,
        "phase_deg": 45.0,
    },
    "rio": {"available": False, "reason": "device 'rio' unavailable: disabled"},
    "tec": {
        "available": True,
        "setpoint_C": 20.5,
        "temperature_C": 20.52,
        "te_current_A": -0.12,
        "output": True,
        "limit_low_C": 10.0,
        "limit_high_C": 35.1,
    },
    "piezo": {"available": True, "voltage_V": 35.6, "max_V": 75.0},
    "servo": {
        "available": True,
        "slot": 1,
        "mode": "MAN",
        "output_V": 2.0,
        "input_V": 0.01,
        "setpoint_V": 0.0,
        "prop_gain": -0.2,
        "intg_gain": 25000.0,
        "out_min_V": 0.0,
        "out_max_V": 7.5,
        "limit_hit": False,
    },
    "scope": {"available": True},
}


#: the tab tests need PyQt6 and pytest-qt (the "gui" extra), which the CI
#: "dev" install does not have; a skip mark is evaluated before fixtures
#: are resolved, so the missing ``qtbot`` fixture is never looked up there
needs_qt = pytest.mark.skipif(
    importlib.util.find_spec("PyQt6") is None or importlib.util.find_spec("pytestqt") is None,
    reason="needs PyQt6 and pytest-qt",
)


@pytest.fixture
def tab(qtbot):
    from keckogeco.gui.filter_cavity import FilterCavityTab

    widget = FilterCavityTab(FakeFcClient())
    qtbot.addWidget(widget)
    yield widget
    widget.stop()


@needs_qt
def test_tab_shows_status_and_greys_out_missing_devices(tab):
    tab.update_status(STATUS)
    assert tab.ramp.offset.value() == pytest.approx(0.25)
    assert tab.ramp.note.text() == "output channel 1"
    tab.ramp.update_section({**STATUS["ramp"], "load_high_z": False})
    assert "2×" in tab.ramp.note.text()  # the 50 ohm-setting warning
    assert tab.pdh.frequency.value() == pytest.approx(10.0)  # shown in MHz
    assert tab.cavity.tec.setpoint.maximum() == pytest.approx(35.1)  # the unit's own limit
    assert tab.cavity.piezo.voltage.value() == pytest.approx(35.6)
    assert tab.servo.status.text() == "Unlocked"
    assert tab.servo.output.isEnabled()
    # the RIO is not connected: its section is disabled and says why
    assert not tab.rio.body.isEnabled()
    assert "disabled" in tab.rio._reason.text()


@needs_qt
def test_tab_writes_only_the_edited_setting(tab, qtbot):
    tab.update_status(STATUS)
    client = tab._client
    tab.ramp.offset.setValue(0.5)  # an arrow step / committed edit
    tab.pdh.frequency.setValue(4.0)  # MHz box -> Hz on the wire
    tab.ramp.mode_buttons["dc"].click()
    qtbot.waitUntil(lambda: len(client.calls) == 3, timeout=3000)
    assert client.calls == [
        ("ramp", {"offset_V": 0.5}),
        ("pdh", {"frequency_Hz": pytest.approx(4e6)}),
        ("ramp", {"mode": "dc"}),
    ]
    # a status refresh is not a user edit: nothing more is written
    tab.update_status(STATUS)
    assert len(client.calls) == 3


@needs_qt
def test_tab_lock_button_and_limit_lamp(tab, qtbot):
    from keckogeco.gui.filter_cavity import servo_lamp_state

    tab.update_status(STATUS)
    tab.servo.lock_button.click()
    qtbot.waitUntil(lambda: ("lock", True) in tab._client.calls, timeout=3000)
    qtbot.waitUntil(lambda: tab.servo.status.text() == "Locked", timeout=3000)
    assert tab.servo.lock_button.text() == "Unlock"
    assert not tab.servo.output.isEnabled()  # the PID owns the output now

    locked = {**STATUS["servo"], "mode": "PID"}
    assert servo_lamp_state(STATUS["servo"]) == (False, None)
    assert servo_lamp_state(locked)[0] is True
    assert servo_lamp_state({**locked, "output_V": 6.8})[0] == "warn"  # within 1 V of 7.5
    assert servo_lamp_state({**locked, "output_V": 0.4})[0] == "warn"  # ...or of 0
    assert servo_lamp_state({**locked, "limit_hit": True})[0] == "fault"


@needs_qt
def test_tab_scope_axes_and_csv(tab, tmp_path):
    capture = {
        "time": "2026-12-21T09:00:00",
        "t_s": [-0.002, -0.001, 0.0, 0.001, 0.002],
        "traces": {"1": [0.0, 0.1, 2.0, 0.1, 0.0], "2": [0.0, -0.5, 0.0, 0.5, 0.0]},
        "x_ramp_V": [None, -0.16, 0.0, 0.16, None],
    }
    tab.scope.show_capture(capture)
    if tab.scope.plot is not None:
        xs, ys = tab.scope._curves[1].getData()
        assert list(xs) == pytest.approx([-2.0, -1.0, 0.0, 1.0, 2.0])  # ms
        tab.scope.x_axis.setCurrentText("ramp voltage")
        xs, ys = tab.scope._curves[1].getData()
        assert list(xs) == pytest.approx([-0.16, 0.0, 0.16])  # nulls dropped
        tab.scope.normalize.setChecked(True)
        _xs, ys = tab.scope._curves[2].getData()
        assert (min(ys), max(ys)) == pytest.approx((0.0, 1.0))

    path = tmp_path / "capture.csv"
    tab.save_capture(path, capture)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[1] == "t_s,ramp_V,ch1_V,ch2_V"
    assert lines[2] == "-0.002,,0.0,0.0"  # no ramp voltage on the falling half
    assert lines[4] == "0.0,0.0,2.0,0.0"


@needs_qt
def test_tab_reports_failures_and_stops_live_grabs(tab):
    tab.scope.live_box.setChecked(True)
    tab._on_failed("grab", "scope timed out")
    assert not tab.scope.live_box.isChecked()  # no tight retry loop on a dead scope
    assert "scope timed out" in tab.error.text()
    tab._on_failed("ramp", "the Pritel amplifier is ON")
    assert "Pritel" in tab.error.text()
