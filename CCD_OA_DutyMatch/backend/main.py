import shutil
import tempfile
from pathlib import Path
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend.priority_engine import (
    compute_backend_slots,
    get_active_duty_for_slot,
    get_ranked_prs,
    get_weekday_from_date,
)
from database.init_db import get_connection, import_pr_excel, init_database

app = FastAPI(title="CCD OA Duty Match API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
def on_startup():
    init_database()


# =============================================================================
# PYDANTIC REQUEST SCHEMAS
# =============================================================================
class CreateEventPayload(BaseModel):
    spoc_id: str = "SPOC_01"
    company_name: str
    duty_date: str
    oa_start_hour: str
    oa_end_hour: str
    reporting_before_mins: int = 30
    venue: str = ""
    pr_reporting_venue: str = ""
    pr_ids: list[str]


class UpdateEventPayload(BaseModel):
    company_name: str
    duty_date: str
    oa_start_hour: str
    oa_end_hour: str
    reporting_before_mins: int = 30
    venue: str = ""
    pr_reporting_venue: str = ""
    duty_ids: list[int]


class AttendancePayload(BaseModel):
    attendance: str | None  # 'present', 'absent', or None


class SubstituteCreatePayload(BaseModel):
    duty_id: int
    from_pr_id: str
    to_pr_id: str


class SubstituteRejectPayload(BaseModel):
    reject_reason: str


class TimetableTogglePayload(BaseModel):
    day_of_week: str
    slot: str
    status: str  # 'Busy' or 'Free'


# =============================================================================
# 1. PRIORITY LIST & EVENT CREATION / EDIT / CANCELLATION (SPOC & ADMIN)
# =============================================================================
@app.get("/priority-list")
def priority_list(
    day: str = Query("Mon", example="Mon"),
    duty_date: str | None = Query(None, example="2026-12-07"),
    oa_start_hour: str | None = Query(None, example="11"),
    oa_end_hour: str | None = Query(None, example="12"),
    reporting_before_mins: int = Query(30),
    slots: list[str] | None = Query(None),
    spoc_id: str | None = Query(None),
    company_name: str | None = Query(None),
    is_admin: bool = Query(False),
):
    resolved_day = get_weekday_from_date(duty_date) if duty_date else day.strip().capitalize()[:3]
    if oa_start_hour and oa_end_hour:
        resolved_slots = compute_backend_slots(oa_start_hour, oa_end_hour, reporting_before_mins)
    else:
        resolved_slots = [str(s).strip() for s in (slots or ["10", "11"])]

    return {
        "day": resolved_day,
        "duty_date": duty_date,
        "slots": resolved_slots,
        "prs": get_ranked_prs(
            day=resolved_day,
            slots=resolved_slots,
            duty_date=duty_date,
            spoc_id=spoc_id,
            company_name=company_name,
            is_admin=is_admin,
        ),
    }


@app.post("/events")
def create_oa_event(payload: CreateEventPayload):
    if not payload.pr_ids:
        raise HTTPException(status_code=400, detail="Select at least 1 PR before creating the event")

    day_clean = get_weekday_from_date(payload.duty_date)
    slots = compute_backend_slots(payload.oa_start_hour, payload.oa_end_hour, payload.reporting_before_mins)
    slot_csv = ",".join(slots)
    created_ids = []

    with get_connection() as conn:
        for pr_id in payload.pr_ids:
            if not conn.execute("SELECT 1 FROM prs WHERE id = ?;", (pr_id,)).fetchone():
                raise HTTPException(status_code=404, detail=f"PR {pr_id} not found")
            if get_active_duty_for_slot(conn, pr_id, payload.duty_date, day_clean, slots):
                raise HTTPException(status_code=409, detail=f"PR {pr_id} already has an overlapping duty")

            cur = conn.execute(
                """
                INSERT INTO duty_history (
                    spoc_id, original_pr_id, pr_id, company_name, duty_date, day_of_week,
                    oa_start_hour, oa_end_hour, reporting_before_mins, venue, pr_reporting_venue,
                    slot, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending');
                """,
                (
                    payload.spoc_id,
                    pr_id,
                    pr_id,
                    payload.company_name.strip(),
                    payload.duty_date,
                    day_clean,
                    str(payload.oa_start_hour),
                    str(payload.oa_end_hour),
                    int(payload.reporting_before_mins),
                    payload.venue.strip(),
                    payload.pr_reporting_venue.strip(),
                    slot_csv,
                ),
            )
            created_ids.append(cur.lastrowid)

    return {"status": "created", "duty_ids": created_ids, "notify_pr_ids": payload.pr_ids}


@app.put("/events")
def update_oa_event(payload: UpdateEventPayload):
    day_clean = get_weekday_from_date(payload.duty_date)
    slots = compute_backend_slots(payload.oa_start_hour, payload.oa_end_hour, payload.reporting_before_mins)
    slot_csv = ",".join(slots)

    with get_connection() as conn:
        for duty_id in payload.duty_ids:
            conn.execute(
                """
                UPDATE duty_history
                SET company_name = ?, duty_date = ?, day_of_week = ?,
                    oa_start_hour = ?, oa_end_hour = ?, reporting_before_mins = ?,
                    venue = ?, pr_reporting_venue = ?, slot = ?
                WHERE id = ?;
                """,
                (
                    payload.company_name.strip(),
                    payload.duty_date,
                    day_clean,
                    str(payload.oa_start_hour),
                    str(payload.oa_end_hour),
                    int(payload.reporting_before_mins),
                    payload.venue.strip(),
                    payload.pr_reporting_venue.strip(),
                    slot_csv,
                    duty_id,
                ),
            )
    return {"status": "updated", "duty_ids": payload.duty_ids}


@app.delete("/events")
def cancel_oa_event(duty_ids: list[int] = Query(...)):
    cancelled_prs = []
    with get_connection() as conn:
        for duty_id in duty_ids:
            row = conn.execute("SELECT pr_id FROM duty_history WHERE id = ?;", (duty_id,)).fetchone()
            if row:
                cancelled_prs.append(row["pr_id"])
            conn.execute("UPDATE duty_history SET status = 'cancelled' WHERE id = ?;", (duty_id,))
            conn.execute(
                "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND status = 'pending';",
                (duty_id,),
            )
    return {"status": "cancelled", "notify_cancelled_pr_ids": cancelled_prs}


# =============================================================================
# 2. DUTY ACTIONS (ACCEPT, ATTENDANCE, COMPLETE, LIST)
# =============================================================================
@app.get("/duties")
def get_duties(spoc_id: str | None = None, pr_id: str | None = None):
    with get_connection() as conn:
        if spoc_id:
            rows = conn.execute(
                "SELECT * FROM duty_history WHERE spoc_id = ? ORDER BY id DESC;", (spoc_id,)
            ).fetchall()
        elif pr_id:
            rows = conn.execute(
                "SELECT * FROM duty_history WHERE pr_id = ? OR original_pr_id = ? ORDER BY id DESC;",
                (pr_id, pr_id),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM duty_history ORDER BY id DESC;").fetchall()
    return [dict(r) for r in rows]


@app.post("/duties/{duty_id}/accept")
def accept_spoc_duty(duty_id: int):
    with get_connection() as conn:
        duty = conn.execute("SELECT * FROM duty_history WHERE id = ?;", (duty_id,)).fetchone()
        if not duty:
            raise HTTPException(status_code=404, detail="Duty not found")
        conn.execute("UPDATE duty_history SET status = 'accepted' WHERE id = ?;", (duty_id,))
        conn.execute(
            "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND status = 'pending';",
            (duty_id,),
        )
    return {"status": "accepted", "duty_id": duty_id, "notify_spoc_id": duty["spoc_id"]}


@app.patch("/duties/{duty_id}/attendance")
def mark_duty_attendance(duty_id: int, payload: AttendancePayload):
    if payload.attendance not in ("present", "absent", None):
        raise HTTPException(status_code=400, detail="Attendance must be 'present', 'absent', or null")
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE duty_history SET attendance = ? WHERE id = ?;",
            (payload.attendance, duty_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Duty not found")
    return {"status": "updated", "duty_id": duty_id, "attendance": payload.attendance}


@app.post("/duties/{duty_id}/complete")
def complete_duty(duty_id: int):
    with get_connection() as conn:
        duty = conn.execute("SELECT * FROM duty_history WHERE id = ?;", (duty_id,)).fetchone()
        if not duty:
            raise HTTPException(status_code=404, detail="Duty not found")
        final_attendance = duty["attendance"] or "present"
        conn.execute(
            "UPDATE duty_history SET status = 'completed', attendance = ? WHERE id = ?;",
            (final_attendance, duty_id),
        )
        conn.execute(
            "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND status = 'pending';",
            (duty_id,),
        )
    return {"status": "completed", "duty_id": duty_id, "attendance": final_attendance}


# =============================================================================
# 3. PEER-TO-PEER SUBSTITUTE REQUESTS (MAX 3 ACTIVE, AUTO-REJECT ON OVERLAP)
# =============================================================================
@app.get("/substitute-requests")
def list_substitute_requests(pr_id: str | None = None):
    with get_connection() as conn:
        if pr_id:
            rows = conn.execute(
                """
                SELECT * FROM substitute_requests
                WHERE from_pr_id = ? OR to_pr_id = ?
                ORDER BY id DESC;
                """,
                (pr_id, pr_id),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM substitute_requests ORDER BY id DESC;").fetchall()
    return [dict(r) for r in rows]


@app.post("/substitute-requests")
def create_substitute_request(payload: SubstituteCreatePayload):
    if payload.from_pr_id == payload.to_pr_id:
        raise HTTPException(status_code=400, detail="Cannot request yourself as a substitute")

    with get_connection() as conn:
        duty = conn.execute("SELECT * FROM duty_history WHERE id = ?;", (payload.duty_id,)).fetchone()
        if not duty:
            raise HTTPException(status_code=404, detail="Duty not found")

        active_count = conn.execute(
            """
            SELECT COUNT(*) FROM substitute_requests
            WHERE duty_id = ? AND from_pr_id = ? AND status = 'pending';
            """,
            (payload.duty_id, payload.from_pr_id),
        ).fetchone()[0]
        if active_count >= 3:
            raise HTTPException(status_code=400, detail="Maximum 3 active substitute requests reached")

        slots = [s.strip() for s in duty["slot"].split(",") if s.strip()]
        if get_active_duty_for_slot(conn, payload.to_pr_id, duty["duty_date"], duty["day_of_week"], slots):
            raise HTTPException(status_code=409, detail="Target PR is not available for this slot")

        cur = conn.execute(
            """
            INSERT INTO substitute_requests (duty_id, from_pr_id, to_pr_id, status)
            VALUES (?, ?, ?, 'pending');
            """,
            (payload.duty_id, payload.from_pr_id, payload.to_pr_id),
        )
    return {"status": "pending", "request_id": cur.lastrowid, "notify_pr_id": payload.to_pr_id}


@app.post("/substitute-requests/{request_id}/accept")
def accept_substitute_request(request_id: int):
    with get_connection() as conn:
        req = conn.execute("SELECT * FROM substitute_requests WHERE id = ?;", (request_id,)).fetchone()
        if not req or req["status"] != "pending":
            raise HTTPException(status_code=404, detail="Pending substitute request not found")

        duty = conn.execute("SELECT * FROM duty_history WHERE id = ?;", (req["duty_id"],)).fetchone()
        if not duty:
            raise HTTPException(status_code=404, detail="Duty not found")

        accepting_pr_id = req["to_pr_id"]
        duty_slots = set(s.strip() for s in duty["slot"].split(",") if s.strip())

        # 1. Mark accepted & cancel competing peer requests for the same duty
        conn.execute("UPDATE substitute_requests SET status = 'accepted' WHERE id = ?;", (request_id,))
        conn.execute(
            "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND id != ? AND status = 'pending';",
            (duty["id"], request_id),
        )

        # 2. Auto-reject any other overlapping pending requests sent to accepting_pr_id
        other_incoming = conn.execute(
            """
            SELECT sr.id, dh.duty_date, dh.day_of_week, dh.slot
            FROM substitute_requests sr
            JOIN duty_history dh ON dh.id = sr.duty_id
            WHERE sr.to_pr_id = ? AND sr.id != ? AND sr.status = 'pending';
            """,
            (accepting_pr_id, request_id),
        ).fetchall()

        auto_rejected = 0
        for other in other_incoming:
            same_day = other["duty_date"] == duty["duty_date"]
            other_slots = set(s.strip() for s in other["slot"].split(",") if s.strip())
            if same_day and (duty_slots & other_slots):
                conn.execute(
                    """
                    UPDATE substitute_requests
                    SET status = 'auto_rejected', reject_reason = 'Rejected because PR is already assigned'
                    WHERE id = ?;
                    """,
                    (other["id"],),
                )
                auto_rejected += 1

        # 3. Transfer duty ownership
        conn.execute(
            """
            UPDATE duty_history
            SET pr_id = ?, passed_to_pr_id = ?, status = 'accepted'
            WHERE id = ?;
            """,
            (accepting_pr_id, accepting_pr_id, duty["id"]),
        )

    return {
        "status": "accepted",
        "auto_rejected_count": auto_rejected,
        "notify_requesting_pr_id": req["from_pr_id"],
        "notify_spoc_id": duty["spoc_id"],
    }


@app.post("/substitute-requests/{request_id}/reject")
def reject_substitute_request(request_id: int, payload: SubstituteRejectPayload):
    reason = payload.reject_reason.strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Reject reason is mandatory")

    with get_connection() as conn:
        cur = conn.execute(
            """
            UPDATE substitute_requests
            SET status = 'rejected', reject_reason = ?
            WHERE id = ? AND status = 'pending';
            """,
            (reason, request_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Pending substitute request not found")
    return {"status": "rejected", "request_id": request_id}


@app.post("/substitute-requests/{request_id}/cancel")
def cancel_substitute_request(request_id: int):
    with get_connection() as conn:
        req = conn.execute("SELECT * FROM substitute_requests WHERE id = ?;", (request_id,)).fetchone()
        if not req or req["status"] != "pending":
            raise HTTPException(status_code=404, detail="Pending substitute request not found")
        conn.execute("UPDATE substitute_requests SET status = 'cancelled' WHERE id = ?;", (request_id,))
    return {"status": "cancelled", "notify_cancelled_pr_id": req["to_pr_id"]}


# =============================================================================
# 4. ADMIN HUB ENDPOINTS (MON–SUN SCHEDULE EDITOR & DEPT-WISE DUTY LEAVE LIST)
# =============================================================================
@app.get("/admin/prs/{pr_id}/timetable")
def get_pr_timetable(pr_id: str):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT day_of_week, slot FROM timetables WHERE pr_id = ?;", (pr_id,)
        ).fetchall()
    schedule: dict[str, dict[str, str]] = {d: {} for d in ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]}
    for r in rows:
        schedule.setdefault(r["day_of_week"], {})[r["slot"]] = "Busy"
    return {"pr_id": pr_id, "timetable": schedule}


@app.patch("/admin/prs/{pr_id}/timetable")
def toggle_pr_timetable_slot(pr_id: str, payload: TimetableTogglePayload):
    day_clean = payload.day_of_week.strip().capitalize()[:3]
    slot_clean = str(payload.slot).strip()
    status_clean = payload.status.strip().capitalize()

    with get_connection() as conn:
        if not conn.execute("SELECT 1 FROM prs WHERE id = ?;", (pr_id,)).fetchone():
            raise HTTPException(status_code=404, detail="PR not found")

        if status_clean == "Busy":
            conn.execute(
                "INSERT OR IGNORE INTO timetables (pr_id, day_of_week, slot) VALUES (?, ?, ?);",
                (pr_id, day_clean, slot_clean),
            )
        else:
            conn.execute(
                "DELETE FROM timetables WHERE pr_id = ? AND day_of_week = ? AND slot = ?;",
                (pr_id, day_clean, slot_clean),
            )
    return {"pr_id": pr_id, "day_of_week": day_clean, "slot": slot_clean, "status": status_clean}


@app.get("/admin/duty-leave")
def get_department_duty_leave(
    target: str = Query("prs", pattern="^(spocs|prs)$"),
    branch: str = Query("ALL"),
):
    with get_connection() as conn:
        if target == "spocs":
            query = """
                SELECT dh.spoc_id, s.name AS spoc_name, s.roll_number, COALESCE(s.branch, 'CCD') AS branch,
                       dh.company_name, dh.duty_date, dh.oa_start_hour, dh.oa_end_hour, dh.reporting_before_mins
                FROM duty_history dh
                LEFT JOIN spocs s ON s.id = dh.spoc_id
                WHERE dh.status = 'completed'
                  AND (? = 'ALL' OR COALESCE(s.branch, 'CCD') = ?)
                GROUP BY dh.spoc_id, dh.company_name, dh.duty_date, dh.oa_start_hour, dh.oa_end_hour
                ORDER BY dh.duty_date DESC;
            """
            rows = conn.execute(query, (branch, branch)).fetchall()
        else:
            query = """
                SELECT dh.id AS duty_id, dh.pr_id, p.name AS pr_name, COALESCE(p.branch, 'B.Tech') AS branch,
                       dh.company_name, dh.duty_date, dh.oa_start_hour, dh.oa_end_hour,
                       dh.reporting_before_mins, COALESCE(dh.attendance, 'present') AS attendance
                FROM duty_history dh
                JOIN prs p ON p.id = dh.pr_id
                WHERE dh.status = 'completed'
                  AND COALESCE(dh.attendance, 'present') != 'absent'
                  AND (? = 'ALL' OR COALESCE(p.branch, 'B.Tech') = ?)
                ORDER BY dh.duty_date DESC;
            """
            rows = conn.execute(query, (branch, branch)).fetchall()

    return {"target": target, "branch": branch, "records": [dict(r) for r in rows]}


@app.post("/upload-timetables")
async def upload_timetables(files: list[UploadFile] = File(...)):
    imported = []
    for file in files:
        if not file.filename.endswith(".xlsx"):
            raise HTTPException(status_code=400, detail=f"{file.filename} must be .xlsx")
        with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
            shutil.copyfileobj(file.file, tmp)
            tmp_path = Path(tmp.name)
        try:
            imported.append(import_pr_excel(tmp_path, pr_id_override=Path(file.filename).stem))
        finally:
            tmp_path.unlink(missing_ok=True)
    return {"imported": imported}


from datetime import datetime
import shutil
import tempfile
from pathlib import Path
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend.priority_engine import (
    compute_backend_slots,
    get_active_duty_for_slot,
    get_ranked_prs,
    get_weekday_from_date,
)
from database.init_db import get_connection, import_pr_excel, init_database

app = FastAPI(title="CCD OA Duty Match API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
def on_startup():
    init_database()


@app.get("/users")
def list_users():
    """Return all registered SPOCs, PRs, and Admin metadata for frontend login & selectors."""
    with get_connection() as conn:
        spocs = [dict(r) for r in conn.execute("SELECT * FROM spocs ORDER BY id;").fetchall()]
        prs = []
        for row in conn.execute("SELECT * FROM prs ORDER BY id;").fetchall():
            pr_dict = dict(row)
            completed = conn.execute(
                """
                SELECT COUNT(*) FROM duty_history
                WHERE pr_id = ? AND status = 'completed' AND COALESCE(attendance, 'present') != 'absent';
                """,
                (pr_dict["id"],),
            ).fetchone()[0]
            pr_dict["completed_duties"] = completed
            prs.append(pr_dict)
    return {
        "admin": {
            "id": "ADMIN_01",
            "name": "CCD Coordinator (Admin)",
            "roll_number": "NITC-CCD-ADMIN",
            "branch": "Training & Placement (CCD)",
            "email": "ccd.admin@nitc.ac.in",
            "phone": "+91 94470 11223",
        },
        "spocs": spocs,
        "prs": prs,
    }


@app.post("/duties/sync-lifecycle")
def sync_duty_lifecycle():
    """Automatically mark past OA duties as completed (defaulting unmarked attendance to present)."""
    now = datetime.now()
    today_iso = now.strftime("%Y-%m-%d")
    current_hour = now.hour + (now.minute / 60.0)
    completed_count = 0

    with get_connection() as conn:
        active_rows = conn.execute(
            "SELECT * FROM duty_history WHERE status IN ('pending', 'accepted');"
        ).fetchall()
        for row in active_rows:
            d_date = (row["duty_date"] or "").strip()
            end_h = float(row["oa_end_hour"] or 24)
            is_past = (d_date and d_date < today_iso) or (d_date == today_iso and current_hour >= end_h)
            if is_past:
                final_att = row["attendance"] or "present"
                conn.execute(
                    "UPDATE duty_history SET status = 'completed', attendance = ? WHERE id = ?;",
                    (final_att, row["id"]),
                )
                conn.execute(
                    "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND status = 'pending';",
                    (row["id"],),
                )
                completed_count += 1

    return {"status": "synced", "auto_completed": completed_count}


# =============================================================================
# PYDANTIC REQUEST SCHEMAS
# =============================================================================
class CreateEventPayload(BaseModel):
    spoc_id: str = "SPOC_01"
    company_name: str
    duty_date: str
    oa_start_hour: str
    oa_end_hour: str
    reporting_before_mins: int = 30
    venue: str = ""
    pr_reporting_venue: str = ""
    pr_ids: list[str]


class UpdateEventPayload(BaseModel):
    company_name: str
    duty_date: str
    oa_start_hour: str
    oa_end_hour: str
    reporting_before_mins: int = 30
    venue: str = ""
    pr_reporting_venue: str = ""
    duty_ids: list[int]


class AttendancePayload(BaseModel):
    attendance: str | None  # 'present', 'absent', or None


class SubstituteCreatePayload(BaseModel):
    duty_id: int
    from_pr_id: str
    to_pr_id: str


class SubstituteRejectPayload(BaseModel):
    reject_reason: str


class TimetableTogglePayload(BaseModel):
    day_of_week: str
    slot: str
    status: str  # 'Busy' or 'Free'


# =============================================================================
# 1. PRIORITY LIST & EVENT CREATION / EDIT / CANCELLATION (SPOC & ADMIN)
# =============================================================================
@app.get("/priority-list")
def priority_list(
    day: str = Query("Mon", example="Mon"),
    duty_date: str | None = Query(None, example="2026-12-07"),
    oa_start_hour: str | None = Query(None, example="11"),
    oa_end_hour: str | None = Query(None, example="12"),
    reporting_before_mins: int = Query(30),
    slots: list[str] | None = Query(None),
    spoc_id: str | None = Query(None),
    company_name: str | None = Query(None),
    is_admin: bool = Query(False),
):
    resolved_day = get_weekday_from_date(duty_date) if duty_date else day.strip().capitalize()[:3]
    if oa_start_hour and oa_end_hour:
        resolved_slots = compute_backend_slots(oa_start_hour, oa_end_hour, reporting_before_mins)
    else:
        resolved_slots = [str(s).strip() for s in (slots or ["10", "11"])]

    return {
        "day": resolved_day,
        "duty_date": duty_date,
        "slots": resolved_slots,
        "prs": get_ranked_prs(
            day=resolved_day,
            slots=resolved_slots,
            duty_date=duty_date,
            spoc_id=spoc_id,
            company_name=company_name,
            is_admin=is_admin,
        ),
    }


@app.post("/events")
def create_oa_event(payload: CreateEventPayload):
    if not payload.pr_ids:
        raise HTTPException(status_code=400, detail="Select at least 1 PR before creating the event")

    day_clean = get_weekday_from_date(payload.duty_date)
    slots = compute_backend_slots(payload.oa_start_hour, payload.oa_end_hour, payload.reporting_before_mins)
    slot_csv = ",".join(slots)
    created_ids = []

    with get_connection() as conn:
        for pr_id in payload.pr_ids:
            if not conn.execute("SELECT 1 FROM prs WHERE id = ?;", (pr_id,)).fetchone():
                raise HTTPException(status_code=404, detail=f"PR {pr_id} not found")
            if get_active_duty_for_slot(conn, pr_id, payload.duty_date, day_clean, slots):
                raise HTTPException(status_code=409, detail=f"PR {pr_id} already has an overlapping duty")

            cur = conn.execute(
                """
                INSERT INTO duty_history (
                    spoc_id, original_pr_id, pr_id, company_name, duty_date, day_of_week,
                    oa_start_hour, oa_end_hour, reporting_before_mins, venue, pr_reporting_venue,
                    slot, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending');
                """,
                (
                    payload.spoc_id,
                    pr_id,
                    pr_id,
                    payload.company_name.strip(),
                    payload.duty_date,
                    day_clean,
                    str(payload.oa_start_hour),
                    str(payload.oa_end_hour),
                    int(payload.reporting_before_mins),
                    payload.venue.strip(),
                    payload.pr_reporting_venue.strip(),
                    slot_csv,
                ),
            )
            created_ids.append(cur.lastrowid)

    return {"status": "created", "duty_ids": created_ids, "notify_pr_ids": payload.pr_ids}


@app.put("/events")
def update_oa_event(payload: UpdateEventPayload):
    day_clean = get_weekday_from_date(payload.duty_date)
    slots = compute_backend_slots(payload.oa_start_hour, payload.oa_end_hour, payload.reporting_before_mins)
    slot_csv = ",".join(slots)

    with get_connection() as conn:
        for duty_id in payload.duty_ids:
            conn.execute(
                """
                UPDATE duty_history
                SET company_name = ?, duty_date = ?, day_of_week = ?,
                    oa_start_hour = ?, oa_end_hour = ?, reporting_before_mins = ?,
                    venue = ?, pr_reporting_venue = ?, slot = ?
                WHERE id = ?;
                """,
                (
                    payload.company_name.strip(),
                    payload.duty_date,
                    day_clean,
                    str(payload.oa_start_hour),
                    str(payload.oa_end_hour),
                    int(payload.reporting_before_mins),
                    payload.venue.strip(),
                    payload.pr_reporting_venue.strip(),
                    slot_csv,
                    duty_id,
                ),
            )
    return {"status": "updated", "duty_ids": payload.duty_ids}


@app.delete("/events")
def cancel_oa_event(duty_ids: list[int] = Query(...)):
    cancelled_prs = []
    with get_connection() as conn:
        for duty_id in duty_ids:
            row = conn.execute("SELECT pr_id FROM duty_history WHERE id = ?;", (duty_id,)).fetchone()
            if row:
                cancelled_prs.append(row["pr_id"])
            conn.execute("UPDATE duty_history SET status = 'cancelled' WHERE id = ?;", (duty_id,))
            conn.execute(
                "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND status = 'pending';",
                (duty_id,),
            )
    return {"status": "cancelled", "notify_cancelled_pr_ids": cancelled_prs}


# =============================================================================
# 2. DUTY ACTIONS (ACCEPT, ATTENDANCE, COMPLETE, LIST)
# =============================================================================
@app.get("/duties")
def get_duties(spoc_id: str | None = None, pr_id: str | None = None):
    with get_connection() as conn:
        if spoc_id:
            rows = conn.execute(
                "SELECT * FROM duty_history WHERE spoc_id = ? ORDER BY id DESC;", (spoc_id,)
            ).fetchall()
        elif pr_id:
            rows = conn.execute(
                "SELECT * FROM duty_history WHERE pr_id = ? OR original_pr_id = ? ORDER BY id DESC;",
                (pr_id, pr_id),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM duty_history ORDER BY id DESC;").fetchall()
    return [dict(r) for r in rows]


@app.post("/duties/{duty_id}/accept")
def accept_spoc_duty(duty_id: int):
    with get_connection() as conn:
        duty = conn.execute("SELECT * FROM duty_history WHERE id = ?;", (duty_id,)).fetchone()
        if not duty:
            raise HTTPException(status_code=404, detail="Duty not found")
        conn.execute("UPDATE duty_history SET status = 'accepted' WHERE id = ?;", (duty_id,))
        conn.execute(
            "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND status = 'pending';",
            (duty_id,),
        )
    return {"status": "accepted", "duty_id": duty_id, "notify_spoc_id": duty["spoc_id"]}


@app.patch("/duties/{duty_id}/attendance")
def mark_duty_attendance(duty_id: int, payload: AttendancePayload):
    if payload.attendance not in ("present", "absent", None):
        raise HTTPException(status_code=400, detail="Attendance must be 'present', 'absent', or null")
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE duty_history SET attendance = ? WHERE id = ?;",
            (payload.attendance, duty_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Duty not found")
    return {"status": "updated", "duty_id": duty_id, "attendance": payload.attendance}


@app.post("/duties/{duty_id}/complete")
def complete_duty(duty_id: int):
    with get_connection() as conn:
        duty = conn.execute("SELECT * FROM duty_history WHERE id = ?;", (duty_id,)).fetchone()
        if not duty:
            raise HTTPException(status_code=404, detail="Duty not found")
        final_attendance = duty["attendance"] or "present"
        conn.execute(
            "UPDATE duty_history SET status = 'completed', attendance = ? WHERE id = ?;",
            (final_attendance, duty_id),
        )
        conn.execute(
            "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND status = 'pending';",
            (duty_id,),
        )
    return {"status": "completed", "duty_id": duty_id, "attendance": final_attendance}


# =============================================================================
# 3. PEER-TO-PEER SUBSTITUTE REQUESTS (MAX 3 ACTIVE, AUTO-REJECT ON OVERLAP)
# =============================================================================
@app.get("/substitute-requests")
def list_substitute_requests(pr_id: str | None = None):
    with get_connection() as conn:
        if pr_id:
            rows = conn.execute(
                """
                SELECT * FROM substitute_requests
                WHERE from_pr_id = ? OR to_pr_id = ?
                ORDER BY id DESC;
                """,
                (pr_id, pr_id),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM substitute_requests ORDER BY id DESC;").fetchall()
    return [dict(r) for r in rows]


@app.post("/substitute-requests")
def create_substitute_request(payload: SubstituteCreatePayload):
    if payload.from_pr_id == payload.to_pr_id:
        raise HTTPException(status_code=400, detail="Cannot request yourself as a substitute")

    with get_connection() as conn:
        duty = conn.execute("SELECT * FROM duty_history WHERE id = ?;", (payload.duty_id,)).fetchone()
        if not duty:
            raise HTTPException(status_code=404, detail="Duty not found")

        active_count = conn.execute(
            """
            SELECT COUNT(*) FROM substitute_requests
            WHERE duty_id = ? AND from_pr_id = ? AND status = 'pending';
            """,
            (payload.duty_id, payload.from_pr_id),
        ).fetchone()[0]
        if active_count >= 3:
            raise HTTPException(status_code=400, detail="Maximum 3 active substitute requests reached")

        slots = [s.strip() for s in duty["slot"].split(",") if s.strip()]
        if get_active_duty_for_slot(conn, payload.to_pr_id, duty["duty_date"], duty["day_of_week"], slots):
            raise HTTPException(status_code=409, detail="Target PR is not available for this slot")

        cur = conn.execute(
            """
            INSERT INTO substitute_requests (duty_id, from_pr_id, to_pr_id, status)
            VALUES (?, ?, ?, 'pending');
            """,
            (payload.duty_id, payload.from_pr_id, payload.to_pr_id),
        )
    return {"status": "pending", "request_id": cur.lastrowid, "notify_pr_id": payload.to_pr_id}


@app.post("/substitute-requests/{request_id}/accept")
def accept_substitute_request(request_id: int):
    with get_connection() as conn:
        req = conn.execute("SELECT * FROM substitute_requests WHERE id = ?;", (request_id,)).fetchone()
        if not req or req["status"] != "pending":
            raise HTTPException(status_code=404, detail="Pending substitute request not found")

        duty = conn.execute("SELECT * FROM duty_history WHERE id = ?;", (req["duty_id"],)).fetchone()
        if not duty:
            raise HTTPException(status_code=404, detail="Duty not found")

        accepting_pr_id = req["to_pr_id"]
        duty_slots = set(s.strip() for s in duty["slot"].split(",") if s.strip())

        # 1. Mark accepted & cancel competing peer requests for the same duty
        conn.execute("UPDATE substitute_requests SET status = 'accepted' WHERE id = ?;", (request_id,))
        conn.execute(
            "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND id != ? AND status = 'pending';",
            (duty["id"], request_id),
        )

        # 2. Auto-reject any other overlapping pending requests sent to accepting_pr_id
        other_incoming = conn.execute(
            """
            SELECT sr.id, dh.duty_date, dh.day_of_week, dh.slot
            FROM substitute_requests sr
            JOIN duty_history dh ON dh.id = sr.duty_id
            WHERE sr.to_pr_id = ? AND sr.id != ? AND sr.status = 'pending';
            """,
            (accepting_pr_id, request_id),
        ).fetchall()

        auto_rejected = 0
        for other in other_incoming:
            same_day = other["duty_date"] == duty["duty_date"]
            other_slots = set(s.strip() for s in other["slot"].split(",") if s.strip())
            if same_day and (duty_slots & other_slots):
                conn.execute(
                    """
                    UPDATE substitute_requests
                    SET status = 'auto_rejected', reject_reason = 'Rejected because PR is already assigned'
                    WHERE id = ?;
                    """,
                    (other["id"],),
                )
                auto_rejected += 1

        # 3. Transfer duty ownership
        conn.execute(
            """
            UPDATE duty_history
            SET pr_id = ?, passed_to_pr_id = ?, status = 'accepted'
            WHERE id = ?;
            """,
            (accepting_pr_id, accepting_pr_id, duty["id"]),
        )

    return {
        "status": "accepted",
        "auto_rejected_count": auto_rejected,
        "notify_requesting_pr_id": req["from_pr_id"],
        "notify_spoc_id": duty["spoc_id"],
    }


@app.post("/substitute-requests/{request_id}/reject")
def reject_substitute_request(request_id: int, payload: SubstituteRejectPayload):
    reason = payload.reject_reason.strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Reject reason is mandatory")

    with get_connection() as conn:
        cur = conn.execute(
            """
            UPDATE substitute_requests
            SET status = 'rejected', reject_reason = ?
            WHERE id = ? AND status = 'pending';
            """,
            (reason, request_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Pending substitute request not found")
    return {"status": "rejected", "request_id": request_id}


@app.post("/substitute-requests/{request_id}/cancel")
def cancel_substitute_request(request_id: int):
    with get_connection() as conn:
        req = conn.execute("SELECT * FROM substitute_requests WHERE id = ?;", (request_id,)).fetchone()
        if not req or req["status"] != "pending":
            raise HTTPException(status_code=404, detail="Pending substitute request not found")
        conn.execute("UPDATE substitute_requests SET status = 'cancelled' WHERE id = ?;", (request_id,))
    return {"status": "cancelled", "notify_cancelled_pr_id": req["to_pr_id"]}


# =============================================================================
# 4. ADMIN HUB ENDPOINTS (MON–SUN SCHEDULE EDITOR & DEPT-WISE DUTY LEAVE LIST)
# =============================================================================
@app.get("/admin/prs/{pr_id}/timetable")
def get_pr_timetable(pr_id: str):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT day_of_week, slot FROM timetables WHERE pr_id = ?;", (pr_id,)
        ).fetchall()
    schedule: dict[str, dict[str, str]] = {d: {} for d in ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]}
    for r in rows:
        schedule.setdefault(r["day_of_week"], {})[r["slot"]] = "Busy"
    return {"pr_id": pr_id, "timetable": schedule}


@app.patch("/admin/prs/{pr_id}/timetable")
def toggle_pr_timetable_slot(pr_id: str, payload: TimetableTogglePayload):
    day_clean = payload.day_of_week.strip().capitalize()[:3]
    slot_clean = str(payload.slot).strip()
    status_clean = payload.status.strip().capitalize()

    with get_connection() as conn:
        if not conn.execute("SELECT 1 FROM prs WHERE id = ?;", (pr_id,)).fetchone():
            raise HTTPException(status_code=404, detail="PR not found")

        if status_clean == "Busy":
            conn.execute(
                "INSERT OR IGNORE INTO timetables (pr_id, day_of_week, slot) VALUES (?, ?, ?);",
                (pr_id, day_clean, slot_clean),
            )
        else:
            conn.execute(
                "DELETE FROM timetables WHERE pr_id = ? AND day_of_week = ? AND slot = ?;",
                (pr_id, day_clean, slot_clean),
            )
    return {"pr_id": pr_id, "day_of_week": day_clean, "slot": slot_clean, "status": status_clean}


@app.get("/admin/duty-leave")
def get_department_duty_leave(
    target: str = Query("prs", pattern="^(spocs|prs)$"),
    branch: str = Query("ALL"),
):
    with get_connection() as conn:
        if target == "spocs":
            query = """
                SELECT dh.spoc_id, s.name AS spoc_name, s.roll_number, COALESCE(s.branch, 'CCD') AS branch,
                       dh.company_name, dh.duty_date, dh.oa_start_hour, dh.oa_end_hour, dh.reporting_before_mins
                FROM duty_history dh
                LEFT JOIN spocs s ON s.id = dh.spoc_id
                WHERE dh.status = 'completed'
                  AND (? = 'ALL' OR COALESCE(s.branch, 'CCD') = ?)
                GROUP BY dh.spoc_id, dh.company_name, dh.duty_date, dh.oa_start_hour, dh.oa_end_hour
                ORDER BY dh.duty_date DESC;
            """
            rows = conn.execute(query, (branch, branch)).fetchall()
        else:
            query = """
                SELECT dh.id AS duty_id, dh.pr_id, p.name AS pr_name, COALESCE(p.branch, 'B.Tech') AS branch,
                       dh.company_name, dh.duty_date, dh.oa_start_hour, dh.oa_end_hour,
                       dh.reporting_before_mins, COALESCE(dh.attendance, 'present') AS attendance
                FROM duty_history dh
                JOIN prs p ON p.id = dh.pr_id
                WHERE dh.status = 'completed'
                  AND COALESCE(dh.attendance, 'present') != 'absent'
                  AND (? = 'ALL' OR COALESCE(p.branch, 'B.Tech') = ?)
                ORDER BY dh.duty_date DESC;
            """
            rows = conn.execute(query, (branch, branch)).fetchall()

    return {"target": target, "branch": branch, "records": [dict(r) for r in rows]}


@app.post("/upload-timetables")
async def upload_timetables(files: list[UploadFile] = File(...)):
    imported = []
    for file in files:
        if not file.filename.endswith(".xlsx"):
            raise HTTPException(status_code=400, detail=f"{file.filename} must be .xlsx")
        with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as tmp:
            shutil.copyfileobj(file.file, tmp)
            tmp_path = Path(tmp.name)
        try:
            imported.append(import_pr_excel(tmp_path, pr_id_override=Path(file.filename).stem))
        finally:
            tmp_path.unlink(missing_ok=True)
    return {"imported": imported}


# =============================================================================
# 5. FRONTEND USER DIRECTORY & LIFECYCLE SYNC HELPERS
# =============================================================================
@app.get("/users")
def list_portal_users():
    """Return all registered SPOCs, PRs, and Admin metadata for frontend login & selectors."""
    with get_connection() as conn:
        spocs = [dict(r) for r in conn.execute("SELECT * FROM spocs ORDER BY id;").fetchall()]
        prs = []
        for row in conn.execute("SELECT * FROM prs ORDER BY id;").fetchall():
            pr_dict = dict(row)
            completed = conn.execute(
                """
                SELECT COUNT(*) FROM duty_history
                WHERE pr_id = ? AND status = 'completed' AND COALESCE(attendance, 'present') != 'absent';
                """,
                (pr_dict["id"],),
            ).fetchone()[0]
            pr_dict["completed_duties"] = completed
            prs.append(pr_dict)
    return {
        "admin": {
            "id": "ADMIN_01",
            "name": "CCD Coordinator (Admin)",
            "roll_number": "NITC-CCD-ADMIN",
            "branch": "Training & Placement (CCD)",
            "email": "ccd.admin@nitc.ac.in",
            "phone": "+91 94470 11223",
        },
        "spocs": spocs,
        "prs": prs,
    }


@app.post("/duties/sync-lifecycle")
def sync_duty_lifecycle():
    """Automatically mark past OA duties as completed (defaulting unmarked attendance to present)."""
    now = datetime.now()
    today_iso = now.strftime("%Y-%m-%d")
    current_hour = now.hour + (now.minute / 60.0)
    completed_count = 0

    with get_connection() as conn:
        active_rows = conn.execute(
            "SELECT * FROM duty_history WHERE status IN ('pending', 'accepted');"
        ).fetchall()
        for row in active_rows:
            d_date = (row["duty_date"] or "").strip()
            end_h = float(row["oa_end_hour"] or 24)
            is_past = (d_date and d_date < today_iso) or (d_date == today_iso and current_hour >= end_h)
            if is_past:
                final_att = row["attendance"] or "present"
                conn.execute(
                    "UPDATE duty_history SET status = 'completed', attendance = ? WHERE id = ?;",
                    (final_att, row["id"]),
                )
                conn.execute(
                    "UPDATE substitute_requests SET status = 'cancelled' WHERE duty_id = ? AND status = 'pending';",
                    (row["id"],),
                )
                completed_count += 1

    return {"status": "synced", "auto_completed": completed_count}