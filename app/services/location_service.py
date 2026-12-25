"""
LifeLink - Geolocation, Haversine Distance & Privacy Masking Service
Supports real-time GPS matching across all 31 districts of Karnataka, India
without exposing donors' exact residential coordinates.
"""

import hashlib
import json
import math
import os
from typing import Any, Dict, List, Optional, Tuple

EARTH_RADIUS_KM = 6371.0

# Approximate bounding box covering all of Karnataka, India
KARNATAKA_BOUNDS = {
    "min_lat": 11.4,
    "max_lat": 18.6,
    "min_lng": 74.0,
    "max_lng": 78.7,
}

HOSPITAL_VERIFICATION_DISCLAIMER = (
    "Potential match only — hospital blood bank verification and cross-matching "
    "are required prior to transfusion."
)

# All 31 official districts of Karnataka with headquarters approximate coordinates
KARNATAKA_DISTRICTS: List[Dict[str, Any]] = [
    {"name": "Bagalkote", "hq": "Bagalkote", "lat": 16.1691, "lng": 75.6615},
    {"name": "Ballari", "hq": "Ballari", "lat": 15.1394, "lng": 76.9214},
    {"name": "Belagavi", "hq": "Belagavi", "lat": 15.8497, "lng": 74.4977},
    {"name": "Bengaluru Rural", "hq": "Doddaballapura", "lat": 13.2957, "lng": 77.5370},
    {"name": "Bengaluru Urban", "hq": "Bengaluru", "lat": 12.9716, "lng": 77.5946},
    {"name": "Bidar", "hq": "Bidar", "lat": 17.9104, "lng": 77.5199},
    {"name": "Chamarajanagara", "hq": "Chamarajanagara", "lat": 11.9261, "lng": 76.9437},
    {"name": "Chikkaballapura", "hq": "Chikkaballapura", "lat": 13.4355, "lng": 77.7315},
    {"name": "Chikkamagaluru", "hq": "Chikkamagaluru", "lat": 13.3161, "lng": 75.7720},
    {"name": "Chitradurga", "hq": "Chitradurga", "lat": 14.2251, "lng": 76.3980},
    {"name": "Dakshina Kannada", "hq": "Mangaluru", "lat": 12.9141, "lng": 74.8560},
    {"name": "Davanagere", "hq": "Davanagere", "lat": 14.4644, "lng": 75.9218},
    {"name": "Dharwad", "hq": "Dharwad", "lat": 15.4589, "lng": 75.0078},
    {"name": "Gadag", "hq": "Gadag", "lat": 15.4315, "lng": 75.6355},
    {"name": "Hassan", "hq": "Hassan", "lat": 13.0033, "lng": 76.1004},
    {"name": "Haveri", "hq": "Haveri", "lat": 14.7951, "lng": 75.3991},
    {"name": "Kalaburagi", "hq": "Kalaburagi", "lat": 17.3297, "lng": 76.8343},
    {"name": "Kodagu", "hq": "Madikeri", "lat": 12.4244, "lng": 75.7382},
    {"name": "Kolar", "hq": "Kolar", "lat": 13.1367, "lng": 78.1292},
    {"name": "Koppal", "hq": "Koppal", "lat": 15.3547, "lng": 76.1548},
    {"name": "Mandya", "hq": "Mandya", "lat": 12.5218, "lng": 76.8951},
    {"name": "Mysuru", "hq": "Mysuru", "lat": 12.2958, "lng": 76.6394},
    {"name": "Raichur", "hq": "Raichur", "lat": 16.2120, "lng": 77.3439},
    {"name": "Ramanagara", "hq": "Ramanagara", "lat": 12.7159, "lng": 77.2814},
    {"name": "Shivamogga", "hq": "Shivamogga", "lat": 13.9299, "lng": 75.5681},
    {"name": "Tumakuru", "hq": "Tumakuru", "lat": 13.3379, "lng": 77.1173},
    {"name": "Udupi", "hq": "Udupi", "lat": 13.3409, "lng": 74.7421},
    {"name": "Uttara Kannada", "hq": "Karwar", "lat": 14.8136, "lng": 74.1297},
    {"name": "Vijayanagara", "hq": "Hosapete", "lat": 15.2689, "lng": 76.3909},
    {"name": "Vijayapura", "hq": "Vijayapura", "lat": 16.8302, "lng": 75.7100},
    {"name": "Yadgir", "hq": "Yadgir", "lat": 16.7700, "lng": 77.1376},
]

ALLOWED_RADIUS_KM = (5, 10, 25, 50, 100)


def validate_coordinates(lat: Any, lng: Any) -> Tuple[bool, str, Optional[float], Optional[float]]:
    """Validates numeric latitude and longitude coordinates."""
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (ValueError, TypeError):
        return False, "Latitude and longitude must be valid numbers.", None, None

    if math.isnan(lat_f) or math.isnan(lng_f) or math.isinf(lat_f) or math.isinf(lng_f):
        return False, "Coordinates must be finite numbers.", None, None

    if not (-90.0 <= lat_f <= 90.0):
        return False, "Latitude must be between -90 and 90.", None, None

    if not (-180.0 <= lng_f <= 180.0):
        return False, "Longitude must be between -180 and 180.", None, None

    if abs(lat_f) < 1e-6 and abs(lng_f) < 1e-6:
        return False, "Invalid GPS coordinates (0, 0).", None, None

    return True, "", lat_f, lng_f


