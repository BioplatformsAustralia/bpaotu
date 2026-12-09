from contextlib import suppress
import os

from django.apps import AppConfig
from django.conf import settings

class BpaotuConfig(AppConfig):
    name = 'bpaotu'
    default_auto_field = 'django.db.models.BigAutoField'

    def ready(self):
        # Ensure generated download directories exist before tasks write to them.
        # Each separately, so one that already exists doesn't stop the next
        for path in (settings.BLAST_RESULTS_PATH, settings.OTU_EXPORT_PATH):
            with suppress(PermissionError):
                os.makedirs(path, exist_ok=True)
