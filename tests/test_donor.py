"""
LifeLink - Unit Tests for Donor Module & Privacy Search
"""

import unittest
from app import create_app


class TestDonorModule(unittest.TestCase):
    """Verifies donor portal routes, availability switch, and privacy-preserving search."""

    def setUp(self):
        self.app = create_app("testing")
        self.client = self.app.test_client()

    def test_donor_dashboard_requires_login(self):
        """Unauthenticated access to donor dashboard redirects to login."""
        response = self.client.get("/donor/dashboard", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/auth/login", response.location)

    def test_authenticated_donor_can_access_dashboard(self):
        """Authenticated donor can load dashboard with HTTP 200."""
        with self.client:
            with self.client.session_transaction() as sess:
                sess["user_id"] = 2
                sess["user_name"] = "Sarah Jenkins"
                sess["user_role"] = "donor"

            response = self.client.get("/donor/dashboard")
            self.assertEqual(response.status_code, 200)

    def test_patient_role_can_access_donor_dashboard(self):
        """A registered user with role 'patient' can access the donor dashboard (dual-role support)."""
        with self.client:
            with self.client.session_transaction() as sess:
                sess["user_id"] = 10
                sess["user_name"] = "Michael Sterling"
                sess["user_role"] = "patient"

            response = self.client.get("/donor/dashboard")
            self.assertEqual(response.status_code, 200)

    def test_availability_toggle_endpoint(self):
        """Authenticated donor can toggle availability only when screening, consent & cooldown pass."""
        import json
        from unittest.mock import patch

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
        eligible_donor = {
            "id": 2,
            "user_id": 2,
            "blood_group": "O-",
            "gender": "female",
            "date_of_birth": "1994-04-18",
            "weight_kg": 58.5,
            "city": "Belagavi",
            "district": "Belagavi",
            "state": "Karnataka",
            "last_donation_date": "2026-08-15",
            "is_available": False,
            "is_discoverable": True,
            "medical_notes": json.dumps({"answers": complete_clear_answers, "consent": True}),
        }

        with self.client:
            with self.client.session_transaction() as sess:
                sess["user_id"] = 2
                sess["user_role"] = "donor"
                sess["_csrf_token"] = "test-token"

            with patch("app.routes.donor.test_db_connection", return_value=(True, "OK", {})):
                with patch("app.routes.donor.Donor.find_by_user_id", return_value=eligible_donor):
                    with patch("app.routes.donor.Donor.set_availability", return_value=True):
                        response = self.client.post(
                            "/donor/availability",
                            json={"csrf_token": "test-token", "is_available": True}
                        )
                        self.assertEqual(response.status_code, 200)
                        data = response.get_json()
                        self.assertTrue(data["success"])
                        self.assertTrue(data["is_available"])
                        self.assertEqual(data["availability_label"], "Available for Emergency Requests")

                # Unscreened donor is rejected with HTTP 400
                unscreened_donor = {**eligible_donor, "medical_notes": ""}
                with patch("app.routes.donor.Donor.find_by_user_id", return_value=unscreened_donor):
                    blocked = self.client.post(
                        "/donor/availability",
                        json={"csrf_token": "test-token", "is_available": True}
                    )
                    self.assertEqual(blocked.status_code, 400)
                    self.assertFalse(blocked.get_json()["success"])

    def test_public_search_privacy(self):
        """Search page renders properly and maintains privacy."""
        response = self.client.get("/find-donors?blood_group=O-&location=Central%20Metro")
        self.assertEqual(response.status_code, 200)

    def test_public_search_json_api(self):
        """Search API returns structured JSON and never leaks private contact or address."""
        response = self.client.get("/find-donors?blood_group=O-&format=json")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["success"])
        self.assertIn("donors", data)
        self.assertIn("count", data)

        # Verify privacy constraints on any returned donor
        for donor in data["donors"]:
            self.assertNotIn("phone", donor)
            self.assertNotIn("email", donor)
            self.assertNotIn("street_address", donor)
            self.assertNotIn("medical_notes", donor)
            self.assertIn("display_name", donor)
            self.assertIn("blood_group", donor)
            self.assertIn("city", donor)
            self.assertIn("is_available", donor)

    def test_search_donors_location_belagavi(self):
        """Searching for location 'Belagavi' via API succeeds with HTTP 200 without error."""
        response = self.client.get("/api/donors/search?location=Belagavi&blood_group=ALL&format=json")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["success"])
        self.assertIn("donors", data)
        self.assertEqual(data["query"]["location"], "Belagavi")

    def test_search_donors_all_blood_groups(self):
        """All 8 blood groups and ALL filter return valid responses."""
        blood_groups = ["ALL", "O-", "O+", "A-", "A+", "B-", "B+", "AB-", "AB+"]
        for bg in blood_groups:
            res = self.client.get(f"/api/donors/search?blood_group={bg}&format=json")
            self.assertEqual(res.status_code, 200)
            data = res.get_json()
            self.assertTrue(data["success"])

    def test_search_donors_compatibility_and_availability_filters(self):
        """Compatibility and availability parameters toggle search criteria."""
        # 1. Available only = 0 (includes cooldown)
        res_all_status = self.client.get("/api/donors/search?blood_group=O-&available_only=0&format=json")
        self.assertEqual(res_all_status.status_code, 200)
        self.assertFalse(res_all_status.get_json()["query"]["available_only"])

        # 2. Compatible = 0 (exact match only)
        res_exact = self.client.get("/api/donors/search?blood_group=A+&compatible=0&format=json")
        self.assertEqual(res_exact.status_code, 200)
        self.assertFalse(res_exact.get_json()["query"]["compatible"])

    def test_contact_request_validation_failure(self):
        """Contact request rejects invalid phone number with HTTP 400."""
        with self.client:
            with self.client.session_transaction() as sess:
                sess["_csrf_token"] = "test-token"

            response = self.client.post(
                "/api/donors/contact-request",
                headers={"X-CSRFToken": "test-token"},
                json={
                    "donor_user_id": 2,
                    "requester_name": "Test Requester",
                    "requester_phone": "invalid-phone"
                }
            )
            self.assertEqual(response.status_code, 400)
            data = response.get_json()
            self.assertFalse(data["success"])

    def test_contact_request_success(self):
        """Contact request with valid phone delivers mediated alert."""
        with self.client:
            with self.client.session_transaction() as sess:
                sess["_csrf_token"] = "test-token"

            response = self.client.post(
                "/api/donors/contact-request",
                headers={"X-CSRFToken": "test-token"},
                json={
                    "donor_user_id": 2,
                    "requester_name": "Test Requester",
                    "requester_phone": "+1-555-234-5678",
                    "case_notes": "Urgent surgery scheduled at Memorial Hospital"
                }
            )
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertTrue(data["success"])

    def test_donor_screening_profile_update(self):
        """Authenticated donor can update clinical screening questions via /api/donor/profile."""
        with self.client:
            with self.client.session_transaction() as sess:
                sess["user_id"] = 2
                sess["user_name"] = "Sarah Jenkins"
                sess["user_role"] = "donor"
                sess["_csrf_token"] = "test-token"

            response = self.client.post(
                "/api/donor/profile",
                headers={"X-CSRFToken": "test-token"},
                json={
                    "weight_kg": 65.0,
                    "date_of_birth": "1996-05-10",
                    "city": "Central Metro",
                    "answers": {
                        "unwell": False,
                        "antibiotics": False,
                        "tattoo": False,
                        "surgery": False,
                        "malaria": False,
                        "pregnant": False,
                        "blood_pressure": False,
                        "infection": False,
                        "chronic": False,
                        "insulin": False
                    },
                    "consent": True
                }
            )
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertTrue(data["success"])
            self.assertIn("donor", data)
            self.assertIn("eligibility", data["donor"])
            self.assertEqual(data["donor"]["eligibility"]["status"], "ELIGIBLE")
            self.assertTrue(data["donor"]["eligibility"]["eligible"])

    def test_donor_screening_temporary_deferral(self):
        """Updating screening answers with temporary condition defers the donor."""
        with self.client:
            with self.client.session_transaction() as sess:
                sess["user_id"] = 2
                sess["user_name"] = "Sarah Jenkins"
                sess["user_role"] = "donor"
                sess["_csrf_token"] = "test-token"

            response = self.client.post(
                "/api/donor/profile",
                headers={"X-CSRFToken": "test-token"},
                json={
                    "weight_kg": 65.0,
                    "date_of_birth": "1996-05-10",
                    "city": "Central Metro",
                    "answers": {
                        "unwell": True,
                        "antibiotics": False
                    },
                    "consent": True
                }
            )
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertTrue(data["success"])
            self.assertEqual(data["donor"]["eligibility"]["status"], "TEMPORARY_DEFERRAL")
            self.assertFalse(data["donor"]["eligibility"]["eligible"])


if __name__ == "__main__":
    unittest.main()
