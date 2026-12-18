"""Session state machine: the server-side source of truth (spec: Approach A).

[TH] เครื่องสถานะของเซสชัน ฝั่งเซิร์ฟเวอร์ถือเป็นความจริงหลัก (ต้นทาง)
     รับเหตุการณ์/สัญญาณชีพจาก ESP32 และคำสั่ง start/stop จากแอป แล้วบันทึกลงฐานข้อมูล
     พร้อมกลไกเยียวยา เช่น ปิดเซสชันค้างเมื่ออุปกรณ์เงียบหรือพลาดเหตุการณ์ 'stopped'
"""

import functools
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db
from .db import DEFAULT_DEVICE_ID
from .state import COMMAND_TTL_SEC, DeviceState

AUTO_CLOSE_AFTER_SEC = 60
# An idle heartbeat closes an open session only once the session is this old: a
# heartbeat built before the start can land just after the started event.
# [TH] สัญญาณชีพ idle จะปิดรอบที่เปิดอยู่ได้เมื่อรอบมีอายุเกินนี้ เพราะสัญญาณชีพที่สร้างก่อนเริ่มอาจมาถึงหลังเหตุการณ์ started
HEAL_GRACE_SEC = 10

# A running heartbeat that arrives this soon after a stopped event was built
# before the stop, so it does not reopen a session.
# [TH] สัญญาณชีพ running ที่มาถึงภายในเวลานี้หลังเหตุการณ์ stopped ถูกสร้างก่อนหยุด จึงไม่เปิดรอบใหม่
STOP_SETTLE_SEC = 5

# A pain report this soon after a session ends is about that session: it is what
# the after-session check-in collects.
# [TH] รายงานอาการที่มาภายในเวลานี้หลังรอบจบ ถือเป็นของรอบนั้น ซึ่งคือสิ่งที่การถามอาการหลังจบรอบเก็บ
RECENT_SESSION_SEC = 15 * 60

# The device writes its card in Thai local time, which has no DST.
# [TH] อุปกรณ์เขียนเวลาลงการ์ดเป็นเวลาไทย ซึ่งไม่มีการปรับเวลาตามฤดูกาล
DEVICE_TZ = timezone(timedelta(hours=7))


def _start_blocked(block: str | None, command: str | None) -> bool:
    # The controller supports standalone app starts, but voice needs a display.
    return block in ("panel_required", "fault", "start_stuck", "updating") or (
        block == "no_display" and command == "voice_start"
    )


