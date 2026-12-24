"""Opt-in, local project notes for Nyx. No audio or credentials are stored."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3

_SECRET = re.compile(
    r"(?i)(?:api[_ -]?key|password|passwd|secret|access[_ -]?token)\s*[:=]\s*\S+"
    r"|(?:sk-[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,})"
    r"|bearer\s+[A-Za-z0-9._-]{16,}"
)
_LABEL = re.compile(r"^[\w .()'-]{1,80}$", re.UNICODE)


def _default_db() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share"))
    return base / "Nyx" / "context.sqlite3"


def _label(value: str, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    value = value.strip()
    if not _LABEL.fullmatch(value):
        raise ValueError(f"Invalid {field}; use a short name without paths")
    return value


def _fact(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1200 or "\0" in value:
        raise ValueError("Fact must contain 1-1200 characters")
    value = value.strip()
    if _SECRET.search(value):
        raise ValueError("Credentials and secret-like values cannot be saved")
    return value


def run(op: str, project: str, key: str = "", text: str = "", db_path: str | Path | None = None) -> dict:
    """Remember, recall or forget an explicitly approved project fact."""
    if op not in ("remember", "recall", "forget", "clear"):
        raise ValueError("Unsupported memory operation")
    project = _label(project, "project")
    db_file = Path(db_path) if db_path is not None else _default_db()
    if db_file.exists() and db_file.is_symlink():
        raise PermissionError("Memory database symlinks are refused")
    db_file.parent.mkdir(parents=True, exist_ok=True)
    if db_file.is_symlink():
        raise PermissionError("Memory database symlinks are refused")
    if op in ("remember", "forget"):
        key = _label(key, "key")
    elif op == "recall" and key:
        key = _label(key, "key")

    db = sqlite3.connect(db_file, timeout=3)
    try:
        with db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute(
                "CREATE TABLE IF NOT EXISTS project_facts "
                "(project TEXT NOT NULL, key TEXT NOT NULL, fact TEXT NOT NULL, "
                "PRIMARY KEY(project, key))"
            )
            if op == "clear":
                removed = db.execute(
                    "DELETE FROM project_facts WHERE project=?", (project,)
                ).rowcount
                return {"status": "cleared", "project": project, "removed": removed}
            if op == "remember":
                fact = _fact(text)
                db.execute(
                    "INSERT INTO project_facts(project, key, fact) VALUES(?, ?, ?) "
                    "ON CONFLICT(project, key) DO UPDATE SET fact=excluded.fact",
                    (project, key, fact),
                )
                return {"status": "saved", "project": project, "key": key}
            if op == "forget":
                removed = db.execute(
                    "DELETE FROM project_facts WHERE project=? AND key=?", (project, key)
                ).rowcount
                return {"status": "forgotten" if removed else "not_found", "removed": removed}
            if key:
                rows = db.execute(
                    "SELECT key, fact FROM project_facts WHERE project=? AND key=?",
                    (project, key),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT key, fact FROM project_facts WHERE project=? ORDER BY key LIMIT 20",
                    (project,),
                ).fetchall()
        return {"status": "recalled", "project": project,
                "items": [{"key": name, "text": fact} for name, fact in rows]}
    finally:
        db.close()
