# [TH] เทสตรรกะหลักของ SessionService: วงจรเซสชันสองต้นทาง (แอป/ปุ่มอุปกรณ์),
# กติกาการ queue คำสั่ง, และการเยียวยาตัวเองเมื่อ heartbeat ขาดหาย
# Tests for SessionService's core logic: dual-origin (app/device button) session
# lifecycle, command-queueing rules, and self-healing on missed heartbeats
import pytest

from app import db
from app.service import AUTO_CLOSE_AFTER_SEC, ConflictError, SessionService


def make_service(clock):
    return SessionService(now=clock)


# --- dual-origin session lifecycle ---

def test_app_started_session_has_app_origin(clock):
    svc = make_service(clock)
    svc.queue_start()
    assert svc.fetch_command() == "start"
    session_id = svc.handle_event("started", 0, 0)
    assert session_id is not None
    assert db.get_open_session()["origin"] == "app"


def test_button_started_session_has_device_origin(clock):
    svc = make_service(clock)
    session_id = svc.handle_event("started", 0, 0)
    assert session_id is not None
    assert db.get_open_session()["origin"] == "device"


def test_stopped_event_closes_session_with_final_numbers(clock):
    svc = make_service(clock)
    session_id = svc.handle_event("started", 0, 0)
    clock.advance(300)
    assert svc.handle_event("stopped", 300, 25) == session_id
    assert db.get_open_session() is None
    svc.claim(session_id, "PT001")
    row = svc.list_for_patient("PT001")[0]
    assert row["durationSec"] == 300
    assert row["reps"] == 25


def test_stop_command_repeats_until_stopped_event(clock):
    svc = make_service(clock)
    svc.handle_event("started", 0, 0)
    svc.queue_stop()
    assert svc.fetch_command() == "stop"
    assert svc.fetch_command() == "stop"
    svc.handle_event("stopped", 5, 1)
    assert svc.fetch_command() is None


def test_stopped_with_no_open_session_is_noop(clock):
    svc = make_service(clock)
    assert svc.handle_event("stopped", 10, 1) is None


def test_started_while_open_closes_stale_and_opens_new(clock):
    svc = make_service(clock)
    stale_id = svc.handle_event("started", 0, 0)
    svc.handle_heartbeat("running", 120, 9)
    new_id = svc.handle_event("started", 0, 0)
    assert new_id != stale_id
    open_row = db.get_open_session()
    assert open_row["id"] == new_id
    svc.claim(stale_id, "PT001")
    stale_row = svc.list_for_patient("PT001")[0]
    assert stale_row["durationSec"] == 120
    assert stale_row["reps"] == 9


def test_started_event_refreshes_liveness_after_long_silence(clock):
    svc = make_service(clock)
    svc.handle_heartbeat("idle", 0, 0)
    clock.advance(AUTO_CLOSE_AFTER_SEC + 1)  # >60s silence, e.g. power-cycle/WiFi drop
    session_id = svc.handle_event("started", 0, 0)
    view = svc.current()
    assert view["state"] == "running"
    assert view["sessionId"] == session_id


def test_button_win_clears_stale_pending_start_and_avoids_phantom_starting(clock):
    svc = make_service(clock)
    svc.queue_start()
    # [TH] ปุ่มกดที่ตัวเครื่องชนะ race ก่อนอุปกรณ์จะไป fetch คำสั่งที่ queue ไว้
    # physical button wins the race before the device fetches the queued command
    session_id = svc.handle_event("started", 0, 0)
    assert db.get_open_session()["origin"] == "device"

    # [TH] อุปกรณ์ poll มาช้าต้องไม่เห็นคำสั่ง "start" ค้างอยู่ -- เจตนาสำเร็จไปแล้ว
    # จึงต้องไม่ถูกรายงานว่ายัง fetch ได้
    # device's late poll must not see a stale "start" -- the intent is already
    # satisfied, so it must not be reported as still fetchable
    assert svc.fetch_command() is None

    clock.advance(5)
    assert svc.handle_event("stopped", 5, 1) == session_id
    assert db.get_open_session() is None

    # [TH] ต้องไม่มีสถานะ "starting" หลอกๆ และไม่มี 409 มั่วจากแฟลก in-flight ที่หลงเหลือ
    # no phantom "starting" state and no bogus 409 from a leftover in-flight flag
    assert svc.current()["state"] == "idle"
    svc.queue_start()  # must not raise


def test_start_in_flight_flag_cleared_on_stop_prevents_origin_leak(clock):
    svc = make_service(clock)
    # device genuinely fetched a start command (in-flight flag set)
    svc.queue_start()
    svc.fetch_command()
    assert svc.device.start_in_flight() is True

    svc.handle_event("started", 0, 0)
    svc.handle_event("stopped", 5, 1)
    assert svc.device.start_in_flight() is False

    # [TH] การ start ด้วยปุ่มล้วนๆ ครั้งถัดไป (ไม่มีแอปเกี่ยวข้อง) ต้องได้ origin เป็น device
    # ไม่ใช่ "app" จากแฟลก in-flight ที่หลุดค้างมา
    # a subsequent pure button start (no app involvement) must get device origin,
    # not "app" from a leaked in-flight flag
    svc.handle_event("started", 0, 0)
    assert db.get_open_session()["origin"] == "device"


