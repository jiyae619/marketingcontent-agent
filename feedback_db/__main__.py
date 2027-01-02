"""python3 -m feedback_db [stats]: create the database, or print totals."""

import sys

from . import DB_PATH, init_db, stats_by_platform

init_db()
if len(sys.argv) > 1 and sys.argv[1] == "stats":
    for row in stats_by_platform():
        print(
            f"{row['platform']:10} gens={row['generations']:4} "
            f"copies={row['copies']:4} avg_eval={row['avg_eval']:.1f}"
        )
else:
    print(f"feedback DB initialized at {DB_PATH}")
