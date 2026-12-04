from database.init_db import get_connection


def get_ranked_prs(day: str, slots: list[str]) -> list[dict]:
    day_clean = day.strip().capitalize()[:3]
    slots_clean = [str(s).strip() for s in slots]

    with get_connection() as conn:
        prs = [dict(r) for r in conn.execute("SELECT id, name FROM prs ORDER BY id;").fetchall()]
        busy_array = [
            sum(
                1
                for s in slots_clean
                if conn.execute(
                    "SELECT 1 FROM timetables WHERE pr_id = ? AND day_of_week = ? AND slot = ?;",
                    (pr["id"], day_clean, s),
                ).fetchone()
            )
            for pr in prs
        ]
        prev_duties = [
            conn.execute(
                "SELECT COUNT(*) FROM duty_history WHERE pr_id = ? AND status = 'completed';",
                (pr["id"],),
            ).fetchone()[0]
            for pr in prs
        ]

    # Bubble Sort: ascending busy slots, tie-breaker ascending completed duties
    n = len(prs)
    for i in range(n):
        for j in range(n - i - 1):
            if (busy_array[j], prev_duties[j]) > (busy_array[j + 1], prev_duties[j + 1]):
                busy_array[j], busy_array[j + 1] = busy_array[j + 1], busy_array[j]
                prev_duties[j], prev_duties[j + 1] = prev_duties[j + 1], prev_duties[j]
                prs[j], prs[j + 1] = prs[j + 1], prs[j]

    return [
        {
            "id": prs[i]["id"],
            "name": prs[i]["name"],
            "busy_slots": busy_array[i],
            "completed_duties": prev_duties[i],
            "status_color": "green" if busy_array[i] == 0 else "red",
        }
        for i in range(n)
    ]