# --- queueing rules ---

def test_queue_start_conflicts_while_running(clock):
    svc = make_service(clock)
    svc.handle_event("started", 0, 0)
    with pytest.raises(ConflictError):
        svc.queue_start()


def test_queue_start_conflicts_while_start_pending(clock):
    svc = make_service(clock)
    svc.queue_start()
    with pytest.raises(ConflictError):
        svc.queue_start()


def test_queue_stop_conflicts_when_idle(clock):
    svc = make_service(clock)
    with pytest.raises(ConflictError):
        svc.queue_stop()


def test_queue_start_allowed_after_command_expiry(clock):
    svc = make_service(clock)
    svc.queue_start()
    clock.advance(31)
    svc.queue_start()  # must not raise


# --- current() view ---

def test_current_idle(clock):
    svc = make_service(clock)
    view = svc.current()
    assert view == {
        "sessionId": None,
        "state": "idle",
        "elapsedSec": 0,
        "reps": 0,
        "deviceOnline": False,
        "targetReps": 0,
    }


def test_current_starting_then_running(clock):
    svc = make_service(clock)
    svc.handle_heartbeat("idle", 0, 0)
    svc.queue_start()
    assert svc.current()["state"] == "starting"
    svc.fetch_command()
    session_id = svc.handle_event("started", 0, 0)
    svc.handle_heartbeat("running", 5, 1)
    view = svc.current()
    assert view["state"] == "running"
    assert view["sessionId"] == session_id
    assert view["elapsedSec"] == 5
    assert view["reps"] == 1
    assert view["deviceOnline"] is True


def test_current_starting_expires_back_to_idle(clock):
    svc = make_service(clock)
    svc.queue_start()
    clock.advance(31)
    assert svc.current()["state"] == "idle"


def test_fetched_start_still_reports_starting_until_confirmed(clock):
    svc = make_service(clock)
    svc.queue_start()
    svc.fetch_command()
    assert svc.current()["state"] == "starting"
    with pytest.raises(ConflictError):
        svc.queue_start()


def test_fetched_start_in_flight_expires(clock):
    svc = make_service(clock)
    svc.queue_start()
    svc.fetch_command()
    clock.advance(31)
    assert svc.current()["state"] == "idle"
    svc.queue_start()  # must not raise


# --- healing rules ---

def test_auto_close_after_heartbeat_silence(clock):
    svc = make_service(clock)
    session_id = svc.handle_event("started", 0, 0)
    svc.handle_heartbeat("running", 90, 7)
    clock.advance(AUTO_CLOSE_AFTER_SEC + 1)
    assert svc.current()["state"] == "idle"
    svc.claim(session_id, "PT001")
    row = svc.list_for_patient("PT001")[0]
    assert row["durationSec"] == 90
    assert row["reps"] == 7


def test_idle_heartbeat_closes_lost_session(clock):
    svc = make_service(clock)
    session_id = svc.handle_event("started", 0, 0)
    svc.handle_heartbeat("running", 45, 4)
    clock.advance(HEAL_GRACE_SEC + 1)
    svc.handle_heartbeat("idle", 0, 0)
    assert db.get_open_session() is None
    svc.claim(session_id, "PT001")
    row = svc.list_for_patient("PT001")[0]
    assert row["durationSec"] == 45
    assert row["reps"] == 4


from app.db import DEFAULT_DEVICE_ID
from app.service import HEAL_GRACE_SEC


def test_two_devices_have_isolated_queues_and_sessions(clock):
    svc = SessionService(now=clock)
    svc.queue_start("KNEE-01")
    # only KNEE-01's queue has the command
    assert svc.fetch_command("KNEE-02") is None
    assert svc.fetch_command("KNEE-01") == "start"
    # KNEE-01 starts; KNEE-02 stays idle
    svc.handle_event("started", 0, 0, "KNEE-01")
    assert svc.current("KNEE-01")["state"] == "running"
    assert svc.current("KNEE-02")["state"] == "idle"
    # stopping KNEE-01 does not touch KNEE-02
    svc.handle_event("stopped", 40, 2, "KNEE-01")
    assert svc.current("KNEE-01")["state"] == "idle"
    assert svc.current("KNEE-02")["sessionId"] is None


def test_queue_start_with_a_target_sets_the_desired_target(clock):
    svc = make_service(clock)
    svc.queue_start(target_reps=5)
    assert svc.fetch_target() == 5
    assert svc.fetch_command() == "start"


def test_set_target_works_while_a_session_runs(clock):
    svc = make_service(clock)
    svc.handle_event("started", 0, 0)
    svc.set_target(12)
    assert svc.fetch_target() == 12


def test_current_reports_the_live_target(clock):
    svc = make_service(clock)
    svc.handle_heartbeat("idle", 0, 0, target=8)
    assert svc.current()["targetReps"] == 8


