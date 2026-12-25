"""
LifeLink - Mobile JSON API Blueprint (/api/mobile/*)
Additive, non-breaking REST API for the React Native / Expo mobile application.
Preserves all existing web routes, templates, cookies, CSRF checks, and DB schema.

Authentication:
- Uses signed, expiring Bearer tokens via itsdangerous (bundled with Flask).
- Public endpoints: /health, /home, /auth/login, /auth/register, /auth/forgot-password,
  /auth/reset-password, /donors/search, /donors/<id>, /donors/contact-request, /requests (GET),
  /requests/<id> (GET), /contact.
- Protected endpoints require 'Authorization: Bearer <token>' (or valid web session).
"""

import json
import logging
import os
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import wraps
from typing import Any, Dict, List, Optional

from flask import Blueprint, current_app, jsonify, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.database.connection import is_db_online
from app.extensions import execute_query, test_db_connection
from app.models.blood_request import BloodRequest
from app.models.donor import Donor
from app.models.message import AdminActivityLog, ContactMessage
from app.models.notification import Notification
from app.models.response import RequestResponse
from app.models.user import User
from app.routes.public import FALLBACK_DEMO_DONORS
from app.routes.requests import dispatch_emergency_notifications
from app.services.donor_service import (
    DONOR_SCREENING_QUESTIONS,
    check_eligibility,
    evaluate_donor_availability,
    get_today_local,
    parse_iso_date,
    parse_screening_metadata,
)
from app.services.location_service import (
    ALLOWED_RADIUS_KM,
    HOSPITAL_VERIFICATION_DISCLAIMER,
    KARNATAKA_DISTRICTS,
    search_karnataka_locations,
    validate_coordinates,
)
from app.services.matching_service import RBC_COMPATIBILITY_MAP, get_compatible_donors
from app.services.push_service import (
    EMERGENCY_CHANNEL_ID,
    GENERAL_CHANNEL_ID,
    fetch_expo_push_receipts,
    has_device_tokens_table,
    is_valid_expo_push_token,
    send_push_to_users,
)
from app.services.security import (
    csrf_exempt,
    rate_limit,
    validate_blood_request_payload,
    validate_donor_profile_payload,
    validate_email,
    validate_password_strength,
    validate_phone,
)

logger = logging.getLogger(__name__)
mobile_api_bp = Blueprint("mobile_api", __name__, url_prefix="/api/mobile")

TOKEN_SALT = "lifelink-mobile-bearer-auth"
TOKEN_MAX_AGE = 60 * 60 * 24 * 7  # 7 days


# ==============================================================================
# HELPERS: SERIALIZATION & BEARER TOKEN AUTH
# ==============================================================================

def _json_safe(value: Any) -> Any:
    """Recursively converts date, datetime, and Decimal values for JSON output."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


def _get_serializer() -> URLSafeTimedSerializer:
    secret = current_app.config.get("SECRET_KEY") or "lifelink-fallback-dev-secret-key-32chars-min"
    return URLSafeTimedSerializer(secret)


def create_mobile_token(user: Dict[str, Any]) -> str:
    """Creates a signed, expiring mobile Bearer token."""
    payload = {
        "uid": int(user["id"]),
        "role": user.get("role", "patient"),
        "email": user.get("email", ""),
    }
    return _get_serializer().dumps(payload, salt=TOKEN_SALT)


def verify_mobile_token(token: str) -> Optional[Dict[str, Any]]:
    """Verifies a signed mobile Bearer token and returns its payload or None."""
    try:
        data = _get_serializer().loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
        if isinstance(data, dict) and data.get("uid"):
            return data
    except (SignatureExpired, BadSignature, Exception):
        return None
    return None


def _get_authenticated_user() -> Optional[Dict[str, Any]]:
    """Resolves the authenticated user from Authorization Bearer header or session.
    Uses lightweight per-request is_db_online() (single g.db connection, no SHOW TABLES).
    """
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        raw_token = auth_header[7:].strip()
        payload = verify_mobile_token(raw_token)
        if not payload:
            return None
        uid = int(payload["uid"])
        if is_db_online():
            user = User.find_by_id(uid)
            if user and user.get("is_active", True):
                return user
            return None
        # Testing/dev offline fallback
        if current_app.config.get("TESTING") or os.getenv("FLASK_ENV") == "development":
            return {
                "id": uid,
                "full_name": payload.get("name", "LifeLink Member"),
                "email": payload.get("email", "member@lifelink.local"),
                "phone": "+1-555-019-0010",
                "role": payload.get("role", "patient"),
                "is_active": True,
                "is_verified": False,
            }
        return None

    # Fallback: allow web session if present
    uid = session.get("user_id")
    if not uid:
        return None
    if is_db_online():
        user = User.find_by_id(int(uid))
        if user and user.get("is_active", True):
            return user
    elif current_app.config.get("TESTING") or os.getenv("FLASK_ENV") == "development":
        return {
            "id": int(uid),
            "full_name": session.get("user_name", "LifeLink Member"),
            "email": session.get("user_email", "member@lifelink.local"),
            "phone": "+1-555-019-0010",
            "role": session.get("user_role", "patient"),
            "is_active": True,
            "is_verified": False,
        }
    return None


def _is_dev_or_test() -> bool:
    return bool(current_app.config.get("TESTING") or os.getenv("FLASK_ENV") == "development")


def mobile_auth_required(f):
    """Requires a valid Bearer token (or active session)."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = _get_authenticated_user()
        if not user:
            return jsonify({"success": False, "message": "Authentication required. Please sign in."}), 401
        request.mobile_user = user  # type: ignore[attr-defined]
        return f(*args, **kwargs)
    return wrapper


def mobile_role_required(*roles: str):
    """Requires authentication and membership in one of the specified roles."""
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            user = _get_authenticated_user()
            if not user:
                return jsonify({"success": False, "message": "Authentication required. Please sign in."}), 401
            if user.get("role") not in roles:
                return jsonify({"success": False, "message": "Access denied: insufficient privileges."}), 403
            request.mobile_user = user  # type: ignore[attr-defined]
            return f(*args, **kwargs)
        return wrapper
    return decorator


def _user_summary(user: Dict[str, Any]) -> Dict[str, Any]:
    """Returns a safe public/self representation without password_hash."""
    return _json_safe({
        "id": user.get("id"),
        "full_name": user.get("full_name"),
        "email": user.get("email"),
        "phone": user.get("phone"),
        "role": user.get("role", "patient"),
        "is_active": bool(user.get("is_active", True)),
        "is_verified": bool(user.get("is_verified", False)),
        "created_at": user.get("created_at"),
    })


def _sanitize_donor_public(donor: Dict[str, Any], requested_bg: str = "ALL") -> Dict[str, Any]:
    """Ensures zero private contact info or exact residential coordinates leak publicly."""
    bg = donor.get("blood_group", "")
    return _json_safe({
        "id": donor.get("id"),
        "user_id": donor.get("user_id"),
        "display_name": donor.get("display_name", "Verified Donor"),
        "blood_group": bg,
        "city": donor.get("city", ""),
        "district": donor.get("district", ""),
        "village": donor.get("village"),
        "state": donor.get("state", ""),
        "is_available": bool(donor.get("is_available", False)),
        "total_donations": int(donor.get("total_donations") or 0),
        "donations_count": int(donor.get("donations_count") or donor.get("total_donations") or 0),
        "contact_preference": donor.get("contact_preference", "both"),
        "is_verified": bool(donor.get("is_verified", False)),
        "exact_match": (requested_bg not in ("", "ALL") and bg == requested_bg),
        "approximate_lat": donor.get("approximate_lat"),
        "approximate_lng": donor.get("approximate_lng"),
        "location_is_approximate": bool(donor.get("location_is_approximate", False)),
        "distance_km": donor.get("distance_km"),
        "match_disclaimer": HOSPITAL_VERIFICATION_DISCLAIMER,
    })


def _safe_unread_count(user_id: int) -> int:
    try:
        rows = Notification.get_by_user(user_id, unread_only=True, limit=100) or []
        return len(rows)
    except Exception:
        return 0


# ==============================================================================
# 1. HEALTH & HOME DASHBOARD
# ==============================================================================

@mobile_api_bp.route("/health", methods=["GET"])
def mobile_health():
    db_ok, db_msg, details = test_db_connection()
    return jsonify({
        "success": True,
        "status": "healthy" if db_ok else "degraded",
        "app": current_app.config.get("APP_NAME", "LifeLink"),
        "database_connected": db_ok,
        "database_message": db_msg,
        "table_count": details.get("table_count", 0),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }), (200 if db_ok else 503)


