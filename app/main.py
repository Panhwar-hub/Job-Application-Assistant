"""Browser routes for the local document vault and candidate profile."""
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from .ai import FACT_CATEGORIES, draft_application, extract_job_requirements, suggest_facts
from .db import database, get_document, initialize
from .documents import DocumentError, extract_sections

# __file__ locates this module on disk so templates and static files can be found
# even if Uvicorn starts from a different directory.
APP_DIR = Path(__file__).parent
DOCUMENT_CATEGORIES = ("Résumé / CV", "Education", "Publication", "Course", "Conference", "Other")
MAX_UPLOAD = 15 * 1024 * 1024
templates = Jinja2Templates(directory=APP_DIR / "templates")


# An app factory builds the web app with a database path and optional model.
# Passing these in also lets tests use a separate database.
def create_app(db_path: Path, model: str = "") -> FastAPI:
    # FastAPI runs the lifespan code before yield at startup. Create the tables
    # before the first HTTP request can try to use them.
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        initialize(db_path)
        yield

    app = FastAPI(title="Job Search Assistant", lifespan=lifespan)
    # TrustedHostMiddleware checks that the request targets a local hostname.
    # The static mount serves assets such as the stylesheet directly from a folder.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")

    # Middleware wraps route handlers. This checks where POST requests originated
    # before calling the route and adds browser security headers afterward.
    @app.middleware("http")
    async def protect_local_forms(request: Request, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin")
            host = request.headers.get("host", "")
            expected_origin = f"{request.url.scheme}://{host}"
            if (origin and origin != expected_origin) or request.headers.get("sec-fetch-site") == "cross-site":
                return Response("Cross-origin form submissions are disabled.", status_code=403)
        response = await call_next(request)
        # nosniff tells the browser to honor the declared content type. no-store asks it
        # to avoid caching responses, which may contain personal document text.
        # The content security policy limits resource loading, form targets and embedding.
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    # The vault and document detail pages share one renderer. Load the document list,
    # the selected excerpt data and the saved facts, then pass them to Jinja.
    def render(request: Request, document_id: int | None = None, *, error="", suggestions=(), status_code=200):
        with database(db_path) as connection:
            documents = connection.execute(
                "SELECT id, name, category FROM documents ORDER BY id DESC"
            ).fetchall()
            active_id = document_id or (documents[0]["id"] if documents else None)
            active = get_document(connection, active_id) if active_id else None
            if document_id is not None and active is None:
                raise HTTPException(404, "Document not found.")
        # The dictionary is the template context. Jinja uses its values in vault.html
        # and generates the HTML that the browser displays.
        return templates.TemplateResponse(
            request,
            "vault.html",
            {
                "documents": documents, "active": active,
                "document_categories": DOCUMENT_CATEGORIES, "fact_categories": FACT_CATEGORIES,
                "error": error, "suggestions": suggestions, "model": model,
            },
            status_code=status_code,
        )

    @app.get("/")
    def vault(request: Request):
        return render(request)

    def render_profile(request: Request, *, error: str = "", status_code: int = 200):
        with database(db_path) as connection:
            facts = connection.execute(
                """SELECT facts.*, documents.name AS document_name
                   FROM facts JOIN documents ON documents.id = facts.document_id
                   ORDER BY facts.category, facts.id"""
            ).fetchall()
        return templates.TemplateResponse(
            request, "profile.html",
            {"facts": facts, "fact_categories": FACT_CATEGORIES, "error": error},
            status_code=status_code,
        )

    @app.get("/profile")
    def profile_page(request: Request):
        return render_profile(request)

    # A path parameter comes from the URL. FastAPI parses document_id as an integer,
    # and render uses it to select the document or return 404 if it is missing.
    @app.get("/documents/{document_id}")
    def document_view(request: Request, document_id: int):
        return render(request, document_id)

    # The multipart form in vault.html sends file and category. File() and Form()
    # tell FastAPI where to find them. A missing required field gives a 422 before
    # the upload function runs.
    @app.post("/documents")
    async def upload(request: Request, file: UploadFile = File(), category: str = Form()):
        # Keep only the file name, even if the client sends a path. Read one byte past
        # the limit so the handler can tell an exact-limit file from a larger one.
        filename = Path((file.filename or "").replace("\\", "/")).name
        content = await file.read(MAX_UPLOAD + 1)
        await file.close()
        if category not in DOCUMENT_CATEGORIES:
            return await run_in_threadpool(render, request, error="Choose a document category.", status_code=400)
        if not content or len(content) > MAX_UPLOAD:
            return await run_in_threadpool(render, request, error="Choose a non-empty file up to 15 MB.", status_code=400)
        try:
            # The route is async and the parser is synchronous. A worker thread lets parsing
            # run without blocking the server's event loop.
            sections = await run_in_threadpool(extract_sections, filename, content)
        except DocumentError as exc:
            return await run_in_threadpool(render, request, error=str(exc), status_code=400)

        # Store the original bytes and the extracted excerpts in the same row. SQLite
        # needs a text value for sections, so json.dumps converts the list to JSON.
        # The question marks are SQL parameters, and lastrowid is the new document ID.
        def save_document():
            with database(db_path) as connection:
                cursor = connection.execute(
                    "INSERT INTO documents (name, category, content, sections) VALUES (?, ?, ?, ?)",
                    (filename, category, content, json.dumps(sections, ensure_ascii=False)),
                )
                return cursor.lastrowid

        document_id = await run_in_threadpool(save_document)
        # A 303 sends the browser to the document page with GET. Refreshing then reloads
        # that page instead of repeating the upload POST.
        return RedirectResponse(f"/documents/{document_id}", status_code=303)

    # The original bytes come back from SQLite. Content-Disposition tells the
    # browser to download them as a file and supplies the original filename.
    @app.get("/documents/{document_id}/download")
    def download(document_id: int):
        with database(db_path) as connection:
            row = connection.execute("SELECT name, content FROM documents WHERE id = ?", (document_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Document not found.")
        return Response(
            row["content"],
            media_type="application/octet-stream",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(row['name'], safe='')}"},
        )

    # Give the local model the saved excerpts and render its candidates on the page.
    # This route makes no profile writes. Approval is a separate form submission.
    @app.post("/documents/{document_id}/suggest")
    def suggest(request: Request, document_id: int):
        with database(db_path) as connection:
            document = get_document(connection, document_id)
        if document is None:
            raise HTTPException(404, "Document not found.")
        if not model:
            return render(request, document_id, error="Set JOB_ASSISTANT_MODEL to enable suggestions.", status_code=400)
        try:
            suggestions = suggest_facts(model, document["sections"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return render(
                request, document_id,
                error=f"Could not get suggestions from {model}. Check that Ollama is running and the model is installed.",
                status_code=503,
            )
        return render(
            request, document_id, suggestions=suggestions,
            error="" if suggestions else "No suggestions with matching source quotes were found. You can add facts by hand.",
        )

    # The manual entry form saves a statement linked to one excerpt. The stored
    # section number is a zero-based list index, so Page 1 has index 0.
    @app.post("/documents/{document_id}/facts")
    def add_fact(
        request: Request, document_id: int, section_number: int = Form(),
        category: str = Form(), statement: str = Form(),
    ):
        statement = statement.strip()
        with database(db_path) as connection:
            document = get_document(connection, document_id)
            if document is None:
                raise HTTPException(404, "Document not found.")
            if not (0 <= section_number < len(document["sections"])):
                return render(request, document_id, error="Choose a source excerpt.", status_code=400)
            if category not in FACT_CATEGORIES or not 1 <= len(statement) <= 600:
                return render(request, document_id, error="Choose a category and enter a fact up to 600 characters.", status_code=400)
            connection.execute(
                "INSERT INTO facts (document_id, section_number, category, statement) VALUES (?, ?, ?, ?)",
                (document_id, section_number, category, statement),
            )
        return RedirectResponse(str(request.url_for("profile_page")), status_code=303)

    # The review form submits repeated fields as lists. Each checkbox value is the
    # index of one suggestion across the section, category and statement lists.
    @app.post("/documents/{document_id}/approve")
    def approve_suggestions(
        request: Request,
        document_id: int,
        section_number: list[int] = Form(),
        category: list[str] = Form(),
        statement: list[str] = Form(),
        selected: list[int] = Form(default=[]),
    ):
        with database(db_path) as connection:
            document = get_document(connection, document_id)
            if document is None:
                raise HTTPException(404, "Document not found.")
            if not selected or len(statement) != len(category) or len(category) != len(section_number):
                return render(request, document_id, error="Select at least one valid suggestion.", status_code=400)

            facts = []
            for index in dict.fromkeys(selected):
                if not 0 <= index < len(statement):
                    return render(request, document_id, error="Select a valid suggestion.", status_code=400)
                text = statement[index].strip()
                number = section_number[index]
                kind = category[index]
                if not (0 <= number < len(document["sections"]) and kind in FACT_CATEGORIES and 1 <= len(text) <= 600):
                    return render(request, document_id, error="Check the selected facts and their sources.", status_code=400)
                facts.append((document_id, number, kind, text))
            # Every selected entry has passed validation. executemany applies the same SQL
            # insert to each entry within this database transaction.
            connection.executemany(
                "INSERT INTO facts (document_id, section_number, category, statement) VALUES (?, ?, ?, ?)",
                facts,
            )
        return RedirectResponse(str(request.url_for("profile_page")), status_code=303)

    # Use the fact ID to update its category and statement while retaining its source.
    @app.post("/facts/{fact_id}")
    def edit_fact(request: Request, fact_id: int, category: str = Form(), statement: str = Form()):
        statement = statement.strip()
        with database(db_path) as connection:
            fact = connection.execute("SELECT document_id FROM facts WHERE id = ?", (fact_id,)).fetchone()
            if fact is None:
                raise HTTPException(404, "Profile fact not found.")
            if category not in FACT_CATEGORIES or not 1 <= len(statement) <= 600:
                return render_profile(request, error="Choose a category and enter a fact up to 600 characters.", status_code=400)
            connection.execute(
                "UPDATE facts SET category = ?, statement = ? WHERE id = ?", (category, statement, fact_id)
            )
        return RedirectResponse(str(request.url_for("profile_page")), status_code=303)

    # Delete the selected profile fact. The source document lives in a separate row.
    @app.post("/facts/{fact_id}/remove")
    def remove_fact(request: Request, fact_id: int):
        with database(db_path) as connection:
            fact = connection.execute("SELECT document_id FROM facts WHERE id = ?", (fact_id,)).fetchone()
            if fact is None:
                raise HTTPException(404, "Profile fact not found.")
            connection.execute("DELETE FROM facts WHERE id = ?", (fact_id,))
        return RedirectResponse(str(request.url_for("profile_page")), status_code=303)

    def render_jobs(request: Request, *, error: str = "", status_code: int = 200):
        with database(db_path) as connection:
            jobs = connection.execute(
                """
                SELECT jobs.id, title, organization, source_url, description,
                       job_requirements.job_id AS reviewed_job_id, job_requirements.deadline
                FROM jobs
                LEFT JOIN job_requirements ON job_requirements.job_id = jobs.id
                ORDER BY jobs.id DESC
                """
            ).fetchall()

        return templates.TemplateResponse(
            request,
            "jobs.html",
            {"jobs": jobs, "error": error},
            status_code=status_code,
        )

    @app.get("/jobs")
    def jobs_page(request: Request):
        return render_jobs(request)

    @app.post("/jobs")
    def save_job(
        request: Request,
        title: str = Form(),
        organization: str = Form(),
        description: str = Form(),
        source_url: str = Form(""),
    ):
        title = title.strip()
        organization = organization.strip()
        description = description.strip()

        if not title or not organization or not description:
            return render_jobs(
                request, error="Enter a job title, organization, and description.", status_code=400,
            )

        with database(db_path) as connection:
            connection.execute(
                """
                INSERT INTO jobs (title, organization, description, source_url)
                VALUES (?, ?, ?, ?)
                """,
                (title, organization, description, source_url.strip() or None),
            )

        return RedirectResponse("/jobs", status_code=303)


    @app.post("/jobs/{job_id}/extract")
    def extract_requirements(request: Request, job_id: int):
        with database(db_path) as connection:
            job = connection.execute(
                "SELECT id, title, description FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()

        if job is None:
            raise HTTPException(status_code=404, detail="Job posting not found.")

        if not model:
            return render_jobs(request, error="Start the app with JOB_ASSISTANT_MODEL set.", status_code=400)

        try:
            requirements = extract_job_requirements(model, job["description"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return render_jobs(
                request, error="Could not extract requirements. Check Ollama and try again.", status_code=503,
            )

        return templates.TemplateResponse(
            request,
            "job_requirements.html",
            {
                "job": job,
                "requirements": {
                    "deadline": requirements.deadline,
                    "required_documents": "\n".join(requirements.required_documents),
                    "submission_instructions": "\n".join(
                        requirements.submission_instructions
                    ),
                },
            },
        )


    @app.get("/jobs/{job_id}/requirements")
    def edit_job_requirements(request: Request, job_id: int):
        with database(db_path) as connection:
            row = connection.execute(
                """
                SELECT jobs.id, jobs.title, job_requirements.deadline,
                       job_requirements.required_documents,
                       job_requirements.submission_instructions
                FROM jobs
                LEFT JOIN job_requirements
                    ON job_requirements.job_id = jobs.id
                WHERE jobs.id = ?
                """,
                (job_id,),
            ).fetchone()

        if row is None:
            raise HTTPException(status_code=404, detail="Job posting not found.")

        return templates.TemplateResponse(
            request,
            "job_requirements.html",
            {"job": row, "requirements": row},
        )

    @app.post("/jobs/{job_id}/requirements")
    def save_job_requirements(
        job_id: int,
        deadline: str = Form(""),
        required_documents: str = Form(""),
        submission_instructions: str = Form(""),
    ):
        with database(db_path) as connection:
            job = connection.execute(
                "SELECT id FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if job is None:
                raise HTTPException(status_code=404, detail="Job posting not found.")

            connection.execute(
                """
                INSERT INTO job_requirements (
                    job_id, deadline, required_documents, submission_instructions
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    deadline = excluded.deadline,
                    required_documents = excluded.required_documents,
                    submission_instructions = excluded.submission_instructions
                """,
                (
                    job_id,
                    deadline.strip(),
                    required_documents.strip(),
                    submission_instructions.strip(),
                ),
            )

        return RedirectResponse(f"/jobs/{job_id}/requirements", status_code=303)

    # Read the saved posting and the approved facts before making the model call.
    @app.post("/jobs/{job_id}/draft")
    def draft_job_application(request: Request, job_id: int):
        with database(db_path) as connection:
            job = connection.execute(
                "SELECT id, title, organization, description FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if job is None:
                raise HTTPException(status_code=404, detail="Job posting not found.")
            facts = [
                dict(row) for row in connection.execute(
                    "SELECT id, category, statement FROM facts ORDER BY id"
                )
            ]

        if not facts:
            return render_jobs(
                request, error="Add at least one profile fact from the document vault before drafting.",
                status_code=400,
            )
        if not model:
            return render_jobs(request, error="Start the app with JOB_ASSISTANT_MODEL set.", status_code=400)

        try:
            draft = draft_application(model, dict(job), facts)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return render_jobs(
                request, error="Could not generate the draft. Check Ollama and try again.", status_code=503,
            )

        # The CV uses the selected facts verbatim. Keep their order within each section.
        facts_by_id = {fact["id"]: fact for fact in facts}
        cv_sections = {}
        for fact_id in dict.fromkeys(draft.cv_fact_ids):
            fact = facts_by_id[fact_id]
            cv_sections.setdefault(fact["category"], []).append(fact["statement"])

        letter_facts = [
            facts_by_id[fact_id]["statement"]
            for fact_id in dict.fromkeys(draft.cover_letter_fact_ids)
        ]
        return templates.TemplateResponse(
            request,
            "application_draft.html",
            {
                "job": job, "cv_sections": cv_sections,
                "cover_letter": draft.cover_letter, "letter_facts": letter_facts,
            },
        )

    return app


# Uvicorn's app.main:app imports this object. JOB_ASSISTANT_MODEL is an
# environment variable naming the installed Ollama model.
app = create_app(APP_DIR.parent / "data" / "vault.sqlite3", os.environ.get("JOB_ASSISTANT_MODEL", ""))
