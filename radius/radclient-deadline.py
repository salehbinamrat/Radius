"""Local, guarded correction to the pinned FreeRADIUS radclient only.

Upstream 00abf778c6c0af0320879c2b1ade9cf252a42506, src/main/radclient.c.
For a single attempt, tries=1 and retries=1. The wake expression used
zero remaining seconds even though the outstanding attempt still has a
reply window. Crossing a wall-clock second can then break out of the
loop without incrementing lost, yielding a successful empty summary.
Retain send_one_packet's existing timeout/accounting and retry semantics.
"""
from pathlib import Path
import sys

OLD = "this->timestamp + ((int) timeout) * (retries - this->tries)"
NEW = "this->timestamp + ((int) timeout) * (retries - this->tries + 1)"
EARLY = """\t\t\tif (wake < now) {
\t\t\t\tbreak;
\t\t\t}"""
CHECK = """\t\t\tif (wake < now) {
\t\t\t\t/* Let send_one_packet account for expired requests. */
\t\t\t\tcontinue;
\t\t\t}"""


def transform(source):
    # Both comparisons and assignments in the two wake calculation sites.
    if source.count(OLD) != 4 or source.count(EARLY) != 1:
        raise ValueError("Unexpected pinned radclient deadline layout")
    for guard in ("request->timestamp = time(NULL);", "request->tries = 1;",
                  "if (request->tries == retries)", "stats.lost++;",
                  "if ((stats.lost > 0) || (stats.failed > 0))"):
        if guard not in source:
            raise ValueError("Unexpected pinned radclient retry contract")
    return source.replace(OLD, NEW).replace(EARLY, CHECK, 1)


if __name__ == "__main__":
    path = Path(sys.argv[1])
    path.write_text(transform(path.read_text(encoding="utf-8")), encoding="utf-8")
