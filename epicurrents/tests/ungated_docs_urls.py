"""A URLconf whose Ninja API serves its docs whatever DEBUG says, for the docs-mount system check's test."""

from django.urls import path
from ninja import NinjaAPI

api = NinjaAPI(title="Ungated Test API", urls_namespace="ungated-docs-test")

urlpatterns = [path("ungated/api/v1/", api.urls)]
