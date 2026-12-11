"""
The Database access page: a researcher registers an SSH public key and the
address they connect from, and gets a personal read-only MySQL login to use
from their own SQL tool, through the bastion.

Each step outside the database (the bastion's firewall, the MySQL login) is
safe to repeat and runs before the record is saved, so a failure half-way
leaves nothing a second click does not put right.

Wired into the admin by ChatbotLabAdminSite.get_urls (admin_site.py).
"""

import base64
import hashlib
import logging
import os
from datetime import timedelta

from botocore.exceptions import ClientError
from django import forms
from django.conf import settings
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.template.response import TemplateResponse
from django.utils import timezone

from .access_log import client_ip
from .admin_studies import EXPORT_FILES
from .models import DatabaseAccess
from .services import db_firewall, db_logins

logger = logging.getLogger(__name__)

RIGHT = "chatbot.use_database_access"
EXPIRES_AFTER = timedelta(days=30)


class DatabaseAccessForm(forms.ModelForm):
    class Meta:
        model = DatabaseAccess
        fields = ("public_key", "ip")
        labels = {"public_key": "SSH public key", "ip": "Your address"}
        widgets = {"public_key": forms.Textarea(attrs={"rows": 4, "cols": 80})}


def exportable_tables(request):
    """The tables of the participant data this user may export: each table's
    own admin decides, as in admin_studies.studies_export_view."""
    admins = [admin.site.get_model_admin(model) for _filename, model in EXPORT_FILES]
    return [
        model_admin.opts.db_table
        for model_admin in admins
        if model_admin.has_export_permission(request)
    ]


def may_use_sql_page(request):
    """Superusers, and staff who may export every table of participant data
    (the Data viewer role): the page's database login reads all of them."""
    user = request.user
    return (
        user.is_active
        and user.is_staff
        and (user.is_superuser or len(exportable_tables(request)) == len(EXPORT_FILES))
    )


def release_address(access, ip):
    """Close the bastion to `ip`, unless another active record connects from it.
    Returns whether it was closed."""
    others = DatabaseAccess.objects.active().exclude(pk=access.pk)
    if others.filter(ip=ip).exists():
        return False
    db_firewall.disallow(ip)
    return True


@receiver(pre_delete, sender=DatabaseAccess)
def _clean_up(sender, instance, **kwargs):
    """However a record goes (the page, the expiry command, its user deleted),
    its address and its login go first. If either fails, the record stays."""
    # Without a bastion there is no firewall to ask; the login still goes.
    instance.address_closed = db_firewall.enabled() and release_address(
        instance, instance.ip
    )
    # DROP USER commits. It runs before any row is deleted.
    db_logins.drop_login(instance.login_name)


def remove(access):
    """Returns whether the address was closed (see release_address)."""
    access.delete()
    return access.address_closed


def _fingerprint(public_key):
    """As `ssh-keygen -l` prints it."""
    digest = hashlib.sha256(base64.b64decode(public_key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def _save(request, form, old_ip, tables):
    """Open the firewall, make the login if there is none, save the record.
    Returns the new login's password, or None. `old_ip` is the saved record's
    address, None when there is no record (and so no login) yet."""
    access = form.instance
    login = access.login_name
    if old_ip:
        # First, so nothing is renewed for a login that can still read a table
        # the user may no longer export. The password stays.
        db_logins.set_tables(login, tables)
    access.expires_at = timezone.now() + EXPIRES_AFTER
    label = f"{request.user.username} until {access.expires_at:%Y-%m-%d}"
    try:
        db_firewall.allow(access.ip, label)
    except ValueError as error:
        form.add_error("ip", str(error))
        return None
    try:
        if old_ip and old_ip != access.ip:
            release_address(access, old_ip)
        password = None if old_ip else db_logins.create_login(login, tables)
        access.save()
    except Exception:
        # Leave no address open, and no login, that no record stands for.
        if access.ip != old_ip:
            release_address(access, access.ip)
        if not old_ip:
            db_logins.drop_login(login)
        raise
    return password


def database_access_view(request):
    if not request.user.has_perm(RIGHT):
        raise PermissionDenied

    context = {
        **admin.site.each_context(request),
        "title": "Database access",
        "enabled": db_firewall.enabled(),
    }
    if not context["enabled"]:
        return TemplateResponse(request, "admin/database_access.html", context)

    access = DatabaseAccess.objects.filter(user=request.user).first()
    action = request.POST.get("action")
    tables = exportable_tables(request)
    form = password = error = notice = None
    try:
        if action in ("save", "new_password") and not tables:
            error = (
                "Your account may not export any table of participant data, "
                "so there is nothing a database login could read."
            )
            if access:
                # Their login could still read what they once could export.
                remove(access)
                error += " Your database access was removed."
        elif action == "save":
            old_ip = access and access.ip
            form = DatabaseAccessForm(
                request.POST, instance=access or DatabaseAccess(user=request.user)
            )
            if form.is_valid():
                password = _save(request, form, old_ip, tables)
                # _save turns an address the firewall refuses into a form error.
                notice = "Saved." if form.is_valid() else None
        elif action == "new_password" and access:
            if DatabaseAccess.objects.active().filter(pk=access.pk).exists():
                password = db_logins.create_login(access.login_name, tables)
            else:
                # Saving runs every check again; a password alone would not.
                error = "Your access has expired: save again, then ask for a password."
        elif action == "remove" and access:
            remove(access)
            notice = "Your database access was removed."
    except ClientError as failure:
        # Readable, and nothing was saved: every step can be repeated.
        logger.exception("Database access: AWS refused")
        error = (
            "The bastion's firewall could not be changed "
            f"({failure.response['Error']['Code']}). Nothing was saved; try again."
        )

    # Read again: a form that failed has already changed `access` in memory.
    access = DatabaseAccess.objects.filter(user=request.user).first()
    if not form or notice:
        form = DatabaseAccessForm(instance=access, initial={"ip": client_ip(request)})
    database = settings.DATABASES["default"]
    context.update(
        access=access,
        fingerprint=access and _fingerprint(access.public_key),
        expired=access and access.expires_at <= timezone.now(),
        form=form,
        password=password,
        error=error,
        notice=notice,
        days=EXPIRES_AFTER.days,
        details=(
            ("SSH host", os.getenv("DB_BASTION_HOST", "")),
            ("SSH user", "tunnel"),
            ("SSH key", "your own private key (the file without .pub)"),
            ("Database host", database["HOST"]),
            ("Database port", database["PORT"] or 3306),
            ("Database name", database["NAME"]),
            ("Username", access.login_name if access else "shown once you save"),
            ("Password", "shown once, when the login is made"),
            (
                "SSL",
                "on. If your tool has no SSL option, set allowPublicKeyRetrieval to true",
            ),
        ),
    )
    return TemplateResponse(request, "admin/database_access.html", context)
