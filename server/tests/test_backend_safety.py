import asyncio
import time
from types import SimpleNamespace

import pytest

from app import admin, db, voice
from app.service import AUTO_CLOSE_AFTER_SEC, ConflictError, SessionService


@pytest.fixture
def svc(clock):
    return SessionService(now=clock)


def cancel_fetched_start(svc):
    svc.queue_start()
    assert svc.fetch_command() == "start"
    svc.queue_stop()


def test_stop_blocks_update_until_expiry(svc, clock):
    cancel_fetched_start(svc)
    assert svc.busy()
    clock.advance(31)
    assert not svc.busy()


def test_stop_retry_while_waiting_for_start_ack(svc):
    cancel_fetched_start(svc)
    svc.queue_stop()
    assert svc.fetch_command() == "stop"


def test_closed_uid_cannot_confirm_new_stop(svc):
    old = svc.handle_event("started", 0, 0, uid="old")
    svc.handle_event("stopped", 3, 1, uid="old")
    cancel_fetched_start(svc)
    assert svc.handle_event("stopped", 3, 1, uid="old") == old
    assert svc.fetch_command() == "stop"


@pytest.mark.parametrize("command", ["start", "voice_start"])
def test_running_heartbeat_consumes_start(svc, command):
    svc.queue_start(command=command)
    assert svc.fetch_command() == command
    svc.handle_heartbeat("running", 1, 0)
    assert svc.fetch_command() is None
    svc.queue_stop()
    svc.handle_heartbeat("running", 2, 0)
    assert svc.fetch_command() == "stop"


@pytest.mark.parametrize("restart", [False, True])
def test_update_waits_for_silent_device(svc, clock, restart):
    svc.handle_event("started", 0, 0, uid="active")
    if restart:
        svc = SessionService(now=clock)
    clock.advance(15)
    assert svc.busy()
    clock.advance(AUTO_CLOSE_AFTER_SEC)
    assert not svc.busy()


def test_live_upload_confirms_stop_but_replay_does_not(svc):
    svc.handle_event("started", 0, 0, uid="active")
    svc.queue_stop()
    svc.handle_upload("active", None, 5, 1, False, None)
    assert svc.fetch_command() is None
    cancel_fetched_start(svc)
    svc.handle_upload("active", None, 5, 1, False, None)
    assert svc.fetch_command() == "stop"


def test_voice_takeover_keeps_update_blocked(svc, monkeypatch, tmp_path):
    observed = []

    async def close():
        observed.append(admin.close_and_request(svc, "origin/main", "auto"))

    async def converse(*args):
        observed.append(admin.busy(svc))

    monkeypatch.setattr(admin, "REQUEST_FILE", tmp_path / "request.json")
    monkeypatch.setattr(voice, "_open", {"d"})
    monkeypatch.setattr(voice, "_holder", {"d": SimpleNamespace(close=close)})
    monkeypatch.setattr(voice, "_last_rx", {"d": time.monotonic() - 60})
    monkeypatch.setattr(voice, "_converse", converse)
    ws = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(service=svc)))
    asyncio.run(voice._serve(ws, "d", False, False))
    assert observed == [None, True]
    assert not svc.closing
    assert not admin.busy(svc)


def test_unmatched_history_cannot_clear_in_flight_start_or_stop(svc):
    svc.queue_start()
    assert svc.fetch_command() == "start"
    svc.handle_event("stopped", 10, 2, uid="missing")
    svc.queue_stop()
    svc.handle_event("stopped", 10, 2, uid="missing")
    assert svc.fetch_command() == "stop"


def test_repeat_upload_preserves_reported_fault(svc):
    for fault in (False, True, False):
        svc.handle_upload("u1", None, 20, 3, fault, None)
    assert db.get_session_by_uid("default", "u1")["fault"] == 1


def test_missing_start_stop_then_sd_upload_merges(svc):
    svc.handle_heartbeat("running", 10, 1)
    healed = svc.current()["sessionId"]
    assert svc.handle_event("stopped", 24, 3, uid="u2") == healed
    assert svc.handle_upload("u2", None, 24, 3, True, None) == healed
    assert db.get_session_by_uid("default", "u2")["fault"] == 1


def test_missing_start_delayed_start_after_stop_does_not_reopen(svc):
    svc.handle_heartbeat("running", 10, 1)
    finished = svc.handle_event("stopped", 24, 3, uid="u3")
    assert svc.handle_event("started", 0, 0, uid="u3") == finished
    assert svc.current()["state"] == "idle"


