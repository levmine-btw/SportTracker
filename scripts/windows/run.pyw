import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
try:
    from sporttracker.cli import main

    code = main(["--root", str(ROOT), "--scheduled", sys.argv[1]])
except Exception as exc:
    code = 1
    logs = ROOT / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / "startup.log").open("a", encoding="utf-8") as stream:
        stream.write(f"{datetime.now().isoformat()} {type(exc).__name__}\n")
raise SystemExit(code)
