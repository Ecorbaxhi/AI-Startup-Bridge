import os
import re
from datetime import date, timedelta
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url

test_database_url = os.getenv("TEST_DATABASE_URL", "sqlite:///./test_bridge.db")
if test_database_url.startswith(("postgres://", "postgresql://", "postgresql+")):
    if make_url(test_database_url).database != "albania_bridge_test":
        raise RuntimeError("PostgreSQL tests may only use the albania_bridge_test database")
os.environ["DATABASE_URL"] = test_database_url
os.environ["SESSION_SECRET_KEY"] = "test-secret"
os.environ["ENVIRONMENT"] = "test"

from fastapi.testclient import TestClient
from app.database import Base, SessionLocal, engine
from app.main import app
from app.matching import match_student_project
from app.auth import hash_password
from app.invitations import new_invitation, send_invitation, token_digest, utc_now
from app.models import Application, Invitation, Project, StartupProfile, StudentProfile, StudentResume, University, User
from scripts.invite_accounts import invite_accounts, read_accounts


def csrf(client, path):
    page = client.get(path)
    match = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert match, f"No CSRF token on {path}"
    return match.group(1)


def student_data(**overrides):
    data = {
        "first_name": "Demo", "last_name": "Student", "date_of_birth": "2000-01-01",
        "university": "Universiteti i Tiranes", "field_of_study": "Computer Science",
    }
    data.update(overrides)
    return data


def register_student(client, email, **overrides):
    data = student_data(**overrides)
    data.update(csrf=csrf(client, "/register"), email=email, password="password123", role="student")
    return client.post("/register", data=data, follow_redirects=False)


def setup_function():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    db = SessionLocal()
    db.add(University(name="Universiteti i Tiranes", city="Tirana"))
    db.commit()
    db.close()


def test_health_registration_and_csrf():
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok", "database": "ok"}
        assert client.post("/register", data={"email": "bad@test.local", "password": "password123", "role": "student"}, follow_redirects=False).status_code == 422
        response = register_student(client, "student@test.local")
        assert response.status_code == 303
        assert client.get("/student/dashboard").status_code == 200


@pytest.mark.parametrize(("path", "empty_message"), [
    ("/", "No projects are live yet. Be the first startup to publish one."),
    ("/projects", "There are no active projects yet."),
])
def test_project_lists_show_empty_message_only_without_active_projects(path, empty_message):
    with TestClient(app) as client:
        empty_page = client.get(path)
        assert empty_message in empty_page.text
        assert "{else}" not in empty_page.text

        with SessionLocal() as db:
            owner = User(email="listing-startup@test.local", password_hash=hash_password("password123"), role="startup")
            db.add(owner)
            db.flush()
            company = StartupProfile(user_id=owner.id, company_name="Listing Startup")
            db.add(company)
            db.flush()
            db.add_all([
                Project(startup_id=company.id, title="Active listing", description="Active project"),
                Project(startup_id=company.id, title="Closed listing", description="Closed project", status="closed"),
            ])
            db.commit()

        populated_page = client.get(path)
        assert "Active listing" in populated_page.text
        assert "Closed listing" not in populated_page.text
        assert empty_message not in populated_page.text
        assert "{else}" not in populated_page.text


def test_student_dashboard_menu_and_project_links():
    with SessionLocal() as db:
        startup = User(email="dashboard-startup@test.local", password_hash=hash_password("password123"), role="startup")
        db.add(startup)
        db.flush()
        company = StartupProfile(user_id=startup.id, company_name="Dashboard Startup")
        db.add(company)
        db.flush()
        project = Project(startup_id=company.id, title="Example project", description="Demo project")
        db.add(project)
        db.commit()
        project_id = project.id
    with TestClient(app) as client:
        register_student(client, "dashboard-student@test.local", first_name="Demo", last_name="Person")
        response = client.get("/student/dashboard")
        assert "Demo Person" in response.text
        assert 'href="/static/css/dashboard.css"' in response.text
        assert client.get("/static/css/dashboard.css").status_code == 200
        assert 'href="/student/profile">Edit profile' in response.text
        assert 'href="#applications">My applications' in response.text
        assert 'href="#recommendations">Recommended for you' in response.text
        assert 'href="/projects">Browse all projects' in response.text
        assert f'href="/projects/{project_id}">View project and apply' in response.text
        assert "Contact career center" in response.text
        assert "AI career assistant" in response.text
        assert "Diaspora expert network" in response.text
        token = csrf(client, f"/projects/{project_id}")
        client.post(f"/projects/{project_id}/apply", data={"csrf": token, "message": "I am interested."})
        dashboard = client.get("/student/dashboard")
        assert "I am interested." in dashboard.text
        assert "submitted" in dashboard.text


