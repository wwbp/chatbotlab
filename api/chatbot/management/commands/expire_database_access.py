from django.core.management.base import BaseCommand

from chatbot.admin_database_access import remove
from chatbot.models import DatabaseAccess
from chatbot.services import db_firewall


class Command(BaseCommand):
    help = (
        "Remove Database access that is no longer active (expired, user "
        "deactivated, right taken away), and close every address on the "
        "bastion that no active record uses. Safe to run again at any time."
    )

    def handle(self, *args, **options):
        if not db_firewall.enabled():
            self.stdout.write("Database access is not set up on this deployment.")
            return

        active = DatabaseAccess.objects.active()
        stale = DatabaseAccess.objects.exclude(pk__in=active).select_related("user")
        for access in stale:
            username, login, ip = access.user.username, access.login_name, access.ip
            closed = remove(access)
            self.stdout.write(
                f"Removed {username}: login {login} dropped, address {ip} "
                + ("closed" if closed else "left open for another user")
            )

        # Nothing else uses the bastion's group, so an address with no active
        # record is one a failed or interrupted change left behind.
        in_use = set(active.values_list("ip", flat=True))
        for ip in sorted(db_firewall.allowed() - in_use):
            db_firewall.disallow(ip)
            self.stdout.write(f"Closed {ip}: no active record uses it")
