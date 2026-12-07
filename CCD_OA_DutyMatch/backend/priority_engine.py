from datetime import datetime
from database.init_db import get_connection

WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def get_weekday_from_date(duty_date: str) -> str:
    try:
        dt = datetime.strptime(duty_date.strip(), "%Y-%m-%d")
        return WEEKDAY_NAMES[dt.weekday()]
    except ValueError:
        return "Mon"


def compute_backend_slots(oa_start_hour: str, oa_end_hour: str, reporting_before_mins: int = 30) -> list[str]:
    start_h = int(oa_start_hour)
    end_h = max(start_h + 1, int(oa_end_hour))
    first_hour = max(8, start_h - 1) if int(reporting_before_mins) > 0 else start_h
    return [str(h) for h in range(first_hour, end_h)]


def _slots_overlap(slots_a: list[str], slots_b: list[str]) -> bool:
    return bool(set(slots_a) & set(slots_b))


def get_active_duty_for_slot(conn, pr_id: str, duty_date: str, day_clean: str, slots_clean: list[str]) -> dict | None:
    rows = conn.execute(
        """
        SELECT * FROM duty_history
        WHERE pr_id = ?
          AND status IN ('pending', 'accepted')
          AND (duty_date = ? OR (duty_date = '' AND day_of_week = ?));
        """,
        (pr_id, duty_date, day_clean),
    ).fetchall()

    for r in rows:
        existing_slots = [s.strip() for s in r["slot"].split(",") if s.strip()]
        if _slots_overlap(existing_slots, slots_clean):
            return dict(r)
    return None


def get_ranked_prs(
    day: str,
    slots: list[str],
    duty_date: str | None = None,
    spoc_id: str | None = None,
    company_name: str | None = None,
    is_admin: bool = False,
) -> list[dict]:
    day_clean = get_weekday_from_date(duty_date) if duty_date else day.strip().capitalize()[:3]
    slots_clean = [str(s).strip() for s in slots]

    eligible_prs = []
    busy_array = []
    prev_duties = []

    with get_connection() as conn:
        all_prs = [dict(r) for r in conn.execute("SELECT id, name, branch FROM prs ORDER BY id;").fetchall()]

        for pr in all_prs:
            active_duty = get_active_duty_for_slot(conn, pr["id"], duty_date or "", day_clean, slots_clean)
            is_assigned_to_this_event = False
            if active_duty:
                same_company = company_name and active_duty["company_name"].strip() == company_name.strip()
                same_owner = is_admin or (spoc_id and active_duty["spoc_id"] == spoc_id)
                if same_company and same_owner:
                    is_assigned_to_this_event = True
                else:
                    # Already assigned to another SPOC/event in this overlapping window -> exclude
                    continue

            timetable_busy = sum(
                1
                for s in slots_clean
                if conn.execute(
                    "SELECT 1 FROM timetables WHERE pr_id = ? AND day_of_week = ? AND slot = ?;",
                    (pr["id"], day_clean, s),
                ).fetchone()
            )
            completed_count = conn.execute(
                """
                SELECT COUNT(*) FROM duty_history
                WHERE pr_id = ? AND status = 'completed' AND COALESCE(attendance, 'present') != 'absent';
                """,
                (pr["id"],),
            ).fetchone()[0]

            eligible_prs.append(
                {
                    **pr,
                    "is_assigned_to_this_event": is_assigned_to_this_event,
                    "active_duty_id": active_duty["id"] if is_assigned_to_this_event else None,
                }
            )
            busy_array.append(timetable_busy)
            prev_duties.append(completed_count)

    # Bubble Sort: ascending busy slots, tie-breaker ascending completed duties
    n = len(eligible_prs)
    for i in range(n):
        for j in range(n - i - 1):
            if (busy_array[j], prev_duties[j]) > (busy_array[j + 1], prev_duties[j + 1]):
                busy_array[j], busy_array[j + 1] = busy_array[j + 1], busy_array[j]
                prev_duties[j], prev_duties[j + 1] = prev_duties[j + 1], prev_duties[j]
                eligible_prs[j], eligible_prs[j + 1] = eligible_prs[j + 1], eligible_prs[j]

    return [
        {
            "id": eligible_prs[i]["id"],
            "name": eligible_prs[i]["name"],
            "branch": eligible_prs[i]["branch"],
            "busy_slots": busy_array[i],
            "completed_duties": prev_duties[i],
            "status_color": "green" if busy_array[i] == 0 else "red",
            "is_assigned_to_this_event": eligible_prs[i]["is_assigned_to_this_event"],
            "active_duty_id": eligible_prs[i]["active_duty_id"],
        }
        for i in range(n)
    ]