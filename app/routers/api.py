from datetime import timedelta
import hmac
import logging

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.config import DEV_MODE, get_camera_readonly_token
from app.database import AccessLog, Card, DoorControlSettings, DoorEvent, get_db
from app.routers.dependencies import get_current_admin
from app.services.door_mode import SCHEDULE_PHASE_HELD_OPEN, evaluate_schedule
from app.services.rfid_reader import rfid_reader
from app.services.telegram import send_telegram
from app.timezone import serialize_datetime, utcnow
from app.versioning import get_build_info

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["api"])


@router.get("/version")
async def api_version():
    """Return the runtime application version and build metadata."""
    return get_build_info()


def _verify_camera_readonly_token(authorization: str | None = Header(default=None)) -> None:
    """驗證攝影機整合專用的唯讀 Bearer Token；未設定環境變數時預設關閉。"""
    expected = get_camera_readonly_token()
    if not expected:
        raise HTTPException(status_code=503, detail="唯讀開門查詢介面未啟用")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="缺少唯讀存取憑證")
    provided = authorization[len("Bearer "):].strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="無效的唯讀存取憑證")


@router.get("/door/recent-unlocks")
async def api_recent_unlocks(
    seconds: int = Query(default=120, ge=1, le=600, description="查詢最近幾秒內的開門紀錄（1~600 秒）"),
    _: None = Depends(_verify_camera_readonly_token),
    db: Session = Depends(get_db),
):
    """純唯讀端點：回傳門目前是否常開，以及最近 N 秒內合法刷卡／遠端開門的時間戳（不含個資）。

    供外部攝影機未刷卡偵測使用：
    - 僅需獨立 CAMERA_READONLY_TOKEN，不需要管理員帳密
    - 不回傳使用者姓名、學號、卡片 UID 或管理員名稱
    - 不寫入資料庫、不觸發硬體 GPIO
    """
    cutoff = utcnow() - timedelta(seconds=seconds)

    settings = db.query(DoorControlSettings).filter(DoorControlSettings.id == 1).first()
    door_unlocked = bool(
        settings is not None and evaluate_schedule(settings).phase == SCHEDULE_PHASE_HELD_OPEN
    )

    events: list[tuple[object, str]] = []

    rfid_rows = (
        db.query(AccessLog.timestamp)
        .filter(AccessLog.action == "entry", AccessLog.timestamp >= cutoff)
        .order_by(AccessLog.timestamp.asc())
        .all()
    )
    for (ts,) in rfid_rows:
        if ts is not None:
            events.append((ts, "rfid"))

    remote_rows = (
        db.query(DoorEvent.created_at)
        .filter(
            DoorEvent.action == "remote_unlock",
            DoorEvent.result == "accepted",
            DoorEvent.created_at >= cutoff,
        )
        .order_by(DoorEvent.created_at.asc())
        .all()
    )
    for (ts,) in remote_rows:
        if ts is not None:
            events.append((ts, "remote_unlock"))

    events.sort(key=lambda item: item[0])
    return {
        "door_unlocked": door_unlocked,
        "window_seconds": seconds,
        "unlocks": [
            {"source": source, "at": serialize_datetime(ts)}
            for ts, source in events
        ],
    }

@router.post("/scan")
async def api_scan(
    request: Request,
    current_admin: dict = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Handle RFID scan for access control (僅限管理員測試)

    **需要管理員權限**
    **僅在開發模式啟用**
    """
    # 僅在開發模式啟用
    if not DEV_MODE:
        raise HTTPException(403, "此端點僅在開發模式可用")

    data = await request.json()
    rfid_uid = data.get("rfid_uid")

    if not rfid_uid:
        return JSONResponse({"error": "missing rfid_uid"}, status_code=400)

    # 檢查卡片是否已註冊（使用新的一對多架構）
    card = db.query(Card).filter(Card.rfid_uid == rfid_uid).first()

    if card and card.user:
        user = card.user
        log.info(f"✅ Access granted (via API scan by {current_admin['name']}): {user.name} ({user.student_id})")

        # Log access
        db.add(AccessLog(
            user_id=user.id,
            card_id=card.id,
            rfid_uid=rfid_uid,
            action="entry"
        ))
        db.commit()

        # Send notification
        send_telegram(f"歡迎！{user.name} ({user.student_id}) 解鎖門禁（測試模式 - {current_admin['name']}）")

        return {
            "status": "allow",
            "user_id": user.id,
            "student_id": user.student_id,
            "name": user.name
        }
    else:
        log.warning(f"⚠️ Unknown card: {rfid_uid} (API scan by {current_admin['name']})")
        return {"status": "deny"}

@router.post("/register/start")
async def api_register_start_deprecated(request: Request):
    """
    **DEPRECATED**: 此端點已廢棄

    請改用：
    - 前端：`POST /register` (web.py)
    - 內部：`POST /mode/register` (main.py)

    Raises:
        HTTPException 410: Gone（端點已移除）
    """
    log.warning("⚠️ Deprecated endpoint called: POST /api/register/start")
    raise HTTPException(
        status_code=410,
        detail="此端點已廢棄，請使用 POST /register 或 POST /mode/register"
    )

@router.post("/register/scan")
async def api_register_scan_deprecated(request: Request):
    """
    **DEPRECATED**: 此端點已廢棄

    綁定流程已整合到主註冊流程中。

    Raises:
        HTTPException 410: Gone（端點已移除）
    """
    log.warning("⚠️ Deprecated endpoint called: POST /api/register/scan")
    raise HTTPException(
        status_code=410,
        detail="此端點已廢棄，綁定功能已整合到主註冊流程"
    )

    return JSONResponse({"error": "invalid_state"}, status_code=400)

# ========== Development Mode API ==========

@router.post("/dev/simulate-scan")
async def simulate_rfid_scan(card_uid: str = Form(...)):
    """
    [開發模式] 模擬 RFID 刷卡
    - 用於本地開發測試，無需實際讀卡機
    - 生產環境應禁用此端點
    """
    if not DEV_MODE:
        raise HTTPException(403, "此端點僅在開發模式可用")

    if not rfid_reader.dev_mode:
        raise HTTPException(403, "RFID 讀卡機不在開發模式")

    try:
        success = await rfid_reader.simulate_scan(card_uid)
        if success:
            return {"status": "ok", "message": f"已模擬刷卡: {card_uid}"}
        else:
            return JSONResponse(
                {"status": "error", "message": "RFID 讀卡機未就緒"},
                status_code=500
            )
    except Exception as e:
        log.error(f"模擬刷卡失敗: {e}")
        raise HTTPException(500, f"模擬刷卡失敗: {str(e)}")
