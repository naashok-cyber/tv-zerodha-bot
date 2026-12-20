"""The switch registry, its route, and the /control rows generated from it."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app import state, switches as sw
from app.config import Settings, get_settings
from app.main import _auth_guard, _switch_rows, app, get_current_settings


@pytest.fixture
def cfg() -> Settings:
    return get_settings()


@pytest.fixture
def client(cfg, monkeypatch):
    # The autouse lifespan fixture hands back a MagicMock session manager, whose
    # age_hours cannot be %-formatted by the Kite Session card.
    session_mgr = MagicMock()
    session_mgr.get_token_info.return_value = {
        "is_valid": True, "age_hours": 2.0, "reason": "",
    }
    monkeypatch.setattr("app.main.get_session_manager", lambda: session_mgr)

    app.dependency_overrides[get_current_settings] = lambda: cfg
    app.dependency_overrides[_auth_guard] = lambda: None
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


# ── Registry integrity ───────────────────────────────────────────────────────

def test_every_switch_has_a_working_getter_and_subtitle(cfg):
    """A subtitle that raises would blank the row it describes.

    They call into settings, hedge_tunables and the window-straddle config, so
    a renamed field breaks them silently until someone opens /control.
    """
    for s in sw.SWITCHES:
        assert isinstance(s.is_on(cfg), bool), s.key
        assert s.subtitle(cfg), f"{s.key} rendered an empty subtitle"


def test_keys_and_groups_are_sound():
    keys = [s.key for s in sw.SWITCHES]
    assert len(keys) == len(set(keys)), "duplicate switch key"
    known = {g for g, _ in sw.GROUPS}
    assert {s.group for s in sw.SWITCHES} <= known
    for s in sw.SWITCHES:
        for other in s.conflicts_with:
            assert sw.get_switch(other) is not None, f"{s.key} conflicts with unknown {other}"


def test_conflicts_are_declared_both_ways():
    """Whichever of the two the user taps, the double-hedging pill must appear."""
    for s in sw.SWITCHES:
        for other in s.conflicts_with:
            assert s.key in sw.get_switch(other).conflicts_with


def test_every_switch_reads_through_state_not_settings(cfg):
    """The reason GOLDM and BANKNIFTY had no usable switch.

    A getter that closes over `settings` cannot be flipped at runtime, so the
    row would render, accept a tap, and change nothing until a redeploy.
    """
    for s in sw.SWITCHES:
        before = s.is_on(cfg)
        s.setter(not before)
        try:
            assert s.is_on(cfg) is (not before), f"{s.key} ignored its setter"
        finally:
            s.setter(before)


# ── Applying a switch ────────────────────────────────────────────────────────

def test_set_on_is_idempotent(cfg):
    """The UI sends the state it wants, so a double-tap must not flip twice."""
    first = sw.set_on("goldm_hedge", True, cfg, notify=False)
    second = sw.set_on("goldm_hedge", True, cfg, notify=False)
    assert first["on"] is True and first["changed"] is True
    assert second["on"] is True and second["changed"] is False


def test_conflicting_engines_are_reported(cfg):
    sw.set_on("ng_hedge", True, cfg, notify=False)
    res = sw.set_on("ng_fmove_hedge", True, cfg, notify=False)
    assert res["conflicts"] == ["ng_hedge"]

    sw.set_on("ng_hedge", False, cfg, notify=False)
    assert sw.set_on("ng_fmove_hedge", True, cfg, notify=False)["conflicts"] == []


def test_a_failing_hook_does_not_fail_the_switch(cfg, monkeypatch):
    """State first, side effects after — a dead socket must not look like a
    rejected tap, or the user taps again and turns the engine back off."""
    import dataclasses

    def explode(on, settings):
        raise RuntimeError("socket down")

    broken = dataclasses.replace(sw.get_switch("orderflow"), on_change=explode)
    monkeypatch.setitem(sw._BY_KEY, "orderflow", broken)

    res = sw.set_on("orderflow", True, cfg, notify=False)
    assert res["on"] is True
    assert sw.is_on("orderflow", cfg) is True


def test_notify_pushes_once_and_survives_a_dead_bot(cfg, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr("app.commodity_agents.notify.send_telegram",
                        lambda s, text: sent.append(text))
    sw.set_on("silverm_hedge", True, cfg)
    assert len(sent) == 1 and "STARTED" in sent[0]

    monkeypatch.setattr("app.commodity_agents.notify.send_telegram",
                        lambda s, text: (_ for _ in ()).throw(RuntimeError("429")))
    assert sw.set_on("silverm_hedge", False, cfg)["on"] is False


def test_read_only_switches_do_not_notify(cfg, monkeypatch):
    """Order flow records ticks and never places an order — a Telegram per tap
    would train the user to ignore the ones that do move money."""
    sent: list[str] = []
    monkeypatch.setattr("app.commodity_agents.notify.send_telegram",
                        lambda s, text: sent.append(text))
    sw.set_on("orderflow", True, cfg)
    assert sent == []


def test_override_persists_across_a_reload(cfg):
    sw.set_on("bnf_hedge", True, cfg, notify=False)
    state._BNF_HEDGE_ENABLED_OVERRIDE = None
    state.load_overrides_from_disk()
    assert sw.is_on("bnf_hedge", cfg) is True


# ── The route ────────────────────────────────────────────────────────────────

def test_post_applies_and_describes_the_row(client, cfg):
    r = client.post("/api/switch/goldm_hedge", data={"on": "true"})
    assert r.status_code == 200
    body = r.json()
    assert body["on"] is True
    assert body["word"] == "ON"
    assert body["subtitle"]
    assert sw.is_on("goldm_hedge", cfg) is True


def test_post_can_turn_one_off(client, cfg):
    client.post("/api/switch/goldm_hedge", data={"on": "true"})
    assert client.post("/api/switch/goldm_hedge",
                       data={"on": "false"}).json()["on"] is False


def test_unknown_key_is_404(client):
    assert client.post("/api/switch/not_a_switch", data={"on": "true"}).status_code == 404


def test_listing_covers_every_registry_entry(client):
    body = client.get("/api/switches").json()
    assert {s["key"] for s in body["switches"]} == set(sw.switch_keys())
    assert [g["key"] for g in body["groups"]] == [k for k, _ in sw.GROUPS]


# ── Rendering ────────────────────────────────────────────────────────────────

def test_rows_render_one_per_switch(cfg):
    html = _switch_rows(cfg)
    for s in sw.SWITCHES:
        assert f"data-switch='{s.key}'" in html, f"{s.key} missing from /control"
    assert html.count("class='swform'") == len(sw.SWITCHES)


def test_row_extras_are_injected(cfg):
    html = _switch_rows(cfg, extras={"straddle_defense": "<i>MODE</i>"})
    assert "<i>MODE</i>" in html


def test_control_page_renders_every_switch_once(client, cfg):
    """The bug this closes: five switches used to render twice on one page, and
    the two copies could disagree because each computed its own label."""
    html = client.get("/control").text
    assert html.count("data-switch=") == len(sw.SWITCHES)
    for s in sw.SWITCHES:
        assert html.count(f"data-switch='{s.key}'") == 1, f"{s.key} rendered twice"


def test_every_tunables_slug_names_a_real_engine(cfg):
    """A typo'd slug renders no drawer, which is a silent failure on a phone."""
    from app import hedge_tunables as ht

    linked = {s.tunables_slug for s in sw.SWITCHES if s.tunables_slug}
    assert linked <= set(ht.engine_slugs())
    # And the other direction: an engine nobody links to is unreachable.
    assert set(ht.engine_slugs()) <= linked