def is_in_karnataka_bounds(lat: float, lng: float) -> bool:
    """Returns True if coordinates fall within Karnataka's approximate bounding box."""
    return (
        KARNATAKA_BOUNDS["min_lat"] <= lat <= KARNATAKA_BOUNDS["max_lat"]
        and KARNATAKA_BOUNDS["min_lng"] <= lng <= KARNATAKA_BOUNDS["max_lng"]
    )


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculates straight-line great-circle distance in kilometers via Haversine formula."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_KM * c


def bounding_box(lat: float, lng: float, radius_km: float) -> Tuple[float, float, float, float]:
    """Computes a conservative lat/lng bounding box for fast SQL pre-filtering."""
    lat_delta = radius_km / 111.0
    cos_lat = max(0.1, math.cos(math.radians(lat)))
    lng_delta = radius_km / (111.0 * cos_lat)
    return (lat - lat_delta, lat + lat_delta, lng - lng_delta, lng + lng_delta)


def mask_coordinates(lat: float, lng: float, donor_user_id: int) -> Tuple[float, float]:
    """
    Privacy-preserving coordinate approximation for public donor maps.
    Deterministically shifts coordinates by ~400m to ~900m seeded by donor_user_id
    so map pins remain stable without ever revealing exact residential addresses.
    """
    digest = hashlib.sha256(f"{donor_user_id}:lifelink-privacy-v1".encode("utf-8")).digest()
    angle = (int.from_bytes(digest[:4], "big") / 0xFFFFFFFF) * (2.0 * math.pi)
    distance_km = 0.4 + (int.from_bytes(digest[4:8], "big") / 0xFFFFFFFF) * 0.5

    d_lat = (distance_km * math.cos(angle)) / 111.0
    cos_lat = max(0.1, math.cos(math.radians(lat)))
    d_lng = (distance_km * math.sin(angle)) / (111.0 * cos_lat)

    return (round(lat + d_lat, 3), round(lng + d_lng, 3))


# ==============================================================================
# VERIFIED KARNATAKA A-Z LOCAL INDEXED LOCATION DATASET
# ==============================================================================

_LOCATIONS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "karnataka_locations.json",
)
_LOCATION_LIST: List[Dict[str, Any]] = []
_LOCATION_PREFIX_INDEX: Dict[str, List[Dict[str, Any]]] = {}


def _load_location_index() -> None:
    """Loads and builds an A-Z first-letter index from the verified JSON dataset."""
    global _LOCATION_LIST, _LOCATION_PREFIX_INDEX
    if _LOCATION_LIST:
        return
    try:
        with open(_LOCATIONS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            _LOCATION_LIST = sorted(data, key=lambda x: str(x.get("name", "")).lower())
            idx: Dict[str, List[Dict[str, Any]]] = {}
            for item in _LOCATION_LIST:
                keys = set()
                name = str(item.get("name", "")).strip()
                if name:
                    keys.add(name[0].upper())
                for al in item.get("aliases") or []:
                    al_s = str(al).strip()
                    if al_s:
                        keys.add(al_s[0].upper())
                for k in keys:
                    idx.setdefault(k, []).append(item)
            _LOCATION_PREFIX_INDEX = idx
    except Exception:
        _LOCATION_LIST = []
        _LOCATION_PREFIX_INDEX = {}


def search_karnataka_locations(query: str, limit: int = 25) -> List[Dict[str, Any]]:
    """
    Fast A-Z autocomplete over the verified Karnataka dataset.
    - Triggers from 1 character.
    - Case-insensitive, supports partial names and alternate spellings.
    - Prioritizes locations whose name starts with the query, sorted alphabetically.
    - Returns [] when no genuine Karnataka location matches (never invents names).
    """
    _load_location_index()
    q = (query or "").strip().lower()
    if not q or not _LOCATION_LIST:
        return []

    first_char = q[0].upper()
    scored: List[Tuple[int, str, Dict[str, Any]]] = []

    # Fast path for single-letter prefix priority using the letter index, then check full list for partial matches
    candidates = _LOCATION_PREFIX_INDEX.get(first_char, []) if len(q) == 1 else _LOCATION_LIST
    seen_keys = set()

    for item in candidates:
        name = str(item.get("name", ""))
        name_low = name.lower()
        aliases = [str(a) for a in (item.get("aliases") or [])]
        aliases_low = [a.lower() for a in aliases]
        district_low = str(item.get("district", "")).lower()

        rank: Optional[int] = None
        if name_low.startswith(q):
            rank = 0
        elif any(a.startswith(q) for a in aliases_low):
            rank = 1
        elif q in name_low or any(q in a for a in aliases_low):
            rank = 2
        elif len(q) >= 2 and q in district_low:
            rank = 3

        if rank is not None:
            uid = (name_low, district_low)
            if uid not in seen_keys:
                seen_keys.add(uid)
                scored.append((rank, name_low, item))

    scored.sort(key=lambda t: (t[0], t[1]))
    return [entry[2] for entry in scored[:limit]]


def get_all_karnataka_locations() -> List[Dict[str, Any]]:
    """Returns all verified Karnataka locations sorted alphabetically."""
    _load_location_index()
    return list(_LOCATION_LIST)
