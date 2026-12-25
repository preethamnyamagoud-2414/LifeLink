"""
LifeLink - Donor Eligibility Service
Implements standard clinical guidelines: 90-day donation interval, age/weight verification.
"""

from typing import Dict, Any, Tuple, Optional
from datetime import date, timedelta


"""
LifeLink - Donor Eligibility Service
Implements standard clinical guidelines: 90-day donation interval, age/weight verification,
and 10-point comprehensive health screening questionnaire.
"""

from typing import Dict, Any, Tuple, Optional, List
from datetime import date, datetime, timedelta, timezone
import json
import logging

logger = logging.getLogger(__name__)

# Clinical guidelines (NBTC India / whole blood donation intervals)
MIN_DONATION_INTERVAL_DAYS = 90          # Male / unspecified whole blood interval
MIN_DONATION_INTERVAL_DAYS_FEMALE = 120  # Female whole blood interval (4 months)
MIN_DONOR_AGE = 18
MAX_DONOR_AGE = 65
MIN_DONOR_WEIGHT_KG = 45.0
PRELIMINARY_DISCLAIMER = (
    "Preliminary self-screening only — not final medical clearance. "
    "Final eligibility is verified by the hospital blood bank before donation."
)


def get_today_local() -> date:
    """Returns today's calendar date in IST (Asia/Kolkata) so UTC serverless midnight never shifts cooldowns."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata")).date()
    except Exception:
        ist = timezone(timedelta(hours=5, minutes=30))
        return datetime.now(ist).date()


def get_min_donation_interval_days(gender: Optional[str] = None) -> int:
    """Returns minimum whole-blood interval days per NBTC India guidelines (90 male/other, 120 female)."""
    return MIN_DONATION_INTERVAL_DAYS_FEMALE if (gender or "").strip().lower() == "female" else MIN_DONATION_INTERVAL_DAYS


def parse_iso_date(value: Any) -> Optional[date]:
    """Safely parses a date from date/datetime/ISO string, returning None for empty or invalid values."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw or raw.lower() in ("null", "none", "n/a", "0000-00-00"):
        return None
    try:
        return datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return None

# 10 Clinical Health Screening Questionnaire Definitions
DONOR_SCREENING_QUESTIONS = [
    {
        "key": "unwell",
        "text": "In the last 7 days, have you had fever, cold, flu, or felt unwell?",
        "deferral": "TEMPORARY_DEFERRAL",
        "days": 7,
        "msg": "Currently unwell or recovering from fever/cold/flu in last 7 days"
    },
    {
        "key": "antibiotics",
        "text": "Have you taken antibiotics in the last 7 days?",
        "deferral": "TEMPORARY_DEFERRAL",
        "days": 7,
        "msg": "Recent antibiotic medication course in last 7 days"
    },
    {
        "key": "tattoo",
        "text": "Have you had a tattoo, body piercing or acupuncture in the last 12 months?",
        "deferral": "TEMPORARY_DEFERRAL",
        "days": 180,
        "msg": "Tattoo, body piercing, or acupuncture within last 12 months (infection window)"
    },
    {
        "key": "surgery",
        "text": "Have you had major surgery in the last 6 months?",
        "deferral": "TEMPORARY_DEFERRAL",
        "days": 180,
        "msg": "Major surgical procedure within last 6 months"
    },
    {
        "key": "malaria",
        "text": "Have you had malaria in the last 3 months?",
        "deferral": "TEMPORARY_DEFERRAL",
        "days": 90,
        "msg": "Malaria infection or anti-malarial treatment in last 3 months"
    },
    {
        "key": "pregnant",
        "text": "Are you pregnant, or have you given birth / been breastfeeding in the last 12 months?",
        "female_only": True,
        "deferral": "TEMPORARY_DEFERRAL",
        "days": 365,
        "msg": "Current pregnancy or postpartum / lactation within last 12 months"
    },
    {
        "key": "blood_pressure",
        "text": "Do you have high or low blood pressure that is not under control?",
        "deferral": "TEMPORARY_DEFERRAL",
        "days": 14,
        "msg": "Blood pressure currently not medically stabilized"
    },
    {
        "key": "infection",
        "text": "Have you ever tested positive for HIV, Hepatitis B, Hepatitis C or syphilis?",
        "deferral": "PERMANENT_DEFERRAL",
        "msg": "History of blood-borne viral infection (HIV/Hepatitis/Syphilis)"
    },
    {
        "key": "chronic",
        "text": "Do you have heart disease, cancer, kidney or liver disease, epilepsy, or a bleeding disorder?",
        "deferral": "PERMANENT_DEFERRAL",
        "msg": "Chronic underlying medical condition (cardiac, oncologic, renal, or bleeding disorder)"
    },
    {
        "key": "insulin",
        "text": "Do you have diabetes that is treated with insulin?",
        "deferral": "PERMANENT_DEFERRAL",
        "msg": "Insulin-dependent diabetes mellitus"
    }
]


