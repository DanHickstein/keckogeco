"""REST surface of the filter-cavity lock workbench (``/api/v1/fc/...``).

Engineering-GUI endpoints, like the OSA and IM-scan ones: none of this
is part of the KTL keyword contract. Kept out of ``app.py`` only for
size; :func:`register` is called from ``create_app``.

Every section answers with its read-back, so the GUI shows what the
instrument accepted. Status codes: 400 = value refused by a limit,
409 = refused by a safe-guard (Pritel on, lock engaged, action
running), 502 = the instrument did not answer, 503 = the instrument is
not configured / offline.
"""

from __future__ import annotations

from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from keckogeco.comb.filter_cavity import FcRefused, FcUnavailable, FilterCavity
from keckogeco.drivers.errors import InstrumentError

__all__ = ["register"]


class RampRequest(BaseModel):
    """Laser ramp from the ``fg_ramp`` generator; omitted fields keep
    the generator's present value."""

    mode: Literal["ramp", "dc", "off"] | None = None
    frequency_Hz: float | None = None
    amplitude_Vpp: float | None = None
    offset_V: float | None = None


class PdhRequest(BaseModel):
    """PDH modulation (ch 1) + demodulation LO (ch 2) on ``fg_pdh``."""

    on: bool | None = None
    frequency_Hz: float | None = None
    mod_amplitude_Vpp: float | None = None
    lo_amplitude_Vpp: float | None = None
    phase_deg: float | None = None


class RioRequest(BaseModel):
    current_mA: float | None = None
    tec_setpoint_C: float | None = None


class TecRequest(BaseModel):
    setpoint_C: float | None = None
    output: bool | None = None


class PiezoRequest(BaseModel):
    voltage_V: float


class ServoRequest(BaseModel):
    """Partial update of the cavity servo (SIM960); bounds mirror the
    module's documented ranges, the manual output is further limited to
    the configured window."""

    setpoint_V: float | None = Field(None, ge=-10.0, le=10.0)
    prop_gain: float | None = Field(None, ge=-1000.0, le=1000.0)
    intg_gain: float | None = Field(None, ge=0.01, le=5e5)
    manual_V: float | None = Field(None, ge=-10.0, le=10.0)


class LockRequest(BaseModel):
    engage: bool


class ScopeGrabRequest(BaseModel):
    channels: list[int] = Field(default=[1, 2], min_length=1, max_length=4)
    live: bool = False


class ScopeSetupRequest(BaseModel):
    trigger_source: Literal["EXT", "CH1", "CH2", "CH3", "CH4"] = "EXT"


def register(app: FastAPI, controller, prefix: str, auth, refuse_during_action) -> None:
    """Attach the ``/fc`` routes to ``app``."""

    def workbench() -> FilterCavity:
        fc = controller.filter_cavity
        if fc is None:
            raise HTTPException(status_code=503, detail="controller not started")
        return fc

    def run(operation):
        """Call into the workbench, mapping its errors to HTTP codes."""
        try:
            return operation()
        except FcUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except FcRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except InstrumentError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    def given(body: BaseModel) -> dict:
        return body.model_dump(exclude_none=True)

    @app.get(f"{prefix}/fc", dependencies=[auth])
    def fc_status() -> dict:
        """All sections at once; an unreachable section reports
        ``available: false`` with the reason instead of failing the call."""
        return workbench().status()

    @app.put(f"{prefix}/fc/ramp", dependencies=[auth])
    def fc_ramp(body: RampRequest) -> dict:
        refuse_during_action()
        return run(lambda: workbench().set_ramp(**given(body)))

    @app.put(f"{prefix}/fc/pdh", dependencies=[auth])
    def fc_pdh(body: PdhRequest) -> dict:
        refuse_during_action()
        return run(lambda: workbench().set_pdh(**given(body)))

    @app.put(f"{prefix}/fc/rio", dependencies=[auth])
    def fc_rio(body: RioRequest) -> dict:
        refuse_during_action()
        return run(lambda: workbench().set_rio(**given(body)))

    @app.put(f"{prefix}/fc/tec", dependencies=[auth])
    def fc_tec(body: TecRequest) -> dict:
        refuse_during_action()
        return run(lambda: workbench().set_tec(**given(body)))

    @app.put(f"{prefix}/fc/piezo", dependencies=[auth])
    def fc_piezo(body: PiezoRequest) -> dict:
        refuse_during_action()
        return run(lambda: workbench().set_piezo(body.voltage_V))

    @app.put(f"{prefix}/fc/servo", dependencies=[auth])
    def fc_servo(body: ServoRequest) -> dict:
        refuse_during_action()
        return run(lambda: workbench().set_servo(**given(body)))

    @app.post(f"{prefix}/fc/lock", dependencies=[auth])
    def fc_lock(body: LockRequest) -> dict:
        if body.engage:  # releasing the lock is never refused
            refuse_during_action()
        return run(lambda: workbench().set_lock(body.engage))

    @app.post(f"{prefix}/fc/scope/setup", dependencies=[auth])
    def fc_scope_setup(body: ScopeSetupRequest) -> dict:
        return run(lambda: workbench().scope_setup(body.trigger_source))

    @app.post(f"{prefix}/fc/scope/grab", dependencies=[auth])
    def fc_scope_grab(body: ScopeGrabRequest) -> dict:
        """One capture, returned inline (about 1 s per channel). ``live``
        lets consecutive frames share the scope's scaling readout."""
        if any(channel not in (1, 2, 3, 4) for channel in body.channels):
            raise HTTPException(status_code=400, detail="scope channels are 1..4")
        return run(lambda: workbench().scope_grab(body.channels, live=body.live))
