"""Live-price wake (app/tick_trigger.py) and the /control on/off buttons for it
and the deep-ITM roll."""
from __future__ import annotations

import json

import pytest

from app import delta_hedge, state, tick_trigger
from app.config import Settings
from app.tick_trigger import TickTrigger

TOK = 146112007
SYM = "NATURALGAS26OCTFUT"


@pytest.fixture
def cfg(tmp_path) -> Settings:
    return Settings(SECRET_KEY="x" * 32,
                    NG_FMOVE_HEDGE_STATE_PATH=str(tmp_path / "fmove.json"))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Woken(list):
    """Records (job_id, delay); compares equal to the job-id list for brevity."""
    def __call__(self, job_id, delay=0.0):
        self.append(job_id)
        self.delays.append(delay)

    def __init__(self):
        super().__init__()
        self.delays = []


def _trig(cfg, clock=None):
    woken = Woken()
    subs: list[list[int]] = []
    t = TickTrigger(settings_fn=lambda: cfg, subscribe_fn=subs.append,
                    wake_fn=woken, clock=clock or Clock())
    t.watch("NATURALGAS", TOK, SYM)
    return t, woken, subs


def _tick(t, F, clock=None, step=6.0):
    if clock is not None:
        clock.t += step          # past the 5 s config cache
    t.on_ticks([{"instrument_token": TOK, "last_price": F}])


def _enable(**kw):
    state.set_hedge_tunable("ng_tick", "enabled", 1)
    for k, v in kw.items():
        state.set_hedge_tunable("ng_tick", k, v)


def test_off_by_default_never_wakes(cfg):
    clk = Clock()
    t, woken, subs = _trig(cfg, clk)
    assert subs == [[TOK]]
    for F in (301.9, 299.2, 296.0, 293.4):
        _tick(t, F, clk)
    assert woken == []


def test_wakes_both_jobs_on_a_one_rupee_move(cfg):
    _enable()
    delta_hedge._take_run_requests()
    clk = Clock()
    t, woken, _ = _trig(cfg, clk)
    _tick(t, 301.9, clk)                  # first tick only sets the reference
    _tick(t, 301.2, clk)                  # 0.7 — not yet
    assert woken == []
    _tick(t, 300.8, clk)                  # 1.1 from 301.9 → wake
    assert woken == ["ng_delta_hedge", "ng_fmove_hedge"]
    # band at once, F-move staggered so it sees the band's fill
    assert woken.delays[0] == 0 and woken.delays[1] >= 21
    # the band engine is told to run off its 2-min cadence once
    assert delta_hedge._take_run_requests() == {"NATURALGAS"}
    assert delta_hedge._take_run_requests() == set()


def test_min_gap_rate_limits(cfg):
    _enable(min_gap_sec=15)
    clk = Clock()
    t, woken, _ = _trig(cfg, clk)
    _tick(t, 301.9, clk)
    _tick(t, 300.5, clk)                  # wake 1
    _tick(t, 299.0, clk, step=5)          # 5 s later — blocked
    assert len(woken) == 2
    _tick(t, 298.9, clk, step=11)         # 16 s after wake 1 — allowed
    assert len(woken) == 4


def test_fmove_trigger_cross_wakes_once_per_anchor(cfg):
    """With a wide wake_move the only reason to wake is the F-move trigger."""
    _enable(wake_move_inr=10)
    with open(cfg.NG_FMOVE_HEDGE_STATE_PATH, "w") as f:
        json.dump({"F_anchor": 301.4, "fut_symbol": SYM}, f)
    clk = Clock()
    t, woken, _ = _trig(cfg, clk)
    _tick(t, 300.0, clk)
    _tick(t, 298.5, clk)                  # −2.9 — below ₹3
    assert woken == []
    _tick(t, 298.3, clk)                  # −3.1 → cross
    assert len(woken) == 2
    _tick(t, 297.0, clk, step=30)         # same anchor — no second wake
    assert len(woken) == 2
    with open(cfg.NG_FMOVE_HEDGE_STATE_PATH, "w") as f:
        json.dump({"F_anchor": 297.0, "fut_symbol": SYM}, f)   # engine re-anchored
    _tick(t, 293.9, clk, step=30)
    assert len(woken) == 4


