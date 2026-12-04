import shutil
import tempfile
from pathlib import Path
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend.priority_engine import get_ranked_prs
from database.init_db import get_connection, import_pr_excel, init_database

app = FastAPI(title="CCD OA Duty Match API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
def on_startup():
    init_database()


class AssignDuty(BaseModel):
    pr_id: str
    company_name: str
    duty_date: str
    slots: list[str]


class DutyStatus(BaseModel):
    status: str  # 'completed' or 'cancelled'


@app.get("/priority-list")
def priority_list(day: str = Query(..., example="Mon"), slots: list[str] = Query(..., example=["10", "11"])):
    return {
        "day": day.strip().capitalize()[:3],
        "slots": [str(s).strip() for s in slots],
        "prs": get_ranked_prs(day, slots),
    }


@app.post("/assign-duty")
def assign_duty(payload: AssignDuty):
    with get_connection() as conn:
        if not conn.execute("SELECT 1 FROM prs WHERE id = ?;", (payload.pr_id,)).fetchone():
            raise HTTPException(status_code=404, detail="PR not found")
        cur = conn.execute(
            "INSERT INTO duty_history (pr_id, company_name, duty_date, slot, status) VALUES (?, ?, ?, ?, 'assigned');",
            (payload.pr_id, payload.company_name, payload.duty_date, ",".join(payload.slots)),
        )
    return {"status": "assigned", "duty_id": cur.lastrowid}


@app.patch("/duties/{duty_id}")
def update_duty(duty_id: int, payload: DutyStatus):
    if payload.status not in ("completed", "cancelled"):
        raise HTTPException(status_code=400, detail="Use 'completed' or 'cancelled'")
    with get_connection() as conn:
        cur = conn.execute("UPDATE duty_history SET status = ? WHERE id = ?;", (payload.status, duty_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Duty not found")
    return {"status": payload.status, "duty_id": duty_id}


@app.get("/duties")
def get_duties():
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM duty_history ORDER BY id DESC;").fetchall()
    return [dict(r) for r in rows]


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