from pathlib import Path
from contextlib import asynccontextmanager
from datetime import date
from io import BytesIO
import re
from typing import TypeGuard
from zipfile import BadZipFile, ZipFile
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from starlette.middleware.sessions import SessionMiddleware

from .auth import current_user, csrf_token, hash_password, require_role, verify_csrf, verify_password
from .config import settings
from .database import Base, engine, get_db
from .invitations import token_digest, utc_now
from .matching import match_student_project
from .models import Application, Invitation, Project, StartupProfile, StudentProfile, StudentResume, University, User

UNIVERSITIES = ("Universiteti i Tiranes", "Universiteti i Durresit")
RESUME_MAX_BYTES = 5 * 1024 * 1024
DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.environment != "production":
        Base.metadata.create_all(bind=engine, tables=[
            table for table in Base.metadata.sorted_tables if table.name not in {"invitations", "student_resumes"}
        ])
    yield


app = FastAPI(title="Albania AI Startup Bridge", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret_key, https_only=settings.environment == "production", same_site="lax")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


def render(request, name, **context):
    context["current"] = current_user(request)
    context["csrf_token"] = csrf_token(request)
    context["university_options"] = UNIVERSITIES
    return templates.TemplateResponse(request=request, name=name, context=context)


def reject_csrf(request: Request, token: str):
    if not verify_csrf(request, token):
        response = render(request, "error.html", message="Your form expired. Refresh the page and try again.")
        response.status_code = 403
        return response
    return None


def student_details(first_name: str, last_name: str, date_of_birth: str, university: str, field_of_study: str):
    first_name, last_name, university, field_of_study = (
        value.strip() for value in (first_name, last_name, university, field_of_study)
    )
    date_of_birth = date_of_birth.strip()
    if not all((first_name, last_name, university, field_of_study, date_of_birth)):
        raise ValueError("Please complete all required student details.")
    if university not in UNIVERSITIES:
        raise ValueError("Please choose one of the listed universities.")
    if len(first_name) > 80 or len(last_name) > 80 or len(first_name) + len(last_name) + 1 > 160 or len(university) > 200 or len(field_of_study) > 160:
        raise ValueError("One of the student details is too long.")
    try:
        birth_date = date.fromisoformat(date_of_birth)
    except ValueError as exc:
        raise ValueError("Enter a valid date of birth.") from exc
    if birth_date > date.today():
        raise ValueError("Date of birth cannot be in the future.")
    return {
        "first_name": first_name,
        "last_name": last_name,
        "full_name": f"{first_name} {last_name}",
        "date_of_birth": birth_date,
        "university": university,
        "field_of_study": field_of_study,
    }


def save_student_details(db: Session, profile: StudentProfile, details: dict):
    university_name = details["university"]
    university = db.scalar(select(University).where(func.lower(University.name) == university_name.lower()))
    if not university:
        university = University(name=university_name, city="")
        db.add(university)
    profile.university = university
    for key in ("first_name", "last_name", "full_name", "date_of_birth", "field_of_study"):
        setattr(profile, key, details[key])


def student_profile_complete(profile: StudentProfile | None) -> TypeGuard[StudentProfile]:
    return bool(profile and profile.first_name and profile.last_name and profile.date_of_birth and profile.university_id and profile.field_of_study.strip())


def read_resume(upload: UploadFile | None) -> tuple[bytes, str] | None:
    if not upload or not upload.filename:
        return None
    content = upload.file.read(RESUME_MAX_BYTES + 1)
    if len(content) > RESUME_MAX_BYTES:
        raise ValueError("The resume must be 5 MB or smaller. Please select it again.")
    filename = upload.filename.lower()
    if filename.endswith(".pdf") and content.startswith(b"%PDF-"):
        return content, "application/pdf"
    if filename.endswith(".docx"):
        try:
            with ZipFile(BytesIO(content)) as archive:
                names = set(archive.namelist())
                if {"[Content_Types].xml", "word/document.xml"} <= names and not any(name.lower().endswith("vbaproject.bin") for name in names):
                    return content, DOCX_MEDIA_TYPE
        except BadZipFile:
            pass
    raise ValueError("Select a valid PDF or DOCX resume. Please select it again.")