def test_anchor_from_another_contract_is_ignored(cfg):
    _enable(wake_move_inr=10)
    with open(cfg.NG_FMOVE_HEDGE_STATE_PATH, "w") as f:
        json.dump({"F_anchor": 330.0, "fut_symbol": "NATURALGAS26NOVFUT"}, f)
    clk = Clock()
    t, woken, _ = _trig(cfg, clk)
    _tick(t, 300.0, clk)
    _tick(t, 299.5, clk)
    assert woken == []


def test_contract_roll_resubscribes_and_resets(cfg):
    _enable()
    clk = Clock()
    t, woken, subs = _trig(cfg, clk)
    _tick(t, 300.0, clk)
    t.watch("NATURALGAS", 147025671, "NATURALGAS26NOVFUT")
    assert subs[-1] == [147025671]
    # a tick on the old token is ignored; the new one starts a fresh reference
    _tick(t, 290.0, clk)
    t.on_ticks([{"instrument_token": 147025671, "last_price": 330.0}])
    assert woken == []


def test_other_instruments_and_bad_ticks_are_harmless(cfg):
    _enable()
    clk = Clock()
    t, woken, _ = _trig(cfg, clk)
    t.on_ticks([{"instrument_token": 1, "last_price": 5.0}, {"foo": "bar"}])
    t.on_ticks([{"instrument_token": TOK, "last_price": None}])
    assert woken == []


def test_module_watch_is_noop_without_trigger():
    tick_trigger.set_trigger(None)
    tick_trigger.watch("NATURALGAS", TOK, SYM)   # must not raise


# ── other books ─────────────────────────────────────────────────────────────

CRUDE_TOK, GOLD_TOK, SILV_TOK = 111, 222, 333


def _multi(cfg, tmp_path):
    cfg = cfg.model_copy(update={
        "CRUDEOILM_FMOVE_HEDGE_STATE_PATH": str(tmp_path / "crude.json"),
        "GOLDM_HEDGE_STATE_PATH": str(tmp_path / "gold.json"),
        "SILVERM_HEDGE_STATE_PATH": str(tmp_path / "silver.json"),
    })
    clk = Clock()
    woken = Woken()
    t = TickTrigger(settings_fn=lambda: cfg, wake_fn=woken, clock=clk)
    t.watch("CRUDEOILM", CRUDE_TOK, "CRUDEOILM26NOVFUT")
    t.watch("GOLDM", GOLD_TOK, "GOLDM26DECFUT")
    t.watch("SILVERM", SILV_TOK, "SILVERM26NOVFUT")
    return cfg, t, woken, clk


def _px(t, clk, tok, F, step=6.0):
    clk.t += step
    t.on_ticks([{"instrument_token": tok, "last_price": F}])


def test_crude_wakes_band_then_fmove_staggered(cfg, tmp_path):
    cfg, t, woken, clk = _multi(cfg, tmp_path)
    state.set_hedge_tunable("crudeoilm_tick", "enabled", 1)
    delta_hedge._take_run_requests()
    _px(t, clk, CRUDE_TOK, 9000)
    _px(t, clk, CRUDE_TOK, 8975)          # ₹25 < ₹30
    assert woken == []
    _px(t, clk, CRUDE_TOK, 8965)          # ₹35 → wake
    assert woken == ["ng_delta_hedge", "crudeoilm_fmove_hedge"]
    assert woken.delays == [0.0, pytest.approx(25.0)]
    assert delta_hedge._take_run_requests() == {"CRUDEOILM"}