@pytest.mark.parametrize("field", ["first_name", "last_name", "date_of_birth", "university", "field_of_study"])
def test_student_registration_requires_details(field):
    with TestClient(app) as client:
        response = register_student(client, "incomplete@test.local", **{field: " "})
        assert "complete all required student details" in response.text
    with SessionLocal() as db:
        assert db.scalar(select(User).where(User.email == "incomplete@test.local")) is None


def test_student_registration_validates_dates_and_reuses_university():
    with TestClient(app) as client:
        response = register_student(client, "student@test.local", date_of_birth="not-a-date")
        assert "valid date of birth" in response.text
        response = register_student(client, "student@test.local", date_of_birth="2999-01-01")
        assert "cannot be in the future" in response.text
        response = register_student(client, "student@test.local", university="Universiteti i Tiranes")
        assert response.status_code == 303
    with SessionLocal() as db:
        student = db.scalar(select(StudentProfile))
        assert student.full_name == "Demo Student"
        assert student.date_of_birth == date(2000, 1, 1)
        assert student.university.name == "Universiteti i Tiranes"
        assert len(db.scalars(select(University)).all()) == 1


def test_university_is_limited_to_the_two_choices():
    with TestClient(app) as client:
        page = client.get("/register")
        assert "Universiteti i Tiranes" in page.text
        assert "Universiteti i Durresit" in page.text
        response = register_student(client, "other@test.local", university="Other University")
        assert "choose one of the listed universities" in response.text
        assert register_student(client, "durres@test.local", university="Universiteti i Durresit").status_code == 303
        data = student_data(university="Other University")
        data["csrf"] = csrf(client, "/student/profile")
        assert "choose one of the listed universities" in client.post("/student/profile", data=data).text
    with SessionLocal() as db:
        profile = db.scalar(select(StudentProfile))
        assert profile.university.name == "Universiteti i Durresit"


