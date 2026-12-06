"""Re-encrypt every stored sensitive Config value under the current key.

Run during a CONFIG_ENCRYPTION_KEY rotation, after CONFIG_ENCRYPTION_KEY
holds the new key and CONFIG_ENCRYPTION_KEY_PREVIOUS the old one:

    python manage.py rotate_config_encryption           # re-encrypt
    python manage.py rotate_config_encryption --check   # prove it

`--check` uses the current key alone and exits non-zero if any stored
value still needs the previous key. Only then remove
CONFIG_ENCRYPTION_KEY_PREVIOUS. Idempotent: a second run re-encrypts
again under the same key. Prints counts and row ids, never values.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import Config
from core.services.encryption import (
    PREVIOUS_KEY_ENV,
    EncryptionUnavailableError,
    opens_with_current_key,
    rotate_token,
)


class Command(BaseCommand):
    help = "Re-encrypt sensitive Config values under CONFIG_ENCRYPTION_KEY."

    def add_arguments(self, parser):
        parser.add_argument(
            "--check",
            action="store_true",
            help="Change nothing; fail if any value does not open with the current key alone.",
        )

    def handle(self, *args, **opts):
        encrypted = Config.objects.filter(value__startswith="enc:")
        if opts["check"]:
            bad = [
                (row.id, row.key)
                for row in encrypted.only("id", "key", "value")
                if not opens_with_current_key(row.value)
            ]
            total = encrypted.count()
            if bad:
                raise CommandError(
                    f"{len(bad)} of {total} encrypted value(s) do not open with the "
                    f"current key: {bad}. Keep {PREVIOUS_KEY_ENV} set and rerun "
                    "rotate_config_encryption."
                )
            self.stdout.write(f"OK: all {total} encrypted value(s) open with the current key.")
            return

        rotated, failed = 0, []
        with transaction.atomic():
            for row in encrypted.select_for_update().only("id", "key", "value"):
                try:
                    new_value = rotate_token(row.value)
                except EncryptionUnavailableError:
                    failed.append((row.id, row.key))
                    continue
                Config.objects.filter(pk=row.pk).update(value=new_value)
                rotated += 1
            if failed:
                # Roll back so a half-rotated table never needs untangling.
                raise CommandError(
                    f"{len(failed)} value(s) open with neither key: {failed}. "
                    "Nothing was changed. Check both keys before retrying."
                )
        self.stdout.write(f"Re-encrypted {rotated} value(s) under the current key.")
