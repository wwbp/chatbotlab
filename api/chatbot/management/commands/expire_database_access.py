from django.core.management.base import BaseCommand

from chatbot.admin_database_access import remove
from chatbot.models import DatabaseAccess
from chatbot.services import db_firewall, db_logins


class Command(BaseCommand):
    help = (
        "Remove Database access that is no longer active (expired, user "
        "deactivated, right taken away), and close every address on the "
        "bastion, and drop every personal login, that no active record uses. "
        "Move the remaining logins to the bastion's private address. Safe to "
        "run again at any time."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--move-logins",
            action="store_true",
            help="Only move the logins. Uses the database alone, not AWS, so "
            "the server can run it as it starts.",
        )

    def _move(self, logins):
        # A login made before the bastion's private address was known, or for
        # a bastion since replaced, moves to the address logins work from now.
        for login in sorted(logins):
            if db_logins.move_login(login):
                self.stdout.write(f"Moved login {login} to the bastion's address")

    def handle(self, *args, **options):
        if not db_firewall.enabled():
            self.stdout.write("Database access is not set up on this deployment.")
            return
        if options["move_logins"]:
            self._move(db_logins.logins())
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

        # The same for logins. This server holds one deployment's database, so
        # every dbx_u login on it is ours.
        in_use = {access.login_name for access in active}
        for login in sorted(db_logins.logins() - in_use):
            db_logins.drop_login(login)
            self.stdout.write(f"Dropped login {login}: no active record uses it")

        self._move(in_use)
