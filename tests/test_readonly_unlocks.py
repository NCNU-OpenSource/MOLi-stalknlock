"""測試攝影機整合專用唯讀端點 GET /api/door/recent-unlocks。"""

import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import AccessLog, Base, DoorControlSettings, DoorEvent, User, get_db
from app.routers.api import router as api_router
from app.services.door_mode import MODE_FIRST_SCAN_HOLD, MODE_NORMAL
from app.timezone import APP_TIMEZONE, utcnow


def _make_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    app = FastAPI()
    app.include_router(api_router)

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app), SessionLocal


class ReadonlyUnlocksTests(unittest.TestCase):
    def test_disabled_without_token(self):
        with patch.dict(os.environ, {"CAMERA_READONLY_TOKEN": ""}, clear=False), patch(
            "app.config.CAMERA_READONLY_TOKEN", ""
        ):
            client, _ = _make_client()
            resp = client.get("/api/door/recent-unlocks")
            self.assertEqual(resp.status_code, 503)

    def test_rejects_missing_or_wrong_token(self):
        with patch.dict(os.environ, {"CAMERA_READONLY_TOKEN": "secret-readonly-token"}, clear=False):
            client, _ = _make_client()
            self.assertEqual(client.get("/api/door/recent-unlocks").status_code, 401)
            self.assertEqual(
                client.get("/api/door/recent-unlocks", headers={"Authorization": "Bearer wrong"}).status_code,
                401,
            )
            self.assertEqual(
                client.get("/api/door/recent-unlocks", headers={"Authorization": "Basic abc"}).status_code,
                401,
            )

    def test_returns_only_timestamps_without_pii(self):
        with patch.dict(os.environ, {"CAMERA_READONLY_TOKEN": "secret-readonly-token"}, clear=False):
            client, SessionLocal = _make_client()

            now = utcnow()
            with SessionLocal() as db:
                user = User(id="u-1", name="王小明", student_id="11223344", is_active=True)
                db.add(user)
                db.add(DoorControlSettings(id=1, access_mode=MODE_NORMAL))
                # 時間窗內的合法刷卡
                db.add(AccessLog(user_id="u-1", rfid_uid="DEADBEEF", action="entry", timestamp=now - timedelta(seconds=30)))
                # 超出時間窗的舊刷卡（不應回傳）
                db.add(AccessLog(user_id="u-1", rfid_uid="DEADBEEF", action="entry", timestamp=now - timedelta(seconds=300)))
                # 非進門事件（不應回傳）
                db.add(AccessLog(user_id="u-1", rfid_uid="DEADBEEF", action="deny", timestamp=now - timedelta(seconds=10)))
                # 時間窗內的合法遠端開門
                db.add(DoorEvent(
                    admin_id="a-1",
                    admin_name="管理員甲",
                    action="remote_unlock",
                    source="door_control_ui",
                    result="accepted",
                    description="手動開門",
                    created_at=now - timedelta(seconds=15),
                ))
                # 被拒絕的遠端開門（不應回傳）
                db.add(DoorEvent(
                    admin_id="a-1",
                    admin_name="管理員甲",
                    action="remote_unlock",
                    source="door_control_ui",
                    result="rejected",
                    description="權限不足",
                    created_at=now - timedelta(seconds=5),
                ))
                db.commit()

            resp = client.get(
                "/api/door/recent-unlocks?seconds=120",
                headers={"Authorization": "Bearer secret-readonly-token"},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertFalse(body["door_unlocked"])
            self.assertEqual(body["window_seconds"], 120)
            self.assertEqual([u["source"] for u in body["unlocks"]], ["rfid", "remote_unlock"])

            # 確認只含 source 與 at，不洩漏任何個資欄位
            raw_text = resp.text
            for forbidden in ("王小明", "11223344", "DEADBEEF", "管理員甲", "u-1"):
                self.assertNotIn(forbidden, raw_text)
            for item in body["unlocks"]:
                self.assertEqual(set(item.keys()), {"source", "at"})
                self.assertIsNotNone(datetime.fromisoformat(item["at"]).tzinfo)

    def test_reports_door_unlocked_when_held_open(self):
        fixed_local = datetime(2026, 12, 16, 14, 0, tzinfo=APP_TIMEZONE)
        with patch.dict(os.environ, {"CAMERA_READONLY_TOKEN": "secret-readonly-token"}, clear=False), patch(
            "app.services.door_mode.now_app_timezone", return_value=fixed_local
        ):
            client, SessionLocal = _make_client()
            with SessionLocal() as db:
                db.add(DoorControlSettings(
                    id=1,
                    access_mode=MODE_FIRST_SCAN_HOLD,
                    first_unlock_time="09:00",
                    daily_lock_time="22:00",
                    schedule_hold_date="2026-12-16",
                ))
                db.commit()

            resp = client.get(
                "/api/door/recent-unlocks",
                headers={"Authorization": "Bearer secret-readonly-token"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["door_unlocked"])


if __name__ == "__main__":
    unittest.main()