@mobile_api_bp.route("/home", methods=["GET"])
def mobile_home():
    db_ok, _, _ = test_db_connection()
    active_requests: List[Dict[str, Any]] = []
    stats: Dict[str, Any] = {}
    if db_ok:
        active_requests = BloodRequest.get_active(limit=6) or []
        stats = Donor.get_aggregate_stats() or {}
    elif _is_dev_or_test():
        active_requests = BloodRequest.get_active(limit=6) or []
        stats = {"total_donors": 8, "active_donors": 6, "total_donations": 44}

    return jsonify(_json_safe({
        "success": True,
        "database_connected": db_ok,
        "stats": stats,
        "active_requests": active_requests,
        "compatibility_map": RBC_COMPATIBILITY_MAP,
        "screening_questions": DONOR_SCREENING_QUESTIONS,
    }))


# ==============================================================================
# 2. AUTHENTICATION & PASSWORD RESET
# ==============================================================================

@mobile_api_bp.route("/auth/login", methods=["POST"])
@csrf_exempt
@rate_limit(max_requests=30, window_seconds=60)
def mobile_login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    require_admin = bool(data.get("admin_only", False))

    ok, err = validate_email(email)
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    if not password:
        return jsonify({"success": False, "message": "Password is required."}), 400

    db_ok, _, _ = test_db_connection()
    if not db_ok:
        return jsonify({"success": False, "message": "Database connection offline. Please try again shortly."}), 503

    user = User.find_by_email(email)
    if not user or not User.verify_password(user["password_hash"], password):
        return jsonify({"success": False, "message": "Invalid email or password."}), 401

    if not user.get("is_active", True):
        return jsonify({"success": False, "message": "This account is deactivated. Please contact support."}), 403

    if require_admin and user.get("role") != "admin":
        return jsonify({"success": False, "message": "Access denied: administrator privileges required."}), 403

    if user.get("role") == "admin":
        try:
            AdminActivityLog.log(
                admin_user_id=user["id"],
                action_type="ADMIN_LOGIN_MOBILE",
                target_entity="users",
                target_id=user["id"],
                description=f"Administrator {user['full_name']} signed in via LifeLink Mobile App",
                ip_address=request.remote_addr,
            )
        except Exception:
            pass

    donor = None
    has_donor_profile = False
    try:
        donor = Donor.find_by_user_id(user["id"])
        has_donor_profile = donor is not None
    except Exception:
        has_donor_profile = (user.get("role") == "donor")

    token = create_mobile_token(user)
    return jsonify(_json_safe({
        "success": True,
        "message": f"Welcome back, {user['full_name']}!",
        "token": token,
        "user": _user_summary(user),
        "has_donor_profile": has_donor_profile,
        "donor": donor,
        "unread_notifications": _safe_unread_count(user["id"]),
    }))


@mobile_api_bp.route("/auth/register", methods=["POST"])
@csrf_exempt
@rate_limit(max_requests=30, window_seconds=60)
def mobile_register():
    data = request.get_json(silent=True) or {}
    full_name = str(data.get("full_name") or "").strip()
    email = str(data.get("email") or "").strip().lower()
    phone = str(data.get("phone") or "").strip()
    password = str(data.get("password") or "")
    become_donor = bool(data.get("become_donor") or data.get("enable_donor_profile") or data.get("donor"))

    if not full_name:
        return jsonify({"success": False, "message": "Full name is required."}), 400
    ok_e, err_e = validate_email(email)
    if not ok_e:
        return jsonify({"success": False, "message": err_e}), 400
    ok_p, err_p = validate_phone(phone)
    if not ok_p:
        return jsonify({"success": False, "message": err_p}), 400
    ok_pw, err_pw = validate_password_strength(password)
    if not ok_pw:
        return jsonify({"success": False, "message": err_pw}), 400

    # Prevent public admin creation
    role = "donor" if become_donor else "patient"

    donor_data = data.get("donor") if isinstance(data.get("donor"), dict) else {}
    if become_donor:
        blood_group = str(donor_data.get("blood_group") or data.get("blood_group") or "O+").strip().upper()
        gender = str(donor_data.get("gender") or data.get("gender") or "other").strip().lower()
        dob = str(donor_data.get("date_of_birth") or donor_data.get("dob") or "1998-05-15").strip()
        weight_raw = donor_data.get("weight_kg") or data.get("weight_kg") or 65.0
        try:
            weight_kg = float(weight_raw)
        except (ValueError, TypeError):
            weight_kg = 65.0
        city = str(donor_data.get("city") or data.get("city") or "Central Metro").strip()
        district = str(donor_data.get("district") or data.get("district") or "District 1").strip()
        state = str(donor_data.get("state") or data.get("state") or "Metro State").strip()
        pin_code = str(donor_data.get("pin_code") or "00000").strip() or "00000"
        never_donated = bool(donor_data.get("never_donated") or data.get("never_donated"))
        last_donation = None if never_donated else parse_iso_date(donor_data.get("last_donation_date"))
        last_donation_iso = last_donation.isoformat() if last_donation else None
        answers = donor_data.get("answers") if isinstance(donor_data.get("answers"), dict) else {}
        consent = bool(donor_data.get("consent", True))

        valid_donor, donor_errors = validate_donor_profile_payload({
            "blood_group": blood_group,
            "weight_kg": weight_kg,
            "city": city,
            "state": state,
            "district": district,
            "date_of_birth": dob,
        })
        if not valid_donor:
            return jsonify({
                "success": False,
                "message": next(iter(donor_errors.values())),
                "errors": donor_errors,
            }), 400

    db_ok, _, _ = test_db_connection()
    if not db_ok and not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline. Please try again shortly."}), 503

    if db_ok:
        if User.find_by_email(email):
            return jsonify({"success": False, "message": "An account with this email address already exists."}), 409
        if User.find_by_phone(phone):
            return jsonify({"success": False, "message": "An account with this phone number already exists."}), 409
        user_id = User.create(full_name, email, phone, password, role=role)
        user = User.find_by_id(user_id) or {
            "id": user_id,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "role": role,
            "is_active": True,
            "is_verified": False,
        }
    else:
        user_id = 9999
        user = {
            "id": user_id,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "role": role,
            "is_active": True,
            "is_verified": False,
        }

    donor_obj = None
    eligibility = None
    if become_donor:
        notes_json = json.dumps({
            "screened_at": datetime.now(timezone.utc).isoformat(),
            "answers": answers,
            "consent": consent,
        })
        if db_ok:
            Donor.create(
                user_id=user_id,
                blood_group=blood_group,
                gender=gender,
                date_of_birth=dob,
                weight_kg=weight_kg,
                state=state,
                city=city,
                district=district,
                pin_code=pin_code,
                last_donation_date=last_donation_iso,
                contact_preference=str(donor_data.get("contact_preference") or "both").lower(),
                is_discoverable=bool(donor_data.get("is_discoverable", True)),
                medical_notes=notes_json,
            )
            donor_obj = Donor.find_by_user_id(user_id)
            can_enable, _, eligibility = evaluate_donor_availability(donor_obj)
            if donor_obj and not can_enable:
                Donor.set_availability(user_id, False)
                donor_obj["is_available"] = False
        else:
            eval_obj = {
                "user_id": user_id,
                "blood_group": blood_group,
                "gender": gender,
                "date_of_birth": dob,
                "weight_kg": weight_kg,
                "city": city,
                "district": district,
                "state": state,
                "last_donation_date": last_donation_iso,
                "medical_notes": notes_json,
                "total_donations": 0,
            }
            can_enable, _, eligibility = evaluate_donor_availability(eval_obj)
            donor_obj = {**eval_obj, "is_available": can_enable}

    token = create_mobile_token(user)
    return jsonify(_json_safe({
        "success": True,
        "message": "Account created successfully!",
        "token": token,
        "user": _user_summary(user),
        "has_donor_profile": become_donor,
        "donor": {**(donor_obj or {}), "eligibility": eligibility} if donor_obj else None,
        "unread_notifications": 0,
    })), 201


@mobile_api_bp.route("/auth/me", methods=["GET"])
@mobile_auth_required
def mobile_me():
    user = request.mobile_user  # type: ignore[attr-defined]
    donor = None
    try:
        donor = Donor.find_by_user_id(user["id"])
    except Exception:
        pass
    return jsonify(_json_safe({
        "success": True,
        "user": _user_summary(user),
        "has_donor_profile": donor is not None,
        "donor": donor,
        "unread_notifications": _safe_unread_count(user["id"]),
    }))


@mobile_api_bp.route("/auth/logout", methods=["POST"])
@csrf_exempt
def mobile_logout():
    session.clear()
    return jsonify({"success": True, "message": "Signed out successfully."})


