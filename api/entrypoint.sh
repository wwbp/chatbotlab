#!/bin/bash
set -e

# Apply database migrations. chatbot overrides migrate to hold a database lock,
# so instances that start together take turns instead of racing.
echo "Applying database migrations..."
python manage.py migrate --noinput

# The SQL page's database login, which reads the study-data tables only. If
# this fails the app still starts, and the page refuses queries.
python manage.py ensure_sql_page_login ||
  echo "ensure_sql_page_login failed (exit $?)" >&2

# Collect static files
echo "Collecting static files..."
python manage.py collectstatic --noinput

# Load your bots (and ensure models exist)
echo "Loading bots..."
python manage.py load_bots

# Create superuser on first deploy if DJANGO_SUPERUSER_PASSWORD is set
if [ -n "$DJANGO_SUPERUSER_PASSWORD" ]; then
  echo "Creating superuser..."
  python manage.py createsuperuser --noinput \
    --username "${DJANGO_SUPERUSER_USERNAME:-admin}" \
    --email "${DJANGO_SUPERUSER_EMAIL:-admin@example.com}" || true
fi

# Database access: personal logins work only from the bastion's private
# address. Before the web server starts, move the logins made for another
# address, so none stays usable from elsewhere. Database only, no AWS. A
# failure is reported and the 15-minute run below does the same move.
if [ -n "$DB_BASTION_PRIVATE_IP" ]; then
  python manage.py expire_database_access --move-logins ||
    echo "expire_database_access --move-logins failed (exit $?); the next expiry run tries again" >&2
fi

# Database access: every 15 minutes, take away the firewall rules and database
# logins of access that expired or was withdrawn. In the background, so it can
# neither delay the web server nor stop it; the first run is one interval after
# start, and a run that fails is reported and tried again at the next. Every
# app server runs it: the command is safe to repeat. Output goes to the
# container's log. (Lowercase: not an environment variable.)
# Only where a bastion exists (the same test as db_firewall.enabled); elsewhere
# there is nothing to expire, so say so once and start no loop.
expire_every_seconds=900
if [ -z "$DB_BASTION_SECURITY_GROUP_ID" ]; then
  echo "Database access is not set up on this deployment: no expiry runs."
else
  (
    while sleep "$expire_every_seconds"; do
      python manage.py expire_database_access ||
        echo "expire_database_access failed (exit $?); trying again in ${expire_every_seconds}s" >&2
    done
  ) &
fi

echo "Starting Gunicorn..."
# Finally, run the command passed in the Dockerfile CMD or via `docker run`
exec "$@"