def get_required_screening_keys(gender: Optional[str] = None) -> List[str]:
    """Returns required health screening question keys for the given gender."""
    normalized_gender = (gender or "").strip().lower()
    keys: List[str] = []
    for q in DONOR_SCREENING_QUESTIONS:
        if q.get("female_only") and normalized_gender != "female":
            continue
        keys.append(q["key"])
    return keys


def parse_screening_metadata(medical_notes: Optional[str]) -> Tuple[Dict[str, bool], bool, Optional[str]]:
    """Extracts (answers_dict, consent_bool, screened_at_iso) from JSON medical_notes."""
    answers: Dict[str, bool] = {}
    consent = False
    screened_at: Optional[str] = None
    if not medical_notes:
        return answers, consent, screened_at
    try:
        parsed = json.loads(medical_notes)
        if isinstance(parsed, dict):
            raw_answers = parsed.get("answers")
            if isinstance(raw_answers, dict):
                for k, v in raw_answers.items():
                    if isinstance(v, bool):
                        answers[k] = v
                    elif v in ("true", "yes", 1, "1"):
                        answers[k] = True
                    elif v in ("false", "no", 0, "0"):
                        answers[k] = False
            consent = parsed.get("consent") in (True, "true", "1", 1, "on")
            raw_screened = parsed.get("screened_at")
            if isinstance(raw_screened, str) and raw_screened.strip():
                screened_at = raw_screened.strip()
    except Exception:
        pass
    return answers, consent, screened_at


def _normalize_answers(raw: Optional[Dict[str, Any]]) -> Dict[str, bool]:
    normalized: Dict[str, bool] = {}
    if not isinstance(raw, dict):
        return normalized
    for k, v in raw.items():
        if v is None or v == "":
            continue
        if isinstance(v, bool):
            normalized[k] = v
        elif v in ("true", "yes", 1, "1"):
            normalized[k] = True
        elif v in ("false", "no", 0, "0"):
            normalized[k] = False
    return normalized


