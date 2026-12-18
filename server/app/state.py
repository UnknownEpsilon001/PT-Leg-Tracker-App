"""In-memory device-facing state: one-slot command queue + liveness tracking.

[TH] สถานะฝั่งอุปกรณ์ที่เก็บในหน่วยความจำ: คิวคำสั่งช่องเดียว + การติดตามว่าอุปกรณ์ยังมีชีวิต
     ใช้เป็นตัวกลางระหว่างแอป (สั่ง start/stop) กับ ESP32 (มาดึงคำสั่งและส่งสัญญาณชีพ)
"""

import logging
import time

COMMAND_TTL_SEC = 30  # คำสั่งที่ค้างเกินนี้ถือว่าหมดอายุ (วินาที)
LIVE_EXTRAPOLATE_MAX_SEC = 5  # นับเวลาต่อเองได้ไม่เกินนี้หลังสัญญาณชีพล่าสุด (วินาที)
log = logging.getLogger("uvicorn.error")
DEVICE_OFFLINE_AFTER_SEC = 10  # ไม่ได้ยินสัญญาณชีพเกินนี้ถือว่าอุปกรณ์ออฟไลน์ (วินาที)

# "voice_start" is a start the voice assistant asked for. The device runs it
# through its own gate (the confirmation screen or a countdown), never at once
# like an app "start". Both count as a start for every guard here.
# [TH] "voice_start" คือคำสั่งเริ่มที่ผู้ช่วยเสียงขอ อุปกรณ์จะผ่านด่านของตัวเองก่อน
#      (หน้ายืนยันหรือการนับถอยหลัง) ไม่เริ่มทันทีแบบ "start" ของแอป ทุกการตรวจในไฟล์นี้นับทั้งสองเป็นการเริ่ม
START_COMMANDS = ("start", "voice_start")


