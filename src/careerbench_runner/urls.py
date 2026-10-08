"""Root URL configuration."""
from django.contrib import admin
from django.urls import include, path

from careerbench_runner.api import api

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/", api.urls),
    path("docs/", include("careerbench_runner.docs.urls")),
    path("", include("careerbench_runner.explorer.urls")),
]
