import os
import subprocess
import sys


def test_api_starts_with_sentry_enabled():
    """A Sentry option the installed SDK rejects would take the whole API down."""
    env = {**os.environ, "SENTRY_DSN": "https://key@localhost/1"}
    result = subprocess.run(
        [sys.executable, "-c", "import api.main as m; assert m.HAS_MODULES, m.IMPORT_ERROR"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
