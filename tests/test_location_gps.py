"""
LifeLink - Unit Tests for Real-Time GPS Location, Haversine Matching & Privacy
"""

import unittest
from unittest.mock import patch

from app import create_app
from app.models.donor import Donor
from app.routes.mobile_api import create_mobile_token
from app.services.location_service import (
    KARNATAKA_DISTRICTS,
    haversine_km,
    is_in_karnataka_bounds,
    mask_coordinates,
    validate_coordinates,
)


class TestKarnatakaGpsLocation(unittest.TestCase):
    def setUp(self):
        self.app = create_app("testing")
        self.client = self.app.test_client()
        with self.app.app_context():
            self.donor_token = create_mobile_token({"id": 2, "role": "donor", "email": "donor@test.local"})

    def _auth(self, token: str):
        return {"Authorization": f"Bearer {token}"}

    def test_all_31_karnataka_districts_present(self):
        self.assertEqual(len(KARNATAKA_DISTRICTS), 31)
        names = {d["name"] for d in KARNATAKA_DISTRICTS}
        for must_have in ("Belagavi", "Bengaluru Urban", "Mysuru", "Dakshina Kannada", "Kalaburagi", "Vijayanagara"):
            self.assertIn(must_have, names)
        for d in KARNATAKA_DISTRICTS:
            self.assertTrue(is_in_karnataka_bounds(d["lat"], d["lng"]), f"Out of bounds: {d}")

    def test_haversine_distance_accuracy(self):
        # Belagavi (15.8497, 74.4977) to Dharwad (15.4589, 75.0078) ≈ 69.8 km
        dist = haversine_km(15.8497, 74.4977, 15.4589, 75.0078)
        self.assertTrue(65.0 < dist < 75.0)
        # Same point = 0 km
        self.assertAlmostEqual(haversine_km(12.9716, 77.5946, 12.9716, 77.5946), 0.0, places=4)

    def test_coordinate_validation(self):
        ok, _, lat, lng = validate_coordinates("15.8497", "74.4977")
        self.assertTrue(ok)
        self.assertAlmostEqual(lat, 15.8497)
        self.assertAlmostEqual(lng, 74.4977)

        self.assertFalse(validate_coordinates(95, 74)[0])
        self.assertFalse(validate_coordinates(15, 200)[0])
        self.assertFalse(validate_coordinates(0, 0)[0])
        self.assertFalse(validate_coordinates("abc", 74)[0])

    def test_privacy_coordinate_masking_never_exposes_exact_point(self):
        raw_lat, raw_lng = 15.849712, 74.497734
        approx_lat, approx_lng = mask_coordinates(raw_lat, raw_lng, 42)
        dist = haversine_km(raw_lat, raw_lng, approx_lat, approx_lng)
        # Masked marker must be meaningfully offset (~0.3 to ~1.2 km), not exact home
        self.assertGreater(dist, 0.25)
        self.assertLess(dist, 1.5)
        # Deterministic for stability
        self.assertEqual(mask_coordinates(raw_lat, raw_lng, 42), (approx_lat, approx_lng))

    def test_karnataka_endpoint(self):
        res = self.client.get("/api/mobile/locations/karnataka")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["count"], 31)
        self.assertEqual(data["allowed_radius_km"], [5, 10, 25, 50, 100])

    def test_location_api_requires_auth_and_consent(self):
        # Unauthenticated rejected
        self.assertEqual(self.client.get("/api/mobile/donor/location").status_code, 401)
        self.assertEqual(
            self.client.post("/api/mobile/donor/location", json={"latitude": 15.85, "longitude": 74.50, "location_consent": True}).status_code,
            401,
        )
        self.assertEqual(self.client.delete("/api/mobile/donor/location").status_code, 401)

        # Missing consent rejected
        no_consent = self.client.post(
            "/api/mobile/donor/location",
            headers=self._auth(self.donor_token),
            json={"latitude": 15.85, "longitude": 74.50, "location_consent": False},
        )
        self.assertEqual(no_consent.status_code, 400)

        # Invalid coords rejected
        bad_coords = self.client.post(
            "/api/mobile/donor/location",
            headers=self._auth(self.donor_token),
            json={"latitude": 999, "longitude": 74.50, "location_consent": True},
        )
        self.assertEqual(bad_coords.status_code, 400)

        # Valid save & delete
        saved = self.client.post(
            "/api/mobile/donor/location",
            headers=self._auth(self.donor_token),
            json={"latitude": 15.8497, "longitude": 74.4977, "accuracy_m": 12.5, "city": "Belagavi", "district": "Belagavi", "state": "Karnataka", "pin_code": "590001", "location_consent": True},
        )
        self.assertEqual(saved.status_code, 200)

        deleted = self.client.delete("/api/mobile/donor/location", headers=self._auth(self.donor_token))
        self.assertEqual(deleted.status_code, 200)

    def test_search_sorts_nearest_to_farthest_and_masks_coords(self):
        fake_rows = [
            # Far donor (~70 km from Belagavi, in Dharwad)
            {
                "id": 1, "user_id": 101, "full_name": "Far Donor", "blood_group": "O-",
                "city": "Dharwad", "district": "Dharwad", "village": None, "state": "Karnataka",
                "is_available": True, "total_donations": 2, "last_donation_date": None,
                "contact_preference": "phone", "is_verified": True, "is_demo": False,
                "latitude": 15.4589, "longitude": 75.0078, "location_consent": True,
            },
            # Near donor (~3 km from Belagavi center)
            {
                "id": 2, "user_id": 102, "full_name": "Near Donor", "blood_group": "O-",
                "city": "Belagavi", "district": "Belagavi", "village": "Tilakwadi", "state": "Karnataka",
                "is_available": True, "total_donations": 5, "last_donation_date": None,
                "contact_preference": "both", "is_verified": True, "is_demo": False,
                "latitude": 15.8300, "longitude": 74.5050, "location_consent": True,
            },
            # Non-consenting donor (excluded from radius search!)
            {
                "id": 3, "user_id": 103, "full_name": "Private Donor", "blood_group": "O-",
                "city": "Belagavi", "district": "Belagavi", "village": None, "state": "Karnataka",
                "is_available": True, "total_donations": 1, "last_donation_date": None,
                "contact_preference": "email", "is_verified": False, "is_demo": False,
                "latitude": 15.8497, "longitude": 74.4977, "location_consent": False,
            },
        ]
        with self.app.app_context():
            with patch("app.models.donor.Donor.get_gps_schema_support", return_value={"gps": True, "village": True}):
                with patch("app.models.donor.execute_query", return_value=fake_rows):
                    # 100 km radius returns both consenting donors sorted nearest first
                    results_100 = Donor.search_privacy_filtered(
                        blood_groups=["O-"], user_lat=15.8497, user_lng=74.4977, radius_km=100
                    )
                    self.assertEqual([r["user_id"] for r in results_100], [102, 101])
                    self.assertLess(results_100[0]["distance_km"], results_100[1]["distance_km"])
                    # Exact latitude/longitude must NOT appear
                    for r in results_100:
                        self.assertNotIn("latitude", r)
                        self.assertNotIn("longitude", r)
                        self.assertTrue(r["location_is_approximate"])

                    # 10 km radius returns ONLY the near donor
                    results_10 = Donor.search_privacy_filtered(
                        blood_groups=["O-"], user_lat=15.8497, user_lng=74.4977, radius_km=10
                    )
                    self.assertEqual([r["user_id"] for r in results_10], [102])

    def test_search_rejects_invalid_gps_query_params(self):
        res = self.client.get("/api/mobile/donors/search?lat=999&lng=74.5")
        self.assertEqual(res.status_code, 400)


if __name__ == "__main__":
    unittest.main()
