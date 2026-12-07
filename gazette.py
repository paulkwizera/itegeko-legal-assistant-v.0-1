"""
Official Gazette storage: PDF files (via GridFS) + extracted text (via a
MongoDB $text index) for grounding Itegeko's answers.

Two things live per document:
1. The original PDF, in GridFS (db.fs.files / db.fs.chunks) -- MongoDB's
   built-in mechanism for files over the normal 16MB document limit.
2. An entry in the `gazette` collection with the *extracted text* (so it's
   searchable) plus a reference to the GridFS file id (so the original PDF
   can still be downloaded/viewed).

`store_pdf` and `update_pdf` are how you keep this updatable: re-uploading
under the same title replaces both the GridFS file and the extracted text,
so search/grounding immediately reflects the new version.
"""
import io
import json
import logging
import os
from datetime import datetime, timezone
from urllib.parse import urlparse

import gridfs
from pypdf import PdfReader
from bson import ObjectId
from bson.errors import InvalidId

import db

logger = logging.getLogger("itegeko.gazette")

_fs = None


def _get_fs():
    global _fs
    if _fs is None and db.db is not None:
        _fs = gridfs.GridFS(db.db)
    return _fs


# ---------------------------------------------------------------------------
# Input limits + validation (admin uploads)
# ---------------------------------------------------------------------------
MAX_TITLE_LEN = 300
MAX_SHORT_FIELD_LEN = 120
MAX_TAGS = 25
MAX_TEXT_LEN = 3_000_000  # ~1,500 pages of plain text
ALLOWED_LANGUAGES = {"", "English", "French", "Kinyarwanda"}

# "official": the full text or PDF of the law itself (uploaded by an admin).
# "summary":  a short summary written for the starter library, with a link
#             to where the official text can be read.
KINDS = {"official", "summary"}

STARTER_LIBRARY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "rwanda_laws.json")