def test_hedge_rows_carry_their_own_tuning_drawer(client, cfg):
    """The thresholds sit under the switch that runs them, once each.

    They used to be a separate "Rebalance Triggers" section further down the
    Settings tab, so every hedge was listed twice and the two lists were matched
    by eye.
    """
    from app import hedge_tunables as ht

    html = client.get("/control").text
    assert "Rebalance Triggers" not in html          # the old standalone section
    for slug in ht.engine_slugs():
        assert html.count(f"data-tunables='{slug}'") == 1, slug
        assert html.count(f"action='/control/hedge/{slug}'") == 1, slug

    # Each drawer is the next thing after its own row, not floating elsewhere.
    for s in sw.SWITCHES:
        if not s.tunables_slug:
            continue
        row = html.index(f"data-switch='{s.key}'")
        drawer = html.index(f"data-tunables='{s.tunables_slug}'")
        assert 0 < drawer - row < 2000, s.key


def test_a_group_note_renders_with_its_group(cfg):
    """The copy lives in the registry so it cannot drift from the group."""
    html = _switch_rows(cfg)
    for note in sw.GROUP_NOTES.values():
        assert note in html
    assert html.count("class='cnote'") == len(sw.GROUP_NOTES)


def test_window_straddle_subtitle_tracks_the_config(cfg):
    """The old hand-typed label still advertised scrips the config had dropped."""
    from app.window_straddle import WINDOW_STRADDLE_CFG

    sub = sw.get_switch("window_straddle").subtitle(cfg)
    for und in WINDOW_STRADDLE_CFG:
        assert und in sub


def test_strip_pills_carry_their_key_for_live_repaint(client, cfg):
    """The strip is the always-visible annunciator. Toggling a row patches the
    page in place, so every strip pill needs the key the JSON response echoes
    back or the pill keeps the state the page loaded with."""
    html = client.get("/control").text
    for s in sw.strip_states(cfg):
        assert f"data-strip='{s['key']}'" in html, s["key"]
        assert f"data-strip-label='{sw.strip_label(s['key'])}'" in html


