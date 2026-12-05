# Job Search Assistant

A local web app for preparing job applications. This milestone implements the document vault and the candidate profile that future matching and drafting will use.

## Run it

From this project folder, use Python 3.12 or newer:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
JOB_ASSISTANT_MODEL=llama3.2:3b .venv/bin/python -m uvicorn app.main:app --reload
```

Open [the local app](http://127.0.0.1:8000). For AI suggestions, start Ollama and make sure `ollama list` shows the model. Install it with `ollama pull llama3.2:3b` if needed. Omit `JOB_ASSISTANT_MODEL=llama3.2:3b` to use the vault and enter facts manually.

## Follow an upload through the code

1. **Browser form** — [vault.html](app/templates/vault.html) sends your file and document type to `POST /documents`. The form uses `multipart/form-data` so it can include a binary file alongside a text field.
2. **Route** — [main.py](app/main.py) validates the category and file size, then calls the document parser. A successful upload redirects to the document page, so refreshing the page simply reads the record.
3. **Parser** — [documents.py](app/documents.py) returns a list of labeled excerpts. A PDF uses page numbers. Word uses headings and includes table text. Scanned pages can be stored and downloaded, and you can enter facts from them manually. OCR is a future addition.
4. **Storage** — [db.py](app/db.py) stores each original as bytes and its excerpts as JSON in `data/vault.sqlite3`. A profile fact points to its document and excerpt. For this single-user milestone, one database file keeps the upload and its extracted text together in one transaction. The database is ignored by Git.
5. **AI and review** — [ai.py](app/ai.py) sends up to 12,000 characters of the chosen document to local Ollama. Pydantic checks the response shape, and Python checks that the quote occurs in the cited excerpt. A real quote can still support a poor summary, so check the statement before selecting it. Only a separate save adds selected facts to the profile.

## Try it

1. Upload a PDF CV and open the extracted text. Download the original to see that it was retained.
2. Suggest facts with AI, compare them to the quotes, and save selected entries. You can also add a fact manually from a source page.
3. Edit a fact, refresh the page, and follow its source link.

The next milestone takes a pasted job posting and the approved profile facts and uses them to prepare an editable application package.
