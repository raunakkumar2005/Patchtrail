"""Search files for a regular expression in a process that can be killed.

Python cannot interrupt a running regular expression, so a pathological pattern
is only bounded by stopping the process that evaluates it. Reads a JSON request
on stdin and prints one match per line. Uses only the standard library because
it runs as an isolated script.
"""

import json
import re
import sys

MAX_FILE_BYTES = 2_000_000
MAX_LINE_CHARS = 500


def main() -> None:
    request = json.loads(sys.stdin.buffer.read())
    expression = re.compile(
        request["pattern"], 0 if request["case_sensitive"] else re.IGNORECASE
    )
    limit = request["max_results"]
    output = sys.stdout.buffer
    found = 0
    for name, path in request["files"]:
        try:
            with open(path, "rb") as file:
                data = file.read(MAX_FILE_BYTES + 1)
        except OSError as exc:
            output.write(f"Error reading {name}: {exc}\n".encode())
            continue
        if len(data) > MAX_FILE_BYTES or b"\0" in data[:8_000]:
            continue
        lines = data.decode("utf-8", errors="replace").split("\n")
        for number, line in enumerate(lines, start=1):
            line = line.rstrip("\r")
            if not line and number == len(lines):
                continue
            if expression.search(line):
                if len(line) > MAX_LINE_CHARS:
                    line = line[:MAX_LINE_CHARS] + "..."
                output.write(f"{name}:{number}:{line}\n".encode())
                found += 1
                if found >= limit:
                    output.write(f"[stopped after {limit} matches]\n".encode())
                    return
        output.flush()


if __name__ == "__main__":
    main()
