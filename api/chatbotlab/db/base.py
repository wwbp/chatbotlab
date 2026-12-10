"""Django's MySQL backend, re-reading a rotated RDS master password.

RDS rotates the password it keeps in Secrets Manager (every 7 days by
default) and the old one stops working at once, while each process read it
at start (aws_secrets.py). A connection refused with 1045 (access denied)
reads the secret again and tries once more, if its login is the master's.
Without DATABASE_SECRET_ID
(local development, CI) this is the stock backend.

The "explorer" alias (the SQL page, settings.DATABASES) is also kept read-only
here.
"""

import os

from django.db.backends.mysql import base

from chatbotlab import aws_secrets

ACCESS_DENIED = 1045


def _read_only(execute, sql, params, many, context):
    """Put the session back to read-only before every statement.

    The SQL page's blacklist refuses SET, but it reads SQL with sqlparse and
    MySQL runs what sqlparse takes for a comment (/*! SET ... */). On the raw
    cursor, so it does not come back through here.
    """
    context["cursor"].cursor.execute("SET SESSION TRANSACTION READ ONLY")
    return execute(sql, params, many, context)


class DatabaseWrapper(base.DatabaseWrapper):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.alias == "explorer":
            self.execute_wrappers.append(_read_only)

    def get_new_connection(self, conn_params):
        try:
            return super().get_new_connection(conn_params)
        except base.Database.OperationalError as err:
            secret_id = os.getenv("DATABASE_SECRET_ID")
            if not secret_id or err.args[0] != ACCESS_DENIED:
                raise
            # Only the master's password rotates. A connection with a login of
            # its own stays refused: as the master it could read every table.
            # (The name is read from the copy kept since start.)
            if aws_secrets.read(secret_id)["username"] != self.settings_dict["USER"]:
                raise
            aws_secrets.read.cache_clear()
            db = aws_secrets.read(secret_id)
            self.settings_dict["USER"], self.settings_dict["PASSWORD"] = (
                db["username"],
                db["password"],
            )
            return super().get_new_connection(
                {**conn_params, "user": db["username"], "password": db["password"]}
            )
