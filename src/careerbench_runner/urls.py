"""Root URL configuration."""
from django.contrib import admin
from django.urls import include, path

from careerbench_runner.api import api
from careerbench_runner.explorer.setup_views import admin_login

urlpatterns = [
    # Ahead of the admin's own login so a fresh install is sent to /setup/ to create the first admin.
    path("admin/login/", admin_login),
    path("admin/", admin.site.urls),
    path("api/", api.urls),
    path("docs/", include("careerbench_runner.docs.urls")),
    path("", include("careerbench_runner.explorer.urls")),
]
