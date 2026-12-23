import os

from celery import Celery
from celery.signals import beat_init, worker_process_init

from . import tracing

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "boxoffice.settings")

app = Celery("boxoffice")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


# In each pool process, not in the parent they are forked from.
@worker_process_init.connect
@beat_init.connect
def start_tracing(**kwargs):
    tracing.start()