@mobile_api_bp.route("/auth/forgot-password", methods=["POST"])
@csrf_exempt
@rate_limit(max_requests=10, window_seconds=300)
def mobile_forgot_password():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    ok, err = validate_email(email)
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    token = User.generate_reset_token(email)
    resp: Dict[str, Any] = {
        "success": True,
        "message": f"If an account exists for {email}, a secure reset token has been generated.",
    }
    # Only include direct reset token in local dev/testing (never expose in prod once SMTP is active)
    if _is_dev_or_test():
        resp["reset_token"] = token
    return jsonify(resp)


@mobile_api_bp.route("/auth/reset-password", methods=["POST"])
@csrf_exempt
@rate_limit(max_requests=10, window_seconds=300)
def mobile_reset_password():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token") or "").strip()
    password = str(data.get("password") or "")
    confirm = str(data.get("confirm_password") or password)

    if not token:
        return jsonify({"success": False, "message": "Reset token is required."}), 400

    email = User.verify_reset_token(token, max_age=3600)
    if not email:
        return jsonify({"success": False, "message": "Reset token is invalid or expired."}), 400

    ok_pw, err_pw = validate_password_strength(password)
    if not ok_pw:
        return jsonify({"success": False, "message": err_pw}), 400
    if password != confirm:
        return jsonify({"success": False, "message": "Passwords do not match."}), 400

    db_ok, _, _ = test_db_connection()
    if db_ok:
        User.update_password_by_email(email, password)
    elif not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    return jsonify({"success": True, "message": "Password reset successfully. You may now sign in."})


# ==============================================================================
# 3. DONOR SEARCH, DETAILS & MEDIATED CONTACT
# ==============================================================================

@mobile_api_bp.route("/locations/karnataka", methods=["GET"])
def mobile_karnataka_districts():
    """Returns all 31 official districts of Karnataka with approximate HQ coordinates."""
    return jsonify({
        "success": True,
        "state": "Karnataka",
        "country": "India",
        "count": len(KARNATAKA_DISTRICTS),
        "allowed_radius_km": list(ALLOWED_RADIUS_KM),
        "districts": KARNATAKA_DISTRICTS,
    })


@mobile_api_bp.route("/locations/autocomplete", methods=["GET"])
def mobile_locations_autocomplete():
    """Fast A-Z autocomplete over verified Karnataka districts, cities, taluks, towns & villages."""
    q = request.args.get("q", "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit", 25)), 50))
    except ValueError:
        limit = 25
    results = search_karnataka_locations(q, limit=limit) if q else []
    return jsonify({
        "success": True,
        "query": q,
        "count": len(results),
        "results": results,
    })


@mobile_api_bp.route("/donor/location", methods=["GET"])
@mobile_auth_required
def mobile_get_donor_location():
    user = request.mobile_user  # type: ignore[attr-defined]
    db_ok, _, _ = test_db_connection()
    if not db_ok:
        if current_app.config.get("TESTING"):
            return jsonify({
                "success": True,
                "gps_schema_ready": True,
                "has_location": False,
                "location_consent": False,
                "location_updated_at": None,
                "location_accuracy_m": None,
            })
        return jsonify({"success": False, "message": "Database connection offline."}), 503
    status = Donor.get_gps_location_status(user["id"])
    return jsonify(_json_safe({"success": True, **status}))


@mobile_api_bp.route("/donor/location", methods=["POST"])
@csrf_exempt
@mobile_auth_required
@rate_limit(max_requests=30, window_seconds=60)
def mobile_save_donor_location():
    user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    consent = bool(data.get("location_consent", False))

    if not consent:
        return jsonify({
            "success": False,
            "message": "Explicit location consent is required before saving GPS coordinates.",
        }), 400

    ok_coords, err_coords, lat, lng = validate_coordinates(data.get("latitude"), data.get("longitude"))
    if not ok_coords or lat is None or lng is None:
        return jsonify({"success": False, "message": err_coords}), 400

    accuracy_m = None
    if data.get("accuracy_m") is not None:
        try:
            acc = float(data.get("accuracy_m"))
            if 0 <= acc <= 50000:
                accuracy_m = acc
        except (ValueError, TypeError):
            accuracy_m = None

    city = str(data.get("city") or "").strip() or None
    district = str(data.get("district") or "").strip() or None
    village = str(data.get("village") or "").strip() or None
    state = str(data.get("state") or "").strip() or None
    pin_code = str(data.get("pin_code") or "").strip() or None

    db_ok, _, _ = test_db_connection()
    if not db_ok:
        if current_app.config.get("TESTING"):
            return jsonify({
                "success": True,
                "persisted": True,
                "location_consent": True,
                "message": "Approximate GPS location saved (testing mode).",
            })
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    donor = Donor.find_by_user_id(user["id"])
    if not donor:
        return jsonify({
            "success": False,
            "message": "Please complete your donor profile before enabling GPS location sharing.",
        }), 404

    saved = Donor.update_gps_location(
        user_id=user["id"],
        latitude=lat,
        longitude=lng,
        location_consent=True,
        accuracy_m=accuracy_m,
        city=city,
        district=district,
        village=village,
        state=state,
        pin_code=pin_code,
    )
    if not saved:
        return jsonify({
            "success": False,
            "gps_schema_ready": False,
            "message": "GPS database columns are not migrated yet. Apply migrations/002_donor_gps_location.sql.",
        }), 503

    return jsonify({
        "success": True,
        "persisted": True,
        "location_consent": True,
        "message": "Location saved securely. Only your approximate area is visible to requesters.",
    })


@mobile_api_bp.route("/donor/location", methods=["DELETE"])
@csrf_exempt
@mobile_auth_required
def mobile_delete_donor_location():
    user = request.mobile_user  # type: ignore[attr-defined]
    db_ok, _, _ = test_db_connection()
    if not db_ok:
        if current_app.config.get("TESTING"):
            return jsonify({"success": True, "message": "Saved GPS location deleted (testing mode)."})
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    deleted = Donor.delete_gps_location(user["id"])
    if not deleted:
        return jsonify({
            "success": False,
            "gps_schema_ready": False,
            "message": "GPS database columns are not migrated yet.",
        }), 503

    return jsonify({
        "success": True,
        "location_consent": False,
        "message": "Your saved GPS location has been permanently deleted.",
    })


@mobile_api_bp.route("/donors/search", methods=["GET"])
def mobile_donor_search():
    blood_group = request.args.get("blood_group", "ALL").strip().upper()
    location = request.args.get("location", "").strip()
    include_compatible = request.args.get("compatible", "1") in ("1", "true", "on")
    available_only = request.args.get("available_only", "1") in ("1", "true", "on")

    raw_lat = request.args.get("lat")
    raw_lng = request.args.get("lng")
    raw_radius = request.args.get("radius_km", "").strip()

    user_lat: Optional[float] = None
    user_lng: Optional[float] = None
    if raw_lat is not None and raw_lng is not None and raw_lat.strip() and raw_lng.strip():
        ok_c, err_c, parsed_lat, parsed_lng = validate_coordinates(raw_lat, raw_lng)
        if not ok_c:
            return jsonify({"success": False, "message": err_c, "donors": [], "count": 0}), 400
        user_lat, user_lng = parsed_lat, parsed_lng

    radius_km: Optional[float] = None
    if raw_radius:
        try:
            r_val = float(raw_radius)
            if r_val > 0:
                radius_km = min(r_val, 500.0)
        except ValueError:
            return jsonify({"success": False, "message": "Invalid radius_km value."}), 400

    search_groups: List[str] = []
    if blood_group and blood_group != "ALL":
        search_groups = get_compatible_donors(blood_group) if include_compatible else [blood_group]

    donors: List[Dict[str, Any]] = []
    gps_schema_ready = False
    db_ok, _, _ = test_db_connection()

    if db_ok:
        gps_schema_ready = Donor.get_gps_schema_support()["gps"]
        donors = Donor.search_privacy_filtered(
            blood_groups=search_groups,
            city=location if location else None,
            available_only=available_only,
            limit=50,
            user_lat=user_lat,
            user_lng=user_lng,
            radius_km=radius_km if not location else None,
        ) or []
        # If both GPS + radius and location text were sent, apply Haversine radius filter
        if user_lat is not None and user_lng is not None and radius_km and gps_schema_ready:
            donors = [
                d for d in donors
                if d.get("distance_km") is not None and d["distance_km"] <= radius_km
            ]
    elif current_app.config.get("TESTING"):
        # Strictly automated test suite only — NEVER return fake donors in production
        gps_schema_ready = True
        donors = [d for d in FALLBACK_DEMO_DONORS if not available_only or d["is_available"]]
        if search_groups:
            donors = [d for d in donors if d["blood_group"] in search_groups]
        if location:
            loc_low = location.lower()
            donors = [
                d for d in donors
                if loc_low in d["city"].lower()
                or loc_low in d.get("district", "").lower()
                or loc_low in d.get("state", "").lower()
            ]
    else:
        return jsonify({
            "success": False,
            "message": "Database connection offline. Unable to search live donors right now.",
            "donors": [],
            "count": 0,
        }), 503

    sanitized = [_sanitize_donor_public(d, blood_group) for d in donors]
    return jsonify({
        "success": True,
        "count": len(sanitized),
        "donors": sanitized,
        "gps_schema_ready": gps_schema_ready,
        "match_disclaimer": HOSPITAL_VERIFICATION_DISCLAIMER,
        "query": {
            "blood_group": blood_group,
            "location": location,
            "compatible": include_compatible,
            "available_only": available_only,
            "lat": user_lat,
            "lng": user_lng,
            "radius_km": radius_km,
        },
    })


