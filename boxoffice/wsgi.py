import os

from django.core.wsgi import get_wsgi_application

from . import tracing

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "boxoffice.settings")

# Before the application: the middleware is loaded once, and tracing adds one.
tracing.start()
application = get_wsgi_application()
