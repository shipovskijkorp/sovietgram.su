from config.operations import job_run

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.maintenance import purge_expired_identity_reservations, purge_inactive_accounts
from apps.accounts.security_events import purge_expired_logins
from apps.messenger.services import purge_expired_messages
from apps.messenger.sticker_auto_update import refresh_due_sticker_packs
from apps.messenger.membership_statistics import purge_membership_events


class Command(BaseCommand):
    help = "Remove expired data and refresh opted-in sticker packs in bounded background batches."

    def add_arguments(self, parser):
        parser.add_argument("--message-limit", type=int, default=500)
        parser.add_argument("--account-limit", type=int, default=25)
        parser.add_argument("--sticker-limit", type=int, default=10)

    def handle(self, *args, **options):
        messages = options["message_limit"]
        accounts = options["account_limit"]
        stickers = options["sticker_limit"]
        if not 0 <= messages <= 10000 or not 0 <= accounts <= 1000 or not 0 <= stickers <= 100:
            raise CommandError("Limits: 0–10000 messages, 0–1000 accounts, 0–100 sticker packs.")
        with job_run("maintenance"):
            removed_messages = purge_expired_messages(limit=messages)
            removed_accounts = purge_inactive_accounts(limit=accounts)
            added_stickers = refresh_due_sticker_packs(limit=stickers)
            removed_events = purge_membership_events()
            removed_reservations = purge_expired_identity_reservations()
            removed_logins = purge_expired_logins()
            self.stdout.write(
                f"Maintenance: removed {removed_messages} expired message(s), "
                f"{removed_accounts} inactive account(s). Added {added_stickers} sticker(s). "
                f"Removed {removed_events} expired membership event(s), "
                f"{removed_reservations} expired identity reservation(s), "
                f"{removed_logins} expired login event(s)."
            )
