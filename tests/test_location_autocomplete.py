"""
LifeLink - Unit Tests for A-Z Karnataka Location Autocomplete System
Tests EVERY alphabet from A to Z individually (uppercase & lowercase),
alternate spellings, alphabetical sorting, prefix priority, coordinates,
and empty-state safety (never inventing fake city names).
"""

import string
import unittest

from app import create_app
from app.services.location_service import (
    get_all_karnataka_locations,
    is_in_karnataka_bounds,
    search_karnataka_locations,
)


class TestLocationAutocompleteAZ(unittest.TestCase):
    def setUp(self):
        self.app = create_app("testing")
        self.client = self.app.test_client()

    def test_dataset_integrity_and_bounds(self):
        items = get_all_karnataka_locations()
        self.assertGreaterEqual(len(items), 250)
        for item in items:
            self.assertIn("name", item)
            self.assertIn("district", item)
            self.assertEqual(item["state"], "Karnataka")
            self.assertTrue(is_in_karnataka_bounds(item["lat"], item["lng"]), f"Out of bounds: {item}")

    def test_every_alphabet_a_to_z_individually(self):
        """Queries every single letter A-Z (both upper and lower case) via backend & API."""
        for letter in string.ascii_uppercase:
            upper_res = search_karnataka_locations(letter, limit=50)
            lower_res = search_karnataka_locations(letter.lower(), limit=50)
            self.assertEqual(upper_res, lower_res, f"Case mismatch for letter {letter}")

            if letter in ("Q", "X"):
                # No genuine Karnataka district/town/village starts with Q or X
                self.assertEqual(upper_res, [], f"Expected empty for {letter}")
            else:
                self.assertGreater(len(upper_res), 0, f"No locations found for letter {letter}")
                # Prefix matches must come first and be sorted alphabetically
                prefix_names = [
                    r["name"].lower() for r in upper_res if r["name"].lower().startswith(letter.lower())
                ]
                self.assertEqual(prefix_names, sorted(prefix_names), f"Unsorted prefix matches for {letter}")
                # First returned item must start with the queried letter (or an alias)
                first = upper_res[0]
                first_matches_prefix = first["name"].lower().startswith(letter.lower()) or any(
                    a.lower().startswith(letter.lower()) for a in first.get("aliases", [])
                )
                self.assertTrue(first_matches_prefix, f"Top result for {letter} did not start with {letter}: {first}")

            # Verify live Flask JSON endpoints for both web & mobile
            for url in (
                f"/api/locations/autocomplete?q={letter}",
                f"/api/mobile/locations/autocomplete?q={letter.lower()}",
            ):
                api_res = self.client.get(url)
                self.assertEqual(api_res.status_code, 200)
                data = api_res.get_json()
                self.assertTrue(data["success"])
                self.assertEqual(data["count"], len(data["results"]))

    def test_alternate_spellings_and_partial_names(self):
        cases = {
            "Bangalore": "Bengaluru",
            "Belgaum": "Belagavi",
            "Mysore": "Mysuru",
            "Hubli": "Hubballi",
            "Mangalore": "Mangaluru",
            "Bijapur": "Vijayapura",
            "Gulbarga": "Kalaburagi",
            "Bellary": "Ballari",
            "Shimoga": "Shivamogga",
            "Tumkur": "Tumakuru",
            "Hospet": "Hosapete",
            "belag": "Belagavi",
            "gok": "Gokak",
        }
        for query, expected_name in cases.items():
            res = search_karnataka_locations(query, limit=10)
            names = [r["name"] for r in res]
            self.assertIn(expected_name, names, f"Expected '{expected_name}' for query '{query}', got {names}")

    def test_no_match_returns_empty_without_fake_data(self):
        self.assertEqual(search_karnataka_locations("Q"), [])
        self.assertEqual(search_karnataka_locations("X"), [])
        self.assertEqual(search_karnataka_locations("zzzzinvalidcity"), [])


if __name__ == "__main__":
    unittest.main()
