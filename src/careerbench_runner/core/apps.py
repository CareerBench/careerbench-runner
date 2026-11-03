from django.apps import AppConfig
from django.conf import settings


class CoreConfig(AppConfig):
    """The platform app: the User model, API-key auth, the health middleware, the
    metrics publisher, shared model mixins and admin helpers, management commands.

    The project package (``careerbench``: settings, urls, celery, conf) is not a
    Django app; everything an app needs to exist lives here.
    """

    name = "careerbench_runner.core"
    verbose_name = settings.PROJECT_NAME

    def ready(self) -> None:
        from celery.signals import task_prerun
        from django.contrib import admin

        from careerbench_runner.core.provider_keys import apply_saved_keys_before_task

        admin.site.site_header = f"{settings.PROJECT_NAME} admin"
        admin.site.site_title = settings.PROJECT_NAME
        admin.site.index_title = "Back office"
        task_prerun.connect(apply_saved_keys_before_task, weak=False, dispatch_uid="apply_saved_provider_keys")