def test_gold_crosses_its_checkpoint(cfg, tmp_path):
    cfg, t, woken, clk = _multi(cfg, tmp_path)
    state.set_hedge_tunable("goldm_tick", "enabled", 1)
    state.set_hedge_tunable("goldm_tick", "wake_move_inr", 2000)   # only the cross can wake
    with open(cfg.GOLDM_HEDGE_STATE_PATH, "w") as f:
        json.dump({"F_checkpoint": 120000.0, "fut_symbol": "GOLDM26DECFUT"}, f)
    _px(t, clk, GOLD_TOK, 120100)
    _px(t, clk, GOLD_TOK, 119600)         # −400 < ₹500 trigger
    assert woken == []
    _px(t, clk, GOLD_TOK, 119450)         # −550 → cross
    assert woken == ["goldm_delta_hedge"]
    assert delta_hedge._take_run_requests() == set()   # gold has no band spec


def test_silver_wakes_and_books_are_independent(cfg, tmp_path):
    cfg, t, woken, clk = _multi(cfg, tmp_path)
    state.set_hedge_tunable("silverm_tick", "enabled", 1)      # crude/gold stay off
    _px(t, clk, SILV_TOK, 214000)
    _px(t, clk, CRUDE_TOK, 9000)
    _px(t, clk, GOLD_TOK, 120000)
    _px(t, clk, CRUDE_TOK, 8800)          # big crude move, crude wake is off
    _px(t, clk, GOLD_TOK, 118000)
    assert woken == []
    _px(t, clk, SILV_TOK, 213400)         # −600 ≥ ₹500
    assert woken == ["silverm_hedge"]


def test_unknown_underlying_is_ignored(cfg):
    t, woken, subs = _trig(cfg)
    t.watch("COPPER", 999, "COPPER26NOVFUT")
    assert subs == [[TOK]]


# ── /control buttons ────────────────────────────────────────────────────────

@pytest.fixture
def client(cfg):
    from fastapi.testclient import TestClient

    from app.main import _auth_guard, app, get_current_settings

    app.dependency_overrides[get_current_settings] = lambda: cfg
    app.dependency_overrides[_auth_guard] = lambda: None
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _html(client):
    from unittest.mock import patch

    with patch("app.main.get_session_manager") as m:
        m.return_value.get_token_info.return_value = {
            "is_valid": False, "age_hours": None, "reason": "no token"}
        r = client.get("/control")
    assert r.status_code == 200
    return r.text


@pytest.mark.parametrize("slug,label", [("ng_roll", "NATURALGAS deep-ITM roll"),
                                        ("ng_tick", "NATURALGAS live-price wake"),
                                        ("crudeoilm_tick", "CRUDEOILM live-price wake"),
                                        ("goldm_tick", "GOLDM live-price wake"),
                                        ("silverm_tick", "SILVERM live-price wake")])
def test_job_row_button_toggles_and_persists(client, cfg, slug, label):
    """The row is generated from app/switches.py (key == tunable slug) and posts
    to /api/switch/<slug>; the older /control/hedge-engine/<slug>/toggle route
    stays for bookmarks and is what this exercises."""
    from app import hedge_tunables

    html = _html(client)
    assert label in html and f"data-switch='{slug}'" in html
    assert f"/api/switch/{slug}" in html
    assert hedge_tunables.effective(cfg, slug, "enabled") == 0
    r = client.post(f"/control/hedge-engine/{slug}/toggle", follow_redirects=False)
    assert r.status_code == 302
    assert hedge_tunables.effective(cfg, slug, "enabled") == 1
    client.post(f"/control/hedge-engine/{slug}/toggle", follow_redirects=False)
    assert hedge_tunables.effective(cfg, slug, "enabled") == 0


def test_unknown_engine_toggle_is_404(client):
    assert client.post("/control/hedge-engine/ng/toggle",
                       follow_redirects=False).status_code == 404


def test_band_row_shows_the_widen_cap(client):
    assert "no widening cap" in _html(client)
    state.set_hedge_tunable("ng", "widen_cap", 1.5)
    assert "max widening &times;1.5" in _html(client)
