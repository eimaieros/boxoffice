from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/", include("tickets.urls")),
    # Stands in for the payment provider. See tickets/fakepay.py.
    path("fakepay/", include("tickets.fakepay_urls")),
]
