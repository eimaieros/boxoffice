import subprocess
import sys

from django.conf import settings


def test_nothing_is_imported_unless_there_is_somewhere_to_send_traces():
    """In a fresh interpreter, because this one may have imported anything by now."""
    script = (
        "import sys, boxoffice.wsgi, boxoffice.celery; "
        "sys.exit(any(name.startswith('opentelemetry') for name in sys.modules))"
    )
    run = subprocess.run([sys.executable, "-c", script], env={}, cwd=settings.BASE_DIR)
    assert run.returncode == 0
