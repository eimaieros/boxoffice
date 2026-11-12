from django.urls import path

from . import views

urlpatterns = [
    path("orders/<uuid:order_id>/pay/", views.FakePayView.as_view(), name="fakepay-pay"),
]
