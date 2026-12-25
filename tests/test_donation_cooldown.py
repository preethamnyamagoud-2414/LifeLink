"""
LifeLink - Unit Tests for Donation History, Cooldown Logic & Admin Corrections
Covers isolated scenarios for:
- New donor (NULL last_donation_date, 0 donations)
- Health screening never incrementing total_donations or setting last_donation_date
- NBTC India whole blood intervals (90 days male/other, 120 days female)
- Eligible returning donors vs active cooldown donors
- Duplicate/missing/future donation date guards
- Admin donation correction with mandatory audit logging
"""

import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from app import create_app
from app.routes.mobile_api import create_mobile_token
from app.services.donor_service import (
    check_eligibility,
    evaluate_donor_availability,
    get_today_local,
    parse_iso_date,
)

CLEAR_MALE_ANSWERS = {
    "unwell": False,
    "antibiotics": False,
    "tattoo": False,
    "surgery": False,
    "malaria": False,
    "blood_pressure": False,
    "infection": False,
    "chronic": False,
    "insulin": False,
}

CLEAR_FEMALE_ANSWERS = {**CLEAR_MALE_ANSWERS, "pregnant": False}


class TestDonationCooldownLogic(unittest.TestCase):
    def setUp(self):
        self.app = create_app("testing")
        self.client = self.app.test_client()
        self.today = get_today_local()
        with self.app.app_context():
            self.donor_token = create_mobile_token({"id": 201, "role": "donor", "email": "new@test.local"})
            self.admin_token = create_mobile_token({"id": 1, "role": "admin", "email": "admin@test.local"})

    def _auth(self, token: str):
        return {"Authorization": f"Bearer {token}"}

    def test_parse_iso_date_sanitizes_blank_and_invalid(self):
        for bad in (None, "", "   ", "null", "None", "0000-00-00", "not-a-date"):
            self.assertIsNone(parse_iso_date(bad), f"Expected None for {bad!r}")
        self.assertEqual(parse_iso_date("2026-10-05T14:30:00Z").isoformat(), "2026-10-05")

    def test_new_donor_has_no_cooldown_and_screening_does_not_add_donation(self):
        new_donor = {
            "id": 10,
            "user_id": 201,
            "blood_group": "O+",
            "gender": "male",
            "date_of_birth": "1997-04-12",
            "weight_kg": 68.0,
            "city": "Belagavi",
            "district": "Belagavi",
            "state": "Karnataka",
            "last_donation_date": None,
            "total_donations": 0,
            "is_available": False,
            "is_discoverable": True,
            "medical_notes": json.dumps({"answers": CLEAR_MALE_ANSWERS, "consent": True}),
        }
        can_enable, reasons, elig = evaluate_donor_availability(new_donor)
        self.assertTrue(can_enable, reasons)
        self.assertTrue(elig["cooldown_complete"])
        self.assertEqual(elig["days_remaining"], 0)
        self.assertIsNone(elig["last_donation_date"])
        self.assertIsNone(elig["next_eligible_date"])
        self.assertEqual(elig["status"], "ELIGIBLE")

        fake_user = {"id": 201, "full_name": "New Donor", "email": "new@test.local", "role": "donor", "is_active": True}
        with patch("app.routes.mobile_api.is_db_online", return_value=True), \
             patch("app.routes.mobile_api.User.find_by_id", return_value=fake_user), \
             patch("app.routes.mobile_api.Donor.find_by_user_id", return_value=new_donor), \
             patch("app.routes.mobile_api.Donor.update_clinical_screening", return_value=True), \
             patch("app.routes.mobile_api.Donor.record_donation") as mock_record:
            res = self.client.post(
                "/api/mobile/donor/profile",
                headers=self._auth(self.donor_token),
                json={"answers": CLEAR_MALE_ANSWERS, "consent": True},
            )
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertEqual(body["donor"]["total_donations"], 0)
            self.assertIsNone(body["donor"]["last_donation_date"])
            self.assertTrue(body["eligibility"]["cooldown_complete"])
            mock_record.assert_not_called()

    def test_returning_donor_intervals_male_90_female_120(self):
        # Male donated 95 days ago -> ELIGIBLE (90-day interval passed)
        _, _, male_elig = check_eligibility(
            birth_date="1995-01-01",
            weight_kg=70.0,
            last_donation=(self.today - timedelta(days=95)).isoformat(),
            gender="male",
            screening_answers=CLEAR_MALE_ANSWERS,
            consent=True,
        )
        self.assertTrue(male_elig["cooldown_complete"])
        self.assertEqual(male_elig["interval_days"], 90)
        self.assertEqual(male_elig["status"], "ELIGIBLE")

        # Female donated 95 days ago -> ACTIVE COOLDOWN (120-day interval -> 25 days remaining)
        ld_95 = self.today - timedelta(days=95)
        expected_next = (ld_95 + timedelta(days=120)).isoformat()
        _, _, female_cd = check_eligibility(
            birth_date="1995-01-01",
            weight_kg=58.0,
            last_donation=ld_95.isoformat(),
            gender="female",
            screening_answers=CLEAR_FEMALE_ANSWERS,
            consent=True,
        )
        self.assertFalse(female_cd["cooldown_complete"])
        self.assertEqual(female_cd["interval_days"], 120)
        self.assertEqual(female_cd["days_remaining"], 25)
        self.assertEqual(female_cd["next_eligible_date"], expected_next)
        self.assertEqual(female_cd["status"], "TEMPORARY_DEFERRAL")

        # Female donated 125 days ago -> ELIGIBLE
        _, _, female_ok = check_eligibility(
            birth_date="1995-01-01",
            weight_kg=58.0,
            last_donation=(self.today - timedelta(days=125)).isoformat(),
            gender="female",
            screening_answers=CLEAR_FEMALE_ANSWERS,
            consent=True,
        )
        self.assertTrue(female_ok["cooldown_complete"])
        self.assertEqual(female_ok["status"], "ELIGIBLE")

    def test_record_donation_rejects_blank_future_and_duplicate(self):
        fake_user = {"id": 201, "full_name": "Donor", "email": "new@test.local", "role": "donor", "is_active": True}
        with patch("app.routes.mobile_api.is_db_online", return_value=True), \
             patch("app.routes.mobile_api.User.find_by_id", return_value=fake_user):
            # Blank date rejected
            r_blank = self.client.post(
                "/api/mobile/donor/history",
                headers=self._auth(self.donor_token),
                json={"donation_date": ""},
            )
            self.assertEqual(r_blank.status_code, 400)

            # Future date rejected
            r_future = self.client.post(
                "/api/mobile/donor/history",
                headers=self._auth(self.donor_token),
                json={"donation_date": (self.today + timedelta(days=3)).isoformat()},
            )
            self.assertEqual(r_future.status_code, 400)

            # Duplicate same-day rejected (409)
            with patch("app.routes.mobile_api.Donor.record_donation", return_value="duplicate"):
                r_dup = self.client.post(
                    "/api/mobile/donor/history",
                    headers=self._auth(self.donor_token),
                    json={"donation_date": self.today.isoformat()},
                )
                self.assertEqual(r_dup.status_code, 409)

    def test_admin_correct_donation_record_and_audit_log(self):
        admin_user = {"id": 1, "full_name": "Admin", "email": "admin@test.local", "role": "admin", "is_active": True}
        donor_user = {"id": 201, "full_name": "Donor", "email": "new@test.local", "role": "donor", "is_active": True}

        # Non-admin denied (403)
        with patch("app.routes.mobile_api.is_db_online", return_value=True), \
             patch("app.routes.mobile_api.User.find_by_id", return_value=donor_user):
            denied = self.client.post(
                "/api/mobile/admin/donors/201/correct-donation",
                headers=self._auth(self.donor_token),
                json={"total_donations": 0, "last_donation_date": None, "reason": "Remove accidental record"},
            )
            self.assertEqual(denied.status_code, 403)

        # Admin without reason rejected (400)
        with patch("app.routes.mobile_api.is_db_online", return_value=True), \
             patch("app.routes.mobile_api.User.find_by_id", return_value=admin_user):
            bad_reason = self.client.post(
                "/api/mobile/admin/donors/201/correct-donation",
                headers=self._auth(self.admin_token),
                json={"total_donations": 0, "last_donation_date": None, "reason": "no"},
            )
            self.assertEqual(bad_reason.status_code, 400)

            corrected_donor = {
                "id": 10,
                "user_id": 201,
                "blood_group": "O+",
                "gender": "male",
                "date_of_birth": "1997-04-12",
                "weight_kg": 68.0,
                "city": "Belagavi",
                "last_donation_date": None,
                "total_donations": 0,
                "is_available": False,
                "medical_notes": json.dumps({"answers": CLEAR_MALE_ANSWERS, "consent": True}),
            }
            with patch(
                "app.routes.mobile_api.Donor.correct_donation_record",
                return_value={
                    "before": {"total_donations": 1, "last_donation_date": self.today.isoformat()},
                    "after": {"total_donations": 0, "last_donation_date": None},
                },
            ), patch("app.routes.mobile_api.Donor.find_by_user_id", return_value=corrected_donor), \
               patch("app.routes.mobile_api.AdminActivityLog.log") as mock_log:
                ok_res = self.client.post(
                    "/api/mobile/admin/donors/201/correct-donation",
                    headers=self._auth(self.admin_token),
                    json={
                        "total_donations": 0,
                        "last_donation_date": None,
                        "reason": "Accidental donation record removed",
                    },
                )
                self.assertEqual(ok_res.status_code, 200)
                self.assertTrue(ok_res.get_json()["eligibility"]["cooldown_complete"])
                mock_log.assert_called_once()
                self.assertEqual(mock_log.call_args.kwargs["action_type"], "DONATION_RECORD_CORRECTED")


if __name__ == "__main__":
    unittest.main()
