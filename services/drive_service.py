"""
services/drive_service.py
Drive-matching logic moved out of niyukti_drive_management/main.py.
No FastAPI / no Mongo connection in here: it only receives collections from app.py.
"""
import re
from datetime import datetime, timezone

from bson import ObjectId

# One list used by BOTH the student form and the create-drive form.
# (code stored in MongoDB, label shown to the user)
BRANCHES = [
    ("CSE", "Computer Science Engineering"),
    ("CSE-AIML", "CSE - AI & ML"),
    ("CSE-DS", "CSE - Data Science"),
    ("IT", "Information Technology"),
    ("ECE", "Electronics & Communication"),
    ("EE", "Electrical Engineering"),
    ("ME", "Mechanical Engineering"),
    ("CE", "Civil Engineering"),
    ("Other", "Other"),
]

# cleaned text -> canonical code. Specific entries are checked first.
_ALIASES = {
    "cse aiml": "CSE-AIML", "cse ai ml": "CSE-AIML", "cse ai and ml": "CSE-AIML",
    "cse data science": "CSE-DS", "cse ds": "CSE-DS",
    "cse": "CSE", "cs": "CSE", "computer science": "CSE",
    "computer science engineering": "CSE",
    "computer science and engineering": "CSE",
    "it": "IT", "information technology": "IT",
    "ece": "ECE", "electronics and communication": "ECE",
    "electronics and communication engineering": "ECE",
    "ee": "EE", "eee": "EE", "electrical engineering": "EE",
    "electrical and electronics engineering": "EE",
    "me": "ME", "mechanical engineering": "ME",
    "ce": "CE", "civil engineering": "CE",
    "other": "OTHER",
}


def normalize_branch(value):
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    cleaned = " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())

    if cleaned in _ALIASES:
        return _ALIASES[cleaned]

    # branch mentioned inside a longer degree title
    if "computer science" in cleaned and "engineering" in cleaned:
        return "CSE"
    if "information technology" in cleaned:
        return "IT"
    if "electronics" in cleaned and "communication" in cleaned:
        return "ECE"
    return cleaned.upper()


def get_education_entries(resume):
    education = resume.get("education", [])
    if isinstance(education, dict):
        return [education]
    if isinstance(education, list):
        return [item for item in education if isinstance(item, dict)]
    return []


def extract_branch(resume):
    # 1. top-level branch (saved from the student registration form)
    if resume.get("branch"):
        return normalize_branch(resume["branch"])

    entries = get_education_entries(resume)

    # 2. explicit branch-like fields (field_of_study is the resume parser's field)
    for edu in entries:
        for key in ("branch", "department", "major", "specialization", "field_of_study"):
            if edu.get(key):
                return normalize_branch(edu[key])

    # 3. infer from degree title
    for edu in entries:
        if edu.get("degree"):
            found = normalize_branch(edu["degree"])
            if found in {"CSE", "IT", "ECE", "EE", "ME", "CE"}:
                return found
    return None


def convert_to_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        match = re.search(r"\d+(?:\.\d+)?", str(value))
        if match:
            try:
                return float(match.group())
            except ValueError:
                return None
    return None


def _valid_cgpa(value):
    # a percentage like "85%" would parse as 85, so reject anything outside 0-10
    return value if value is not None and 0 <= value <= 10 else None


def extract_cgpa(resume):
    cgpa = _valid_cgpa(convert_to_float(resume.get("cgpa")))
    if cgpa is not None:
        return cgpa
    for edu in get_education_entries(resume):
        # grade_or_gpa is the resume parser's field name
        cgpa = _valid_cgpa(convert_to_float(edu.get("cgpa") or edu.get("grade_or_gpa")))
        if cgpa is not None:
            return cgpa
    return None


def make_mongo_safe(value):
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, dict):
        return {k: make_mongo_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [make_mongo_safe(v) for v in value]
    return value


def candidate_name(resume):
    return resume.get("name") or (resume.get("profile") or {}).get("full_name") or "Name unavailable"


def student_row(resume):
    """The dict shape the frontend tables expect (student.id, .name, ...)."""
    return {
        "id": str(resume["_id"]),
        "name": candidate_name(resume),
        "enrollment": resume.get("enrollment") or "-",
        "branch": extract_branch(resume) or "-",
        "cgpa": extract_cgpa(resume) if extract_cgpa(resume) is not None else "-",
    }


def match_candidates(resumes_collection, branches, min_cgpa):
    """Returns the student rows whose branch is in `branches` and cgpa >= min_cgpa."""
    wanted = {normalize_branch(b) for b in branches}
    matched = []
    for resume in resumes_collection.find({}):
        branch, cgpa = extract_branch(resume), extract_cgpa(resume)
        if branch is None or cgpa is None:
            continue
        if branch in wanted and cgpa >= min_cgpa:
            matched.append(student_row(resume))
    return matched


def save_drive(drives_collection, drive_name, branches, min_cgpa, matched):
    doc = {
        "drive_name": drive_name,
        "filters": {"branches": sorted({normalize_branch(b) for b in branches}),
                    "min_cgpa": min_cgpa},
        "total_candidates": len(matched),
        "matched_candidates": matched,   # snapshot at creation time
        "created_at": datetime.now(timezone.utc),
    }
    return str(drives_collection.insert_one(doc).inserted_id)