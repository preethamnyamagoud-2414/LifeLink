"""
LifeLink - Unit Tests for Expo Push Notifications Pipeline
Covers:
- Strict Expo push token validation (never mixes raw FCM tokens)
- Authenticated token registration & status endpoints
- Privacy-safe lock-screen push payload on emergency requests (no patient PII)
- Deduplication & DeviceNotRegistered auto-deactivation
- Administrator alert broadcasting with RBAC & audit logging
"""

import json
import unittest
from unittest.mock import MagicMock, patch

from app import create_app
from app.routes.mobile_api import create_mobile_token
from app.routes.requests import dispatch_emergency_notifications
from app.services.push_service import (
    EMERGENCY_CHANNEL_ID,
    build_push_message,
    is_valid_expo_push_token,
    send_expo_push_messages,
)


class TestExpoPushNotifications(unittest.TestCase):
    def setUp(self):
        self.app = create_app("testing")
        self.client = self.app.test_client()
        with self.app.app_context():
            self.donor_token = create_mobile_token({"id": 2, "role": "donor", "email": "donor@test.local"})
            self.admin_token = create_mobile_token({"id": 1, "role": "admin", "email": "admin@test.local"})

    def _auth(self, token: str):
        return {"Authorization": f"Bearer {token}"}

    def test_expo_token_validation(self):
        self.assertTrue(is_valid_expo_push_token("ExponentPushToken[abc123_XYZ-456]"))
        self.assertTrue(is_valid_expo_push_token("ExpoPushToken[abc123_XYZ-456]"))
        # Raw FCM token & malformed values must be rejected
        self.assertFalse(is_valid_expo_push_token("dK3f9s8d7f6s5:APA91bFrawfcmtokenexample1234567890"))
        self.assertFalse(is_valid_expo_push_token(""))
        self.assertFalse(is_valid_expo_push_token("not-a-token"))

    def test_device_token_registration_and_status(self):
        fake_user = {"id": 2, "full_name": "Donor", "email": "donor@test.local", "role": "donor", "is_active": True}
        valid_tok = "ExponentPushToken[LifeLinkTestToken_001]"

        with patch("app.routes.mobile_api.is_db_online", return_value=True), \
             patch("app.routes.mobile_api.User.find_by_id", return_value=fake_user):
            # Reject raw FCM token (400)
            bad = self.client.post(
                "/api/mobile/device-tokens",
                headers=self._auth(self.donor_token),
                json={"token": "raw-fcm-token:APA91bExample12345", "platform": "android"},
            )
            self.assertEqual(bad.status_code, 400)
            self.assertFalse(bad.get_json()["push_enabled"])

            # Missing device_tokens table -> 503 with migration_required
            with patch("app.routes.mobile_api.has_device_tokens_table", return_value=False):
                not_ready = self.client.post(
                    "/api/mobile/device-tokens",
                    headers=self._auth(self.donor_token),
                    json={"token": valid_tok, "platform": "android"},
                )
                self.assertEqual(not_ready.status_code, 503)
                self.assertTrue(not_ready.get_json()["migration_required"])
                self.assertFalse(not_ready.get_json()["push_enabled"])

            # Valid Expo token + table ready -> 200 persisted=True
            with patch("app.routes.mobile_api.has_device_tokens_table", return_value=True), \
                 patch("app.routes.mobile_api.execute_query", return_value={"last_insert_id": 1, "row_count": 1}):
                ok = self.client.post(
                    "/api/mobile/device-tokens",
                    headers=self._auth(self.donor_token),
                    json={"token": valid_tok, "platform": "android"},
                )
                self.assertEqual(ok.status_code, 200)
                body = ok.get_json()
                self.assertTrue(body["persisted"])
                self.assertTrue(body["push_enabled"])
                self.assertEqual(body["message"], "Push Notifications Enabled")

            # Status endpoint reports enabled when active row count > 0
            with patch("app.routes.mobile_api.has_device_tokens_table", return_value=True), \
                 patch("app.routes.mobile_api.execute_query", return_value={"cnt": 1}):
                st = self.client.get("/api/mobile/device-tokens/status", headers=self._auth(self.donor_token))
                self.assertEqual(st.status_code, 200)
                self.assertTrue(st.get_json()["push_enabled"])
                self.assertEqual(st.get_json()["active_devices"], 1)

    def test_send_expo_push_deactivates_invalid_token(self):
        fake_response_body = json.dumps({
            "data": [
                {"status": "ok", "id": "ticket-1"},
                {"status": "error", "message": "Device not registered", "details": {"error": "DeviceNotRegistered"}},
            ]
        }).encode("utf-8")

        mock_resp = MagicMock()
        mock_resp.read.return_value = fake_response_body
        mock_resp.__enter__.return_value = mock_resp

        msgs = [
            build_push_message("ExponentPushToken[Good_1]", "URGENT", "O- needed"),
            build_push_message("ExponentPushToken[Stale_2]", "URGENT", "O- needed"),
        ]
        self.assertEqual(msgs[0]["channelId"], EMERGENCY_CHANNEL_ID)
        self.assertEqual(msgs[0]["priority"], "high")
        self.assertEqual(msgs[0]["sound"], "default")

        with patch("app.services.push_service.urllib.request.urlopen", return_value=mock_resp), \
             patch("app.services.push_service.deactivate_token") as mock_deactivate:
            res = send_expo_push_messages(msgs)
            self.assertEqual(res["sent"], 1)
            self.assertEqual(res["failed"], 1)
            self.assertEqual(res["deactivated"], 1)
            mock_deactivate.assert_called_once_with("ExponentPushToken[Stale_2]")

    def test_emergency_dispatch_deduplicates_and_protects_lockscreen_privacy(self):
        duplicate_donors = [
            {"user_id": 11, "full_name": "Donor One", "blood_group": "O-", "city": "Belagavi"},
            {"user_id": 11, "full_name": "Donor One", "blood_group": "O-", "city": "Belagavi"},
            {"user_id": 12, "full_name": "Donor Two", "blood_group": "O-", "city": "Belagavi"},
        ]
        with patch("app.extensions.execute_query", return_value=duplicate_donors), \
             patch("app.routes.requests.Notification.create") as mock_inapp, \
             patch("app.services.push_service.send_push_to_users") as mock_push:
            count = dispatch_emergency_notifications(
                req_id=42,
                payload={
                    "blood_group": "O-",
                    "patient_name": "Secret Patient Fullname",
                    "hospital_name": "Private Ward 9",
                    "city": "Belagavi",
                    "urgency_level": "CRITICAL",
                },
                requester_id=99,
            )
            # Only 2 unique donors alerted (user 11 deduplicated)
            self.assertEqual(count, 2)
            # 2 donor in-app notifications + 1 requester confirmation
            self.assertEqual(mock_inapp.call_count, 3)

            # Lock-screen push MUST NOT expose patient full name!
            donor_push_call = mock_push.call_args_list[0].kwargs
            self.assertEqual(sorted(donor_push_call["user_ids"]), [11, 12])
            self.assertNotIn("Secret Patient Fullname", donor_push_call["title"])
            self.assertNotIn("Secret Patient Fullname", donor_push_call["body"])
            self.assertEqual(donor_push_call["data"]["request_id"], 42)
            self.assertEqual(donor_push_call["channel_id"], EMERGENCY_CHANNEL_ID)

    def test_admin_alert_endpoint_rbac_and_audit_log(self):
        admin_user = {"id": 1, "full_name": "Admin", "email": "admin@test.local", "role": "admin", "is_active": True}
        donor_user = {"id": 2, "full_name": "Donor", "email": "donor@test.local", "role": "donor", "is_active": True}

        with patch("app.routes.mobile_api.is_db_online", return_value=True), \
             patch("app.routes.mobile_api.User.find_by_id", return_value=donor_user):
            forbidden = self.client.post(
                "/api/mobile/admin/alerts",
                headers=self._auth(self.donor_token),
                json={"title": "Camp", "message": "Blood camp tomorrow"},
            )
            self.assertEqual(forbidden.status_code, 403)

        with patch("app.routes.mobile_api.is_db_online", return_value=True), \
             patch("app.routes.mobile_api.User.find_by_id", return_value=admin_user), \
             patch("app.routes.mobile_api.execute_query", return_value=[{"id": 2}, {"id": 3}]), \
             patch("app.routes.mobile_api.Notification.create") as mock_notif, \
             patch("app.routes.mobile_api.send_push_to_users", return_value={"sent": 2, "failed": 0, "deactivated": 0, "token_count": 2}) as mock_push, \
             patch("app.routes.mobile_api.AdminActivityLog.log") as mock_log:
            ok = self.client.post(
                "/api/mobile/admin/alerts",
                headers=self._auth(self.admin_token),
                json={"title": "Blood Drive", "message": "Join us in Belagavi", "audience": "all"},
            )
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(mock_notif.call_count, 2)
            mock_push.assert_called_once()
            mock_log.assert_called_once()
            self.assertEqual(mock_log.call_args.kwargs["action_type"], "ADMIN_ALERT_SENT")


if __name__ == "__main__":
    unittest.main()