def check_eligibility(
    birth_date: Optional[date] = None,
    weight_kg: Optional[float] = None,
    last_donation: Optional[date] = None,
    gender: Optional[str] = None,
    screening_answers: Optional[Dict[str, Any]] = None,
    medical_notes: Optional[str] = None,
    consent: Optional[bool] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Evaluates preliminary clinical criteria for voluntary whole blood donation.
    Checks 90-day cooldown interval, age (18-65), weight (>=45 kg), consent,
    and completeness + results of the 10-point health screening questionnaire.
    Unanswered questionnaires are NEVER treated as cleared.
    """
    today = get_today_local()
    interval_days = get_min_donation_interval_days(gender)
    reasons: List[Dict[str, Any]] = []
    block_reasons: List[str] = []
    has_permanent_deferral = False
    max_deferral_date: Optional[date] = None

    stored_answers, stored_consent, screened_at = parse_screening_metadata(medical_notes)
    answers = _normalize_answers(screening_answers) if screening_answers is not None else stored_answers
    consent_given = bool(consent) if consent is not None else stored_consent

    required_keys = get_required_screening_keys(gender)
    unanswered_keys = [k for k in required_keys if k not in answers]
    answered_count = len(required_keys) - len(unanswered_keys)
    screening_complete = len(unanswered_keys) == 0

    parsed_last_donation = parse_iso_date(last_donation)
    if parsed_last_donation and parsed_last_donation > today:
        parsed_last_donation = None

    details: Dict[str, Any] = {
        "cooldown_complete": True,
        "days_remaining": 0,
        "interval_days": interval_days,
        "last_donation_date": parsed_last_donation.isoformat() if parsed_last_donation else None,
        "next_eligible_date": None,
        "eligible_date": today.isoformat(),
        "cooldown_guideline": f"{interval_days}-day whole blood interval ({'female' if interval_days == MIN_DONATION_INTERVAL_DAYS_FEMALE else 'standard'} guideline)",
        "age_valid": True,
        "weight_valid": True,
        "screening_valid": screening_complete,
        "screening_complete": screening_complete,
        "answered_count": answered_count,
        "required_count": len(required_keys),
        "unanswered_keys": unanswered_keys,
        "consent_given": consent_given,
        "screened_at": screened_at,
        "eligible": False,
        "status": "NOT_SCREENED",
        "message": "",
        "reasons": reasons,
        "answers": answers,
        "eligible_from": None,
        "can_enable_availability": False,
        "availability_block_reasons": block_reasons,
        "preliminary_disclaimer": PRELIMINARY_DISCLAIMER,
    }

    # 1. Evaluate Screening Questionnaire Answers (explicit True triggers deferral immediately)
    normalized_gender = (gender or "").strip().lower()
    for q in DONOR_SCREENING_QUESTIONS:
        k = q["key"]
        if q.get("female_only") and normalized_gender != "female":
            continue

        if answers.get(k) is True:
            details["screening_valid"] = False
            if q["deferral"] == "PERMANENT_DEFERRAL":
                has_permanent_deferral = True
                reasons.append({"message": q["msg"], "until": None})
                block_reasons.append(q["msg"])
            else:
                days = q.get("days", 30)
                until_date = today + timedelta(days=days)
                if max_deferral_date is None or until_date > max_deferral_date:
                    max_deferral_date = until_date
                reasons.append({"message": q["msg"], "until": until_date.isoformat()})
                block_reasons.append(q["msg"])

    # 2. Cooldown Interval Check (genuine donation records only; NULL = no prior donation)
    if parsed_last_donation:
        days_since = (today - parsed_last_donation).days
        if 0 <= days_since < interval_days:
            days_left = interval_days - days_since
            next_date = parsed_last_donation + timedelta(days=interval_days)
            details["cooldown_complete"] = False
            details["days_remaining"] = days_left
            details["eligible_date"] = next_date.isoformat()
            details["next_eligible_date"] = next_date.isoformat()
            if max_deferral_date is None or next_date > max_deferral_date:
                max_deferral_date = next_date
            msg = (
                f"Mandatory {interval_days}-day donation cooldown active "
                f"({days_left} days remaining; next eligible date: {next_date.isoformat()})"
            )
            reasons.append({"message": msg, "until": next_date.isoformat()})
            block_reasons.append(msg)

    # 3. Weight Check (clinical minimum: 45 kg)
    if weight_kg is None or weight_kg < MIN_DONOR_WEIGHT_KG:
        details["weight_valid"] = False
        if weight_kg is None:
            msg = f"Body weight is required (minimum {MIN_DONOR_WEIGHT_KG} kg)."
        else:
            msg = f"Minimum body weight requirement is {MIN_DONOR_WEIGHT_KG} kg (current: {weight_kg} kg)."
        reasons.append({"message": msg, "until": None})
        block_reasons.append(msg)

    # 4. Age Check (18 to 65)
    parsed_dob = parse_iso_date(birth_date)
    if not parsed_dob:
        details["age_valid"] = False
        msg = (
            f"Valid date of birth is required to verify age eligibility ({MIN_DONOR_AGE}-{MAX_DONOR_AGE} years)."
        )
        reasons.append({"message": msg, "until": None})
        block_reasons.append(msg)
    else:
        age = today.year - parsed_dob.year - ((today.month, today.day) < (parsed_dob.month, parsed_dob.day))
        if age < MIN_DONOR_AGE or age > MAX_DONOR_AGE:
            details["age_valid"] = False
            if age < MIN_DONOR_AGE:
                msg = f"Donor must be at least {MIN_DONOR_AGE} years of age (current: {age})."
                reasons.append({"message": msg, "until": None})
                block_reasons.append(msg)
            else:
                has_permanent_deferral = True
                msg = f"Donor age exceeds maximum clinical threshold of {MAX_DONOR_AGE} years."
                reasons.append({"message": msg, "until": None})
                block_reasons.append(msg)

    # 5. Incomplete questionnaire check (NEVER mark unanswered as cleared)
    if not screening_complete:
        details["screening_valid"] = False
        block_reasons.append(
            f"Complete all {len(required_keys)} health screening questions ({answered_count}/{len(required_keys)} answered)."
        )

    # 6. Explicit consent check
    if not consent_given:
        block_reasons.append("Confirm your consent for health screening and emergency donor alerts.")

    # Determine final verdict
    if has_permanent_deferral:
        details["status"] = "PERMANENT_DEFERRAL"
        details["eligible"] = False
        details["eligible_from"] = None
        first_msg = reasons[0]["message"] if reasons else "Permanent deferral"
        msg = f"Donor is not eligible: {first_msg}"
        details["message"] = msg
        return False, msg, details

    if reasons:
        details["status"] = "TEMPORARY_DEFERRAL"
        details["eligible"] = False
        if max_deferral_date:
            details["eligible_from"] = max_deferral_date.isoformat()
            details["eligible_date"] = max_deferral_date.isoformat()
        first_msg = reasons[0]["message"]
        msg = f"Temporary deferral: {first_msg}"
        details["message"] = msg
        return False, msg, details

    if not screening_complete:
        details["status"] = "NOT_SCREENED"
        details["eligible"] = False
        msg = f"Preliminary health screening incomplete ({answered_count}/{len(required_keys)} questions answered)."
        details["message"] = msg
        return False, msg, details

    # All medical/screening/cooldown/age/weight checks cleared
    details["status"] = "ELIGIBLE"
    details["eligible"] = True
    details["can_enable_availability"] = consent_given
    if not consent_given:
        msg = "Preliminary screening cleared, but consent confirmation is required to enable Emergency Availability."
    else:
        msg = "Preliminary pre-screening cleared (not final medical clearance)."
    details["message"] = msg
    return True, msg, details


def evaluate_donor_availability(donor: Optional[Dict[str, Any]]) -> Tuple[bool, List[str], Dict[str, Any]]:
    """
    Single source of truth for whether a donor may turn ON Emergency Availability.
    Enforces profile existence, age, weight, cooldown, complete screening, and consent.
    """
    if not donor:
        reason = "Donor profile not configured yet. Complete your donor profile before enabling availability."
        return False, [reason], {
            "cooldown_complete": True,
            "days_remaining": 0,
            "age_valid": False,
            "weight_valid": False,
            "screening_valid": False,
            "screening_complete": False,
            "answered_count": 0,
            "required_count": len(get_required_screening_keys()),
            "unanswered_keys": get_required_screening_keys(),
            "consent_given": False,
            "eligible": False,
            "status": "NOT_SCREENED",
            "message": reason,
            "reasons": [],
            "answers": {},
            "eligible_from": None,
            "can_enable_availability": False,
            "availability_block_reasons": [reason],
            "preliminary_disclaimer": PRELIMINARY_DISCLAIMER,
        }

    profile_blockers: List[str] = []
    if not str(donor.get("blood_group") or "").strip():
        profile_blockers.append("Blood group is required in your donor profile.")
    if not str(donor.get("city") or "").strip():
        profile_blockers.append("City/location is required in your donor profile.")

    weight_raw = donor.get("weight_kg")
    weight_val: Optional[float] = None
    if weight_raw is not None and str(weight_raw).strip():
        try:
            weight_val = float(weight_raw)
        except (ValueError, TypeError):
            weight_val = None

    _, _, eligibility = check_eligibility(
        birth_date=donor.get("date_of_birth"),
        weight_kg=weight_val,
        last_donation=donor.get("last_donation_date"),
        gender=donor.get("gender"),
        medical_notes=donor.get("medical_notes"),
    )

    block_reasons = profile_blockers + list(eligibility.get("availability_block_reasons") or [])
    # Deduplicate while preserving order
    seen = set()
    unique_reasons: List[str] = []
    for r in block_reasons:
        if r and r not in seen:
            seen.add(r)
            unique_reasons.append(r)

    can_enable = len(unique_reasons) == 0 and bool(eligibility.get("eligible")) and bool(eligibility.get("consent_given"))
    eligibility["can_enable_availability"] = can_enable
    eligibility["availability_block_reasons"] = unique_reasons
    return can_enable, unique_reasons, eligibility