@mobile_api_bp.route("/donors/<int:user_id>", methods=["GET"])
def mobile_donor_detail(user_id: int):
    db_ok, _, _ = test_db_connection()
    if db_ok:
        donors = Donor.search_privacy_filtered(blood_groups=[], available_only=False, limit=200) or []
        match = next((d for d in donors if int(d.get("user_id", -1)) == user_id), None)
        if not match:
            return jsonify({"success": False, "message": "Donor not found or not publicly discoverable."}), 404
        return jsonify({"success": True, "donor": _sanitize_donor_public(match)})

    if current_app.config.get("TESTING"):
        match = next((d for d in FALLBACK_DEMO_DONORS if int(d["user_id"]) == user_id), None)
        if not match:
            return jsonify({"success": False, "message": "Donor not found."}), 404
        return jsonify({"success": True, "donor": _sanitize_donor_public(match)})

    return jsonify({"success": False, "message": "Database connection offline."}), 503


@mobile_api_bp.route("/donors/contact-request", methods=["POST"])
@csrf_exempt
@rate_limit(max_requests=10, window_seconds=60)
def mobile_contact_donor():
    data = request.get_json(silent=True) or {}
    donor_user_id = data.get("donor_user_id")
    requester_name = str(data.get("requester_name") or "").strip()
    requester_phone = str(data.get("requester_phone") or "").strip()
    case_notes = str(data.get("case_notes") or "").strip()

    if not donor_user_id or not requester_name or not requester_phone:
        return jsonify({"success": False, "message": "Donor, requester name, and callback phone are required."}), 400
    ok_p, err_p = validate_phone(requester_phone)
    if not ok_p:
        return jsonify({"success": False, "message": err_p}), 400

    db_ok, _, _ = test_db_connection()
    if db_ok:
        Notification.create(
            user_id=int(donor_user_id),
            title="Emergency Transfusion Contact Alert",
            message=f"{requester_name} requested urgent blood donation coordination. Reach out at {requester_phone}. Notes: {case_notes}",
            notification_type="EMERGENCY_ALERT",
        )
        # Privacy-safe lock-screen push alert (no requester phone or private notes)
        try:
            send_push_to_users(
                user_ids=[int(donor_user_id)],
                title="Urgent Blood Contact Alert",
                body="Someone requested urgent blood donation coordination. Open LifeLink to view details.",
                data={"screen": "notifications", "notification_type": "EMERGENCY_ALERT"},
                channel_id=EMERGENCY_CHANNEL_ID,
                priority="high",
            )
        except Exception as pe:
            logger.warning(f"Push delivery skipped for contact request to user #{donor_user_id}: {pe}")
    elif not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    return jsonify({"success": True, "message": "Urgent contact alert delivered to the donor's notifications."})


# ==============================================================================
# 4. DONOR DASHBOARD, AVAILABILITY, SCREENING & HISTORY
# ==============================================================================

@mobile_api_bp.route("/donor/dashboard", methods=["GET"])
@mobile_auth_required
def mobile_donor_dashboard():
    user = request.mobile_user  # type: ignore[attr-defined]
    user_id = user["id"]
    donor = Donor.find_by_user_id(user_id)
    profile_completion = Donor.calculate_profile_completion(donor)
    can_enable, block_reasons, eligibility = evaluate_donor_availability(donor)
    recent_requests: List[Dict[str, Any]] = []
    responded_requests: List[Dict[str, Any]] = []
    notifications: List[Dict[str, Any]] = []

    if donor:
        # Safety sync: if DB says available but donor no longer qualifies, auto-pause
        if bool(donor.get("is_available")) and not can_enable and is_db_online():
            try:
                Donor.set_availability(user_id, False)
                donor["is_available"] = False
            except Exception:
                pass
        recent_requests = BloodRequest.get_active(limit=15, city=donor.get("city")) or []
        responded_requests = RequestResponse.find_by_donor(user_id) or []
    else:
        recent_requests = BloodRequest.get_active(limit=15) or []

    try:
        notifications = Notification.get_by_user(user_id, limit=20) or []
    except Exception:
        notifications = []

    is_avail = bool(donor.get("is_available")) if donor else False
    return jsonify(_json_safe({
        "success": True,
        "donor": donor,
        "profile_completion": profile_completion,
        "eligibility": eligibility,
        "can_enable_availability": can_enable,
        "availability_block_reasons": block_reasons,
        "availability_label": "Available for Emergency Requests" if is_avail else "Currently Unavailable",
        "screening_questions": DONOR_SCREENING_QUESTIONS,
        "requests": recent_requests,
        "responded_requests": responded_requests,
        "notifications": notifications,
    }))


