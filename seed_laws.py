"""Load the starter library of Rwandan law summaries into the Law Vault.

    python seed_laws.py

Needs MONGODB_URI (and MONGODB_DB_NAME if you use one) in the environment or
.env. Safe to run more than once: laws already in the library are skipped.
The same import is available to admins at /admin/documents.
"""
import logging
import sys

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import db
import gazette


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    db.init_db()
    if db.gazette is None:
        print("Could not connect to MongoDB. Set MONGODB_URI and try again.")
        return 1
    added, skipped = gazette.seed_starter_library(uploaded_by="seed_laws.py")
    print(f"Done: {added} added, {skipped} already in the library.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