def resume_response(resume: StudentResume) -> Response:
    extension = "pdf" if resume.media_type == "application/pdf" else "docx"
    return Response(
        content=resume.content,
        media_type=resume.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="resume.{extension}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return {"status": "ok", "database": "ok"}


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    projects = db.scalars(select(Project).where(Project.status == "active").order_by(Project.created_at.desc()).limit(3)).all()
    return render(request, "index.html", projects=projects)


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    return render(request, "register.html")


@app.post("/register")
def register(request: Request, csrf: str = Form(...), email: str = Form(...), password: str = Form(...), role: str = Form(...), first_name: str = Form(""), last_name: str = Form(""), date_of_birth: str = Form(""), university: str = Form(""), field_of_study: str = Form(""), discovery_enabled: bool = Form(False), resume: UploadFile | None = File(None), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    form = dict(email=email, role=role, first_name=first_name, last_name=last_name, date_of_birth=date_of_birth, university=university, field_of_study=field_of_study, discovery_enabled=discovery_enabled)
    if role not in {"student", "startup"} or len(password) < 8:
        return render(request, "register.html", form=form, error="Choose a valid role and a password of at least 8 characters.")
    email = email.lower().strip()
    if len(email) > 255 or not re.fullmatch(r"[^\s@,]+@[^\s@,]+\.[^\s@,]+", email):
        return render(request, "register.html", form=form, error="Enter a valid email address.")
    if db.scalar(select(User).where(User.email == email)):
        return render(request, "register.html", form=form, error="An account with that email already exists.")
    if role == "student":
        try:
            details = student_details(first_name, last_name, date_of_birth, university, field_of_study)
            resume_data = read_resume(resume)
        except ValueError as exc:
            return render(request, "register.html", form=form, error=str(exc))
    user = User(email=email, password_hash=hash_password(password), role=role)
    db.add(user)
    if role == "student":
        profile = StudentProfile(user=user, discovery_enabled=discovery_enabled)
        save_student_details(db, profile, details)
        db.add(profile)
        if resume_data:
            db.add(StudentResume(student=profile, content=resume_data[0], media_type=resume_data[1]))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return render(request, "register.html", form=form, error="Could not save your account because of a conflicting record. Please try again.")
    db.refresh(user)
    request.session["user"] = {"id": user.id, "email": user.email, "role": user.role}
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, invited: bool = False):
    return render(request, "login.html", invited=invited)


@app.post("/login")
def login(request: Request, csrf: str = Form(...), email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user = db.scalar(select(User).where(User.email == email.lower().strip()))
    if not user or not verify_password(password, user.password_hash):
        return render(request, "login.html", error="Email or password is incorrect.")
    request.session["user"] = {"id": user.id, "email": user.email, "role": user.role}
    return RedirectResponse("/dashboard", status_code=303)


def invitation_response(request: Request, token: str, db: Session, error: str | None = None):
    invitation = db.scalar(select(Invitation).where(
        Invitation.token_hash == token_digest(token), Invitation.expires_at > utc_now()
    ))
    response = render(request, "set_password.html", valid=bool(invitation), token=token, error=error)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/set-password", response_class=HTMLResponse)
def set_password_page(request: Request):
    response = render(request, "set_password.html", valid=True, token="")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.post("/set-password")
def set_password(request: Request, token: str = Form(...), csrf: str = Form(...), password: str = Form(...), confirm_password: str = Form(...), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    invitation = db.scalar(select(Invitation).where(
        Invitation.token_hash == token_digest(token), Invitation.expires_at > utc_now()
    ))
    if not invitation:
        return invitation_response(request, token, db)
    user = db.get(User, invitation.user_id)
    minimum = 12 if user.role == "admin" else 8
    if len(password) < minimum or password != confirm_password:
        return invitation_response(request, token, db, f"Passwords must match and be at least {minimum} characters.")
    new_password_hash = hash_password(password)
    consumed = db.execute(delete(Invitation).where(
        Invitation.token_hash == token_digest(token), Invitation.expires_at > utc_now()
    ).returning(Invitation.user_id)).scalar_one_or_none()
    if consumed is None:
        db.rollback()
        return invitation_response(request, token, db)
    user.password_hash = new_password_hash
    db.commit()
    return RedirectResponse("/login?invited=1", status_code=303)


@app.post("/logout")
def logout(request: Request, csrf: str = Form(...)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)):
    user = current_user(request)
    if not user: return RedirectResponse("/login", status_code=303)
    if user["role"] == "student": return RedirectResponse("/student/dashboard", status_code=303)
    if user["role"] == "startup": return RedirectResponse("/startup/dashboard", status_code=303)
    return RedirectResponse("/admin", status_code=303)


@app.get("/projects", response_class=HTMLResponse)
def projects(request: Request, db: Session = Depends(get_db)):
    return render(request, "projects.html", projects=db.scalars(select(Project).where(Project.status == "active").order_by(Project.created_at.desc())).all())


@app.get("/projects/{project_id}", response_class=HTMLResponse)
def project_detail(request: Request, project_id: int, db: Session = Depends(get_db)):
    project = db.scalar(select(Project).options(joinedload(Project.startup)).where(Project.id == project_id))
    if not project: return render(request, "error.html", message="Project not found.")
    return render(request, "project_detail.html", project=project)


@app.get("/student/dashboard", response_class=HTMLResponse)
def student_dashboard(request: Request, db: Session = Depends(get_db)):
    user, redirect = require_role(request, "student")
    if redirect: return redirect
    profile = db.scalar(select(StudentProfile).options(joinedload(StudentProfile.university)).where(StudentProfile.user_id == user["id"]))
    if not student_profile_complete(profile):
        return RedirectResponse("/student/profile", status_code=303)
    projects = db.scalars(select(Project).where(Project.status == "active")).all()
    recommendations = sorted([(project, match_student_project(profile, project)) for project in projects], key=lambda item: item[1]["score"], reverse=True) if profile else []
    applications = db.scalars(select(Application).options(joinedload(Application.project)).where(Application.student_id == profile.id)).all() if profile else []
    return render(request, "student_dashboard.html", profile=profile, recommendations=recommendations[:5], applications=applications)


@app.get("/student/profile", response_class=HTMLResponse)
def student_profile_page(request: Request, db: Session = Depends(get_db)):
    user, redirect = require_role(request, "student")
    if redirect: return redirect
    profile = db.scalar(select(StudentProfile).options(joinedload(StudentProfile.university)).where(StudentProfile.user_id == user["id"]))
    has_resume = bool(profile and db.get(StudentResume, profile.id))
    return render(request, "student_profile.html", profile=profile, complete=student_profile_complete(profile), has_resume=has_resume)


@app.post("/student/profile")
def student_profile(request: Request, csrf: str = Form(...), first_name: str = Form(""), last_name: str = Form(""), date_of_birth: str = Form(""), university: str = Form(""), field_of_study: str = Form(""), academic_year: str = Form(""), skills: str = Form(""), interests: str = Form(""), bio: str = Form(""), availability: str = Form(""), discovery_enabled: bool = Form(False), resume: UploadFile | None = File(None), remove_resume: bool = Form(False), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user, redirect = require_role(request, "student")
    if redirect: return redirect
    profile = db.scalar(select(StudentProfile).options(joinedload(StudentProfile.university)).where(StudentProfile.user_id == user["id"]))
    existing_resume = db.get(StudentResume, profile.id) if profile else None
    form = dict(first_name=first_name, last_name=last_name, date_of_birth=date_of_birth, university=university, field_of_study=field_of_study, academic_year=academic_year, skills=skills, interests=interests, bio=bio, availability=availability, discovery_enabled=discovery_enabled)
    try:
        details = student_details(first_name, last_name, date_of_birth, university, field_of_study)
        resume_data = read_resume(resume)
        if resume_data and remove_resume:
            raise ValueError("Choose either a new resume or remove the current resume, not both.")
    except ValueError as exc:
        return render(request, "student_profile.html", profile=profile, complete=student_profile_complete(profile), has_resume=bool(existing_resume), form=form, error=str(exc))
    if not profile:
        profile = StudentProfile(user_id=user["id"])
        db.add(profile)
    save_student_details(db, profile, details)
    profile.academic_year = academic_year
    profile.skills = [x.strip() for x in skills.split(",") if x.strip()]
    profile.interests = [x.strip() for x in interests.split(",") if x.strip()]
    profile.bio = bio
    profile.availability = availability
    profile.discovery_enabled = discovery_enabled
    if remove_resume and existing_resume:
        db.delete(existing_resume)
    elif resume_data:
        if existing_resume:
            existing_resume.content, existing_resume.media_type = resume_data
        else:
            db.add(StudentResume(student=profile, content=resume_data[0], media_type=resume_data[1]))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return render(request, "student_profile.html", profile=profile, complete=student_profile_complete(profile), has_resume=bool(existing_resume), form=form, error="Could not save your profile because of a conflicting record. Please try again.")
    return RedirectResponse("/student/dashboard", status_code=303)


@app.get("/student/resume")
def student_resume(request: Request, db: Session = Depends(get_db)):
    user, redirect = require_role(request, "student")
    if redirect: return redirect
    resume = db.scalar(select(StudentResume).join(StudentProfile).where(StudentProfile.user_id == user["id"]))
    if not resume: raise HTTPException(status_code=404, detail="Resume not found")
    return resume_response(resume)


@app.get("/startup/applications/{application_id}/resume")
def application_resume(request: Request, application_id: int, db: Session = Depends(get_db)):
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    resume = db.scalar(
        select(StudentResume)
        .join(Application, Application.student_id == StudentResume.student_id)
        .join(Project, Project.id == Application.project_id)
        .join(StartupProfile, StartupProfile.id == Project.startup_id)
        .where(Application.id == application_id, StartupProfile.user_id == user["id"])
    )
    if not resume: raise HTTPException(status_code=404, detail="Resume not found")
    return resume_response(resume)


@app.post("/projects/{project_id}/apply")
def apply(request: Request, project_id: int, csrf: str = Form(...), message: str = Form(...), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user, redirect = require_role(request, "student")
    if redirect: return redirect
    student = db.scalar(select(StudentProfile).where(StudentProfile.user_id == user["id"]))
    if not student_profile_complete(student):
        return RedirectResponse("/student/profile", status_code=303)
    project = db.get(Project, project_id)
    if not project or project.status != "active": return RedirectResponse("/projects", status_code=303)
    if db.scalar(select(Application).where(Application.student_id == student.id, Application.project_id == project_id)):
        return render(request, "project_detail.html", project=project, error="You have already applied to this project.")
    db.add(Application(student_id=student.id, project_id=project_id, message=message)); db.commit()
    return RedirectResponse("/student/dashboard", status_code=303)


@app.get("/startup/dashboard", response_class=HTMLResponse)
def startup_dashboard(request: Request, db: Session = Depends(get_db)):
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    profile = db.scalar(select(StartupProfile).where(StartupProfile.user_id == user["id"]))
    projects = db.scalars(select(Project).where(Project.startup_id == profile.id).order_by(Project.created_at.desc())).all() if profile else []
    applications = db.scalars(select(Application).options(joinedload(Application.student), joinedload(Application.project)).join(Project).where(Project.startup_id == profile.id)).all() if profile else []
    student_ids = [application.student_id for application in applications]
    resume_student_ids = set(db.scalars(select(StudentResume.student_id).where(StudentResume.student_id.in_(student_ids)))) if student_ids else set()
    students = db.scalars(select(StudentProfile).where(StudentProfile.discovery_enabled.is_(True))).all()
    recommendations = sorted([(project, student, match_student_project(student, project)) for project in projects for student in students], key=lambda item: item[2]["score"], reverse=True)[:8]
    return render(request, "startup_dashboard.html", profile=profile, projects=projects, applications=applications, recommendations=recommendations, resume_student_ids=resume_student_ids)


@app.get("/startup/profile", response_class=HTMLResponse)
def startup_profile_page(request: Request, db: Session = Depends(get_db)):
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    return render(request, "startup_profile.html", profile=db.scalar(select(StartupProfile).where(StartupProfile.user_id == user["id"])))


@app.post("/startup/profile")
def startup_profile(request: Request, csrf: str = Form(...), company_name: str = Form(...), description: str = Form(""), website: str = Form(""), location: str = Form(""), industry: str = Form(""), innovation_zone: str = Form(""), contact_name: str = Form(""), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    profile = db.scalar(select(StartupProfile).where(StartupProfile.user_id == user["id"]))
    values = locals(); fields = "company_name description website location industry innovation_zone contact_name".split()
    if profile: [setattr(profile, key, values[key]) for key in fields]
    else: db.add(StartupProfile(user_id=user["id"], **{key: values[key] for key in fields}))
    db.commit(); return RedirectResponse("/startup/dashboard", status_code=303)


@app.get("/startup/projects/new", response_class=HTMLResponse)
def new_project_page(request: Request):
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    return render(request, "project_form.html")


@app.post("/startup/projects/new")
def new_project(request: Request, csrf: str = Form(...), title: str = Form(...), description: str = Form(...), required_skills: str = Form(""), preferred_fields: str = Form(""), project_duration: str = Form(""), location_type: str = Form("Remote"), compensation_type: str = Form("Unpaid / learning"), expected_deliverables: str = Form(""), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    profile = db.scalar(select(StartupProfile).where(StartupProfile.user_id == user["id"]))
    if not profile: return RedirectResponse("/startup/profile", status_code=303)
    db.add(Project(startup_id=profile.id, title=title, description=description, required_skills=[x.strip() for x in required_skills.split(",") if x.strip()], preferred_fields=[x.strip() for x in preferred_fields.split(",") if x.strip()], project_duration=project_duration, location_type=location_type, compensation_type=compensation_type, expected_deliverables=expected_deliverables)); db.commit()
    return RedirectResponse("/startup/dashboard", status_code=303)


@app.get("/startup/projects/{project_id}/edit", response_class=HTMLResponse)
def edit_project_page(request: Request, project_id: int, db: Session = Depends(get_db)):
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    profile = db.scalar(select(StartupProfile).where(StartupProfile.user_id == user["id"]))
    project = db.scalar(select(Project).where(Project.id == project_id, Project.startup_id == profile.id if profile else False))
    if not project: return render(request, "error.html", message="Project not found.")
    return render(request, "project_form.html", project=project)


@app.post("/startup/projects/{project_id}/edit")
def edit_project(request: Request, project_id: int, csrf: str = Form(...), title: str = Form(...), description: str = Form(...), required_skills: str = Form(""), preferred_fields: str = Form(""), project_duration: str = Form(""), location_type: str = Form("Remote"), compensation_type: str = Form("Unpaid / learning"), expected_deliverables: str = Form(""), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    profile = db.scalar(select(StartupProfile).where(StartupProfile.user_id == user["id"]))
    project = db.scalar(select(Project).where(Project.id == project_id, Project.startup_id == profile.id if profile else False))
    if not project: return RedirectResponse("/startup/dashboard", status_code=303)
    project.title = title; project.description = description; project.required_skills = [x.strip() for x in required_skills.split(",") if x.strip()]
    project.preferred_fields = [x.strip() for x in preferred_fields.split(",") if x.strip()]; project.project_duration = project_duration
    project.location_type = location_type; project.compensation_type = compensation_type; project.expected_deliverables = expected_deliverables
    db.commit(); return RedirectResponse("/startup/dashboard", status_code=303)


@app.post("/startup/projects/{project_id}/status")
def update_project_status(request: Request, project_id: int, csrf: str = Form(...), status: str = Form(...), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    profile = db.scalar(select(StartupProfile).where(StartupProfile.user_id == user["id"]))
    project = db.scalar(select(Project).where(Project.id == project_id, Project.startup_id == profile.id if profile else False))
    if project and status in {"active", "closed"}: project.status = status; db.commit()
    return RedirectResponse("/startup/dashboard", status_code=303)


@app.post("/startup/applications/{application_id}")
def update_application(request: Request, application_id: int, csrf: str = Form(...), status: str = Form(...), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user, redirect = require_role(request, "startup")
    if redirect: return redirect
    application = db.scalar(select(Application).options(joinedload(Application.project)).where(Application.id == application_id))
    profile = db.scalar(select(StartupProfile).where(StartupProfile.user_id == user["id"]))
    if application and profile and application.project.startup_id == profile.id and status in {"submitted", "shortlisted", "accepted", "rejected"}:
        application.status = status; db.commit()
    return RedirectResponse("/startup/dashboard", status_code=303)


@app.post("/admin/projects/{project_id}/deactivate")
def deactivate_project(request: Request, project_id: int, csrf: str = Form(...), db: Session = Depends(get_db)):
    invalid_csrf = reject_csrf(request, csrf)
    if invalid_csrf: return invalid_csrf
    user, redirect = require_role(request, "admin")
    if redirect: return redirect
    project = db.get(Project, project_id)
    if project: project.status = "deactivated"; db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request, db: Session = Depends(get_db)):
    user, redirect = require_role(request, "admin")
    if redirect: return redirect
    stats = {"students": db.scalar(select(func.count(User.id)).where(User.role == "student")), "startups": db.scalar(select(func.count(User.id)).where(User.role == "startup")), "active_projects": db.scalar(select(func.count(Project.id)).where(Project.status == "active")), "applications": db.scalar(select(func.count(Application.id))), "closed_projects": db.scalar(select(func.count(Project.id)).where(Project.status == "closed"))}
    projects = db.scalars(select(Project).order_by(Project.created_at.desc()).limit(20)).all()
    return render(request, "admin_dashboard.html", stats=stats, projects=projects)
