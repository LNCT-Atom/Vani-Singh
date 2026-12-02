import os
from functools import lru_cache

from dotenv import load_dotenv
load_dotenv()          # must run before anything reads MONGO*/API key env vars

from bson import ObjectId
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pymongo.errors import PyMongoError

from src.database import get_mongodb_client
from services.drive_service import (
    BRANCHES, make_mongo_safe, match_candidates, normalize_branch,
    save_drive, student_row,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VALID_BRANCH_CODES = {code for code, _ in BRANCHES}

app = FastAPI(title="Niyukti Placement Portal")
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


# ---------- helpers ----------
def _resumes():
    return get_mongodb_client().collection


def _drives():
    return get_mongodb_client().db[os.getenv("DRIVES_COLLECTION", "drives")]


@lru_cache(maxsize=1)
def get_orchestrator():
    # imported lazily so a missing parser dependency doesn't stop the whole site starting
    from src.orchestrator import ResumeParserOrchestrator
    return ResumeParserOrchestrator()


# ---------- 1. landing ----------
@app.get("/")
def home(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={})


# ---------- 2. student registration ----------
@app.get("/student")
def student_portal(request: Request):
    return templates.TemplateResponse(request=request, name="student.html",
                                      context={"branches": BRANCHES})


# ---------- 3. student resume upload ----------
@app.get("/student/upload")
def student_upload(request: Request):
    if not request.query_params:                    # opened directly, no registration data
        return RedirectResponse("/student", status_code=303)
    return templates.TemplateResponse(request=request, name="student_upload.html",
                                      context={"form": dict(request.query_params)})


@app.post("/student/upload")        # plain def: parsing is blocking work
def student_upload_post(
    request: Request,
    resume: UploadFile = File(...),
    name: str = Form(...), enrollment: str = Form(...), branch: str = Form(...),
    college: str = Form(...), course: str = Form(...), cgpa: float = Form(...),
):
    form = {"name": name, "enrollment": enrollment, "branch": branch,
            "college": college, "course": course, "cgpa": cgpa}

    def page(error=None, message=None, status=200):
        return templates.TemplateResponse(
            request=request, name="student_upload.html",
            context={"form": {} if message else form, "error": error, "message": message},
            status_code=status)

    if branch not in VALID_BRANCH_CODES:
        return page("Invalid branch selected.", status=400)
    if not 0 <= cgpa <= 10:
        return page("CGPA must be between 0 and 10.", status=400)

    file_bytes = resume.file.read()
    if not file_bytes:
        return page("The uploaded file is empty.", status=400)

    try:
        parsed = get_orchestrator().process_file(file_bytes, resume.filename, use_ai=False)
    except ValueError as e:                         # .doc, unsupported type, no readable text
        return page(str(e), status=400)
    except Exception as e:
        return page(f"Could not parse this resume: {e}", status=500)

    try:
        db = get_mongodb_client()
        result = db.upload_resume(parsed)
        # schema validation strips unknown fields, so add the form data afterwards
        db.collection.update_one(
            {"_id": ObjectId(result["document_id"])},
            {"$set": {"name": name.strip(), "enrollment": enrollment.strip(),
                      "branch": normalize_branch(branch), "college": college.strip(),
                      "course": course.strip(), "cgpa": cgpa}},
        )
    except (PyMongoError, ValueError) as e:
        return page(f"Database error: {e}", status=500)

    return page(message="Resume uploaded successfully.")


# ---------- 4. T&P dashboard ----------
@app.get("/tp")
def tp_dashboard(request: Request):
    return templates.TemplateResponse(request=request, name="tp_dashboard.html", context={})


# ---------- 5. resume list ----------
@app.get("/tp/resumes")
def resume_parser(request: Request):
    try:
        students = [student_row(d) for d in _resumes().find().sort("_id", -1).limit(200)]
    except (PyMongoError, ValueError) as e:
        raise HTTPException(status_code=500, detail=f"Database error: {e}")
    return templates.TemplateResponse(request=request, name="resume_parser.html",
                                      context={"students": students})


# ---------- 6. JD parser ----------
@app.get("/tp/jd-parser")
def jd_parser(request: Request):
    return templates.TemplateResponse(request=request, name="jd_parser.html", context={})


@app.post("/tp/jd-parser")
def jd_parser_post(request: Request, jd_file: UploadFile = File(...)):
    def page(error=None, message=None, jd=None, status=200):
        return templates.TemplateResponse(
            request=request, name="jd_parser.html",
            context={"error": error, "message": message, "jd": jd}, status_code=status)

    if not (jd_file.filename or "").lower().endswith(".pdf"):
        return page("Only PDF files are supported for job descriptions.", status=400)
    file_bytes = jd_file.file.read()
    if not file_bytes:
        return page("The uploaded file is empty.", status=400)

    try:
        from backend.app.pdf_extractor import extract_text_from_pdf
        from backend.app.jd_parser import parse_jd_with_llm
        from backend.app.database import jd_collection
    except ImportError as e:
        return page(f"JD parser dependency missing: {e}", status=500)

    try:
        text = extract_text_from_pdf(file_bytes)
    except RuntimeError as e:                       # Tesseract not installed
        return page(str(e), status=503)
    except ValueError as e:
        return page(str(e), status=400)
    except Exception as e:
        return page(f"PDF extraction error: {e}", status=500)

    try:
        jd_dict = parse_jd_with_llm(text).model_dump()
    except Exception as e:
        return page(f"LLM failure: {e}", status=500)

    company = (jd_dict.get("company") or {}).get("name") or ""
    if company.startswith("ERROR:"):                # parser's multi-role signal
        return page(company, status=400)

    try:
        jd_collection.insert_one(jd_dict.copy())    # insert_one adds _id to the dict it is given
        message = "JD parsed and saved."
    except Exception as e:
        message = f"JD parsed, but saving to MongoDB failed: {e}"
    return page(message=message, jd=jd_dict)


# ---------- 7. create drive ----------
@app.get("/tp/create-drive")
def create_drive_page(request: Request):
    return templates.TemplateResponse(request=request, name="create_drive.html",
                                      context={"students": None, "branches": BRANCHES})


@app.post("/tp/create-drive")
def create_drive(request: Request, drive_name: str = Form(...),
                 branches: list[str] = Form(default=[]), min_cgpa: float = Form(...)):
    error, students = None, None
    if not drive_name.strip():
        error = "Drive name is required."
    elif not branches:
        error = "Select at least one branch."
    elif not 0 <= min_cgpa <= 10:
        error = "CGPA must be between 0 and 10."
    else:
        try:
            students = match_candidates(_resumes(), branches, min_cgpa)
            save_drive(_drives(), drive_name.strip(), branches, min_cgpa, students)
        except (PyMongoError, ValueError) as e:
            error, students = f"Database error: {e}", None
    return templates.TemplateResponse(
        request=request, name="create_drive.html",
        context={"students": students, "branches": BRANCHES, "error": error},
        status_code=400 if error else 200)


# ---------- 8. view one resume as JSON ----------
@app.get("/tp/view-json/{student_id}")
def view_json(request: Request, student_id: str):
    doc = get_mongodb_client().get_resume(student_id)     # None if missing / invalid id
    if doc is None:
        raise HTTPException(status_code=404, detail="Resume not found")
    return templates.TemplateResponse(
        request=request, name="view_json.html",
        context={"student_id": student_id, "resume_json": make_mongo_safe(doc)})


# ---------- health ----------
@app.get("/health")
def health():
    return {"mongo": "ok" if get_mongodb_client().ping() else "failed"}