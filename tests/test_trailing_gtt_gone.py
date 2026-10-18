"""TrailingSL must stop retrying a GTT Kite has purged.

Kite answers a modify on a purged GTT with "Error during internal conversion"
(GeneralException), not "Invalid trigger ID". Seen 2026-10-16 on a 300CE GTT
placed 10 days earlier: the DB still said ACTIVE and every 30 s trail retried.
"""
from __future__ import annotations

from types import SimpleNamespace

from kiteconnect.exceptions import GeneralException, InputException, NetworkException

from app.trailing import TrailingSlManager

_CONV = GeneralException("Error during internal conversion.")


def _mgr(get_gtt):
    return TrailingSlManager(None, lambda: SimpleNamespace(get_gtt=get_gtt))


def _raise(exc):
    def f(_id):
        raise exc
    return f


def test_unfetchable_gtt_is_gone():
    assert _mgr(_raise(GeneralException("Error during internal conversion.")))._gtt_gone(1, _CONV)
    assert _mgr(_raise(InputException("Invalid trigger ID")))._gtt_gone(1, _CONV)


def test_fetchable_but_inactive_gtt_is_gone():
    assert _mgr(lambda _id: {"status": "triggered"})._gtt_gone(1, _CONV)


def test_active_gtt_is_not_gone():
    assert not _mgr(lambda _id: {"status": "active"})._gtt_gone(1, _CONV)


def test_network_trouble_is_not_evidence():
    assert not _mgr(_raise(NetworkException("timeout")))._gtt_gone(1, _CONV)


def test_other_errors_are_not_checked():
    calls = []
    m = _mgr(lambda _id: calls.append(_id) or {"status": "cancelled"})
    assert not m._gtt_gone(1, GeneralException("Something else"))
    assert not m._gtt_gone(1, InputException("Error during internal conversion."))
    assert not m._gtt_gone(None, _CONV)
    assert calls == []