class DeviceState:
    def __init__(self, now=time.time):
        self._now = now
        self._pending_command: str | None = None
        self.command_id = ""
        self._queued_at = 0.0
        self._start_command_fetched = False
        self._start_fetched_at = 0.0
        self._last_heartbeat_at: float | None = None
        self.live_state = "idle"
        self.live_elapsed_sec = 0
        self.motion_unconfirmed = False
        self._live_at: float | None = None  # when live_* last came from the device — เวลาที่ได้ค่าสดจากอุปกรณ์ล่าสุด
        self._handed_out: str | None = None
        self.live_reps = 0
        self.live_target = 0
        self._desired_target: int | None = None
        self._start_target: int | None = None
        self._target_queued_at = 0.0
        self._desired_timings: dict | None = None
        self._timings_queued_at = 0.0
        # Why the device cannot start right now ("" = it can, None = never said).
        # [TH] เหตุผลที่อุปกรณ์เริ่มไม่ได้ตอนนี้ ("" = เริ่มได้, None = อุปกรณ์ไม่ได้บอก)
        self.start_block: str | None = None
        # The row a running heartbeat opened for a missed started event, and when
        # the last stopped event came in.
        # [TH] แถวที่สัญญาณชีพ running เปิดแทนเหตุการณ์ started ที่หาย และเวลาที่ได้เหตุการณ์ stopped ล่าสุด
        self.healed_session_id: str | None = None
        self.stopped_at: float | None = None

    def queue_command(self, command: str, *, start_target: int | None = None) -> None:
        self._start_target = start_target if command in START_COMMANDS else None
        if self._start_target is not None:
            # Supersede older edits so they cannot retarget the new run.
            self._desired_target = None
        self._pending_command = command
        self._queued_at = self._now()
        # A new id per queued command, so a device can tell a repeat of the one it
        # already acted on from a new one. Millisecond time, so ids from a restarted
        # server never collide with ones a device remembers.
        # [TH] รหัสใหม่ทุกครั้งที่สั่ง ให้อุปกรณ์แยกคำสั่งซ้ำออกจากคำสั่งใหม่ได้ ใช้เวลาเป็นมิลลิวินาทีจึงไม่ซ้ำแม้เซิร์ฟเวอร์รีสตาร์ต
        self.command_id = str(max(int(self._now() * 1000), int(self.command_id or 0) + 1))

    def restore_stop(self, command_id: str, queued_at: float) -> None:
        self._pending_command = "stop"
        self.motion_unconfirmed = True
        self.command_id = command_id
        self._queued_at = queued_at

    def status_fresh(self) -> bool:
        # A command GET confirms connectivity only, never a motion transition.
        return self._live_at is not None and 0 <= self._now() - self._live_at <= DEVICE_OFFLINE_AFTER_SEC

    def cancel_start(self) -> bool:
        """Withdraw a start that has not become a session. True if the device had
        already fetched it, so it may be moving and needs a stop.

        [TH] ยกเลิก start ที่ยังไม่กลายเป็นรอบ คืน True ถ้าอุปกรณ์ดึงไปแล้ว ซึ่งอาจเริ่มขยับแล้วและต้องสั่งหยุด
        """
        fetched = self.start_in_flight()
        self.clear_pending_start()
        self._start_command_fetched = False
        return fetched

    def pending_command(self) -> str | None:
        """Pending command, dropping it first if older than COMMAND_TTL_SEC."""
        if (
            self._pending_command is not None
            and self._now() - self._queued_at > COMMAND_TTL_SEC
        ):
            self._pending_command = None
        return self._pending_command

    def _record_contact(self) -> None:
        now = self._now()
        last = self._last_heartbeat_at
        # A poll or heartbeat restoring a lost link cannot revive an older START.
        # Preserve the fetched timestamp so an operator can still send STOP.
        if last is None or now - last > DEVICE_OFFLINE_AFTER_SEC:
            queued_before_loss = last is not None and self._queued_at <= last + DEVICE_OFFLINE_AFTER_SEC
            if queued_before_loss or now - self._queued_at > DEVICE_OFFLINE_AFTER_SEC:
                self.clear_pending_start()
        self._last_heartbeat_at = now

    def fetch_command(self) -> str | None:
        """Hand out the command until a device event acknowledges it or it expires.

        Repeating makes delivery survive a lost HTTP response. Controller start/stop
        handling is idempotent while the corresponding transition is in progress.

        [TH] ส่งคำสั่งซ้ำจนกว่าเหตุการณ์จากอุปกรณ์จะยืนยันหรือหมดเวลา เพื่อให้คำตอบ HTTP
             ที่หายครั้งเดียวไม่ทำให้คำสั่งหายตาม
        """
        # A command poll proves the device is alive as much as a heartbeat does.
        # Over a slow link heartbeats can lag, and counting only them showed a
        # polling device as offline and auto-closed its running session.
        # [TH] การดึงคำสั่งก็ยืนยันว่าอุปกรณ์ยังอยู่เหมือนสัญญาณชีพ ถ้านับแค่สัญญาณชีพ
        #      ลิงก์ที่ช้าจะทำให้อุปกรณ์ที่ยังโพลอยู่ดูเหมือนออฟไลน์ และรอบที่กำลังทำงานถูกปิดเอง
        self._record_contact()
        command = self.pending_command()
        # Logged on first hand-out only: the command repeats every poll until acked.
        # [TH] บันทึกเฉพาะครั้งแรกที่ส่งคำสั่ง เพราะคำสั่งถูกส่งซ้ำทุกครั้งที่โพลจนกว่าจะยืนยัน
        if command != self._handed_out:
            if command is not None:
                log.info("[CMD] %s handed to device", command)
            self._handed_out = command
        if command in START_COMMANDS:
            # A timed-out fetch must not lend its old timestamp to a new START.
            if not self.start_in_flight():
                self._start_command_fetched = True
                self._start_fetched_at = self._now()
        elif command is not None:
            self._start_command_fetched = False
        return command

    def clear_pending_command(self, command: str) -> None:
        """Acknowledge one command without clearing a newer replacement."""
        if self._pending_command == command:
            self._pending_command = None

    def clear_pending_start(self) -> None:
        """Drop a still-queued 'start' if the start intent is already satisfied
        (e.g. the physical button won the race before the device fetched it)."""
        for command in START_COMMANDS:
            self.clear_pending_command(command)

    def start_pending(self) -> bool:
        return self.pending_command() in START_COMMANDS

    def clear_start_in_flight(self) -> None:
        """A start cannot be in flight across a completed session."""
        self._start_command_fetched = False

    def consume_start_origin(self) -> bool:
        """True exactly once if the upcoming 'started' event follows an app command."""
        fetched = self.start_in_flight()
        self._start_command_fetched = False
        return fetched

    def start_in_flight(self) -> bool:
        """True while a fetched start awaits its 'started' confirmation (bounded by COMMAND_TTL_SEC)."""
        return (
            self._start_command_fetched
            and self._now() - self._start_fetched_at <= COMMAND_TTL_SEC
        )

    def set_desired_target(self, reps: int) -> None:
        self._start_target = None
        self._desired_target = reps
        self._target_queued_at = self._now()

    def fetch_desired_target(self) -> int | None:
        """The target the device should adopt, or None when it already has it.

        Like commands, it is repeated until the device acknowledges it. A target
        is acknowledged by the device's heartbeat reporting that value, which
        survives a dropped response.

        The acknowledgement is not the only way out, though: it also expires after
        COMMAND_TTL_SEC, like the timings do. A device whose heartbeat omits the
        field entirely — the pre-target-echo image that `target: int | None` in
        routes_device.py exists to model — can never ack, and without the clock
        this would repeat on every 1 Hz poll for the life of the process while
        current_status() kept reporting a desire the machine may never have taken.
        The device polls once a second, so anything online has fetched it long
        before the window closes.

        [TH] ไม่ใช่อ่านแล้วล้างแบบคำสั่ง เพราะคำสั่งที่ถูกใช้ซ้ำจะเริ่มสองรอบ
             แต่เป้าหมายที่ถูกใช้ซ้ำให้ผลเหมือนเดิม
             จึงส่งซ้ำไปจนกว่าสัญญาณชีพของอุปกรณ์จะรายงานค่านั้นกลับมา ซึ่งทนต่อการที่คำตอบหายได้
             แต่การยืนยันกลับไม่ใช่ทางออกทางเดียว ค่านี้หมดอายุตาม COMMAND_TTL_SEC เหมือนค่าเวลาของรอบด้วย
             อุปกรณ์ที่สัญญาณชีพไม่มีฟิลด์นี้เลย ซึ่งเป็นรุ่นก่อนมีการยืนยันกลับที่ target: int | None
             ใน routes_device.py มีไว้รองรับ จะยืนยันกลับไม่ได้เลย
             ถ้าไม่มีการจับเวลา ค่านี้จะถูกส่งซ้ำทุกครั้งที่โพลวินาทีละครั้งไปตลอดอายุโปรเซส
             และ current_status() ก็จะรายงานค่าที่เครื่องอาจไม่เคยรับไปใช้เลย
             อุปกรณ์โพลวินาทีละครั้ง เครื่องที่ออนไลน์อยู่จึงดึงค่าไปนานแล้วก่อนหน้าต่างเวลาจะปิด
        """
        if self._start_target is not None and self.start_pending():
            return self._start_target
        if (
            self._desired_target is not None
            and self._now() - self._target_queued_at > COMMAND_TTL_SEC
        ):
            self._desired_target = None
        return self._desired_target

    def set_desired_timings(self, timings: dict) -> None:
        self._desired_timings = timings
        self._timings_queued_at = self._now()

    def fetch_desired_timings(self) -> dict | None:
        """Cycle timings the device should adopt, until COMMAND_TTL_SEC passes.

        Nothing echoes these back — the heartbeat has no room for four more
        fields and there is nothing useful to do with a mismatch — so a clock
        is the only way they ever expire. The target beside it now expires on
        that same COMMAND_TTL_SEC clock too (see fetch_desired_target), so this
        is no longer the difference between the two: the real difference is
        that the target also clears itself early, the moment the device's own
        heartbeat reports the value back, while timings have no such echo and
        always ride the clock out. Repeating a stale edit forever would
        re-apply it to a controller that had since been reconfigured at its own
        screen.

        [TH] สัญญาณชีพไม่มีที่ให้อีกสี่ฟิลด์ และถึงรู้ว่าไม่ตรงกันก็ทำอะไรไม่ได้
             จึงหมดอายุได้ด้วยการจับเวลาเท่านั้น เป้าหมายจำนวนครั้งที่อยู่ข้างกันตอนนี้
             ก็หมดอายุตาม COMMAND_TTL_SEC เดียวกันนี้เช่นกัน (ดู fetch_desired_target)
             จึงไม่ใช่จุดต่างระหว่างสองค่านี้อีกต่อไป ความต่างจริงคือเป้าหมายจะล้างตัวเองก่อนเวลาได้
             ทันทีที่สัญญาณชีพของอุปกรณ์รายงานค่านั้นกลับมา ส่วนค่าเวลาของรอบไม่มีการยืนยันกลับแบบนั้น
             จึงต้องรอจนหมดเวลาเสมอ ถ้าส่งซ้ำไปเรื่อยๆ ค่าที่แก้ไว้นานแล้วจะไปทับเครื่องที่ถูกตั้งค่าใหม่จากหน้าจอของตัวเองไปแล้ว
        """
        if (
            self._desired_timings is not None
            and self._now() - self._timings_queued_at > COMMAND_TTL_SEC
        ):
            self._desired_timings = None
        return self._desired_timings

    def heartbeat(
        self, state: str, elapsed_sec: int, reps: int, target: int | None = None
    ) -> None:
        # target is None, not 0, for a heartbeat that omits the field entirely
        # (an ESP32 still on a pre-target-echo image) — 0 is itself a valid
        # desired value (unlimited reps), so treating a missing field as 0
        # would ack that desire away and clobber a live_target the device
        # never actually reported. Skip both when the field was not sent.
        # [TH] target เป็น None ไม่ใช่ 0 สำหรับสัญญาณชีพที่ไม่มีฟิลด์นี้เลย
        #      (ESP32 รุ่นเก่าก่อนมีการยืนยันเป้าหมายกลับ) เพราะ 0 เองก็เป็นค่าเป้าหมายที่ถูกต้อง
        #      (ทำไม่จำกัดจำนวนครั้ง) ถ้าถือว่าฟิลด์ที่หายไปคือ 0 จะไปยืนยันความต้องการนั้นทิ้งไป
        #      และทับ live_target ด้วยค่าที่อุปกรณ์ไม่ได้รายงานมาจริง จึงข้ามทั้งสองกรณีถ้าไม่มีฟิลด์นี้ส่งมา
        self._record_contact()
        self.motion_unconfirmed = False
        self._live_at = self._now()
        self.live_state = state
        self.live_elapsed_sec = elapsed_sec
        self.live_reps = reps
        if target is None:
            return
        self.live_target = target
        if self._desired_target is not None and target == self._desired_target:
            self._desired_target = None

    def live_elapsed_now(self) -> int:
        """Session elapsed as of now, not as of the last heartbeat.

        Over a slow link heartbeats arrive every two or three seconds, so the raw
        value stalls and then jumps. While running it advances with the server
        clock, capped so a device that went quiet is not shown counting on.
        [TH] เวลาที่ผ่านไปของรอบ ณ ตอนนี้ ไม่ใช่ ณ สัญญาณชีพล่าสุด
             ลิงก์ที่ช้าทำให้ค่าดิบค้างแล้วกระโดด ระหว่างทำงานจึงนับต่อด้วยนาฬิกาเซิร์ฟเวอร์ แต่จำกัดไว้
        """
        if self.live_state != "running" or self._live_at is None:
            return self.live_elapsed_sec
        ahead = min(max(self._now() - self._live_at, 0.0), LIVE_EXTRAPOLATE_MAX_SEC)
        return self.live_elapsed_sec + int(ahead)

    def device_online(self) -> bool:
        # [TH] อุปกรณ์ออนไลน์ = เพิ่งได้ยินสัญญาณชีพภายในเวลาที่กำหนด
        if self._last_heartbeat_at is None:
            return False
        return self._now() - self._last_heartbeat_at <= DEVICE_OFFLINE_AFTER_SEC

    def seconds_since_heartbeat(self) -> float | None:
        # Since the device was last heard from: a heartbeat or a command poll.
        # [TH] นับจากครั้งล่าสุดที่ได้ยินอุปกรณ์ ทั้งสัญญาณชีพและการดึงคำสั่ง
        if self._last_heartbeat_at is None:
            return None
        return self._now() - self._last_heartbeat_at
