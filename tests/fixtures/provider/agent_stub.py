"""A stand-in agent CLI for the provider replay tests (T92): prints a recorded response and exits with its code."""
import json
import sys
import time

fixture = json.load(open(sys.argv[1], encoding="utf-8"))
out = fixture["output"].replace("{reset_epoch}", str(int(time.time() + fixture.get("reset_in_s", 0))))
stream = sys.stderr if fixture.get("stream") == "stderr" else sys.stdout
stream.write(out)
stream.flush()
sys.exit(int(fixture.get("exit_code", 1)))