def test_early_idle_does_not_erase_running_counters(svc, clock):
    svc.handle_event("started", 0, 0, uid="u4")
    clock.advance(6)
    svc.handle_heartbeat("running", 6, 1)
    svc.handle_heartbeat("idle", 0, 0)
    clock.advance(6)
    svc.handle_heartbeat("idle", 0, 0)
    row = db.get_session_by_uid("default", "u4")
    assert (row["duration_sec"], row["reps"]) == (6, 1)


def test_second_fetched_start_after_timeout_still_delivers_stop(svc, clock):
    svc.queue_start()
    assert svc.fetch_command() == "start"
    clock.advance(31)
    svc.queue_start(command="voice_start")
    assert svc.fetch_command() == "voice_start"
    svc.queue_stop()
    assert svc.fetch_command() == "stop"


def test_manual_start_after_expired_command_has_device_origin(svc, clock):
    svc.queue_start()
    svc.fetch_command()
    clock.advance(31)
    svc.handle_event("started", 0, 0)
    assert db.get_open_session()["origin"] == "device"


@pytest.mark.parametrize("block,command", [
    ("start_stuck", "start"), ("start_stuck", "voice_start"), ("no_display", "voice_start"),
])
def test_interlock_rejects_and_withdraws_starts(svc, block, command):
    svc.queue_start(command=command)
    svc.handle_heartbeat("idle", 0, 0, start_block=block)
    assert svc.fetch_command() is None
    with pytest.raises(ConflictError):
        svc.queue_start(command=command)
    svc.handle_heartbeat("idle", 0, 0, start_block="")
    assert svc.fetch_command() is None


@pytest.mark.parametrize("block", ["fault", "start_stuck", "panel_required", "no_display"])
def test_interlock_preserves_stop_for_already_fetched_start(svc, block):
    svc.queue_start(command="voice_start")
    assert svc.fetch_command() == "voice_start"
    svc.handle_heartbeat("idle", 0, 0, start_block=block)
    assert svc.fetch_command() is None
    svc.queue_stop()
    svc.handle_heartbeat("idle", 0, 0, start_block=block)
    assert svc.fetch_command() == "stop"


def test_no_display_still_allows_standalone_app_start(svc):
    svc.handle_heartbeat("idle", 0, 0, start_block="no_display")
    svc.queue_start()
    assert svc.fetch_command() == "start"


@pytest.mark.parametrize("command", ["start", "voice_start"])
@pytest.mark.parametrize("heartbeat", [False, True])
def test_link_gap_never_replays_a_start(svc, clock, command, heartbeat):
    svc.handle_heartbeat("idle", 0, 0, target=9)
    svc.queue_start(command=command, target_reps=4)
    clock.advance(11)
    if heartbeat:
        svc.handle_heartbeat("idle", 0, 0, target=9)
    polled = svc.poll_command()
    assert polled["command"] is None
    assert polled["targetReps"] is None


def test_link_gap_still_permits_stop_for_fetched_start(svc, clock):
    svc.queue_start()
    assert svc.fetch_command() == "start"
    clock.advance(11)
    assert svc.fetch_command() is None
    svc.queue_stop()
    assert svc.fetch_command() == "stop"


@pytest.mark.parametrize("reason", ["cancel", "fault", "local", "fetched"])
def test_single_run_target_cannot_become_permanent(svc, reason):
    svc.queue_start(target_reps=0)
    if reason == "cancel":
        svc.queue_stop()
    elif reason == "fault":
        svc.handle_heartbeat("idle", 0, 0, start_block="fault")
    else:
        if reason == "fetched":
            assert svc.poll_command()["targetReps"] == 0
        svc.handle_event("started", 0, 0)
    assert svc.poll_command()["targetReps"] is None


def test_explicit_target_edit_survives_start_cancellation(svc):
    svc.queue_start(target_reps=8)
    svc.set_target(4)
    svc.queue_stop()
    assert svc.poll_command()["targetReps"] == 4


def test_first_contact_does_not_resurrect_an_old_start(svc, clock):
    svc.queue_start(target_reps=0)
    clock.advance(11)
    assert svc.fetch_command() is None
    assert svc.fetch_target() is None


def test_old_target_retry_cannot_override_a_new_run(svc):
    svc.handle_heartbeat("idle", 0, 0, target=5)
    svc.set_target(0)
    svc.queue_start(target_reps=8)
    assert svc.poll_command()["targetReps"] == 8
    svc.handle_event("started", 0, 0)
    assert svc.poll_command()["targetReps"] is None


