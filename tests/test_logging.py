import os
import re
import subprocess
import sys
from pathlib import Path

CONFIG = Path(__file__).parent.parent / "app" / "logging.json"

# Logs through the container's configuration in a separate process, so this test's logging stays untouched.
SCRIPT = """
import json, logging, logging.config, sys
logging.config.dictConfig(json.load(open(sys.argv[1])))
logging.getLogger("uvicorn.error").info("Sharing user Alice")
logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "10.0.0.2:1234", "GET", "/health", "1.1", 200)
"""


def run(tz):
    env = dict(os.environ, TZ=tz)
    result = subprocess.run([sys.executable, "-c", SCRIPT, str(CONFIG)], env=env, capture_output=True, text=True,
                            check=True)
    return result.stderr.strip(), result.stdout.strip()


def test_log_lines_start_with_local_time():
    stamp = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} "
    error, access = run("Europe/Rome")
    assert re.fullmatch(stamp + r"\+0[12]00 INFO: +Sharing user Alice", error), error
    assert re.fullmatch(stamp + r'\+0[12]00 INFO: +10\.0\.0\.2:1234 - "GET /health HTTP/1\.1" 200 OK', access), access
    assert run("UTC")[0].split()[2] == "+0000"
