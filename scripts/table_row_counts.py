"""Fail if any business table has fewer than MIN rows."""
import os
import sys
from sqlalchemy import text

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app import create_app
from app.extensions import db

MIN = 3
app = create_app()
with app.app_context():
    low = []
    for name in sorted(db.metadata.tables):
        n = db.session.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar()
        flag = "OK " if n >= MIN else "LOW"
        print(f"{flag} {name:28s} {n:6d}")
        if n < MIN:
            low.append(name)
    print(f"\n{len(db.metadata.tables)} tables, {len(low)} below {MIN} rows")
    sys.exit(1 if low else 0)