@pytest.mark.parametrize("started", [True, False])
def test_pending_stop_survives_restart_with_original_deadline(svc, clock, started):
    if started:
        svc.handle_event("started", 0, 0, uid="live")
        svc.queue_stop()
    else:
        cancel_fetched_start(svc)
    first = svc.poll_command()
    clock.advance(29)
    restored = SessionService(now=clock)
    assert restored.busy()
    assert restored.fetch_command("other") is None
    assert restored.poll_command() == first
    assert restored.current()["stopPending"]
    with pytest.raises(ConflictError):
        restored.queue_start()
    clock.advance(2)
    assert restored.fetch_command() is None
    assert SessionService(now=clock).fetch_command() is None


def test_confirmed_stop_does_not_return_after_restart(svc, clock):
    svc.handle_event("started", 0, 0, uid="round")
    svc.queue_stop()
    restarted = SessionService(now=clock)
    assert restarted.fetch_command() == "stop"
    restarted.handle_event("stopped", 3, 1, uid="round")
    assert SessionService(now=clock).fetch_command() is None


def test_restart_never_replays_start(svc, clock):
    svc.queue_start(target_reps=7)
    assert svc.fetch_command() == "start"
    restored = SessionService(now=clock)
    assert restored.fetch_command() is None
    assert restored.fetch_target() is None


def test_poll_alone_never_confirms_motion_status(svc, clock):
    svc.handle_event("started", 0, 0, uid="round")
    clock.advance(11)
    svc.poll_command()
    assert svc.device.device_online()
    assert not svc.current()["deviceOnline"]
    result = voice.run_tool(svc, "default", "get_session_status", {})
    assert not result["statusConfirmed"]
    svc.handle_heartbeat("running", 12, 1)
    assert svc.current()["deviceOnline"]


def test_stop_after_silence_still_reaches_reconnecting_device(svc, clock):
    svc.handle_event("started", 0, 0)
    clock.advance(AUTO_CLOSE_AFTER_SEC + 1)
    assert svc.current()["state"] == "idle"
    svc.poll_command()
    assert not svc.current()["deviceOnline"]
    svc.queue_stop()
    assert svc.fetch_command() == "stop"


def test_ai_does_not_report_pending_stop_as_confirmed_idle(svc):
    cancel_fetched_start(svc)
    result = voice.run_tool(svc, "default", "get_session_status", {})
    assert result["state"] == "stopping"
    assert not result["statusConfirmed"]


@pytest.mark.parametrize("command", ["start", "voice_start"])
def test_poll_cannot_unlock_new_start_after_silent_close(svc, clock, command):
    svc.handle_event("started", 0, 0)
    clock.advance(AUTO_CLOSE_AFTER_SEC + 1)
    assert svc.current()["state"] == "idle"
    svc.poll_command()
    with pytest.raises(ConflictError):
        svc.queue_start(command=command)
    svc.handle_heartbeat("idle", 0, 0)
    svc.queue_start(command=command)
    assert svc.fetch_command() == command


@pytest.mark.parametrize("reps", [True, 2.7, float("inf"), float("nan"), [], "3.8"])
def test_invalid_ai_target_never_changes_settings(svc, reps):
    svc.set_target(8)
    assert not voice.run_tool(svc, "default", "set_rep_target", {"reps": reps})["ok"]
    assert svc.fetch_target() == 8


@pytest.mark.parametrize("delay", [0, 1, 5])
def test_conflicting_motion_after_stop_is_not_confirmed_idle(svc, clock, delay):
    svc.handle_event("started", 0, 0, uid="one")
    svc.handle_event("stopped", 30, 2, uid="one")
    clock.advance(delay)
    svc.handle_heartbeat("running", 30, 2)
    assert not voice.run_tool(svc, "default", "get_session_status", {})["statusConfirmed"]
    assert svc.busy()
    with pytest.raises(ConflictError):
        svc.queue_start()
    assert voice.run_tool(svc, "default", "stop_session", {})["ok"]
    assert svc.fetch_command() == "stop"


def test_conflicting_motion_resolves_with_idle(svc):
    svc.handle_event("stopped", 30, 2)
    svc.handle_heartbeat("running", 30, 2)
    svc.handle_heartbeat("idle", 0, 0)
    assert not svc.busy()
    svc.queue_start()


def test_voice_cannot_retarget_during_stop_from_another_turn(svc):
    svc.handle_event("started", 0, 0)
    svc.queue_stop()
    assert not voice.run_tool(svc, "default", "set_rep_target", {"reps": 75})["ok"]
    assert svc.fetch_target() is None


def test_restart_with_no_contact_closes_silent_row(svc, clock):
    svc.handle_event("started", 0, 0)
    restored = SessionService(now=clock)
    assert restored.current()["state"] == "running"
    clock.advance(AUTO_CLOSE_AFTER_SEC + 1)
    assert restored.current()["state"] == "idle"
    with pytest.raises(ConflictError):
        restored.queue_start()
    restored.queue_stop()
    assert restored.fetch_command() == "stop"
