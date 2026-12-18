"""Android-app-facing endpoints.

[TH] เอนด์พอยต์ฝั่งแอปแอนดรอยด์: สั่งเริ่ม/หยุด (/start,/stop), อ่านสถานะปัจจุบัน (/current),
     ดึงประวัติตามรหัสผู้ป่วย และผูกเซสชันกับผู้ป่วย (/claim) ; ชนสถานะจะได้ HTTP 409
"""

import os
import secrets
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .service import ConflictError
from . import db

router = APIRouter(prefix="/api/sessions")


class Scores(BaseModel):
    deviceId: str = Field(min_length=1, max_length=128)
    before: int = Field(strict=True, ge=0, le=10)
    after: int = Field(strict=True, ge=0, le=10)


class ClaimBody(BaseModel):
    patientCode: str
    scores: Scores | None = None


class StartBody(BaseModel):
    targetReps: int | None = Field(default=None, ge=0, le=99)


class TargetBody(BaseModel):
    targetReps: int = Field(ge=0, le=99)


@router.post("/start", status_code=202)
def start(request: Request, deviceId: str = "default", body: StartBody | None = None):
    try:
        request.app.state.service.queue_start(
            deviceId, target_reps=None if body is None else body.targetReps
        )
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"queued": True}


@router.post("/target", status_code=202)
def set_target(body: TargetBody, request: Request, deviceId: str = "default"):
    request.app.state.service.set_target(body.targetReps, deviceId)
    return {"queued": True}


class TimingsBody(BaseModel):
    liftSec: int | None = Field(default=None, ge=1, le=20)
    lowerSec: int | None = Field(default=None, ge=1, le=20)
    holdSec: int | None = Field(default=None, ge=1, le=60)
    restSec: int | None = Field(default=None, ge=1, le=60)
    maxTravelSec: int | None = Field(default=None, ge=1, le=20)


@router.post("/timings", status_code=202)
def set_timings(body: TimingsBody, request: Request, deviceId: str = "default"):
    # Only the fields that were sent. lift/lower are bounded to 20 here because
    # that is maxTravelSec's own ceiling; the controller clamps them again to the
    # maxTravelSec it actually holds, which is the only place that knows it.
    # [TH] ส่งเฉพาะฟิลด์ที่ถูกระบุมา ค่ายก/ลงจำกัดที่ 20 ตรงนี้เพราะเป็นเพดานของ maxTravelSec เอง
    #      คอนโทรลเลอร์จะจำกัดซ้ำด้วยค่า maxTravelSec ที่ถืออยู่จริง ซึ่งเป็นที่เดียวที่รู้ค่านั้น
    # An empty body (all fields omitted) would otherwise still queue a 30 s
    # TTL window on the device for a change that touches nothing.
    # [TH] เนื้อหาว่างเปล่า (ไม่ส่งฟิลด์ไหนมาเลย) ถ้าไม่กันไว้จะยังไปเปิดหน้าต่าง TTL 30 วินาที
    #      บนอุปกรณ์สำหรับการเปลี่ยนแปลงที่ไม่แตะอะไรเลย
    timings = body.model_dump(exclude_none=True)
    if timings:
        request.app.state.service.set_timings(timings, deviceId)
    return {"queued": True}


@router.post("/stop", status_code=202)
def stop(request: Request, deviceId: str = "default"):
    try:
        session_id = request.app.state.service.queue_stop(deviceId)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"queued": True, "sessionId": session_id}


@router.get("/current")
def current(request: Request, deviceId: str = "default"):
    return request.app.state.service.current(deviceId)


@router.get("")
def list_sessions(patientCode: str, request: Request):
    return request.app.state.service.list_for_patient(patientCode)


@router.post("/{session_id}/claim")
def claim(session_id: str, body: ClaimBody, request: Request):
    if body.scores is not None:
        token = os.getenv("API_TOKEN", "")
        if not token or not secrets.compare_digest(request.headers.get("authorization", "").encode(),
                                                   ("Bearer " + token).encode()):
            raise HTTPException(401, "token required")
        s = body.scores
        if not body.patientCode.strip() or not db.claim_with_scores(
                session_id, body.patientCode, s.deviceId, s.before, s.after):
            raise HTTPException(409, "session not available for feedback")
        return {"ok": True, "scoresSaved": True}
    if not request.app.state.service.claim(session_id, body.patientCode):
        raise HTTPException(status_code=404, detail="unknown session")
    return {"ok": True}


# Pain the patient reported to the voice assistant on this machine, newest
# first. Read by the app's records screen.
# [TH] อาการเจ็บที่ผู้ป่วยแจ้งผู้ช่วยเสียงบนเครื่องนี้ ล่าสุดก่อน หน้าบันทึกของแอปอ่านจากที่นี่
pain_router = APIRouter(prefix="/api/pain-reports")


@pain_router.get("")
def pain_reports(request: Request, deviceId: str = "default"):
    return request.app.state.service.pain_reports(deviceId)
