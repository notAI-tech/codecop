"""Code that runs once per deployment or by hand, told by its path."""

import re

# code that runs once per deployment or by hand: schema and data migrations, seeds, backfills. Its statements are
# "nothing to gain: runs once" (never asked about, never given an index); the path decides over an area's verdict
RUNS_ONCE_PATH = re.compile(r"(^|/)(migrations?|migrate|db/migrate|seeds?|seeders?|seeding|backfills?|data[-_]migrations?)/|"
                            r"(^|/)migrations\.rs$|(^|/)[^/]*(?:backfill|seed|[-_.]migration)[^/]*\.\w+$", re.I)
