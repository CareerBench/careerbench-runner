"""The User model and the abstract base models the other apps build on."""
from __future__ import annotations

import uuid

from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.utils import timezone
from rest_framework_api_key.models import AbstractAPIKey

from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus


class UserManager(BaseUserManager):
    """Create users by email; there is no username."""

    use_in_migrations = True

    @classmethod
    def normalize_email(cls, email):
        """Lower-case the whole address so the unique constraint is case-insensitive."""
        return super().normalize_email(email).lower()

    def get_by_natural_key(self, username):
        return self.get(**{self.model.USERNAME_FIELD: self.normalize_email(username)})

    def _create_user(self, email: str, password: str | None, **extra_fields):
        if not email:
            raise ValueError("Users require an email address")
        user = self.model(email=self.normalize_email(email), **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        if not extra_fields["is_staff"] or not extra_fields["is_superuser"]:
            raise ValueError("A superuser needs is_staff=True and is_superuser=True")
        return self._create_user(email, password, **extra_fields)


class User(AbstractUser):
    """The project's own user model, from day one, with the email as the login.

    Django recommends a custom user model at the start of every project because
    swapping later is a migration ordeal. This one drops the
    username column: people sign in with their email address, stored lower-case
    so uniqueness is case-insensitive. Profile fields and roles go here when
    they are needed.
    """

    username = None
    email = models.EmailField("email address", unique=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []

    objects = UserManager()

    class Meta:
        verbose_name = "user"
        verbose_name_plural = "users"

    def __str__(self) -> str:
        return self.email


class UUIDModel(models.Model):
    """Adds a public UUID identifier alongside the integer PK."""

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)

    class Meta:
        abstract = True


class TimestampedModel(models.Model):
    """Created/updated timestamps."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class AbstractJob(UUIDModel, TimestampedModel):
    """Shared fields for SyntheticJob and future job types."""

    name = models.CharField(max_length=255)
    status = models.CharField(
        max_length=32,
        choices=JobStatus.choices,
        default=JobStatus.PENDING,
        db_index=True,
    )
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True

    def mark_in_progress(self) -> None:
        """Transition to in_progress if still pending."""
        if self.status == JobStatus.PENDING:
            self.status = JobStatus.IN_PROGRESS
            self.save(update_fields=["status", "updated_at"])

    def mark_completed(self) -> None:
        """Mark job completed."""
        self.status = JobStatus.COMPLETED
        self.completed_at = timezone.now()
        self.save(update_fields=["status", "completed_at", "updated_at"])

    def mark_failed(self) -> None:
        """Mark job failed."""
        self.status = JobStatus.FAILED
        self.completed_at = timezone.now()
        self.save(update_fields=["status", "completed_at", "updated_at"])

    def mark_partial(self) -> None:
        """Mark job partial (some sub-jobs failed)."""
        self.status = JobStatus.PARTIAL
        self.completed_at = timezone.now()
        self.save(update_fields=["status", "completed_at", "updated_at"])


class AbstractSubJob(UUIDModel, TimestampedModel):
    """Shared fields for Transcript and future sub-job types."""

    status = models.CharField(
        max_length=32,
        choices=TranscriptStatus.choices,
        default=TranscriptStatus.PENDING,
        db_index=True,
    )
    celery_task_id = models.CharField(max_length=255, blank=True, default="")
    completion_reason = models.CharField(max_length=64, blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True


class AbstractMetricsModel(TimestampedModel):
    """Token and latency metrics shared by Transcript and future runners."""

    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cached_tokens = models.IntegerField(default=0)
    # Null once a finished conversation's target never reported its cost: unknown, not free.
    total_cost = models.FloatField(null=True, blank=True, default=0.0)
    avg_ttft_ms = models.FloatField(null=True, blank=True)

    class Meta:
        abstract = True


class ProviderKey(TimestampedModel):
    """An LLM provider's API key saved on the Explorer's Settings page; it takes precedence
    over the same key in ``.env`` (see ``core/provider_keys.py``). Not in the admin: a
    saved key is never shown again, only its last four characters."""

    PROVIDERS = [("anthropic", "Anthropic"), ("openrouter", "OpenRouter"), ("openai", "OpenAI")]

    provider = models.CharField(max_length=32, unique=True, choices=PROVIDERS)
    value = models.TextField()

    def __str__(self) -> str:
        return self.provider


class ToolServerBinding(TimestampedModel):
    """A tool server's endpoint saved on the Explorer's Settings page; it replaces that server's
    entry in ``JUDGE_TOOL_SERVERS`` (see ``core/provider_keys.py``). ``binding`` has the same
    shape as one ``JUDGE_TOOL_SERVERS`` entry. Not in the admin: it holds secrets."""

    server = models.CharField(max_length=128, unique=True)
    binding = models.JSONField()

    def __str__(self) -> str:
        return self.server


class ToolServerToken(TimestampedModel):
    """The current OAuth tokens of a tool server bound with ``oauth`` in ``JUDGE_TOOL_SERVERS``.

    Such servers rotate the refresh token on every use and reject a reused one (often by
    revoking the whole grant), so the latest refresh token must outlive the process that got
    it: it lives here, and refreshes take this row's lock. ``seed_hash`` is the sha256 of the
    refresh token configured in the environment; configuring a new one starts over from it.
    Not in the admin: the values are secrets.
    """

    server = models.CharField(max_length=128, unique=True)
    seed_hash = models.CharField(max_length=64)
    refresh_token = models.TextField()
    access_token = models.TextField(blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return self.server


class ReadOnlyAPIKey(AbstractAPIKey):
    """An API key limited to GET/HEAD/OPTIONS; full-access keys stay ``APIKey``."""

    class Meta(AbstractAPIKey.Meta):
        verbose_name = "Read-only API key"
        verbose_name_plural = "Read-only API keys"
