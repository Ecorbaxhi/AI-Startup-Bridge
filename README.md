# Albania AI Startup Bridge

A small, server-rendered talent and innovation pipeline connecting Albanian university students with technology startups. Startups publish real project needs; students create profiles, discover projects, apply, and receive transparent recommendations.

## Stack

Python 3.12, FastAPI, Uvicorn, Jinja2, SQLAlchemy 2, Alembic, PostgreSQL, signed session cookies, Argon2 password hashing, and pytest. Local development defaults to SQLite; production uses PostgreSQL through `DATABASE_URL`.

## Architecture

`app/main.py` owns the HTTP routes and server-rendered pages. `models.py` contains the relational data model. `matching.py` is a deterministic, explainable matcher with normalized skills and aliases. Templates and CSS are under `app/templates` and `app/static`. The optional OpenAI key is reserved for future explanations; the MVP does not require it.

Students provide their first and last names, date of birth, university, field of study, email, and password when registering. Other profile details are optional and can be edited later. Existing or invited students complete any missing required profile details after login; their existing account and optional profile information are retained. The date of birth is not shown in startup recommendations.

Students choose between Universiteti i Tiranes and Universiteti i Durresit. Existing university values remain stored until a student updates their profile. Students may optionally upload, replace, or remove a PDF or DOCX resume (maximum 5 MiB) at registration or in their profile. Resumes are stored in the database and can be downloaded only by the student and startups to whose projects they have applied. Basic file checks are not malware scanning; treat downloaded documents with care.

## Local Windows setup

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
alembic upgrade head
uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000`. The local `.env` created for this workspace contains a generated session secret and is ignored by Git. Change the admin password before using admin provisioning in a real environment.

## Configuration

`DATABASE_URL`, `SESSION_SECRET_KEY`, `ENVIRONMENT`, and optional `OPENAI_API_KEY` are supported. `SESSION_SECRET_KEY` must be generated securely in production. Admin registration is deliberately not exposed in the public form; create an admin through a controlled server-side process. Set `ADMIN_EMAIL` and `ADMIN_PASSWORD` in a protected shell and run `python scripts/create_admin.py`; never put the password in Git.

## Tests and demo data

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m scripts.seed_demo
```

The seed script creates clearly fictional universities, students, startups, and projects. Its demo password is for local demonstration only and must never be used in production.

GitHub Actions is configured in `.github/workflows/tests.yml` to install the dependencies and run the test suite on pushes and pull requests after the repository is connected to GitHub.

## Invite test accounts

The invitation script can create the 10 student, 3 startup, and 1 admin accounts (or any smaller batch). Each recipient gets an email with a single-use password-setup link valid for 48 hours; passwords are never emailed. This sends invitation emails only, not project or application notifications.

1. Create a Resend account, verify a domain you own, and create an API key. Resend's test domain can only send to your own Resend account email. For real recipients, the app must be reachable at an HTTPS URL.
2. Set `RESEND_API_KEY`, `EMAIL_FROM` (an address at your verified domain, such as `Bridge <hello@example.com>`), and `APP_BASE_URL` (the public origin, such as `https://bridge.example.com`) in the private environment where you run the script. Do not share or commit the key. For local testing, the base URL may be `http://localhost:8000` or `http://127.0.0.1:8000`, but other people cannot use a link to your localhost.
3. Ensure the application and script use the same `DATABASE_URL`, and run `alembic upgrade head` before sending invitations, including in development. If an existing development database was created automatically rather than by Alembic, back it up and verify it matches the initial migration before marking that migration as applied with `alembic stamp 0001_initial`; then run `alembic upgrade head`. Do not stamp a database whose schema has not been verified.
4. Create a private CSV outside the repository, for example `C:\private\bridge-accounts.csv`, with the headers and one row per person:

   ```csv
   email,role
   student@example.com,student
   startup@example.com,startup
   admin@example.com,admin
   ```

5. From the project root, preview the role counts, then send only when ready:

   ```powershell
   .\.venv\Scripts\python.exe -m scripts.invite_accounts C:\private\bridge-accounts.csv
   .\.venv\Scripts\python.exe -m scripts.invite_accounts C:\private\bridge-accounts.csv --send
   ```

The script reports submissions and failures; submission to Resend does not guarantee delivery. Check Resend's dashboard for delivery issues. To retry a failed or expired invitation, run the script again with that person's row: it issues a new link and invalidates the old one. Existing activated accounts and accounts with a different role are skipped and reported as failures; they are never overwritten. Keep the CSV private and remove it when no longer needed. Invitation links require JavaScript.

## GitHub and Render

Create a repository, then run `git remote add origin <your-repository-url>` and `git push -u origin main`. Do not commit `.env`, databases, credentials, or private user data.

`render.yaml` defines one Python web service and one managed PostgreSQL database. Render runs `alembic upgrade head` before Uvicorn, binds to the provided `PORT`, and generates `SESSION_SECRET_KEY`. Connect the repository in Render and review the generated environment variables before creating the service. The managed database and web service may require paid Render resources; plans and prices change, so check Render's current pricing. No deployment was performed from this workspace.

## Known limitations and next steps

This MVP uses basic signed sessions and form workflows. Email verification, richer moderation/reporting, and optional semantic explanations should be added before public launch. Add a production PostgreSQL test service and formal migration CI before handling real users.
