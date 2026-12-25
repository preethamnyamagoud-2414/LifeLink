"""
LifeLink - Unit Tests for Additive Mobile JSON API (/api/mobile/*)
Verifies Bearer token auth, privacy guarantees, donor search, registration,
emergency requests, notifications, and strict admin role gating.
"""

import unittest
from unittest.mock import patch

from app import create_app
from app.models.user import User
from app.routes.mobile_api import create_mobile_token


class TestMobileApi(unittest.TestCase):
    def setUp(self):
        self.app = create_app("testing")
        self.client = self.app.test_client()
        with self.app.app_context():
            self.donor_token = create_mobile_token({"id": 2, "role": "donor", "email": "donor@test.local"})
            self.patient_token = create_mobile_token({"id": 10, "role": "patient", "email": "patient@test.local"})
            self.admin_token = create_mobile_token({"id": 1, "role": "admin", "email": "admin@test.local"})

    def _auth(self, token: str):
        return {"Authorization": f"Bearer {token}"}

    def test_mobile_home_endpoint(self):
        res = self.client.get("/api/mobile/home")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("compatibility_map", data)
        self.assertEqual(len(data["screening_questions"]), 10)

    def test_mobile_login_success_and_invalid(self):
        fake_user = {
            "id": 2,
            "full_name": "Sarah Jenkins",
            "email": "sarah@example.com",
            "phone": "+1-555-010-2222",
            "password_hash": User.hash_password("SecurePass123"),
            "role": "donor",
            "is_active": True,
            "is_verified": True,
        }
        with patch("app.routes.mobile_api.test_db_connection", return_value=(True, "OK", {})):
            with patch("app.routes.mobile_api.User.find_by_email", return_value=fake_user):
                with patch("app.routes.mobile_api.Donor.find_by_user_id", return_value=None):
                    ok_res = self.client.post(
                        "/api/mobile/auth/login",
                        json={"email": "sarah@example.com", "password": "SecurePass123"},
                    )
                    self.assertEqual(ok_res.status_code, 200)
                    body = ok_res.get_json()
                    self.assertTrue(body["success"])
                    self.assertIn("token", body)
                    self.assertNotIn("password_hash", body["user"])

                    bad_res = self.client.post(
                        "/api/mobile/auth/login",
                        json={"email": "sarah@example.com", "password": "WrongPassword1"},
                    )
                    self.assertEqual(bad_res.status_code, 401)

    def test_mobile_register_member_and_donor(self):
        res = self.client.post(
            "/api/mobile/auth/register",
            json={
                "full_name": "Mobile Donor",
                "email": "mobile.donor@example.com",
                "phone": "+1-555-333-4444",
                "password": "Password123",
                "become_donor": True,
                "donor": {
                    "blood_group": "O-",
                    "gender": "male",
                    "date_of_birth": "1996-03-10",
                    "weight_kg": 70,
                    "city": "Belagavi",
                    "district": "Belagavi",
                    "state": "Karnataka",
                    "answers": {
                        "unwell": False,
                        "antibiotics": False,
                        "tattoo": False,
                        "surgery": False,
                        "malaria": False,
                        "blood_pressure": False,
                        "infection": False,
                        "chronic": False,
                        "insulin": False,
                    },
                    "consent": True,
                },
            },
        )
        self.assertEqual(res.status_code, 201)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertIn("token", data)
        self.assertEqual(data["user"]["role"], "donor")
        self.assertEqual(data["donor"]["eligibility"]["status"], "ELIGIBLE")

    def test_mobile_donor_search_privacy(self):
        res = self.client.get("/api/mobile/donors/search?blood_group=O-&compatible=1&available_only=1")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        for donor in data["donors"]:
            self.assertNotIn("phone", donor)
            self.assertNotIn("email", donor)
            self.assertNotIn("medical_notes", donor)
            self.assertIn("display_name", donor)

    def test_mobile_donor_detail_privacy(self):
        res = self.client.get("/api/mobile/donors/2")
        self.assertEqual(res.status_code, 200)
        donor = res.get_json()["donor"]
        self.assertNotIn("phone", donor)
        self.assertNotIn("email", donor)

    def test_mobile_protected_endpoints_require_bearer(self):
        self.assertEqual(self.client.get("/api/mobile/auth/me").status_code, 401)
        self.assertEqual(self.client.get("/api/mobile/donor/dashboard").status_code, 401)
        self.assertEqual(self.client.get("/api/mobile/patient/dashboard").status_code, 401)
        self.assertEqual(self.client.get("/api/mobile/notifications").status_code, 401)

    def test_mobile_donor_dashboard_and_screening(self):
        res = self.client.get("/api/mobile/donor/dashboard", headers=self._auth(self.donor_token))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.get_json()["screening_questions"]), 10)

        upd = self.client.post(
            "/api/mobile/donor/profile",
            headers=self._auth(self.donor_token),
            json={"weight_kg": 68, "city": "Belagavi", "answers": {"unwell": True}, "consent": True},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.get_json()["donor"]["eligibility"]["status"], "TEMPORARY_DEFERRAL")

    def test_mobile_availability_safety_and_sync(self):
        import json
        complete_clear_answers = {
            "unwell": False,
            "antibiotics": False,
            "tattoo": False,
            "surgery": False,
            "malaria": False,
            "pregnant": False,
            "blood_pressure": False,
            "infection": False,
            "chronic": False,
            "insulin": False,
        }
        base_donor = {
            "id": 2,
            "user_id": 2,
            "blood_group": "O-",
            "gender": "female",
            "date_of_birth": "1996-05-10",
            "weight_kg": 60.0,
            "city": "Belagavi",
            "district": "Belagavi",
            "state": "Karnataka",
            "last_donation_date": None,
            "is_available": False,
            "is_discoverable": True,
            "medical_notes": "",
            "total_donations": 2,
        }

        fake_user = {"id": 2, "full_name": "Test Donor", "email": "donor@test.local", "role": "donor", "is_active": True}

        with patch("app.routes.mobile_api.is_db_online", return_value=True), \
             patch("app.routes.mobile_api.User.find_by_id", return_value=fake_user):
            # 1. No donor profile -> 404
            with patch("app.routes.mobile_api.Donor.find_by_user_id", return_value=None):
                res_missing = self.client.post(
                    "/api/mobile/donor/availability",
                    headers=self._auth(self.donor_token),
                    json={"is_available": True},
                )
                self.assertEqual(res_missing.status_code, 404)

            # 2. Unanswered questionnaire -> NOT_SCREENED, cannot turn ON (400)
            with patch("app.routes.mobile_api.Donor.find_by_user_id", return_value=dict(base_donor)):
                dash = self.client.get("/api/mobile/donor/dashboard", headers=self._auth(self.donor_token))
                self.assertEqual(dash.status_code, 200)
                self.assertEqual(dash.get_json()["eligibility"]["status"], "NOT_SCREENED")
                self.assertFalse(dash.get_json()["can_enable_availability"])

                blocked = self.client.post(
                    "/api/mobile/donor/availability",
                    headers=self._auth(self.donor_token),
                    json={"is_available": True},
                )
                self.assertEqual(blocked.status_code, 400)
                self.assertFalse(blocked.get_json()["is_available"])

            # 3. Complete clear answers + NO consent -> blocked (400)
            no_consent_donor = dict(base_donor)
            no_consent_donor["medical_notes"] = json.dumps({"answers": complete_clear_answers, "consent": False})
            with patch("app.routes.mobile_api.Donor.find_by_user_id", return_value=no_consent_donor):
                blocked_consent = self.client.post(
                    "/api/mobile/donor/availability",
                    headers=self._auth(self.donor_token),
                    json={"is_available": True},
                )
                self.assertEqual(blocked_consent.status_code, 400)
                self.assertIn("consent", blocked_consent.get_json()["message"].lower())

            # 4. Complete clear answers + consent + eligible -> ON & OFF succeed and persist
            eligible_donor = dict(base_donor)
            eligible_donor["medical_notes"] = json.dumps({"answers": complete_clear_answers, "consent": True})
            eligible_donor_on = {**eligible_donor, "is_available": True}
            eligible_donor_off = {**eligible_donor, "is_available": False}
            with patch("app.routes.mobile_api.Donor.find_by_user_id", side_effect=[eligible_donor, eligible_donor_on, eligible_donor_on, eligible_donor_off]):
                with patch("app.routes.mobile_api.Donor.set_availability", return_value=True) as mock_set:
                    on_res = self.client.post(
                        "/api/mobile/donor/availability",
                        headers=self._auth(self.donor_token),
                        json={"is_available": True},
                    )
                    self.assertEqual(on_res.status_code, 200)
                    self.assertTrue(on_res.get_json()["is_available"])
                    self.assertEqual(on_res.get_json()["message"], "Available for Emergency Requests")
                    mock_set.assert_called_with(2, True)

                    off_res = self.client.post(
                        "/api/mobile/donor/availability",
                        headers=self._auth(self.donor_token),
                        json={"is_available": False},
                    )
                    self.assertEqual(off_res.status_code, 200)
                    self.assertFalse(off_res.get_json()["is_available"])
                    self.assertEqual(off_res.get_json()["message"], "Currently Unavailable")
                    mock_set.assert_called_with(2, False)

            # 5. Mandatory 90-day cooldown blocks availability (400)
            from datetime import date, timedelta
            cooldown_donor = dict(eligible_donor)
            cooldown_donor["last_donation_date"] = (date.today() - timedelta(days=20)).isoformat()
            with patch("app.routes.mobile_api.Donor.find_by_user_id", return_value=cooldown_donor):
                cd_res = self.client.post(
                    "/api/mobile/donor/availability",
                    headers=self._auth(self.donor_token),
                    json={"is_available": True},
                )
                self.assertEqual(cd_res.status_code, 400)
                self.assertIn("cooldown", cd_res.get_json()["message"].lower())

    def test_mobile_create_emergency_request_and_patient_dashboard(self):
        res = self.client.post(
            "/api/mobile/requests",
            headers=self._auth(self.patient_token),
            json={
                "patient_name": "Aarav Rao",
                "blood_group": "O+",
                "units_needed": 2,
                "urgency_level": "CRITICAL",
                "hospital_name": "KLES Hospital",
                "hospital_address": "Nehru Nagar, Belagavi",
                "city": "Belagavi",
                "state": "Karnataka",
                "contact_person": "Ravi Rao",
                "contact_phone": "+91-9845012345",
            },
        )
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.get_json()["code"].startswith("REQ-"))

        dash = self.client.get("/api/mobile/patient/dashboard", headers=self._auth(self.patient_token))
        self.assertEqual(dash.status_code, 200)
        self.assertIn("active_requests", dash.get_json())

    def test_mobile_admin_endpoints_strictly_role_gated(self):
        # Non-admin blocked with 403
        for path in ("/api/mobile/admin/overview", "/api/mobile/admin/users", "/api/mobile/admin/requests"):
            res = self.client.get(path, headers=self._auth(self.donor_token))
            self.assertEqual(res.status_code, 403)

        # Admin allowed
        ok = self.client.get("/api/mobile/admin/overview", headers=self._auth(self.admin_token))
        self.assertEqual(ok.status_code, 200)
        self.assertIn("kpis", ok.get_json())

    def test_mobile_password_reset_flow(self):
        forgot = self.client.post("/api/mobile/auth/forgot-password", json={"email": "sarah@example.com"})
        self.assertEqual(forgot.status_code, 200)
        token = forgot.get_json()["reset_token"]

        reset = self.client.post(
            "/api/mobile/auth/reset-password",
            json={"token": token, "password": "NewPassword123", "confirm_password": "NewPassword123"},
        )
        self.assertEqual(reset.status_code, 200)

        bad = self.client.post(
            "/api/mobile/auth/reset-password",
            json={"token": "invalid-token", "password": "NewPassword123", "confirm_password": "NewPassword123"},
        )
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