def _locked(method):
    """Run the method under the service lock.

    FastAPI runs these sync routes on a thread pool, so two requests could interleave
    inside a check-then-act (two starts both passing the checks, a poll reading a
    command with another command's id). One lock for the whole service is enough at
    a few requests a second.
    [TH] FastAPI รันเส้นทางแบบ sync บนหลายเธรด สองคำขออาจสลับกันกลางการตรวจแล้วทำ จึงล็อกทั้งบริการด้วยล็อกเดียว
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            if not self._restored_stops:
                for row in db.load_stops(self._now(), COMMAND_TTL_SEC):
                    self._device(row["device_id"]).restore_stop(row["command_id"], row["queued_at"])
                self._restored_stops = True
            return method(self, *args, **kwargs)

    return wrapper


class ConflictError(Exception):
    """Request conflicts with current session state (HTTP 409)."""


class SessionService:
    def __init__(self, now=time.time):
        self._now = now
        self._started_at = now()
        self._lock = threading.RLock()
        self._devices: dict[str, DeviceState] = {}
        self._restored_stops = False
        # Set once a server update is about to restart the process: no new
        # remote start or voice call is admitted after that.
        # [TH] ตั้งเมื่อการอัปเดตกำลังจะรีสตาร์ตโปรเซส หลังจากนั้นไม่รับคำสั่งเริ่มหรือการโทรเสียงใหม่
        self.closing = False

    def _device(self, device_id: str) -> DeviceState:
        dev = self._devices.get(device_id)
        if dev is None:
            dev = DeviceState(now=self._now)
            self._devices[device_id] = dev
        return dev

    @property
    def device(self) -> DeviceState:
        """Back-compat accessor for the default device."""
        return self._device(DEFAULT_DEVICE_ID)

    def _iso_now(self) -> str:
        return datetime.fromtimestamp(self._now(), tz=timezone.utc).isoformat()

    # --- ESP32-facing ---

    @_locked
    def fetch_command(self, device_id: str = DEFAULT_DEVICE_ID) -> str | None:
        return self._device(device_id).fetch_command()

    @_locked
    def poll_command(self, device_id: str = DEFAULT_DEVICE_ID) -> dict:
        """Everything a device poll returns, read in one step so the command and its
        id always belong together.
        [TH] ทุกอย่างที่การโพลของอุปกรณ์ได้รับ อ่านในขั้นเดียว คำสั่งกับรหัสของมันจึงตรงกันเสมอ
        """
        dev = self._device(device_id)
        return {
            "command": dev.fetch_command(),
            "commandId": dev.command_id,
            "targetReps": dev.fetch_desired_target(),
            "timings": dev.fetch_desired_timings(),
        }

    @_locked
    def command_id(self, device_id: str = DEFAULT_DEVICE_ID) -> str:
        return self._device(device_id).command_id

    @_locked
    def fetch_target(self, device_id: str = DEFAULT_DEVICE_ID) -> int | None:
        return self._device(device_id).fetch_desired_target()

    @_locked
    def set_target(self, reps: int, device_id: str = DEFAULT_DEVICE_ID, *, voice: bool = False) -> None:
        # Never a ConflictError: the target is editable while a session runs, and
        # the controller applies a lowered one at the end of the current rest.
        # [TH] ไม่เคยชนสถานะ เพราะแก้เป้าหมายได้ระหว่างที่รอบกำลังเดิน
        #      และคอนโทรลเลอร์จะใช้ค่าที่ปรับลดลงเมื่อสิ้นสุดการพักครั้งปัจจุบัน
        dev = self._device(device_id)
        if voice and (dev.pending_command() == "stop" or dev.motion_unconfirmed):
            raise ConflictError("wait for confirmed motion status before changing target")
        dev.set_desired_target(reps)

    @_locked
    def set_timings(self, timings: dict, device_id: str = DEFAULT_DEVICE_ID) -> None:
        self._device(device_id).set_desired_timings(timings)

    @_locked
    def fetch_timings(self, device_id: str = DEFAULT_DEVICE_ID) -> dict | None:
        return self._device(device_id).fetch_desired_timings()

    @_locked
    def handle_event(
        self,
        event_type: str,
        elapsed_sec: int,
        reps: int,
        device_id: str = DEFAULT_DEVICE_ID,
        uid: str | None = None,
    ) -> str | None:
        # [TH] จัดการเหตุการณ์จากอุปกรณ์: "started" เปิดเซสชันใหม่ อื่นๆ ปิดเซสชันที่เปิดอยู่
        dev = self._device(device_id)
        if event_type == "started":
            # A started event whose uid the server already holds is a retry of one
            # it acted on (the reply was lost, not the request). Answering with the
            # same row matters more than it looks: falling through would treat that
            # very session as a stale one and close it seconds after it began.
            # [TH] เหตุการณ์ started ที่มี uid ซึ่งเซิร์ฟเวอร์มีอยู่แล้ว คือการส่งซ้ำของเหตุการณ์ที่ทำไปแล้ว
            #      (คำตอบหาย ไม่ใช่คำขอหาย) การตอบด้วยแถวเดิมสำคัญกว่าที่เห็น ถ้าปล่อยผ่านไป
            #      เซสชันนั้นเองจะถูกมองว่าค้างและถูกปิดไม่กี่วินาทีหลังเริ่ม
            if uid:
                again = db.get_session_by_uid(device_id, uid)
                if again is not None:
                    return again["id"]
            stale = db.get_open_session(device_id)
            # The row a running heartbeat opened because this start event was
            # late becomes this session's row instead of being closed as stale.
            # [TH] แถวที่สัญญาณชีพ running เปิดไว้เพราะเหตุการณ์เริ่มมาช้า กลายเป็นแถวของรอบนี้ ไม่ถูกปิดทิ้ง
            if stale is not None and stale["id"] == dev.healed_session_id:
                dev.healed_session_id = None
                if uid:
                    db.set_session_uid(stale["id"], uid)
                dev.clear_pending_start()
                dev.consume_start_origin()
                dev.heartbeat("running", elapsed_sec, reps, target=dev.live_target)
                return stale["id"]
            if stale is not None:
                # power-glitch recovery: close stale session with last-known numbers
                # [TH] กู้จากไฟกระตุก: ปิดเซสชันค้างด้วยตัวเลขล่าสุดที่รู้
                db.close_session(
                    stale["id"], self._iso_now(), dev.live_elapsed_sec, dev.live_reps
                )
            origin = "app" if dev.consume_start_origin() else "device"
            # the start intent is satisfied; a still-queued "start" would otherwise
            # be fetched stale by the device's next poll
            dev.clear_pending_start()
            session_id = db.create_session(self._iso_now(), origin, device_id, uid)
            # an event is proof of life: refresh liveness so a fresh session isn't
            # immediately auto-closed by silence that preceded this event
            # target is carried through, not defaulted -- this is a lifecycle
            # event, not a target report, so it must not blank live_target
            # [TH] ส่งต่อค่าเป้าหมายเดิม ไม่ใช้ค่าเริ่มต้น เพราะนี่คือเหตุการณ์วงจรชีวิต
            #      ไม่ใช่การรายงานเป้าหมาย จึงต้องไม่ทำให้ live_target ว่างไป
            dev.heartbeat("running", elapsed_sec, reps, target=dev.live_target)
            return session_id

        open_session = db.get_open_session(device_id)
        named = db.get_session_by_uid(device_id, uid) if uid else None
        # A stopped event for an older session than the open one is history: it
        # closes its own row but must not touch the live counters or the newer
        # session's pending stop, or that stop would never reach the device.
        # [TH] เหตุการณ์ stopped ของรอบที่เก่ากว่ารอบที่เปิดอยู่เป็นประวัติ ปิดได้แค่แถวของตัวเอง
        #      ห้ามแตะตัวเลขสดหรือคำสั่งหยุดที่ค้างของรอบใหม่ ไม่อย่างนั้นคำสั่งหยุดจะไม่ถึงเครื่อง
        stale_event = bool(
            uid and open_session is not None and open_session["uid"] and open_session["uid"] != uid
        )
        if named is not None and named["ended_at"] is not None:
            return named["id"]  # A replay cannot acknowledge a later stop.
        # A stopped event that names its session closes that one and nothing else.
        # Closing "the newest open one" let a late stop for an old session end the
        # session that had started after it, with the old one's numbers.
        # [TH] เหตุการณ์ stopped ที่ระบุหมายเลขรอบจะปิดเฉพาะรอบนั้น ไม่ใช่ "รอบล่าสุดที่เปิดอยู่"
        #      ซึ่งเคยทำให้คำสั่งหยุดที่มาช้าของรอบเก่าไปปิดรอบที่เริ่มทีหลังด้วยตัวเลขของรอบเก่า
        if named is not None:
            db.close_session(named["id"], self._iso_now(), elapsed_sec, reps)
            if not stale_event:
                self._mark_stopped(device_id, elapsed_sec, reps)
            return named["id"]
        if stale_event:
            return None
        if open_session is None:
            # An unknown tagged report cannot identify a command in transit.
            if uid and (dev.start_in_flight() or dev.pending_command() == "stop"):
                return None
            self._mark_stopped(device_id, elapsed_sec, reps)
            return None
        # A stop that names a session the server never saw is not for the open one,
        # unless that one carries no uid (a pre-uid device, or a healed row).
        # [TH] stop ที่ระบุรอบที่เซิร์ฟเวอร์ไม่รู้จัก ไม่ใช่ของรอบที่เปิดอยู่ ยกเว้นรอบนั้นไม่มี uid
        # Persist the first known UID with the close so delayed events and SD
        # uploads find this same row even when START never arrived.
        db.close_session(open_session["id"], self._iso_now(), elapsed_sec, reps, uid=uid)
        self._mark_stopped(device_id, elapsed_sec, reps)
        return open_session["id"]

    def _mark_stopped(self, device_id: str, elapsed_sec: int, reps: int) -> None:
        dev = self._device(device_id)
        if dev.pending_command() == "stop":
            db.forget_stop(device_id, dev.command_id)
        dev.heartbeat("idle", elapsed_sec, reps, target=dev.live_target)
        dev.stopped_at = self._now()
        # A stop stays fetchable until this transition confirms that the device
        # acted. This makes one lost command response harmless.
        # [TH] คำสั่งหยุดจะยังถูกส่งซ้ำจนกว่าเหตุการณ์นี้ยืนยันว่าเครื่องทำตามแล้ว
        dev.clear_pending_command("stop")
        # a start cannot be in flight across a completed session
        dev.clear_start_in_flight()
        dev.healed_session_id = None

    @_locked
    def handle_upload(
        self,
        uid: str,
        ended_at: str | None,
        duration_sec: int,
        reps: int,
        fault: bool,
        patient_code: str | None,
        device_id: str = DEFAULT_DEVICE_ID,
    ) -> str:
        """A session row from the device's SD card, sent after the fact.

        ended_at is the card's local "YYYY-MM-DD HH:MM:SS", or None when the device
        did not know the time. Unknown or unreadable times fall back to now: the
        row still counts, it is just dated when it arrived.

        [TH] แถวรอบการทำงานจากการ์ด SD ของอุปกรณ์ ที่ส่งมาทีหลัง
             ended_at คือเวลาท้องถิ่นบนการ์ด หรือ None ถ้าอุปกรณ์ไม่ทราบเวลา
             เวลาที่ไม่ทราบหรืออ่านไม่ออกจะใช้เวลาปัจจุบันแทน แถวยังถูกนับ แค่ลงวันที่ตอนที่มาถึง
        """
        now = datetime.fromtimestamp(self._now(), tz=timezone.utc)
        duration = timedelta(seconds=max(duration_sec, 0))
        ended = None
        if ended_at:
            try:
                ended = datetime.strptime(ended_at, "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=DEVICE_TZ
                )
            except ValueError:
                ended = None
        # A finish time in the future is a device clock set wrong, not a session
        # that has not happened yet; it is dated on arrival like an unknown one.
        # Five minutes of slack covers ordinary drift between the two clocks.
        # [TH] เวลาจบที่อยู่ในอนาคตคือนาฬิกาอุปกรณ์ที่ตั้งผิด ไม่ใช่รอบที่ยังไม่เกิด จึงลงวันที่ตอนที่มาถึง
        #      เหมือนเวลาที่ไม่ทราบ เผื่อไว้ห้านาทีสำหรับความคลาดเคลื่อนปกติระหว่างสองนาฬิกา
        if ended is None or ended > now + timedelta(minutes=5):
            ended = now
        # A session the server already opened live keeps the server's clock at both
        # ends: its start came from that clock, and taking the end from the device's
        # would let any skew between the two make it end before it began.
        # [TH] รอบที่เซิร์ฟเวอร์เปิดไว้แล้วแบบสดใช้นาฬิกาของเซิร์ฟเวอร์ทั้งสองฝั่ง เพราะเวลาเริ่มมาจากนาฬิกานั้น
        #      ถ้าเอาเวลาจบจากนาฬิกาอุปกรณ์ ความคลาดเคลื่อนระหว่างสองนาฬิกาจะทำให้รอบจบก่อนที่จะเริ่มได้
        live = db.get_session_by_uid(device_id, uid)
        if live is not None and live["ended_at"] is None:
            started = datetime.fromisoformat(live["started_at"])
            ended = started + duration
        else:
            started = ended - duration
        # Stored in UTC like every row the server writes itself: the history is
        # sorted as text, and mixed offsets do not sort as times.
        # [TH] เก็บเป็น UTC เหมือนทุกแถวที่เซิร์ฟเวอร์เขียนเอง เพราะประวัติเรียงลำดับแบบข้อความ
        #      และเวลาที่มีเขตเวลาปนกันจะเรียงไม่ตรงตามเวลาจริง
        started = started.astimezone(timezone.utc)
        ended = ended.astimezone(timezone.utc)
        code = patient_code if patient_code and patient_code != "-" else None
        session_id = db.record_device_session(
            device_id,
            uid,
            started.isoformat(),
            ended.isoformat(),
            duration_sec,
            reps,
            fault,
            code,
        )
        if live is not None and live["ended_at"] is None:
            self._mark_stopped(device_id, duration_sec, reps)
        return session_id

    @_locked
    def handle_heartbeat(
        self,
        state: str,
        elapsed_sec: int,
        reps: int,
        target: int | None = None,
        device_id: str = DEFAULT_DEVICE_ID,
        start_block: str | None = None,
    ) -> None:
        dev = self._device(device_id)
        dev.start_block = start_block
        if _start_blocked(start_block, dev.pending_command()):
            # Withdraw retries, but a fetched START may already be in transit.
            # Keep STOP available until acknowledgement or expiry.
            dev.clear_pending_start()
        prev_elapsed = dev.live_elapsed_sec
        prev_reps = dev.live_reps
        open_session = db.get_open_session(device_id) if state == "idle" else None
        if open_session is not None and self._age_sec(open_session) < HEAL_GRACE_SEC:
            # Accept connectivity and target acknowledgements without letting a
            # pre-start idle packet reset the running counters.
            dev.heartbeat("running", prev_elapsed, prev_reps, target=target)
            return
        dev.heartbeat(state, elapsed_sec, reps, target=target)
        if state == "running":
            # heal: the device is running but its started event never arrived.
            # Without a row the server said idle, refused STOP, and let an update
            # restart it mid-session. The late started event adopts this row.
            # [TH] เยียวยา: เครื่องกำลังทำงานแต่เหตุการณ์ started ไม่มาถึง ถ้าไม่มีแถว เซิร์ฟเวอร์จะบอกว่าว่าง
            #      ปฏิเสธคำสั่งหยุด และยอมให้อัปเดตรีสตาร์ตกลางรอบ เหตุการณ์ started ที่มาช้าจะรับแถวนี้ไปใช้
            settled = dev.stopped_at is None or self._now() - dev.stopped_at > STOP_SETTLE_SEC
            if db.get_open_session(device_id) is None:
                if not settled:
                    # Could be an old packet or a new run with a lost START.
                    # Keep STOP available without creating a phantom session.
                    dev.motion_unconfirmed = True
                    dev.clear_pending_start()
                    return
                started = datetime.fromtimestamp(
                    self._now() - max(elapsed_sec, 0), tz=timezone.utc
                ).isoformat()
                origin = "app" if dev.start_in_flight() else "device"
                dev.healed_session_id = db.create_session(started, origin, device_id)
                dev.cancel_start()  # Running confirms START even if its event was lost.
        if state == "idle":
            # heal: device idle but a session is still open (lost 'stopped' event)
            # [TH] เยียวยา: อุปกรณ์ว่างแต่ยังมีเซสชันเปิดค้าง (เหตุการณ์ 'stopped' หาย) จึงปิดให้
            if open_session is not None:
                db.close_session(
                    open_session["id"], self._iso_now(), prev_elapsed, prev_reps
                )

    def _age_sec(self, session) -> float:
        started = datetime.fromisoformat(session["started_at"])
        return self._now() - started.timestamp()

    # --- app-facing ---

    @_locked
    def queue_start(
        self,
        device_id: str = DEFAULT_DEVICE_ID,
        target_reps: int | None = None,
        command: str = "start",
    ) -> None:
        # [TH] แอปสั่งเริ่ม: กันซ้ำหลายทาง (มีเซสชันเปิดอยู่ / คำสั่งค้าง / start กำลังไปถึงอุปกรณ์)
        #      ผู้ช่วยเสียงใช้ฟังก์ชันเดียวกันด้วย command="voice_start"
        self._auto_close_if_silent(device_id)
        dev = self._device(device_id)
        if self.closing:
            raise ConflictError("server is restarting for an update")
        if db.get_open_session(device_id) is not None:
            raise ConflictError("session already running")
        if _start_blocked(dev.start_block, command):
            raise ConflictError("remote start blocked until the machine is checked at the panel")
        # A fetched start can be cancelled before the first session event.
        # Preserve its stop across retries, even when the session still looks idle.
        if dev.pending_command() == "stop":
            raise ConflictError("stop pending")
        if dev.motion_unconfirmed:
            raise ConflictError("waiting for motion status after disconnect")
        if dev.start_pending():
            raise ConflictError("start already queued")
        if dev.start_in_flight():
            raise ConflictError("start in progress")
        # A one-run override must leave with START, never become a settings edit.
        dev.queue_command(command, start_target=target_reps)

    @_locked
    def start_block(self, device_id: str = DEFAULT_DEVICE_ID) -> str | None:
        """Why the device last said it cannot start, or None. Only while it is
        online: an old reason from a machine that went quiet means nothing.

        [TH] เหตุผลล่าสุดที่อุปกรณ์บอกว่าเริ่มไม่ได้ ใช้เฉพาะตอนออนไลน์อยู่
        """
        dev = self._device(device_id)
        return dev.start_block if dev.device_online() else None

    @_locked
    def queue_stop(self, device_id: str = DEFAULT_DEVICE_ID) -> str | None:
        self._auto_close_if_silent(device_id)
        dev = self._device(device_id)
        active = db.get_open_session(device_id)
        if active is None and not dev.motion_unconfirmed and dev.pending_command() != "stop":
            # A stop before the start became a session cancels the start. Without
            # this the start kept repeating to the device for up to 30 s after the
            # user pressed stop, and the leg could still lift.
            # [TH] stop ก่อนที่ start จะกลายเป็นรอบ คือการยกเลิก start ไม่อย่างนั้น start ยังถูกส่งซ้ำอีกถึง 30 วินาที
            if dev.start_pending() or dev.start_in_flight():
                if not dev.cancel_start():
                    return None
            else:
                raise ConflictError("no session running")
        queued_at = self._now()
        dev.queue_command("stop")
        db.save_stop(device_id, dev.command_id, queued_at)
        return active["id"] if active is not None else None

    @_locked
    def current(self, device_id: str = DEFAULT_DEVICE_ID) -> dict:
        self._auto_close_if_silent(device_id)
        dev = self._device(device_id)
        online = dev.status_fresh() and not dev.motion_unconfirmed
        stop_status = {"stopPending": True} if dev.pending_command() == "stop" else {}
        open_session = db.get_open_session(device_id)
        # An edit the device has not yet echoed back over a heartbeat must
        # still show up here immediately: the app's re-read after setTarget()
        # relies on it, and live_target alone is the pre-edit number until the
        # device's next heartbeat. Fall back to live_target only once nothing
        # is outstanding.
        # [TH] การแก้ไขที่อุปกรณ์ยังไม่ได้ส่งสัญญาณชีพยืนยันกลับมาต้องยังปรากฏตรงนี้ทันที
        #      การอ่านซ้ำของแอปหลังเรียก setTarget() พึ่งพาค่านี้อยู่ และ live_target อย่างเดียว
        #      จะเป็นตัวเลขก่อนแก้ไขจนกว่าจะถึงสัญญาณชีพครั้งถัดไปของอุปกรณ์
        #      ใช้ live_target ก็ต่อเมื่อไม่มีค่าค้างอยู่เท่านั้น
        desired_target = dev.fetch_desired_target()
        target_reps = desired_target if desired_target is not None else dev.live_target
        if open_session is not None:
            return {
                **stop_status,
                "sessionId": open_session["id"],
                "state": "running",
                "elapsedSec": dev.live_elapsed_now(),
                "reps": dev.live_reps,
                "deviceOnline": online,
                "targetReps": target_reps,
            }
        state = (
            "starting"
            if dev.start_pending() or dev.start_in_flight()
            else "idle"
        )
        return {
            **stop_status,
            "sessionId": None,
            "state": state,
            "elapsedSec": 0,
            "reps": 0,
            "deviceOnline": online,
            "targetReps": target_reps,
        }

    @_locked
    def busy(self) -> bool:
        """Keep updates out of command delivery and the session recovery window.

        [TH] รอคำสั่งที่ยังค้างและให้เวลาบอร์ดเชื่อมกลับก่อนอัปเดต
        """
        for dev in self._devices.values():
            if dev.pending_command() is not None or dev.start_in_flight():
                return True
            if dev.motion_unconfirmed and dev.status_fresh():
                return True
        for device_id in db.open_session_devices():
            silent = self._device(device_id).seconds_since_heartbeat()
            if silent is None:
                # A persisted session may predate this server process.
                silent = self._now() - self._started_at
            if silent <= AUTO_CLOSE_AFTER_SEC:
                return True
        return False

    @_locked
    def report_pain(
        self, level: int | None, note: str | None, device_id: str = DEFAULT_DEVICE_ID
    ) -> str:
        # [TH] บันทึกอาการเจ็บที่ผู้ป่วยบอกผู้ช่วยเสียง ผูกกับรอบที่กำลังทำงาน
        #      หรือรอบที่เพิ่งจบไม่เกิน RECENT_SESSION_SEC (การถามอาการหลังจบรอบ)
        session = db.get_open_session(device_id) or self._recent_session(device_id)
        return db.insert_pain_report(
            device_id,
            None if session is None else session["id"],
            self._iso_now(),
            level,
            note,
        )

    def _recent_session(self, device_id: str):
        """The last finished session if it ended within RECENT_SESSION_SEC: a
        report made in the after-session check-in belongs to it.

        [TH] รอบล่าสุดที่จบภายใน RECENT_SESSION_SEC รายงานที่ได้ตอนถามอาการหลังจบรอบเป็นของรอบนี้
        """
        last = db.get_last_finished_session(device_id)
        if last is None:
            return None
        ended = datetime.fromisoformat(last["ended_at"]).timestamp()
        return last if self._now() - ended <= RECENT_SESSION_SEC else None

    @_locked
    def last_session_summary(self, device_id: str = DEFAULT_DEVICE_ID) -> dict | None:
        # [TH] สรุปรอบที่เพิ่งจบ ใช้เปิดบทสนทนาถามอาการหลังออกกำลังกาย
        last = self._recent_session(device_id)
        if last is None:
            return None
        return {"reps": last["reps"], "minutes": round((last["duration_sec"] or 0) / 60)}

    @_locked
    def pain_reports(self, device_id: str = DEFAULT_DEVICE_ID, limit: int = 50) -> list[dict]:
        # [TH] อาการเจ็บที่แจ้งผู้ช่วยเสียงบนเครื่องนี้ ล่าสุดก่อน
        rows = db.list_pain_reports(device_id)[::-1][:limit]
        return [
            {
                "id": r["id"],
                "reportedAt": r["reported_at"],
                "level": r["level"],
                "note": r["note"],
            }
            for r in rows
        ]

    @_locked
    def history(self, device_id: str = DEFAULT_DEVICE_ID, days: int = 30) -> dict:
        """This machine's finished sessions and pain reports over the last `days`,
        in Thai local dates, for the voice assistant to analyse.

        [TH] รอบที่จบแล้วและอาการเจ็บของเครื่องนี้ในช่วง `days` วันล่าสุด เป็นวันที่ตามเวลาไทย
             ให้ผู้ช่วยเสียงนำไปวิเคราะห์
        """
        now = datetime.fromtimestamp(self._now(), tz=timezone.utc)
        since = (now - timedelta(days=days)).isoformat()

        def local_day(iso: str) -> str:
            return datetime.fromisoformat(iso).astimezone(DEVICE_TZ).date().isoformat()

        sessions = [
            {
                "date": local_day(r["started_at"]),
                "reps": r["reps"],
                "minutes": round((r["duration_sec"] or 0) / 60, 1),
                "fault": bool(r["fault"]),
            }
            for r in db.list_device_sessions(device_id, since)
        ]
        pain = [
            {"date": local_day(r["reported_at"]), "level": r["level"], "note": r["note"]}
            for r in db.list_pain_reports(device_id)
            if r["reported_at"] >= since
        ]
        return {
            "days": days,
            "today": now.astimezone(DEVICE_TZ).date().isoformat(),
            "sessionCount": len(sessions),
            "totalReps": sum(s["reps"] for s in sessions),
            "sessions": sessions,
            "painReports": pain,
        }

    def progress(self, device_id: str, days: int) -> dict:
        now = datetime.fromtimestamp(self._now(), tz=DEVICE_TZ)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        first = today - timedelta(days=days-1)
        previous = first - timedelta(days=days)
        current, prior = db.progress(device_id, *[
            dt.astimezone(timezone.utc).isoformat()
            for dt in (previous, first, now + timedelta(microseconds=1))
        ])
        return {
            "scope": "this device, all users, finished sessions by start date",
            "asOfBangkok": now.isoformat(timespec="seconds"),
            "days": days,
            "current": {"from": first.date().isoformat(), "through": now.date().isoformat(), **current},
            "previous": {"from": previous.date().isoformat(),
                         "through": (first - timedelta(days=1)).date().isoformat(), **prior},
        }

    @_locked
    def claim(self, session_id: str, patient_code: str) -> bool:
        return db.claim_session(session_id, patient_code)

    @_locked
    def list_for_patient(self, patient_code: str) -> list[dict]:
        # Every device, not just the default one: a patient's sessions can come from
        # any machine, and a stale one left open on another would stay "running".
        # [TH] ทุกอุปกรณ์ ไม่ใช่แค่อุปกรณ์ตั้งต้น เพราะรอบของคนไข้มาจากเครื่องไหนก็ได้
        #      และรอบที่ค้างเปิดไว้บนเครื่องอื่นจะยังเป็น "กำลังทำงาน" อยู่
        for device_id in list(self._devices):
            self._auto_close_if_silent(device_id)
        return [
            {
                "id": row["id"],
                "startedAt": row["started_at"],
                "endedAt": row["ended_at"],
                "durationSec": row["duration_sec"],
                "reps": row["reps"],
                "patientCode": row["patient_code"],
                "fault": bool(row["fault"]),
            }
            for row in db.list_sessions(patient_code)
        ]

    def _auto_close_if_silent(self, device_id: str = DEFAULT_DEVICE_ID) -> None:
        # [TH] ปิดเซสชันอัตโนมัติถ้าอุปกรณ์เงียบนานเกินกำหนด (ป้องกันเซสชันค้างค้าง)
        dev = self._device(device_id)
        silent_for = dev.seconds_since_heartbeat()
        if silent_for is None:
            # Allow persisted sessions the same recovery window as busy().
            silent_for = self._now() - self._started_at
        if silent_for <= AUTO_CLOSE_AFTER_SEC:
            return
        open_session = db.get_open_session(device_id)
        if open_session is not None:
            db.close_session(
                open_session["id"], self._iso_now(), dev.live_elapsed_sec, dev.live_reps
            )
            dev.motion_unconfirmed = True
            dev.live_state = "idle"
