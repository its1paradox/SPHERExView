"""Private recipe index. Scientific products live on the mounted data volume."""
from contextlib import closing, contextmanager
from functools import lru_cache
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import time
from typing import Literal

from pydantic import BaseModel, Field


class FieldView(BaseModel):
    ra: float = Field(ge=0, lt=360)
    dec: float = Field(ge=-90, le=90)
    size: float = Field(gt=0, le=7200)
    survey: Literal["wide", "deep"]
    release: Literal["all", "dr1", "qr3", "qr2"]
    hash: str = Field(default="", max_length=6000, pattern=r"^(#.*)?$")


@lru_cache(maxsize=1)
def version():
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(path.read_bytes())
    for name in ("numpy", "scipy", "astropy", "photutils", "astroquery", "pyvo", "reproject"):
        digest.update(importlib.metadata.version(name).encode())
    return digest.hexdigest()


def recipe_key(name, arguments):
    raw = json.dumps([version(), name, arguments], sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


@contextmanager
def database():
    from .research import root
    folder = root()
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / 'library.sqlite3', timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS products (
            owner TEXT, target TEXT, tool TEXT, recipe TEXT, product TEXT,
            view TEXT, checked REAL, PRIMARY KEY(owner,target,tool,recipe))""")
        yield db


def publish(path, tool, recipe, product, view, incomplete=False):
    checked = time.time()
    metadata = {**view.model_dump(), 'incomplete': bool(incomplete)}
    with database() as db:
        db.execute("INSERT OR REPLACE INTO products VALUES (?,?,?,?,?,?,?)",
                   (path.parent.name, path.name, tool, recipe, product, json.dumps(metadata), checked))
    return checked


def lookup(path, tool, recipe):
    with database() as db:
        row = db.execute("SELECT product, checked FROM products WHERE owner=? AND target=? AND tool=? AND recipe=?",
                         (path.parent.name, path.name, tool, recipe)).fetchone()
    return row


def history(who):
    from .research import target_path
    with database() as db:
        rows = db.execute("SELECT * FROM products WHERE owner=? ORDER BY checked DESC", (who,)).fetchall()
    targets = {}
    seen = set()
    for row in rows:
        spec = json.loads(row['view'])
        view = spec.pop('hash')
        incomplete = spec.pop('incomplete', False)
        target = targets.setdefault(row['target'], dict(id=row['target'], **spec, tools={}, visited_at=row['checked']))
        view_id = (row['target'], row['tool'], view)
        if view_id in seen:
            continue
        seen.add(view_id)
        path = target_path(who, row['target'])
        product = (path/'comparisons'/row['product']/'overview.json' if row['tool']=='detectors'
                   else path/'responses'/(row['product']+'.json'))
        status = ('incomplete' if incomplete else 'saved') if product.is_file() else 'expired'
        summary = dict(hash=view, checked_at=row['checked'], remote=True, status=status)
        tool = target['tools'].setdefault(row['tool'], {**summary, 'recipes': []})
        tool['recipes'].append(summary)
    return list(targets.values())


def forget(path):
    with database() as db:
        db.execute("DELETE FROM products WHERE owner=? AND target=?", (path.parent.name, path.name))


def current_responses(path):
    with database() as db:
        rows = db.execute("SELECT product FROM products WHERE owner=? AND target=? AND tool='timeline'",
                          (path.parent.name, path.name))
        return {row['product'] for row in rows}
