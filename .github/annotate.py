"""Turns a failed pytest run's output into GitHub annotations: the API shows those to anyone, the job log only to
someone signed in. One annotation per failed test (its short traceback), plus the run's summary."""
import re
import sys

text = open(sys.argv[1], encoding="utf-8", errors="replace").read().replace("\r", "")
blocks = [b for b in re.split(r"(?m)^(?=_{3,} \S)", text) if b.startswith("_")]
for b in blocks[:8] + [text[-3000:]]:
    b = b[-6000:].encode("ascii", "backslashreplace").decode()  # ASCII: the runner's console is cp1252
    b = b.replace("%", "%25").replace("\n", "%0A")
    print(f"::error title=pytest::{b}")
