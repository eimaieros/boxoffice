from django.urls import path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter()
router.register("events", views.EventViewSet)

urlpatterns = [
    path("holds/", views.HoldCreateView.as_view(), name="hold-create"),
    path("holds/<uuid:hold_id>/", views.HoldDetailView.as_view(), name="hold-detail"),
    path("orders/", views.OrderCreateView.as_view(), name="order-create"),
    path("orders/<uuid:order_id>/", views.OrderDetailView.as_view(), name="order-detail"),
    path("webhooks/payments/", views.PaymentWebhookView.as_view(), name="payment-webhook"),
    path("health/", views.HealthView.as_view(), name="health"),
    *router.urls,
]