def clean_metadata(title, act_number="", category="", tags=None, language="", source_url="",
                   gazette_ref="", status_note=""):
    """Trims and validates the metadata an admin typed in. Raises ValueError
    with a message that's safe to show back to the admin."""
    title = (title or "").strip()
    if not title:
        raise ValueError("A title is required.")
    if len(title) > MAX_TITLE_LEN:
        raise ValueError(f"The title is too long ({MAX_TITLE_LEN} characters max).")
    language = (language or "").strip()
    if language not in ALLOWED_LANGUAGES:
        raise ValueError("Language must be English, French or Kinyarwanda.")
    source_url = (source_url or "").strip()
    if source_url:
        parsed = urlparse(source_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("The official source link must start with http:// or https://")
        if len(source_url) > 1000:
            raise ValueError("The official source link is too long.")
    tags = [t.strip()[:60] for t in (tags or []) if t and t.strip()][:MAX_TAGS]
    return {
        "title": title,
        "act_number": (act_number or "").strip()[:MAX_SHORT_FIELD_LEN],
        "category": (category or "").strip().lower()[:MAX_SHORT_FIELD_LEN],
        "tags": tags,
        "language": language,
        "source_url": source_url,
        "gazette_ref": (gazette_ref or "").strip()[:200],
        "status_note": (status_note or "").strip()[:1000],
    }


def validate_pdf_bytes(file_bytes):
    """Cheap checks before parsing: real PDF signature, size bounds."""
    if not file_bytes:
        raise ValueError("That file is empty.")
    if b"%PDF-" not in file_bytes[:1024]:
        raise ValueError("That file isn't a PDF. Please upload a .pdf document.")


def _extract_text(file_bytes):
    try:
        reader = PdfReader(io.BytesIO(file_bytes))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as e:
        # Covers pypdf's PdfReadError/PdfStreamError/EmptyFileError and any
        # other "this isn't actually a valid PDF" case -- surfaced as a
        # ValueError so admin.py's existing `except ValueError` path shows
        # it as a clear flash message instead of a generic 500-style
        # "check the server logs" error.
        raise ValueError("That file doesn't appear to be a valid, readable PDF.") from e
    return "\n\n".join(pages).strip()


def store_pdf(file_bytes, filename, title, act_number="", category="", tags=None, language="",
              source_url="", gazette_ref="", status_note="", uploaded_by=""):
    """Insert a brand-new gazette document. Raises ValueError if a document
    with this exact title already exists -- use update_pdf for that instead,
    so callers can't accidentally create duplicates. Returns the number of
    characters extracted (0 means a scanned PDF with no text layer)."""
    if db.gazette is None:
        raise RuntimeError("No MongoDB connection configured.")

    meta = clean_metadata(title, act_number, category, tags, language, source_url, gazette_ref, status_note)
    validate_pdf_bytes(file_bytes)
    fs = _get_fs()
    if db.gazette.find_one({"title": meta["title"]}):
        raise ValueError(f"A document titled '{meta['title']}' already exists. Choose \"Update existing\" to replace it.")

    full_text = _extract_text(file_bytes)[:MAX_TEXT_LEN]
    file_id = fs.put(file_bytes, filename=filename, content_type="application/pdf")

    now = datetime.now(timezone.utc)
    db.gazette.insert_one({
        **meta,
        "kind": "official",
        "full_text": full_text,
        "pdf_file_id": file_id,
        "pdf_filename": filename,
        "created_by": uploaded_by,
        "updated_by": uploaded_by,
        "created_at": now,
        "updated_at": now,
    })
    logger.info("Stored new gazette document '%s' (%d chars extracted) by %s", meta["title"], len(full_text), uploaded_by)
    return len(full_text)


def store_text_entry(title, text, act_number="", category="", tags=None, language="", source_url="",
                     gazette_ref="", status_note="", kind="official", uploaded_by="", replace=False):
    """Create (or, with replace=True, update) a law entry from pasted text
    instead of a PDF -- e.g. when the official text is only available as a
    web page, or for a short summary that links to the official source."""
    if db.gazette is None:
        raise RuntimeError("No MongoDB connection configured.")
    meta = clean_metadata(title, act_number, category, tags, language, source_url, gazette_ref, status_note)
    text = (text or "").strip()
    if not text:
        raise ValueError("Please paste the text of the law (or a summary of it).")
    if len(text) > MAX_TEXT_LEN:
        raise ValueError("That text is too long.")
    if kind not in KINDS:
        kind = "official"

    now = datetime.now(timezone.utc)
    existing = db.gazette.find_one({"title": meta["title"]})
    if existing and not replace:
        raise ValueError(f"A document titled '{meta['title']}' already exists. Choose \"Update existing\" to replace it.")
    if not existing and replace:
        raise ValueError(f"No document titled '{meta['title']}' exists yet. Choose \"Add new\" instead.")

    fields = {**meta, "kind": kind, "full_text": text, "updated_by": uploaded_by, "updated_at": now}
    if existing:
        db.gazette.update_one({"_id": existing["_id"]}, {"$set": fields})
    else:
        db.gazette.insert_one({**fields, "created_by": uploaded_by, "created_at": now})
    logger.info("%s text entry '%s' by %s", "Updated" if existing else "Stored", meta["title"], uploaded_by)
    return len(text)


def update_pdf(title, file_bytes, filename, act_number=None, category=None, tags=None, language=None,
               source_url=None, gazette_ref=None, status_note=None, uploaded_by=""):
    """Replace an existing document's PDF and extracted text in place,
    keyed by title. Raises ValueError if no document with that title exists."""
    if db.gazette is None:
        raise RuntimeError("No MongoDB connection configured.")

    meta = clean_metadata(title, act_number, category, tags, language, source_url, gazette_ref, status_note)
    title = meta["title"]
    validate_pdf_bytes(file_bytes)
    fs = _get_fs()
    existing = db.gazette.find_one({"title": title})
    if not existing:
        raise ValueError(f"No document titled '{title}' exists yet. Use store_pdf to create it.")

    # Remove the old GridFS file before writing the new one, so we don't
    # accumulate orphaned versions every time someone re-uploads.
    old_file_id = existing.get("pdf_file_id")
    if old_file_id:
        try:
            fs.delete(old_file_id)
        except gridfs.errors.NoFile:
            pass

    full_text = _extract_text(file_bytes)[:MAX_TEXT_LEN]
    new_file_id = fs.put(file_bytes, filename=filename, content_type="application/pdf")

    update_fields = {
        "kind": "official",
        "full_text": full_text,
        "pdf_file_id": new_file_id,
        "pdf_filename": filename,
        "updated_by": uploaded_by,
        "updated_at": datetime.now(timezone.utc),
    }
    # Only overwrite metadata the admin actually filled in.
    for key in ("act_number", "category", "language", "source_url", "gazette_ref", "status_note"):
        if meta[key]:
            update_fields[key] = meta[key]
    if meta["tags"]:
        update_fields["tags"] = meta["tags"]

    db.gazette.update_one({"title": title}, {"$set": update_fields})
    logger.info("Updated gazette document '%s' (%d chars extracted) by %s", title, len(full_text), uploaded_by)
    return len(full_text)


def delete_document(title):
    if db.gazette is None:
        return False
    fs = _get_fs()
    existing = db.gazette.find_one({"title": title})
    if not existing:
        return False
    if existing.get("pdf_file_id"):
        try:
            fs.delete(existing["pdf_file_id"])
        except gridfs.errors.NoFile:
            pass
    db.gazette.delete_one({"title": title})
    return True


def list_documents():
    if db.gazette is None:
        return []
    return list(
        db.gazette.find({}, {"title": 1, "act_number": 1, "category": 1, "tags": 1, "language": 1, "updated_at": 1,
                             "pdf_filename": 1, "pdf_file_id": 1, "kind": 1, "source_url": 1, "updated_by": 1})
        .sort("updated_at", -1)
    )


def get_document(doc_id):
    """Fetch a single gazette entry by id -- for the "read this law" page
    that a citation chip or vault search result links to."""
    if db.gazette is None:
        return None
    try:
        object_id = ObjectId(doc_id)
    except (InvalidId, TypeError):
        return None
    return db.gazette.find_one({"_id": object_id})


def get_pdf_file(file_id):
    """Returns a GridOut object (has .read(), .filename, .content_type) or
    None if not found -- callers stream this back as the download response."""
    fs = _get_fs()
    if fs is None:
        return None
    try:
        return fs.get(file_id)
    except gridfs.errors.NoFile:
        return None


# ---------------------------------------------------------------------------
# Search + grounding for the chat endpoint.
# ---------------------------------------------------------------------------

def search_gazette(query, limit=3):
    """Return up to `limit` gazette entries relevant to `query`, best match
    first. Returns [] if there's no database connection or no matches."""
    if db.gazette is None or not query:
        return []
    try:
        cursor = (
            db.gazette.find(
                {"$text": {"$search": query}},
                {"score": {"$meta": "textScore"}, "title": 1, "act_number": 1, "full_text": 1},
            )
            .sort([("score", {"$meta": "textScore"})])
            .limit(limit)
        )
        return list(cursor)
    except Exception:
        logger.exception("Gazette search failed")
        return []


def _format_grounding(matches):
    lines = ["Relevant excerpts from the Official Gazette on file:"]
    for m in matches:
        title = m.get("title", "Untitled entry")
        act = m.get("act_number", "")
        text = (m.get("full_text") or "")[:1500]  # keep the prompt bounded
        header = f"- {title}" + (f" (Act {act})" if act else "")
        lines.append(f"{header}\n  {text}")
    return "\n".join(lines)


def build_grounding_context(query, limit=3):
    """Format matching gazette entries as a short block of extra context.
    Returns "" if nothing relevant was found."""
    matches = search_gazette(query, limit=limit)
    return _format_grounding(matches) if matches else ""


def search_and_ground(query, limit=3):
    """Like build_grounding_context, but also returns a compact
    {"title", "act_number", "id"} list of the same matches -- for surfacing
    "Sources" back to the client alongside the AI's answer, not just
    folding them into the prompt and hoping the model cites them. The id
    is what a citation chip links to for "read this law" (see get_document)."""
    matches = search_gazette(query, limit=limit)
    grounding = _format_grounding(matches) if matches else ""
    sources = [
        {"title": m.get("title", ""), "act_number": m.get("act_number", ""), "id": str(m["_id"])}
        for m in matches
    ]
    return grounding, sources


# ---------------------------------------------------------------------------
# The public "vault" -- lets anyone (a lawyer, or anyone else) search or
# browse the actual law library directly, independent of the AI chat, and
# filter by language. Distinct from search_gazette above: that one is
# tuned for AI-grounding (top 3, minimal fields); this one is tuned for a
# person browsing (more results, a readable snippet, optional language
# filter, and works with an empty query too -- just browse everything).
# ---------------------------------------------------------------------------

VAULT_SNIPPET_LENGTH = 220


def search_public(query="", language=None, limit=60, category=None):
    if db.gazette is None:
        return []

    mongo_filter = {}
    if language:
        mongo_filter["language"] = language
    if category:
        mongo_filter["category"] = category

    projection = {"title": 1, "act_number": 1, "category": 1, "language": 1, "full_text": 1, "updated_at": 1,
                  "kind": 1, "gazette_ref": 1}

    try:
        if query:
            mongo_filter["$text"] = {"$search": query}
            cursor = (
                db.gazette.find(mongo_filter, {**projection, "score": {"$meta": "textScore"}})
                .sort([("score", {"$meta": "textScore"})])
                .limit(limit)
            )
        else:
            cursor = db.gazette.find(mongo_filter, projection).sort("title", 1).limit(limit)
        results = list(cursor)
    except Exception:
        logger.exception("Vault search failed")
        return []

    for r in results:
        r["id"] = str(r["_id"])
        r["kind"] = r.get("kind") or "official"
        text = r.get("full_text") or ""
        r["snippet"] = (text[:VAULT_SNIPPET_LENGTH] + "…") if len(text) > VAULT_SNIPPET_LENGTH else text
    return results


def list_languages():
    """Distinct language values currently in use -- populates the vault's
    filter options from whatever's actually been tagged, rather than a
    hardcoded list that could drift from reality."""
    if db.gazette is None:
        return []
    return sorted(v for v in db.gazette.distinct("language") if v)


def list_categories():
    """Distinct categories in use, for the vault's filter chips."""
    if db.gazette is None:
        return []
    return sorted(v for v in db.gazette.distinct("category") if v)


# ---------------------------------------------------------------------------
# Starter library: summaries of Rwanda's main laws (data/rwanda_laws.json),
# each linking to where the official text can be read. Importing is safe to
# repeat: it only adds laws whose title isn't in the library yet, and never
# touches documents an admin has uploaded or edited.
# ---------------------------------------------------------------------------

def load_starter_library():
    with open(STARTER_LIBRARY_PATH, encoding="utf-8") as f:
        return json.load(f)


def _starter_text(law):
    parts = [law["summary"]]
    if law.get("status"):
        parts.append(f"Status: {law['status']}")
    if law.get("gazette"):
        parts.append(f"Published in: {law['gazette']}")
    parts.append("This is a summary prepared for Itegeko, not the official text. "
                 "Read the official text before relying on it.")
    return "\n\n".join(parts)


def seed_starter_library(uploaded_by="starter-library"):
    """Returns (added, skipped)."""
    if db.gazette is None:
        raise RuntimeError("No MongoDB connection configured.")
    added = skipped = 0
    for law in load_starter_library():
        if db.gazette.find_one({"title": law["title"]}, {"_id": 1}):
            skipped += 1
            continue
        store_text_entry(
            title=law["title"],
            text=_starter_text(law),
            act_number=law.get("act_number", ""),
            category=law.get("category", ""),
            tags=law.get("tags", []) + [law.get("act_number", "")],
            language="English",
            source_url=law.get("source_url", ""),
            gazette_ref=law.get("gazette", ""),
            status_note=law.get("status", ""),
            kind="summary",
            uploaded_by=uploaded_by,
        )
        added += 1
    logger.info("Starter library import: %d added, %d already present", added, skipped)
    return added, skipped
