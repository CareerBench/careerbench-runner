"""core.User is the project's user model; the email is the login."""
from __future__ import annotations

import os
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import AbstractUser
from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase

from careerbench_runner.core.models import User


class UserModelTests(TestCase):
    def test_swapped_in_with_email_login(self) -> None:
        self.assertEqual(settings.AUTH_USER_MODEL, "core.User")
        self.assertIs(get_user_model(), User)
        self.assertTrue(issubclass(User, AbstractUser))
        self.assertEqual(User.USERNAME_FIELD, "email")
        self.assertEqual(User.REQUIRED_FIELDS, [])
        self.assertFalse(any(f.name == "username" for f in User._meta.fields))

    def test_email_is_normalised_and_unique(self) -> None:
        user = User.objects.create_user("Staff@Example.COM", password="pw")
        self.assertEqual(user.email, "staff@example.com")
        self.assertEqual(str(user), user.email)
        with self.assertRaises(IntegrityError):
            User.objects.create_user("STAFF@example.com", password="other")

    def test_authenticate_by_email(self) -> None:
        User.objects.create_user("who@example.com", password="pw")
        self.assertIsNotNone(authenticate(username="who@example.com", password="pw"))
        self.assertIsNotNone(authenticate(username="WHO@Example.com", password="pw"))
        self.assertIsNone(authenticate(username="who@example.com", password="nope"))

    def test_superuser_and_the_non_interactive_command(self) -> None:
        root = User.objects.create_superuser("root@example.com", password="pw")
        self.assertTrue(root.is_staff and root.is_superuser)
        with self.assertRaises(ValueError):
            User.objects.create_superuser("weak@example.com", password="pw", is_staff=False)

        # `just admin <email> <password>` and the runbook rely on these two variables.
        env = {"DJANGO_SUPERUSER_EMAIL": "cli@example.com", "DJANGO_SUPERUSER_PASSWORD": "pw"}
        with patch.dict(os.environ, env):
            call_command("createsuperuser", interactive=False, verbosity=0)
        self.assertTrue(User.objects.get(email="cli@example.com").is_superuser)
