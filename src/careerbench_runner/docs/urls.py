from django.urls import path

from careerbench_runner.docs import views

app_name = "docs"

urlpatterns = [
    path("", views.PageView.as_view(), name="index"),
    path("diagrams/<str:name>.excalidraw", views.DiagramFileView.as_view(), name="diagram_file"),
    path("diagrams/<str:name>/", views.DiagramView.as_view(), name="diagram"),
    path("oaw/<str:name>", views.OawAssetView.as_view(), name="oaw_asset"),
    path("<path:slug>/", views.PageView.as_view(), name="page"),
]