def test_resume_upload_validation_and_replacement():
    pdf = b"%PDF-1.7\nfictional resume"
    docx = BytesIO()
    with ZipFile(docx, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")
    with TestClient(app) as client:
        data = student_data()
        data.update(csrf=csrf(client, "/register"), email="resume@test.local", password="password123", role="student")
        response = client.post("/register", data=data, files={"resume": ("resume.pdf", pdf, "application/pdf")}, follow_redirects=False)
        assert response.status_code == 303
        response = client.get("/student/resume")
        assert response.content == pdf
        assert response.headers["content-disposition"] == 'attachment; filename="resume.pdf"'
        assert response.headers["cache-control"] == "private, no-store"
        data = student_data()
        data["csrf"] = csrf(client, "/student/profile")
        response = client.post("/student/profile", data=data, files={"resume": ("resume.docx", docx.getvalue(), "application/octet-stream")}, follow_redirects=False)
        assert response.status_code == 303
        assert client.get("/student/resume").content == docx.getvalue()
        response = client.post("/student/profile", data=data, files={"resume": ("resume.pdf", b"not a PDF", "application/pdf")})
        assert "valid PDF or DOCX" in response.text
        response = client.post("/student/profile", data=data, files={"resume": ("resume.docx", b"not a DOCX", "application/octet-stream")})
        assert "valid PDF or DOCX" in response.text
        response = client.post("/student/profile", data=data, files={"resume": ("resume.pdf", b"%PDF-" + b"x" * (5 * 1024 * 1024), "application/pdf")})
        assert "5 MB or smaller" in response.text
        assert client.get("/student/resume").content == docx.getvalue()
        max_pdf = b"%PDF-" + b"x" * (5 * 1024 * 1024 - 5)
        assert client.post("/student/profile", data=data, files={"resume": ("resume.pdf", max_pdf, "application/pdf")}, follow_redirects=False).status_code == 303
        assert len(client.get("/student/resume").content) == 5 * 1024 * 1024
        data["remove_resume"] = "on"
        assert client.post("/student/profile", data=data, follow_redirects=False).status_code == 303
        assert client.get("/student/resume").status_code == 404


def test_resume_is_only_visible_to_student_and_receiving_startup():
    with TestClient(app) as student:
        data = student_data()
        data.update(csrf=csrf(student, "/register"), email="applicant-resume@test.local", password="password123", role="student")
        pdf = b"%PDF-1.7\nfictional"
        assert student.post("/register", data=data, files={"resume": ("resume.pdf", pdf, "application/pdf")}, follow_redirects=False).status_code == 303
        with SessionLocal() as db:
            student_profile = db.scalar(select(StudentProfile))
            own = User(email="owner@test.local", password_hash=hash_password("password123"), role="startup")
            other = User(email="other@test.local", password_hash=hash_password("password123"), role="startup")
            db.add_all([own, other])
            db.flush()
            startup = StartupProfile(user_id=own.id, company_name="Owner")
            db.add(startup)
            db.flush()
            project = Project(startup_id=startup.id, title="Project", description="Demo")
            db.add(project)
            db.flush()
            application = Application(student_id=student_profile.id, project_id=project.id, message="Demo")
            db.add(application)
            db.commit()
            application_id = application.id

        with TestClient(app) as owner:
            owner.post("/login", data={"csrf": csrf(owner, "/login"), "email": "owner@test.local", "password": "password123"})
            dashboard = owner.get("/startup/dashboard")
            assert f"/startup/applications/{application_id}/resume" in dashboard.text
            assert owner.get(f"/startup/applications/{application_id}/resume").content == pdf
            assert owner.get("/student/resume", follow_redirects=False).status_code == 303
        with TestClient(app) as other:
            other.post("/login", data={"csrf": csrf(other, "/login"), "email": "other@test.local", "password": "password123"})
            assert other.get(f"/startup/applications/{application_id}/resume").status_code == 404
        with TestClient(app) as anonymous:
            assert anonymous.get(f"/startup/applications/{application_id}/resume", follow_redirects=False).status_code == 303
            assert anonymous.get("/student/resume", follow_redirects=False).status_code == 303
        assert student.get(f"/startup/applications/{application_id}/resume", follow_redirects=False).status_code == 303


def test_existing_student_is_prompted_and_can_complete_profile():
    with SessionLocal() as db:
        user = User(email="existing@test.local", password_hash=hash_password("password123"), role="student")
        db.add(user)
        university = University(name="Legacy University", city="")
        db.add(university)
        db.flush()
        db.add(StudentProfile(user_id=user.id, full_name="Existing Student", university_id=university.id, field_of_study="Math", bio="Existing bio", discovery_enabled=False))
        db.commit()
    with TestClient(app) as client:
        token = csrf(client, "/login")
        client.post("/login", data={"csrf": token, "email": "existing@test.local", "password": "password123"})
        response = client.get("/student/dashboard", follow_redirects=False)
        assert response.headers["location"] == "/student/profile"
        page = client.get("/student/profile")
        assert "Existing Student" in page.text and "Existing bio" in page.text and "Legacy University" in page.text
        data = student_data(first_name="Existing", last_name="Student", university="Universiteti i Durresit", field_of_study="Math", bio="Existing bio")
        data["csrf"] = csrf(client, "/student/profile")
        invalid = dict(data, date_of_birth="2999-01-01")
        response = client.post("/student/profile", data=invalid)
        assert "cannot be in the future" in response.text
        assert "Universiteti i Durresit" in response.text and "Existing bio" in response.text
        assert client.post("/student/profile", data=data, follow_redirects=False).status_code == 303
        assert client.get("/student/dashboard").status_code == 200
    with SessionLocal() as db:
        profile = db.scalar(select(StudentProfile))
        assert profile.university.name == "Universiteti i Durresit"
        assert profile.bio == "Existing bio"
        assert profile.discovery_enabled is False


def test_role_authorization_and_student_profile():
    with TestClient(app) as client:
        register_student(client, "student2@test.local")
        assert client.get("/startup/dashboard", follow_redirects=False).status_code == 303
        token = csrf(client, "/student/profile")
        data = student_data(first_name="Student", last_name="Two", skills="Python, SQL", interests="AI", availability="Part-time", discovery_enabled="on")
        data["csrf"] = token
        response = client.post("/student/profile", data=data, follow_redirects=False)
        assert response.status_code == 303
        db = SessionLocal()
        try:
            profile = db.query(StudentProfile).filter_by(full_name="Student Two").one()
            assert profile.discovery_enabled is True
        finally:
            db.close()


def test_startup_dashboard_without_company_profile():
    with TestClient(app) as client:
        token = csrf(client, "/register")
        client.post("/register", data={"csrf": token, "email": "new-startup@test.local", "password": "password123", "role": "startup"})
        dashboard = client.get("/startup/dashboard")
        assert dashboard.status_code == 200
        assert 'href="/startup/profile">Create profile' in dashboard.text
        assert "Create your company profile before publishing a project." in dashboard.text
        assert 'href="#projects"' not in dashboard.text


def test_startup_project_lifecycle_and_application_flow():
    with TestClient(app) as startup:
        token = csrf(startup, "/register")
        startup.post("/register", data={"csrf": token, "email": "startup@test.local", "password": "password123", "role": "startup"})
        token = csrf(startup, "/startup/profile")
        startup.post("/startup/profile", data={"csrf": token, "company_name": "Bridge Labs", "industry": "AI", "innovation_zone": "TEDA Tirana"})
        token = csrf(startup, "/startup/projects/new")
        response = startup.post("/startup/projects/new", data={"csrf": token, "title": "AI prototype", "description": "Build an AI prototype", "required_skills": "Python, SQL", "preferred_fields": "Computer Science", "project_duration": "8 weeks"}, follow_redirects=False)
        assert response.status_code == 303
    db = SessionLocal(); project = db.query(Project).one(); project_id = project.id; db.close()

    with TestClient(app) as student:
        register_student(student, "applicant@test.local", first_name="Demo", last_name="Applicant")
        token = csrf(student, "/student/profile")
        data = student_data(first_name="Demo", last_name="Applicant", skills="Python", discovery_enabled="on")
        data["csrf"] = token
        student.post("/student/profile", data=data)
        token = csrf(student, f"/projects/{project_id}")
        assert student.post(f"/projects/{project_id}/apply", data={"csrf": token, "message": "I would like to contribute."}, follow_redirects=False).status_code == 303
        token = csrf(student, f"/projects/{project_id}")
        duplicate = student.post(f"/projects/{project_id}/apply", data={"csrf": token, "message": "Again"})
        assert "already applied" in duplicate.text

    with TestClient(app) as startup:
        token = csrf(startup, "/login")
        startup.post("/login", data={"csrf": token, "email": "startup@test.local", "password": "password123"})
        dashboard = startup.get("/startup/dashboard")
        assert dashboard.status_code == 200
        assert "Bridge Labs" in dashboard.text
        assert 'href="/startup/profile">Edit profile' in dashboard.text
        assert 'href="#projects">My publications' in dashboard.text
        assert '<h2>My publications</h2>' in dashboard.text
        assert 'href="#applications">Applicants' in dashboard.text
        assert '<h2>Applicants</h2>' in dashboard.text
        assert 'href="#recommendations">Recommended candidates' in dashboard.text
        assert 'href="/startup/projects/new">Publish project' in dashboard.text
        assert f'href="/startup/projects/{project_id}/edit">Edit' in dashboard.text
        assert "I would like to contribute." in dashboard.text
        assert "Demo Applicant" in dashboard.text
        assert "match · AI prototype" in dashboard.text
        assert "Contact career center" in dashboard.text
        assert "AI talent assistant" in dashboard.text
        assert "Diaspora expert network" in dashboard.text
        assert startup.get("/static/css/dashboard.css").status_code == 200
        db = SessionLocal(); application_id = db.query(Application).one().id; db.close()
        token = csrf(startup, "/startup/dashboard")
        startup.post(f"/startup/applications/{application_id}", data={"csrf": token, "status": "shortlisted"})
        db = SessionLocal(); assert db.get(Application, application_id).status == "shortlisted"; db.close()
        db = SessionLocal(); project = db.query(Project).one(); db.close()
        token = csrf(startup, f"/startup/projects/{project_id}/edit")
        startup.post(f"/startup/projects/{project_id}/edit", data={"csrf": token, "title": "Updated AI prototype", "description": "Updated description"})
        token = csrf(startup, "/startup/dashboard")
        startup.post(f"/startup/projects/{project_id}/status", data={"csrf": token, "status": "closed"})
        db = SessionLocal(); assert db.query(Project).one().status == "closed"; db.close()

    with TestClient(app) as closed_student:
        register_student(closed_student, "closed-applicant@test.local", first_name="Closed", last_name="Applicant")
        token = csrf(closed_student, "/student/profile")
        data = student_data(first_name="Closed", last_name="Applicant", skills="Python")
        data["csrf"] = token
        closed_student.post("/student/profile", data=data)
        token = csrf(closed_student, f"/projects/{project_id}")
        response = closed_student.post(f"/projects/{project_id}/apply", data={"csrf": token, "message": "I would like to contribute."}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/projects"

    with TestClient(app) as other_startup:
        token = csrf(other_startup, "/register")
        other_startup.post("/register", data={"csrf": token, "email": "other-startup@test.local", "password": "password123", "role": "startup"})
        token = csrf(other_startup, f"/startup/projects/{project_id}/edit")
        other_startup.post(f"/startup/projects/{project_id}/edit", data={"csrf": token, "title": "Unauthorized update", "description": "Should not apply"})
    db = SessionLocal(); assert db.query(Project).one().title == "Updated AI prototype"; db.close()


def test_matching_and_discovery_opt_out():
    student = StudentProfile(full_name="A", field_of_study="Computer Science", skills=["Python"], interests=["AI"], availability="Part-time")
    project = Project(title="AI", description="AI project", required_skills=["Python", "SQL"], preferred_fields=["Computer Science"], project_duration="Part-time")
    result = match_student_project(student, project)
    assert result["matching_skills"] == ["python"]
    assert result["missing_skills"] == ["sql"]
    assert result["score"] > 0


def test_admin_route_is_protected():
    with TestClient(app) as client:
        register_student(client, "student3@test.local")
        assert client.get("/admin", follow_redirects=False).status_code == 303
    db = SessionLocal()
    db.add(User(email="admin@test.local", password_hash=hash_password("admin-password-123"), role="admin"))
    startup = User(email="moderated-startup@test.local", password_hash=hash_password("startup-password-123"), role="startup")
    db.add(startup)
    db.flush()
    profile = StartupProfile(user_id=startup.id, company_name="Moderated Startup")
    db.add(profile)
    db.flush()
    db.add(Project(startup_id=profile.id, title="Moderated project", description="Project for moderation test"))
    db.commit()
    db.close()
    with TestClient(app) as client:
        token = csrf(client, "/login")
        client.post("/login", data={"csrf": token, "email": "admin@test.local", "password": "admin-password-123"})
        assert client.get("/admin").status_code == 200

        db = SessionLocal()
        project = db.query(Project).first()
        db.close()
        token = csrf(client, "/admin")
        response = client.post(f"/admin/projects/{project.id}/deactivate", data={"csrf": token}, follow_redirects=False)
        assert response.status_code == 303
        db = SessionLocal()
        assert db.get(Project, project.id).status == "deactivated"
        db.close()


@pytest.mark.parametrize("role,password", [
    ("student", "password123"),
    ("startup", "password123"),
    ("admin", "admin-password-123"),
])
def test_invitation_setup_and_single_use(monkeypatch, role, password):
    sent = []
    monkeypatch.setattr("scripts.invite_accounts.validate_email_settings", lambda: None)
    monkeypatch.setattr("scripts.invite_accounts.send_invitation", lambda email, token: sent.append((email, token)))
    email = f"{role}@test.local"
    assert invite_accounts([(email, role)]) == 0
    token = sent[0][1]
    with TestClient(app) as client:
        page = client.get("/set-password")
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["referrer-policy"] == "no-referrer"
        data = {"token": token, "csrf": csrf(client, "/set-password"), "password": password, "confirm_password": "different"}
        assert "Passwords must match" in client.post("/set-password", data=data).text
        if role == "admin":
            data["password"] = data["confirm_password"] = "shortpass"
            assert "at least 12 characters" in client.post("/set-password", data=data).text
            data["password"] = password
        data["confirm_password"] = password
        response = client.post("/set-password", data=data, follow_redirects=False)
        assert response.status_code == 303
        assert "Password set" in client.get(response.headers["location"]).text
        assert "already used" in client.post("/set-password", data=data).text
        login = client.post("/login", data={"csrf": csrf(client, "/login"), "email": email, "password": password}, follow_redirects=False)
        assert login.headers["location"] == "/dashboard"
        assert client.get("/dashboard", follow_redirects=False).headers["location"] == {
            "student": "/student/dashboard", "startup": "/startup/dashboard", "admin": "/admin"
        }[role]
        if role == "student":
            assert client.get("/student/dashboard", follow_redirects=False).headers["location"] == "/student/profile"
    assert invite_accounts([(email, role)]) == 1
    assert len(sent) == 1


def test_invitation_retry_and_expiry(monkeypatch):
    monkeypatch.setattr("scripts.invite_accounts.validate_email_settings", lambda: None)
    sent = []
    def fail(email, token):
        sent.append(token)
        raise httpx.ConnectError("unavailable")
    monkeypatch.setattr("scripts.invite_accounts.send_invitation", fail)
    assert invite_accounts([("retry@test.local", "student")]) == 1
    monkeypatch.setattr("scripts.invite_accounts.send_invitation", lambda email, token: sent.append(token))
    assert invite_accounts([("retry@test.local", "student")]) == 0
    assert invite_accounts([("retry@test.local", "admin")]) == 1
    assert len(sent) == 2
    assert sent[0] != sent[1]
    with TestClient(app) as client:
        data = {"csrf": csrf(client, "/set-password"), "token": sent[0], "password": "password123", "confirm_password": "password123"}
        invalid_csrf = dict(data, csrf="wrong", token=sent[1])
        assert client.post("/set-password", data=invalid_csrf).status_code == 403
        assert "invalid, expired, or already used" in client.post("/set-password", data=data).text
        with SessionLocal() as db:
            invitation = db.scalar(select(Invitation).where(Invitation.token_hash == token_digest(sent[1])))
            invitation.expires_at = utc_now() - timedelta(seconds=1)
            db.commit()
        data["token"] = sent[1]
        assert "invalid, expired, or already used" in client.post("/set-password", data=data).text


def test_csv_validation_and_resend_request(tmp_path, monkeypatch):
    path = tmp_path / "accounts.csv"
    path.write_text("email,role\nstudent@example.com,student\nstartup@example.com,startup\nadmin@example.com,admin\n")
    assert len(read_accounts(path)) == 3
    path.write_text("email,role\nstudent@example.com,student\nSTUDENT@example.com,admin\n")
    with pytest.raises(ValueError, match="Duplicate"):
        read_accounts(path)

    from app.config import settings
    monkeypatch.setattr(settings, "resend_api_key", "test-key")
    monkeypatch.setattr(settings, "email_from", "Bridge <hello@example.com>")
    monkeypatch.setattr(settings, "app_base_url", "https://bridge.example.com")
    requests = []
    def post(url, **kwargs):
        requests.append((url, kwargs))
        return httpx.Response(200, request=httpx.Request("POST", url))
    monkeypatch.setattr("app.invitations.httpx.post", post)
    token, _, _ = new_invitation()
    send_invitation("student@example.com", token)
    assert requests[0][0] == "https://api.resend.com/emails"
    assert requests[0][1]["json"]["to"] == ["student@example.com"]
    assert f"https://bridge.example.com/set-password#{token}" in requests[0][1]["json"]["text"]
    monkeypatch.setattr(settings, "app_base_url", "http://bridge.example.com")
    with pytest.raises(ValueError, match="HTTPS"):
        send_invitation("student@example.com", token)


def test_inviting_fourteen_accounts(monkeypatch):
    sent = []
    monkeypatch.setattr("scripts.invite_accounts.validate_email_settings", lambda: None)
    monkeypatch.setattr("scripts.invite_accounts.send_invitation", lambda email, token: sent.append(email))
    accounts = (
        [(f"student{i}@example.com", "student") for i in range(10)]
        + [(f"startup{i}@example.com", "startup") for i in range(3)]
        + [("admin@example.com", "admin")]
    )
    assert invite_accounts(accounts) == 0
    with SessionLocal() as db:
        assert len(db.scalars(select(User)).all()) == 14
        assert len(db.scalars(select(Invitation)).all()) == 14
    assert len(sent) == 14
