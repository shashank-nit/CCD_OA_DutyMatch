import sqlite3
from pathlib import Path
import openpyxl

DB_PATH = Path(__file__).parent / "ccd_duty.db"


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column_def: str) -> None:
    col_name = column_def.split()[0]
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table});").fetchall()}
    if col_name not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_def};")


def init_database() -> None:
    with get_connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS spocs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                roll_number TEXT NOT NULL,
                branch TEXT NOT NULL DEFAULT 'CCD',
                email TEXT,
                phone TEXT
            );

            CREATE TABLE IF NOT EXISTS prs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                branch TEXT NOT NULL DEFAULT 'B.Tech',
                email TEXT,
                phone TEXT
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
                spoc_id TEXT NOT NULL DEFAULT 'SPOC_01',
                original_pr_id TEXT,
                pr_id TEXT NOT NULL,
                company_name TEXT NOT NULL,
                duty_date TEXT NOT NULL,
                day_of_week TEXT NOT NULL DEFAULT 'Mon',
                oa_start_hour TEXT NOT NULL DEFAULT '11',
                oa_end_hour TEXT NOT NULL DEFAULT '12',
                reporting_before_mins INTEGER NOT NULL DEFAULT 30,
                venue TEXT DEFAULT '',
                pr_reporting_venue TEXT DEFAULT '',
                slot TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'completed', 'cancelled')),
                attendance TEXT CHECK (attendance IN ('present', 'absent') OR attendance IS NULL),
                passed_to_pr_id TEXT,
                FOREIGN KEY (pr_id) REFERENCES prs(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS substitute_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                duty_id INTEGER NOT NULL,
                from_pr_id TEXT NOT NULL,
                to_pr_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'auto_rejected', 'cancelled')),
                reject_reason TEXT,
                FOREIGN KEY (duty_id) REFERENCES duty_history(id) ON DELETE CASCADE,
                FOREIGN KEY (from_pr_id) REFERENCES prs(id) ON DELETE CASCADE,
                FOREIGN KEY (to_pr_id) REFERENCES prs(id) ON DELETE CASCADE
            );
            """
        )

        # Safe column migrations for pre-existing ccd_duty.db files
        _ensure_column(conn, "prs", "branch TEXT NOT NULL DEFAULT 'B.Tech'")
        _ensure_column(conn, "prs", "email TEXT")
        _ensure_column(conn, "prs", "phone TEXT")
        _ensure_column(conn, "duty_history", "spoc_id TEXT NOT NULL DEFAULT 'SPOC_01'")
        _ensure_column(conn, "duty_history", "original_pr_id TEXT")
        _ensure_column(conn, "duty_history", "day_of_week TEXT NOT NULL DEFAULT 'Mon'")
        _ensure_column(conn, "duty_history", "oa_start_hour TEXT NOT NULL DEFAULT '11'")
        _ensure_column(conn, "duty_history", "oa_end_hour TEXT NOT NULL DEFAULT '12'")
        _ensure_column(conn, "duty_history", "reporting_before_mins INTEGER NOT NULL DEFAULT 30")
        _ensure_column(conn, "duty_history", "venue TEXT DEFAULT ''")
        _ensure_column(conn, "duty_history", "pr_reporting_venue TEXT DEFAULT ''")
        _ensure_column(conn, "duty_history", "attendance TEXT")
        _ensure_column(conn, "duty_history", "passed_to_pr_id TEXT")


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