@mobile_api_bp.route("/donor/availability", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_donor_availability():
    user = request.mobile_user  # type: ignore[attr-defined]
    user_id = user["id"]
    data = request.get_json(silent=True) or {}
    if "is_available" not in data:
        return jsonify({"success": False, "message": "Missing 'is_available' boolean field."}), 400
    requested_available = data.get("is_available") in (True, "true", "1", 1, "on")

    db_ok = is_db_online()
    if not db_ok and not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline. Please retry."}), 503

    donor = Donor.find_by_user_id(user_id)
    if not donor:
        return jsonify(_json_safe({
            "success": False,
            "is_available": False,
            "can_enable_availability": False,
            "availability_block_reasons": [
                "Donor profile not configured yet. Complete your donor profile and health screening first."
            ],
            "availability_label": "Currently Unavailable",
            "message": "Donor profile not configured yet. Please complete your donor profile before enabling availability.",
        })), 404

    can_enable, block_reasons, eligibility = evaluate_donor_availability(donor)

    if requested_available and not can_enable:
        primary_reason = block_reasons[0] if block_reasons else "Required profile, consent, and screening checks are not satisfied."
        return jsonify(_json_safe({
            "success": False,
            "is_available": False,
            "can_enable_availability": False,
            "availability_block_reasons": block_reasons,
            "availability_label": "Currently Unavailable",
            "eligibility": eligibility,
            "donor": donor,
            "message": primary_reason,
        })), 400

    if db_ok:
        updated = Donor.set_availability(user_id, requested_available)
        if not updated:
            return jsonify({
                "success": False,
                "is_available": False,
                "message": "Donor profile not found in database. Please create your donor profile first.",
            }), 404
        refreshed = Donor.find_by_user_id(user_id)
        if refreshed is not None:
            donor = refreshed
            persisted_available = bool(refreshed.get("is_available"))
        else:
            donor["is_available"] = requested_available
            persisted_available = requested_available
    else:
        donor["is_available"] = requested_available
        persisted_available = requested_available

    label = "Available for Emergency Requests" if persisted_available else "Currently Unavailable"
    return jsonify(_json_safe({
        "success": True,
        "is_available": persisted_available,
        "availability_label": label,
        "can_enable_availability": can_enable,
        "availability_block_reasons": block_reasons,
        "eligibility": eligibility,
        "donor": donor,
        "message": label,
    }))


@mobile_api_bp.route("/donor/profile", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_donor_profile():
    user = request.mobile_user  # type: ignore[attr-defined]
    user_id = user["id"]
    data = request.get_json(silent=True) or {}

    incoming_answers = data.get("answers") if isinstance(data.get("answers"), dict) else None
    weight_val = data.get("weight_kg")
    weight_kg = None
    if weight_val is not None and str(weight_val).strip():
        try:
            weight_kg = float(weight_val)
        except (ValueError, TypeError):
            return jsonify({"success": False, "message": "Weight must be a valid number."}), 400

    city = str(data.get("city") or "").strip() or None
    district = str(data.get("district") or "").strip() or None
    state = str(data.get("state") or "").strip() or None
    pin_code = str(data.get("pin_code") or "").strip() or None
    contact_pref = str(data.get("contact_preference") or "").strip().lower() or None
    is_discoverable = data.get("is_discoverable")
    gender = str(data.get("gender") or "").strip().lower() or None
    dob = str(data.get("date_of_birth") or data.get("dob") or "").strip() or None
    blood_group = str(data.get("blood_group") or "").strip().upper() or None
    has_consent_field = "consent" in data
    consent_input = data.get("consent") in (True, "true", "1", 1, "on")

    db_ok = is_db_online()
    if not db_ok and not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    donor = Donor.find_by_user_id(user_id) if db_ok else None
    existing_answers, existing_consent, _ = parse_screening_metadata(donor.get("medical_notes") if donor else None)

    # Merge answers so saving a single question never erases previously answered questions
    merged_answers = dict(existing_answers)
    if incoming_answers is not None:
        for k, v in incoming_answers.items():
            if v is None or v == "":
                merged_answers.pop(k, None)
            elif isinstance(v, bool):
                merged_answers[k] = v
            elif v in ("true", "yes", 1, "1"):
                merged_answers[k] = True
            elif v in ("false", "no", 0, "0"):
                merged_answers[k] = False

    final_consent = consent_input if has_consent_field else existing_consent

    notes_json = json.dumps({
        "screened_at": datetime.now(timezone.utc).isoformat(),
        "answers": merged_answers,
        "consent": final_consent,
    })

    if db_ok:
        if not donor:
            # Creating a brand-new donor profile requires real city, blood_group, dob, weight_kg
            if not city:
                return jsonify({"success": False, "message": "City is required to create your donor profile."}), 400
            if not dob:
                return jsonify({"success": False, "message": "Date of birth is required to create your donor profile."}), 400
            if weight_kg is None:
                return jsonify({"success": False, "message": "Body weight (kg) is required to create your donor profile."}), 400
            if not blood_group:
                return jsonify({"success": False, "message": "Blood group is required to create your donor profile."}), 400
            Donor.create(
                user_id=user_id,
                blood_group=blood_group,
                gender=gender or "other",
                date_of_birth=dob,
                weight_kg=weight_kg,
                state=state or "Karnataka",
                city=city,
                district=district or city,
                pin_code=pin_code or "",
                contact_preference=contact_pref or "both",
                is_discoverable=bool(is_discoverable) if is_discoverable is not None else True,
                medical_notes=notes_json,
            )
            # Newly created donors start paused until screening + consent pass
            Donor.set_availability(user_id, False)
        elif state or pin_code or contact_pref or is_discoverable is not None:
            Donor.update_profile(
                user_id=user_id,
                weight_kg=weight_kg if weight_kg is not None else float(donor.get("weight_kg", 0) or 0),
                state=state or donor.get("state", "Karnataka"),
                city=city or donor.get("city", ""),
                district=district or donor.get("district", ""),
                pin_code=pin_code if pin_code is not None else donor.get("pin_code", ""),
                contact_preference=contact_pref or donor.get("contact_preference", "both"),
                is_discoverable=bool(is_discoverable) if is_discoverable is not None else bool(donor.get("is_discoverable", True)),
                medical_notes=notes_json,
            )
        else:
            Donor.update_clinical_screening(
                user_id=user_id,
                medical_notes=notes_json,
                weight_kg=weight_kg,
                city=city,
                district=district,
            )
        donor = Donor.find_by_user_id(user_id)
        if donor:
            can_enable, block_reasons, eligibility_status = evaluate_donor_availability(donor)
            # Safety rule: auto-pause availability immediately if screening/consent/eligibility fails
            if bool(donor.get("is_available")) and not can_enable:
                Donor.set_availability(user_id, False)
                donor["is_available"] = False
        else:
            can_enable, block_reasons, eligibility_status = evaluate_donor_availability(None)
    else:
        eval_donor = {
            "user_id": user_id,
            "blood_group": blood_group or "O+",
            "gender": gender or "other",
            "date_of_birth": dob or "1996-03-10",
            "weight_kg": weight_kg if weight_kg is not None else 65.0,
            "city": city or "Belagavi",
            "district": district or city or "Belagavi",
            "state": state or "Karnataka",
            "is_available": False,
            "medical_notes": notes_json,
        }
        donor = eval_donor
        can_enable, block_reasons, eligibility_status = evaluate_donor_availability(eval_donor)

    profile_completion = Donor.calculate_profile_completion(donor)
    is_avail = bool(donor.get("is_available")) if donor else False
    return jsonify(_json_safe({
        "success": True,
        "message": "Health screening & donor profile saved.",
        "profile_completion": profile_completion,
        "eligibility": eligibility_status,
        "can_enable_availability": can_enable,
        "availability_block_reasons": block_reasons,
        "availability_label": "Available for Emergency Requests" if is_avail else "Currently Unavailable",
        "donor": {
            **(donor or {}),
            "eligibility": eligibility_status,
            "can_enable_availability": can_enable,
            "availability_block_reasons": block_reasons,
        },
    }))


@mobile_api_bp.route("/donor/history", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_record_donation():
    user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    donation_date_str = str(data.get("donation_date") or "").strip()
    if not donation_date_str:
        return jsonify({
            "success": False,
            "message": "Please enter the actual completed donation date (YYYY-MM-DD).",
        }), 400
    parsed = parse_iso_date(donation_date_str)
    if not parsed:
        return jsonify({"success": False, "message": "Invalid date format. Use YYYY-MM-DD."}), 400
    today_ist = get_today_local()
    if parsed > today_ist:
        return jsonify({"success": False, "message": "Donation date cannot be in the future."}), 400

    db_ok = is_db_online()
    if db_ok:
        outcome = Donor.record_donation(user["id"], parsed)
        if outcome == "not_found":
            return jsonify({"success": False, "message": "Donor profile not found. Complete your donor profile first."}), 404
        if outcome == "duplicate":
            return jsonify({
                "success": False,
                "message": f"A donation on {parsed.isoformat()} is already recorded for your account.",
            }), 409
        # Re-evaluate mandatory donation cooldown and auto-pause if inside cooldown
        donor = Donor.find_by_user_id(user["id"])
        if donor:
            can_enable, _, eligibility = evaluate_donor_availability(donor)
            if bool(donor.get("is_available")) and not can_enable:
                Donor.set_availability(user["id"], False)
                donor["is_available"] = False
            next_date = eligibility.get("next_eligible_date") or eligibility.get("eligible_from")
            return jsonify(_json_safe({
                "success": True,
                "donor": donor,
                "eligibility": eligibility,
                "message": (
                    f"Donation recorded for {parsed.isoformat()}. Next eligible date: {next_date}."
                    if next_date
                    else f"Donation recorded for {parsed.isoformat()}. Thank you for saving lives."
                ),
            }))
    elif not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503
    return jsonify({"success": True, "message": f"Donation recorded for {parsed.isoformat()}."})


# ==============================================================================
# 5. PATIENT DASHBOARD & BLOOD REQUESTS
# ==============================================================================

@mobile_api_bp.route("/patient/dashboard", methods=["GET"])
@mobile_auth_required
def mobile_patient_dashboard():
    user = request.mobile_user  # type: ignore[attr-defined]
    user_id = user["id"]
    all_requests = BloodRequest.find_by_requester(user_id) or []
    active_requests = [r for r in all_requests if r.get("status") == "ACTIVE"]
    previous_requests = [r for r in all_requests if r.get("status") in ("FULFILLED", "CANCELLED")]
    donor_responses = RequestResponse.find_by_patient(user_id) or []

    return jsonify(_json_safe({
        "success": True,
        "active_requests": active_requests,
        "previous_requests": previous_requests,
        "donor_responses": donor_responses,
        "stats": {
            "active_count": len(active_requests),
            "total_requests": len(all_requests),
            "volunteers_count": len(donor_responses),
            "fulfilled_count": sum(1 for r in all_requests if r.get("status") == "FULFILLED"),
        },
    }))


@mobile_api_bp.route("/requests", methods=["GET"])
def mobile_list_requests():
    blood_group = request.args.get("blood_group") or None
    city = request.args.get("city") or None
    limit = min(int(request.args.get("limit", 30)), 100)
    rows = BloodRequest.get_active(limit=limit, blood_group=blood_group, city=city) or []
    return jsonify(_json_safe({"success": True, "count": len(rows), "requests": rows}))


@mobile_api_bp.route("/requests", methods=["POST"])
@csrf_exempt
@mobile_auth_required
@rate_limit(max_requests=10, window_seconds=60)
def mobile_create_request():
    user = request.mobile_user  # type: ignore[attr-defined]
    raw_data = request.get_json(silent=True) or {}

    urgency_raw = str(raw_data.get("urgency_level", "URGENT")).strip().upper()
    urgency_level = "STANDARD" if urgency_raw == "NORMAL" else urgency_raw

    payload = {
        "patient_name": str(raw_data.get("patient_name", "")).strip(),
        "blood_group": str(raw_data.get("blood_group", "")).strip().upper(),
        "units_needed": raw_data.get("units_needed", 1),
        "urgency_level": urgency_raw,
        "hospital_name": str(raw_data.get("hospital_name", "")).strip(),
        "hospital_address": str(raw_data.get("hospital_address", "")).strip(),
        "hospital_area": str(raw_data.get("hospital_area", "")).strip(),
        "city": str(raw_data.get("city", "")).strip(),
        "state": str(raw_data.get("state", "")).strip() or "Metro State",
        "contact_person": str(raw_data.get("contact_person", "")).strip() or user.get("full_name", ""),
        "contact_phone": str(raw_data.get("contact_phone", "")).strip() or user.get("phone", ""),
        "contact_email": str(raw_data.get("contact_email", "")).strip() or user.get("email", ""),
        "preferred_contact_method": str(raw_data.get("preferred_contact_method", "phone")).strip().lower(),
        "required_date": str(raw_data.get("required_date", "")).strip(),
        "doctor_name": str(raw_data.get("doctor_name", "")).strip(),
        "additional_notes": str(raw_data.get("additional_notes", "")).strip(),
        "required_within_hours": 2 if urgency_level == "CRITICAL" else (12 if urgency_level == "URGENT" else 24),
    }

    valid, errors = validate_blood_request_payload(payload)
    if not valid:
        return jsonify({
            "success": False,
            "message": next(iter(errors.values())),
            "errors": errors,
        }), 400

    db_ok, _, _ = test_db_connection()
    notified_count = 0
    if db_ok:
        req_id = BloodRequest.create(
            requester_user_id=user["id"],
            patient_name=payload["patient_name"],
            blood_group=payload["blood_group"],
            units_needed=int(payload["units_needed"]),
            urgency_level=urgency_level,
            hospital_name=payload["hospital_name"],
            hospital_address=payload["hospital_address"],
            city=payload["city"],
            state=payload["state"],
            contact_person=payload["contact_person"],
            contact_phone=payload["contact_phone"],
            contact_email=payload["contact_email"],
            hospital_area=payload["hospital_area"],
            preferred_contact_method=payload["preferred_contact_method"],
            required_date=payload["required_date"] or str(date.today()),
            doctor_name=payload["doctor_name"],
            additional_notes=payload["additional_notes"],
            required_within_hours=payload["required_within_hours"],
        )
        notified_count = dispatch_emergency_notifications(req_id, payload, user["id"])
    elif _is_dev_or_test():
        req_id = 1
        notified_count = 3
    else:
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    return jsonify({
        "success": True,
        "id": req_id,
        "code": f"REQ-{req_id:04d}",
        "alerted": notified_count,
        "message": f"Emergency Request #REQ-{req_id:04d} broadcast to {notified_count} compatible donors.",
    }), 201


@mobile_api_bp.route("/requests/<int:request_id>", methods=["GET"])
def mobile_request_detail(request_id: int):
    req = BloodRequest.find_by_id(request_id)
    if not req:
        return jsonify({"success": False, "message": f"Blood Request #{request_id} not found."}), 404

    current_user = _get_authenticated_user()
    is_owner = bool(
        current_user
        and (current_user.get("id") == req.get("requester_user_id") or current_user.get("role") == "admin")
    )
    volunteers = RequestResponse.find_by_request_sanitized(request_id, is_owner=is_owner) or []

    return jsonify(_json_safe({
        "success": True,
        "request": req,
        "volunteers": volunteers,
        "is_owner": is_owner,
    }))


@mobile_api_bp.route("/requests/<int:request_id>/cancel", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_cancel_request(request_id: int):
    user = request.mobile_user  # type: ignore[attr-defined]
    is_admin = user.get("role") == "admin"
    ok = BloodRequest.cancel_request(request_id, user["id"], is_admin=is_admin)
    if not ok:
        return jsonify({"success": False, "message": "Unable to cancel request. Owner or admin access required."}), 403
    return jsonify({"success": True, "message": f"Request #REQ-{request_id:04d} cancelled."})


@mobile_api_bp.route("/requests/<int:request_id>/volunteer", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_volunteer(request_id: int):
    user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip() or "I am willing to donate."

    try:
        RequestResponse.create(request_id=request_id, donor_user_id=user["id"], message=message)
        req = BloodRequest.find_by_id(request_id)
        if req and req.get("requester_user_id"):
            Notification.create(
                user_id=req["requester_user_id"],
                title="New Donor Volunteer!",
                message=f"A volunteer donor has offered to fulfill your request for {req.get('patient_name')}.",
                notification_type="REQUEST_UPDATE",
                reference_id=request_id,
            )
            # Privacy-safe lock-screen push alert (no patient or donor personal details)
            try:
                send_push_to_users(
                    user_ids=[int(req["requester_user_id"])],
                    title="Donor Volunteer Offer Received",
                    body=f"A compatible donor offered to help with request #REQ-{request_id:04d}. Open LifeLink to view.",
                    data={
                        "screen": "request",
                        "request_id": request_id,
                        "notification_type": "REQUEST_UPDATE",
                    },
                    channel_id=EMERGENCY_CHANNEL_ID,
                    priority="high",
                )
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"Error recording mobile volunteer offer for #{request_id}: {e}")
        if not _is_dev_or_test():
            return jsonify({"success": False, "message": "Database connection offline."}), 503

    return jsonify({"success": True, "message": "Volunteer offer recorded! The requester has been notified."})


# ==============================================================================
# 6. NOTIFICATIONS & DEVICE TOKENS (FCM-ready)
# ==============================================================================

@mobile_api_bp.route("/notifications", methods=["GET"])
@mobile_auth_required
def mobile_notifications():
    user = request.mobile_user  # type: ignore[attr-defined]
    filter_mode = request.args.get("filter", "all").lower()
    limit = min(int(request.args.get("limit", 50)), 100)

    try:
        rows = Notification.get_by_user(user["id"], unread_only=(filter_mode == "unread"), limit=limit) or []
        if filter_mode == "read":
            rows = [n for n in rows if n.get("is_read")]
        unread_count = _safe_unread_count(user["id"])
    except Exception:
        rows = []
        unread_count = 0

    return jsonify(_json_safe({
        "success": True,
        "notifications": rows,
        "unread_count": unread_count,
    }))


@mobile_api_bp.route("/notifications/<int:notif_id>/read", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_mark_notification_read(notif_id: int):
    user = request.mobile_user  # type: ignore[attr-defined]
    try:
        Notification.mark_as_read(notif_id, user["id"])
    except Exception:
        if not _is_dev_or_test():
            return jsonify({"success": False, "message": "Database error."}), 503
    return jsonify({"success": True, "unread_count": _safe_unread_count(user["id"])})


@mobile_api_bp.route("/notifications/read-all", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_mark_all_notifications_read():
    user = request.mobile_user  # type: ignore[attr-defined]
    try:
        Notification.mark_all_as_read(user["id"])
    except Exception:
        if not _is_dev_or_test():
            return jsonify({"success": False, "message": "Database error."}), 503
    return jsonify({"success": True, "unread_count": 0})


@mobile_api_bp.route("/notifications/<int:notif_id>", methods=["DELETE"])
@csrf_exempt
@mobile_auth_required
def mobile_delete_notification(notif_id: int):
    user = request.mobile_user  # type: ignore[attr-defined]
    db_ok, _, _ = test_db_connection()
    if db_ok:
        execute_query(
            "DELETE FROM notifications WHERE id = %s AND user_id = %s;",
            (notif_id, user["id"]),
            commit=True,
        )
    elif not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503
    return jsonify({"success": True, "message": "Notification deleted.", "unread_count": _safe_unread_count(user["id"])})


@mobile_api_bp.route("/device-tokens", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_register_device_token():
    """
    Stores a validated Expo Push Token (ExponentPushToken[...]) securely in MySQL.
    Never mixes incompatible raw FCM tokens with Expo Push API tokens.
    """
    user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    token = str(data.get("token") or "").strip()
    platform = str(data.get("platform") or "android").strip().lower()
    if platform not in ("android", "ios", "web"):
        platform = "android"
    device_label = str(data.get("device_label") or "").strip()[:120] or None

    if not is_valid_expo_push_token(token):
        return jsonify({
            "success": False,
            "persisted": False,
            "push_enabled": False,
            "message": "Invalid push token format. Expected an Expo push token (ExponentPushToken[...]).",
        }), 400

    db_ok = is_db_online()
    if not db_ok:
        if _is_dev_or_test():
            return jsonify({
                "success": True,
                "persisted": False,
                "push_enabled": False,
                "message": "Push token format verified (testing mode — database offline).",
            })
        return jsonify({
            "success": False,
            "persisted": False,
            "push_enabled": False,
            "message": "Database connection offline. Please retry.",
        }), 503

    if not has_device_tokens_table():
        logger.warning(f"Push token received for user #{user['id']}, but device_tokens table is missing.")
        return jsonify({
            "success": False,
            "persisted": False,
            "push_enabled": False,
            "migration_required": True,
            "message": "Server push database table is not ready yet. Apply migrations/003_device_tokens.sql on MySQL.",
        }), 503

    execute_query(
        """
        INSERT INTO device_tokens (user_id, token, platform, device_label, is_active, last_seen_at)
        VALUES (%s, %s, %s, %s, TRUE, CURRENT_TIMESTAMP)
        ON DUPLICATE KEY UPDATE
            user_id = VALUES(user_id),
            platform = VALUES(platform),
            device_label = COALESCE(VALUES(device_label), device_label),
            is_active = TRUE,
            last_seen_at = CURRENT_TIMESTAMP;
        """,
        (user["id"], token, platform, device_label),
        commit=True,
    )
    return jsonify({
        "success": True,
        "persisted": True,
        "push_enabled": True,
        "message": "Push Notifications Enabled",
    })


@mobile_api_bp.route("/device-tokens/status", methods=["GET"])
@mobile_auth_required
def mobile_device_token_status():
    """Returns whether this user has at least one active Expo Push Token saved in MySQL."""
    user = request.mobile_user  # type: ignore[attr-defined]
    if not is_db_online() or not has_device_tokens_table():
        return jsonify({
            "success": True,
            "push_enabled": False,
            "table_ready": has_device_tokens_table() if is_db_online() else False,
            "active_devices": 0,
        })
    row = execute_query(
        "SELECT COUNT(*) AS cnt FROM device_tokens WHERE user_id = %s AND is_active = TRUE;",
        (user["id"],),
        fetchone=True,
    ) or {}
    cnt = int(row.get("cnt") or 0)
    return jsonify({
        "success": True,
        "push_enabled": cnt > 0,
        "table_ready": True,
        "active_devices": cnt,
    })


@mobile_api_bp.route("/device-tokens", methods=["DELETE"])
@csrf_exempt
@mobile_auth_required
def mobile_unregister_device_token():
    """Deactivates a device push token (e.g. on sign-out or disabling alerts)."""
    user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    token = str(data.get("token") or "").strip()
    if is_db_online() and has_device_tokens_table():
        if token:
            execute_query(
                "UPDATE device_tokens SET is_active = FALSE WHERE user_id = %s AND token = %s;",
                (user["id"], token),
                commit=True,
            )
        else:
            execute_query(
                "UPDATE device_tokens SET is_active = FALSE WHERE user_id = %s;",
                (user["id"],),
                commit=True,
            )
    return jsonify({"success": True, "push_enabled": False, "message": "Device push alerts disabled."})


@mobile_api_bp.route("/admin/push-test", methods=["POST"])
@csrf_exempt
@mobile_role_required("admin")
def mobile_admin_push_test():
    """
    Sends an isolated test push notification ONLY to the signed-in administrator's
    own registered device(s). Never notifies real donors and never exposes raw tokens.
    """
    admin_user = request.mobile_user  # type: ignore[attr-defined]
    if not is_db_online() or not has_device_tokens_table():
        return jsonify({"success": False, "message": "Push database table is not ready."}), 503

    push_result = send_push_to_users(
        user_ids=[int(admin_user["id"])],
        title="LifeLink Test Alert",
        body="Real-time push notification delivery test (admin device only).",
        data={"screen": "notifications", "notification_type": "ADMIN_TEST"},
        channel_id=EMERGENCY_CHANNEL_ID,
        priority="high",
    )
    return jsonify({
        "success": True,
        "channel_id": EMERGENCY_CHANNEL_ID,
        "active_tokens": push_result.get("token_count", 0),
        "sent": push_result.get("sent", 0),
        "failed": push_result.get("failed", 0),
        "deactivated": push_result.get("deactivated", 0),
        "ticket_ids": push_result.get("ticket_ids", []),
        "ticket_errors": push_result.get("ticket_errors", []),
        "message": (
            f"Test push sent to {push_result.get('sent', 0)} admin device(s)."
            if push_result.get("sent", 0) > 0
            else "No push was delivered — verify token registration and ticket_errors."
        ),
    })


@mobile_api_bp.route("/admin/push-receipts", methods=["GET"])
@mobile_role_required("admin")
def mobile_admin_push_receipts():
    """Inspects Expo Push Receipts for FCM V1 delivery diagnostics (never exposes tokens)."""
    raw_ids = str(request.args.get("ids") or "").strip()
    ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
    if not ids:
        return jsonify({"success": False, "message": "Provide comma-separated ticket IDs via ?ids=..."}), 400
    receipts = fetch_expo_push_receipts(ids)
    return jsonify({"success": True, **receipts})


@mobile_api_bp.route("/admin/alerts", methods=["POST"])
@csrf_exempt
@mobile_role_required("admin")
def mobile_admin_send_alert():
    """Sends an administrator alert (in-app + Expo Push API) with audit log."""
    admin_user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()[:120]
    message = str(data.get("message") or "").strip()[:500]
    audience = str(data.get("audience") or "all").strip().lower()
    if not title or not message:
        return jsonify({"success": False, "message": "Alert title and message are required."}), 400

    db_ok = is_db_online()
    if not db_ok and not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    recipient_ids: List[int] = []
    push_result = {"sent": 0, "failed": 0, "deactivated": 0, "token_count": 0}
    if db_ok:
        if audience in ("donor", "donors"):
            rows = execute_query("SELECT id FROM users WHERE is_active = TRUE AND role = 'donor' LIMIT 200;", fetchall=True) or []
        elif audience in ("patient", "patients"):
            rows = execute_query("SELECT id FROM users WHERE is_active = TRUE AND role = 'patient' LIMIT 200;", fetchall=True) or []
        else:
            rows = execute_query("SELECT id FROM users WHERE is_active = TRUE LIMIT 200;", fetchall=True) or []

        for r in rows:
            uid = int(r["id"])
            recipient_ids.append(uid)
            try:
                Notification.create(
                    user_id=uid,
                    title=title,
                    message=message,
                    notification_type="SYSTEM",
                )
            except Exception:
                pass

        if recipient_ids:
            push_result = send_push_to_users(
                user_ids=recipient_ids,
                title=title,
                body=message[:180],
                data={"screen": "notifications", "notification_type": "ADMIN_ALERT"},
                channel_id=EMERGENCY_CHANNEL_ID,
                priority="high",
            )

        AdminActivityLog.log(
            admin_user_id=admin_user["id"],
            action_type="ADMIN_ALERT_SENT",
            target_entity="notifications",
            description=f"Sent admin alert '{title}' to {len(recipient_ids)} users (audience={audience}, push_sent={push_result['sent']})",
            ip_address=request.remote_addr,
        )

    return jsonify({
        "success": True,
        "recipients": len(recipient_ids),
        "push": push_result,
        "message": f"Administrator alert dispatched to {len(recipient_ids)} users ({push_result['sent']} push sent).",
    })


# ==============================================================================
# 7. PROFILE & CONTACT
# ==============================================================================

@mobile_api_bp.route("/profile", methods=["POST"])
@csrf_exempt
@mobile_auth_required
def mobile_update_profile():
    user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    full_name = str(data.get("full_name") or "").strip()
    phone = str(data.get("phone") or "").strip()
    city = str(data.get("city") or "").strip()
    district = str(data.get("district") or "").strip()

    if not full_name or not phone:
        return jsonify({"success": False, "message": "Name and phone number are required."}), 400
    ok_p, err_p = validate_phone(phone)
    if not ok_p:
        return jsonify({"success": False, "message": err_p}), 400

    db_ok, _, _ = test_db_connection()
    if db_ok:
        execute_query(
            "UPDATE users SET full_name = %s, phone = %s WHERE id = %s;",
            (full_name, phone, user["id"]),
            commit=True,
        )
        if city or district:
            execute_query(
                "UPDATE donor_profiles SET city = %s, district = %s WHERE user_id = %s;",
                (city, district, user["id"]),
                commit=True,
            )
    elif not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    updated = {**user, "full_name": full_name, "phone": phone}
    return jsonify(_json_safe({"success": True, "message": "Profile updated.", "user": _user_summary(updated)}))


@mobile_api_bp.route("/contact", methods=["POST"])
@csrf_exempt
@rate_limit(max_requests=5, window_seconds=60)
def mobile_contact():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    email = str(data.get("email") or "").strip().lower()
    subject = str(data.get("subject") or "Mobile App Inquiry").strip()
    message = str(data.get("message") or "").strip()

    if not name or not message:
        return jsonify({"success": False, "message": "Name and message are required."}), 400
    ok_e, err_e = validate_email(email)
    if not ok_e:
        return jsonify({"success": False, "message": err_e}), 400

    db_ok, _, details = test_db_connection()
    if db_ok and "contact_messages" in (details.get("tables") or []):
        ContactMessage.create(name, email, subject, message)
    else:
        logger.info(f"Contact inquiry received from {email}: {subject}")

    return jsonify({"success": True, "message": "Thank you! Your inquiry has been received by LifeLink support."})


# ==============================================================================
# 8. ADMIN MANAGEMENT ENDPOINTS (strictly role='admin')
# ==============================================================================

@mobile_api_bp.route("/admin/overview", methods=["GET"])
@mobile_role_required("admin")
def mobile_admin_overview():
    user_counts = User.get_counts()
    donor_stats = Donor.get_aggregate_stats()
    request_counts = BloodRequest.get_status_counts()
    blood_distribution = Donor.get_blood_group_distribution()
    return jsonify(_json_safe({
        "success": True,
        "kpis": {
            "total_users": user_counts.get("total_users", 0),
            "total_donors": donor_stats.get("total_donors", 0),
            "active_donors": donor_stats.get("active_donors", 0),
            "active_requests": request_counts.get("active", 0),
            "fulfilled_requests": request_counts.get("fulfilled", 0),
            "cancelled_requests": request_counts.get("cancelled", 0),
            "total_requests": request_counts.get("total", 0),
            "verified_accounts": user_counts.get("verified_users", 0),
        },
        "blood_distribution": blood_distribution,
    }))


@mobile_api_bp.route("/admin/users", methods=["GET"])
@mobile_role_required("admin")
def mobile_admin_users():
    role_filter = request.args.get("role") or None
    users = User.get_all(role=role_filter, limit=100) or []
    return jsonify(_json_safe({"success": True, "users": users}))


@mobile_api_bp.route("/admin/requests", methods=["GET"])
@mobile_role_required("admin")
def mobile_admin_requests():
    status_filter = request.args.get("status") or None
    rows = BloodRequest.get_all(status=status_filter, limit=100) or []
    return jsonify(_json_safe({"success": True, "requests": rows}))


@mobile_api_bp.route("/admin/audit-logs", methods=["GET"])
@mobile_role_required("admin")
def mobile_admin_audit_logs():
    logs = []
    try:
        logs = AdminActivityLog.get_recent(limit=100) or []
    except Exception:
        logs = []
    return jsonify(_json_safe({"success": True, "logs": logs}))


@mobile_api_bp.route("/admin/donors/<int:user_id>/correct-donation", methods=["POST"])
@csrf_exempt
@mobile_role_required("admin")
def mobile_admin_correct_donation(user_id: int):
    """Authorized admin correction of erroneous donation counts/dates with mandatory audit log."""
    admin_user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason") or "").strip()
    if len(reason) < 5:
        return jsonify({"success": False, "message": "A clear correction reason (min 5 chars) is required for audit logging."}), 400

    try:
        total_donations = int(data.get("total_donations", 0))
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "total_donations must be a non-negative integer."}), 400
    if total_donations < 0 or total_donations > 200:
        return jsonify({"success": False, "message": "total_donations must be between 0 and 200."}), 400

    raw_date = data.get("last_donation_date")
    parsed_date = None
    if total_donations > 0 and raw_date not in (None, ""):
        parsed_date = parse_iso_date(raw_date)
        if not parsed_date:
            return jsonify({"success": False, "message": "Invalid last_donation_date format. Use YYYY-MM-DD or null."}), 400
        if parsed_date > get_today_local():
            return jsonify({"success": False, "message": "last_donation_date cannot be in the future."}), 400

    db_ok = is_db_online()
    if not db_ok and not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503

    if db_ok:
        result = Donor.correct_donation_record(user_id, total_donations, parsed_date)
        if not result:
            return jsonify({"success": False, "message": "Donor profile not found."}), 404
        before = result["before"] or {}
        after = result["after"] or {}

        # Re-evaluate cooldown safety after correction
        donor = Donor.find_by_user_id(user_id)
        if donor:
            can_enable, _, eligibility = evaluate_donor_availability(donor)
            if bool(donor.get("is_available")) and not can_enable:
                Donor.set_availability(user_id, False)
                donor["is_available"] = False
        else:
            eligibility = {}

        AdminActivityLog.log(
            admin_user_id=admin_user["id"],
            action_type="DONATION_RECORD_CORRECTED",
            target_entity="donor_profiles",
            target_id=user_id,
            description=(
                f"Corrected donor #{user_id}: total_donations "
                f"{before.get('total_donations')} -> {after.get('total_donations')}, "
                f"last_donation_date {before.get('last_donation_date')} -> {after.get('last_donation_date')}. "
                f"Reason: {reason}"
            ),
            ip_address=request.remote_addr,
        )
        return jsonify(_json_safe({
            "success": True,
            "message": f"Donation record corrected for donor #{user_id}.",
            "donor": donor,
            "eligibility": eligibility,
        }))

    return jsonify(_json_safe({
        "success": True,
        "message": f"Donation record correction validated for donor #{user_id} (testing mode).",
        "total_donations": total_donations,
        "last_donation_date": parsed_date.isoformat() if parsed_date else None,
    }))


@mobile_api_bp.route("/admin/donors/<int:user_id>/verify", methods=["POST"])
@csrf_exempt
@mobile_role_required("admin")
def mobile_admin_verify_donor(user_id: int):
    admin_user = request.mobile_user  # type: ignore[attr-defined]
    db_ok, _, _ = test_db_connection()
    if db_ok:
        User.set_verified(user_id, status=True)
        AdminActivityLog.log(
            admin_user_id=admin_user["id"],
            action_type="DONOR_VERIFIED",
            target_entity="donor_profiles",
            target_id=user_id,
            description=f"Admin verified donor ID {user_id} via mobile app",
            ip_address=request.remote_addr,
        )
    elif not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503
    return jsonify({"success": True, "message": f"Donor #{user_id} marked as verified."})


@mobile_api_bp.route("/admin/users/<int:user_id>/toggle-status", methods=["POST"])
@csrf_exempt
@mobile_role_required("admin")
def mobile_admin_toggle_user(user_id: int):
    admin_user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    new_status = bool(data.get("is_active", True))
    db_ok, _, _ = test_db_connection()
    if db_ok:
        User.set_active(user_id, status=new_status)
        AdminActivityLog.log(
            admin_user_id=admin_user["id"],
            action_type="ACCOUNT_STATUS_CHANGE",
            target_entity="users",
            target_id=user_id,
            description=f"Admin changed user #{user_id} active status to {new_status} via mobile app",
            ip_address=request.remote_addr,
        )
    elif not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503
    return jsonify({"success": True, "message": f"User #{user_id} {'activated' if new_status else 'deactivated'}."})


@mobile_api_bp.route("/admin/requests/<int:request_id>/moderate", methods=["POST"])
@csrf_exempt
@mobile_role_required("admin")
def mobile_admin_moderate_request(request_id: int):
    admin_user = request.mobile_user  # type: ignore[attr-defined]
    data = request.get_json(silent=True) or {}
    new_status = str(data.get("status") or "FULFILLED").strip().upper()
    if new_status not in ("ACTIVE", "FULFILLED", "CANCELLED"):
        return jsonify({"success": False, "message": "Invalid status. Allowed: ACTIVE, FULFILLED, CANCELLED."}), 400
    db_ok, _, _ = test_db_connection()
    if db_ok:
        BloodRequest.update_status(request_id, new_status)
        AdminActivityLog.log(
            admin_user_id=admin_user["id"],
            action_type="REQUEST_MODERATED",
            target_entity="blood_requests",
            target_id=request_id,
            description=f"Admin marked request #{request_id} as {new_status} via mobile app",
            ip_address=request.remote_addr,
        )
    elif not _is_dev_or_test():
        return jsonify({"success": False, "message": "Database connection offline."}), 503
    return jsonify({"success": True, "message": f"Request #REQ-{request_id:04d} updated to {new_status}."})
