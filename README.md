# Job Search Assistant

A single-user FastAPI app that runs on your computer. SQLite keeps your vault, postings, requirements, package revisions, and tracker. Ollama runs the drafting model locally.

## Start the app

From the project directory:

```bash
python3 -m venv .venv                 # Only if the environment does not exist
.venv/bin/python -m pip install -r requirements.txt
ollama list                          # Check that llama3.2:3b is installed
JOB_ASSISTANT_MODEL=llama3.2:3b .venv/bin/python -m uvicorn app.main:app --reload --port 8001
```

Open [the local app](http://127.0.0.1:8001). Start Ollama first if it is closed. Use `ollama pull llama3.2:3b` if you need to download the model. The vault, manual editing, exports, and tracker are available without Ollama. Model-assisted extraction and drafting need it. Keep Uvicorn bound to localhost with one worker.

## Use the workflow

1. **Document vault and Candidate profile.** Upload a PDF or Word file, check extracted text, then add or approve candidate facts with source references. For image-only scans, attach the original and enter the facts manually.
2. **Discover jobs.** Save your name, contact details, and search phrases. You can ask Ollama to suggest a profile summary and keywords. Add employer board slugs for Greenhouse, Lever, or Lever EU. Add manual search links for LinkedIn, Indeed, HiringCafe, and other careers sites, then paste relevant listings into **Job postings**.
3. **Run search now.** The app searches enabled employer feeds, records the matching phrases, and prepares up to four discovered applications per run. It logs which sources it checked and whether a source or a draft failed. The default repeat interval is 1,440 minutes while the server is running. Set `JOB_ASSISTANT_SEARCH_MINUTES=0` to pause automatic runs or change the value to choose another interval.
4. **Review inbox.** Open a prepared application, check its deadline and instructions against the posting, and edit your CV, letter, portal answers, email, and any extra statement. Select original attachments yourself. Save, then approve the saved revision. Edits to the package or requirements invalidate approval.
5. **Submit and track.** Download individual PDFs, an approved ZIP with portal answers and checklist, or an approved email draft with attachments. Use **Open application link** to complete a third-party portal yourself. After submitting, mark the package submitted to save its contents in the tracker. Use the tracker to record statuses and notes.

A recognizable deadline date is used for sorting. Unknown, ambiguous, and expired deadlines remain visible. Review requests for references, eligibility information, portal-only questions, and supporting documents before approving a package.

## Optional email sending

By default, you can download an `.eml` file and send it yourself. In-app sending appears when `JOB_ASSISTANT_SMTP_HOST` and `JOB_ASSISTANT_SMTP_FROM` are configured. Set `JOB_ASSISTANT_SMTP_USER` and `JOB_ASSISTANT_SMTP_PASSWORD` in your shell if your SMTP provider requires authentication. The app defaults to implicit TLS on port 465. Set `JOB_ASSISTANT_SMTP_STARTTLS=1` for STARTTLS, which defaults to port 587. Use `JOB_ASSISTANT_SMTP_PORT` when your provider uses another port.

Sending requires opening an approved package and clicking its send button. If the result is uncertain, check your mail account before returning the package to review or recording a confirmed submission.

## Read the Python code in this order

1. [main.py](app/main.py) starts the app and connects the vault, profile, and posting forms to their routes.
2. [documents.py](app/documents.py) turns uploaded bytes into labeled PDF pages and Word sections. [db.py](app/db.py) explains database transactions, IDs, and how the tables relate.
3. [ai.py](app/ai.py) defines structured Ollama responses and checks evidence. [workflow.py](app/workflow.py) converts approved facts and a posting into a package.
4. [discovery.py](app/discovery.py) reads employer feeds, deduplicates results, and runs preparation in the background. [workspace.py](app/workspace.py) shows how a revision moves through review, approval, and submission.
5. [delivery.py](app/delivery.py) generates text-selectable PDFs, ZIP and email files, and handles optional SMTP delivery.

Your existing data stays in `data/vault.sqlite3`. Back up that file with the app stopped if you want to move or restore your workspace.
