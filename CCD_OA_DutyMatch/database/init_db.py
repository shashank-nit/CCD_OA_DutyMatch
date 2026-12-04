import sqlite3
from pathlib import Path
import openpyxl

DB_PATH = Path(__file__).parent / "ccd_duty.db"


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_database() -> None:
    with get_connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS prs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS timetables (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pr_id TEXT NOT NULL,
                day_of_week TEXT NOT NULL,
                slot TEXT NOT NULL,
                FOREIGN KEY (pr_id) REFERENCES prs(id) ON DELETE CASCADE,
                UNIQUE (pr_id, day_of_week, slot)
            );
            CREATE TABLE IF NOT EXISTS duty_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pr_id TEXT NOT NULL,
                company_name TEXT,
                duty_date TEXT NOT NULL,
                slot TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('completed', 'cancelled', 'assigned')),
                FOREIGN KEY (pr_id) REFERENCES prs(id) ON DELETE CASCADE
            );
            """
        )


def import_pr_excel(xlsx_path: str | Path, pr_id_override: str | None = None) -> dict:
    path = Path(xlsx_path)
    pr_id = (pr_id_override or path.stem).strip()
    rows = list(openpyxl.load_workbook(path, data_only=True).active.iter_rows(values_only=True))
    if not rows:
        return {"pr_id": pr_id, "busy_slots": 0}

    hours = {
        idx: str(int(val)) if isinstance(val, (int, float)) else str(val).strip()
        for idx, val in enumerate(rows[0][1:], start=1)
        if val is not None
    }

    inserted = 0
    with get_connection() as conn:
        conn.execute("INSERT OR IGNORE INTO prs (id, name) VALUES (?, ?);", (pr_id, pr_id))
        conn.execute("DELETE FROM timetables WHERE pr_id = ?;", (pr_id,))
        for row in rows[1:]:
            if not row or not row[0]:
                continue
            day = str(row[0]).strip().capitalize()[:3]
            for idx, slot in hours.items():
                if idx < len(row) and str(row[idx]).strip().lower() == "busy":
                    inserted += conn.execute(
                        "INSERT OR IGNORE INTO timetables (pr_id, day_of_week, slot) VALUES (?, ?, ?);",
                        (pr_id, day, slot),
                    ).rowcount

    return {"pr_id": pr_id, "busy_slots": inserted}


if __name__ == "__main__":
    init_database()
    sheets = sorted(Path(__file__).parent.glob("pr_sheets/*.xlsx"))
    print([import_pr_excel(f) for f in sheets if not f.name.startswith("~$")])