# A target edit must show up in current() the moment it is made, with no
# intervening heartbeat -- the app's re-read after setTarget() depends on
# this, and a heartbeat is the one thing that is NOT guaranteed to have
# happened yet (it can take up to a few seconds). Covers both branches of
# current(): no open session (idle/starting) and an open session (running).
def test_set_target_is_visible_in_current_with_no_heartbeat(clock):
    svc = make_service(clock)
    svc.set_target(11)
    assert svc.current()["targetReps"] == 11


def test_set_target_is_visible_in_current_while_running_with_no_heartbeat(clock):
    svc = make_service(clock)
    svc.handle_event("started", 0, 0)
    svc.set_target(7)
    assert svc.current()["targetReps"] == 7


def test_current_falls_back_to_live_target_once_the_edit_is_acked(clock):
    svc = make_service(clock)
    svc.set_target(11)
    assert svc.current()["targetReps"] == 11
    svc.handle_heartbeat("idle", 0, 0, target=11)
    # no longer outstanding -- current() now reports it via live_target
    assert svc.current()["targetReps"] == 11
    assert svc.fetch_target() is None


def test_default_device_backcompat(clock):
    svc = SessionService(now=clock)
    svc.queue_start()  # no device_id
    assert svc.fetch_command() == "start"
    assert svc.device is svc._device(DEFAULT_DEVICE_ID)


def test_late_idle_heartbeat_does_not_close_a_fresh_session(clock):
    svc = make_service(clock)
    svc.handle_event("started", 0, 0, uid="u1")
    svc.handle_heartbeat("idle", 0, 0)
    assert db.get_open_session() is not None


def test_stop_cancels_a_start_the_device_has_not_fetched(clock):
    svc = make_service(clock)
    svc.queue_start()
    svc.queue_stop()
    assert svc.fetch_command() is None
    assert svc.current()["state"] == "idle"


def test_stop_after_device_fetched_start_sends_stop(clock):
    svc = make_service(clock)
    svc.queue_start()
    assert svc.fetch_command() == "start"
    svc.queue_stop()
    assert svc.fetch_command() == "stop"
    assert svc.current()["state"] == "idle"


@pytest.mark.parametrize("command", ["start", "voice_start"])
@pytest.mark.parametrize("poll_first", [False, True])
def test_new_start_cannot_replace_unconfirmed_stop(clock, command, poll_first):
    svc = make_service(clock)
    svc.queue_start()
    assert svc.fetch_command() == "start"
    svc.queue_stop()
    stop_id = svc.command_id()
    if poll_first:
        assert svc.fetch_command() == "stop"
    with pytest.raises(ConflictError, match="stop"):
        svc.queue_start(target_reps=37, command=command)
    assert svc.fetch_command() == "stop"
    assert svc.command_id() == stop_id
    assert svc.fetch_target() is None
    svc.handle_event("stopped", 0, 0)
    svc.queue_start(command=command)
    assert svc.fetch_command() == command


def test_each_queued_command_gets_a_new_id(clock):
    svc = make_service(clock)
    svc.queue_start()
    first = svc.command_id()
    svc.fetch_command()
    assert svc.command_id() == first  # a repeat keeps its id
    svc.queue_stop()
    assert svc.command_id() != first


def test_stop_for_unknown_uid_leaves_the_open_session(clock):
    svc = make_service(clock)
    svc.handle_event("started", 0, 0, uid="new")
    svc.handle_event("stopped", 30, 3, uid="old-never-seen")
    assert db.get_open_session() is not None


def test_poll_returns_command_with_its_own_id(clock):
    svc = make_service(clock)
    svc.queue_start()
    polled = svc.poll_command()
    assert polled["command"] == "start"
    assert polled["commandId"] == svc.command_id()


def test_running_heartbeat_without_a_start_event_can_still_be_stopped(clock):
    svc = SessionService(now=clock)
    svc.handle_heartbeat("running", 15, 2, device_id="d1")
    status = svc.current("d1")
    assert status["state"] == "running" and status["sessionId"]
    assert svc.busy()
    svc.queue_stop("d1")
    assert svc.poll_command("d1")["command"] == "stop"


def test_late_started_event_adopts_the_healed_row(clock):
    svc = SessionService(now=clock)
    svc.handle_heartbeat("running", 3, 0, device_id="d1")
    healed = svc.current("d1")["sessionId"]
    assert svc.handle_event("started", 4, 0, "d1", uid="u1") == healed
    assert svc.handle_event("stopped", 40, 3, "d1", uid="u1") == healed
    assert svc.current("d1")["state"] == "idle"


def test_running_heartbeat_just_after_a_stop_does_not_reopen(clock):
    svc = SessionService(now=clock)
    svc.handle_event("started", 0, 0, "d1", uid="u1")
    svc.handle_event("stopped", 30, 2, "d1", uid="u1")
    svc.handle_heartbeat("running", 30, 2, device_id="d1")  # built before the stop
    assert svc.current("d1")["state"] == "idle"
