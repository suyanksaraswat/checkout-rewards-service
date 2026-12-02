"""Block until the stack's /api/health answers 200 (used by `make up` and `make e2e`)."""

import os
import sys
import time
import urllib.request

URL = os.environ.get("BASE_URL", "http://localhost:8000") + "/api/health"

for _ in range(90):
    try:
        with urllib.request.urlopen(URL, timeout=2) as response:
            if response.status == 200:
                print("healthy")
                sys.exit(0)
    except OSError:
        pass
    time.sleep(2)
sys.exit(f"stack did not become healthy at {URL}")