def test_emergency_stop_has_exactly_one_control(client, cfg):
    """It used to sit in the Mode card as well as behind the top-bar STOP, which
    renders on every page.

    Counts the path, not a quoted attribute: the sheet lives in a template now,
    where the house style for attributes is double quotes.
    """
    html = client.get("/control").text
    assert html.count("/control/emergency-stop/toggle") == 1


def test_schedule_rail_follows_the_switch_not_the_env(cfg):
    """The rail greyed out the 22:05 straddle from .env, so it disagreed with
    the switch that had turned it on for the night."""
    from app.main import _todays_schedule

    state.set_scheduled_straddle_enabled(True)
    on_rail, _ = _todays_schedule(cfg)
    state.set_scheduled_straddle_enabled(False)
    off_rail, _ = _todays_schedule(cfg)
    assert on_rail != off_rail


def test_cron_slots_match_what_the_scheduler_registers():
    """The subtitles quote CRON_SLOTS. If a job is re-offset in add_job without
    the table, every row that names its slot starts lying."""
    from apscheduler.schedulers.background import BackgroundScheduler

    from app.scheduler import CRON_SLOTS, make_scheduler

    # make_scheduler builds but does not start it, so there is nothing to shut down.
    sched: BackgroundScheduler = make_scheduler(
        get_settings(), session_factory=MagicMock(),
    )
    checked = 0
    for job_id, (minute, second) in CRON_SLOTS.items():
        job = sched.get_job(job_id)
        if job is None:                         # engine disabled in this env
            continue
        fields = {f.name: str(f) for f in job.trigger.fields}
        assert fields["minute"] == minute, job_id
        assert fields["second"] == str(second), job_id
        checked += 1
    assert checked, "no CRON_SLOTS job was registered — the test proved nothing"


def test_every_cron_slot_is_unique():
    """Two jobs on the same second race Kite's 1 req/sec quote bucket."""
    from app.scheduler import CRON_SLOTS

    seconds = [sec for _, sec in CRON_SLOTS.values()]
    assert len(set(seconds)) == len(seconds), sorted(seconds)


# ── Override persistence ─────────────────────────────────────────────────────

def test_the_saver_writes_every_key_the_loader_reads():
    """A key the loader reads but the saver never writes reverts to its .env
    default on the next restart, and a deploy rebuilds the image every time.
    The NG F-move hedge shipped in exactly that state: the toggle answered
    correctly all session and was gone by morning. Comparing the two key sets
    catches the omission for whichever switch is added next.
    """
    import inspect
    import re

    saved = set(re.findall(r'"([a-z_]+)":\s', inspect.getsource(state._save_overrides)))
    loader = inspect.getsource(state.load_overrides_from_disk)
    loaded = set(re.findall(r'data(?:\.get)?[(\[]"([a-z_]+)"', loader))
    # If either pattern stops matching the source, the comparison below passes
    # vacuously — assert both sides are populated before trusting the diff.
    assert len(saved) > 20 and len(loaded) > 20, (len(saved), len(loaded))
    assert loaded - saved == set(), "read on start but never written"
    assert saved - loaded == set(), "written but never read back"


def test_every_switch_reaches_the_saved_payload(cfg, monkeypatch):
    """The registry-level version of the same guard: flipping any switch must
    change what `_save_overrides` serialises, or the flip dies with the process.

    The payload is captured in memory rather than read back off disk —
    `_save_overrides` swallows a failed write by design, so a disk round-trip
    here fails whenever anything else holds the file open, which on Windows is
    often enough to make the test useless.
    """
    seen: list[dict] = []
    real_dump = state.json.dump
    monkeypatch.setattr(state.json, "dump",
                        lambda data, fh, **kw: (seen.append(dict(data)),
                                                real_dump(data, fh, **kw))[1])

    for sc in sw.SWITCHES:
        was = sw.is_on(sc.key, cfg)
        seen.clear()
        # Flipping back is both the restore and the second sample: conftest only
        # resets the hedge globals, so a leaked flip would land in whichever test
        # file happens to sort after this one.
        sw.set_on(sc.key, not was, cfg, notify=False)
        sw.set_on(sc.key, was, cfg, notify=False)

        assert len(seen) >= 2, f"{sc.key} flipped without calling _save_overrides"
        moved = {k for k in seen[-2] if seen[-2][k] != seen[-1][k]}
        assert moved, f"{sc.key} is absent from the saved payload"
        # Switches whose on/off is a hedge tunable's `enabled` value persist as
        # 1/0 inside the nested "hedge_tunables" dict rather than as a bool key.
        tun_key = state._tunable_key(sc.tunables_slug, "enabled") if sc.tunables_slug else None
        assert any(
            seen[-2][k] == (not was)
            or (k == "hedge_tunables" and tun_key is not None
                and seen[-2][k].get(tun_key) == int(not was))
            for k in moved
        ), f"{sc.key} moved to {not was} but no changed key carries that value"
