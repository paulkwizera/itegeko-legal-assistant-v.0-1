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
import logging
from datetime import datetime, timezone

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


def store_pdf(file_bytes, filename, title, act_number="", category="", tags=None, language=""):
    """Insert a brand-new gazette document. Raises ValueError if a document
    with this exact title already exists -- use update_pdf for that instead,
    so callers can't accidentally create duplicates."""
    if db.gazette is None:
        raise RuntimeError("No MongoDB connection configured.")

    fs = _get_fs()
    if db.gazette.find_one({"title": title}):
        raise ValueError(f"A document titled '{title}' already exists. Use update_pdf to replace it.")

    full_text = _extract_text(file_bytes)
    file_id = fs.put(file_bytes, filename=filename, content_type="application/pdf")

    db.gazette.insert_one({
        "title": title,
        "act_number": act_number,
        "category": category,
        "tags": tags or [],
        "language": language,
        "full_text": full_text,
        "pdf_file_id": file_id,
        "pdf_filename": filename,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    })
    logger.info("Stored new gazette document '%s' (%d chars extracted)", title, len(full_text))
    return file_id


def update_pdf(title, file_bytes, filename, act_number=None, category=None, tags=None, language=None):
    """Replace an existing document's PDF and extracted text in place,
    keyed by title. Raises ValueError if no document with that title exists."""
    if db.gazette is None:
        raise RuntimeError("No MongoDB connection configured.")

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

    full_text = _extract_text(file_bytes)
    new_file_id = fs.put(file_bytes, filename=filename, content_type="application/pdf")

    update_fields = {
        "full_text": full_text,
        "pdf_file_id": new_file_id,
        "pdf_filename": filename,
        "updated_at": datetime.now(timezone.utc),
    }
    if act_number is not None:
        update_fields["act_number"] = act_number
    if category is not None:
        update_fields["category"] = category
    if tags is not None:
        update_fields["tags"] = tags
    if language is not None:
        update_fields["language"] = language

    db.gazette.update_one({"title": title}, {"$set": update_fields})
    logger.info("Updated gazette document '%s' (%d chars extracted)", title, len(full_text))
    return new_file_id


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
        db.gazette.find({}, {"title": 1, "act_number": 1, "category": 1, "tags": 1, "language": 1, "updated_at": 1, "pdf_filename": 1})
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


def search_public(query="", language=None, limit=20):
    if db.gazette is None:
        return []

    mongo_filter = {}
    if language:
        mongo_filter["language"] = language

    projection = {"title": 1, "act_number": 1, "category": 1, "language": 1, "full_text": 1, "updated_at": 1}

    try:
        if query:
            mongo_filter["$text"] = {"$search": query}
            cursor = (
                db.gazette.find(mongo_filter, {**projection, "score": {"$meta": "textScore"}})
                .sort([("score", {"$meta": "textScore"})])
                .limit(limit)
            )
        else:
            cursor = db.gazette.find(mongo_filter, projection).sort("updated_at", -1).limit(limit)
        results = list(cursor)
    except Exception:
        logger.exception("Vault search failed")
        return []

    for r in results:
        r["id"] = str(r["_id"])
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
