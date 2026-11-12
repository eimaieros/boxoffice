from django.db import connection
from rest_framework import status, viewsets
from rest_framework.response import Response
from rest_framework.views import APIView

from . import fakepay, idempotency, inventory, payments
from .models import Event, Hold, Order
from .serializers import (
    CheckoutRequestSerializer,
    EventSerializer,
    FakePayRequestSerializer,
    HoldRequestSerializer,
    HoldSerializer,
    OrderSerializer,
)


def problem(error, http_status):
    return Response({"detail": error.message, "code": error.code}, status=http_status)


class EventViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Event.objects.prefetch_related("ticket_types")
    serializer_class = EventSerializer


class HoldCreateView(APIView):
    def post(self, request):
        incoming = HoldRequestSerializer(data=request.data)
        incoming.is_valid(raise_exception=True)
        try:
            hold = inventory.place_hold(
                incoming.validated_data["ticket_type"], incoming.validated_data["quantity"]
            )
        except (inventory.SoldOut, inventory.SalesClosed) as error:
            return problem(error, status.HTTP_409_CONFLICT)
        return Response(HoldSerializer(hold).data, status=status.HTTP_201_CREATED)


class HoldDetailView(APIView):
    def get(self, request, hold_id):
        try:
            hold = Hold.objects.get(pk=hold_id)
        except Hold.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(HoldSerializer(hold).data)

    def delete(self, request, hold_id):
        try:
            inventory.release_hold(hold_id)
        except Hold.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except inventory.HoldGone as error:
            return problem(error, status.HTTP_409_CONFLICT)
        return Response(status=status.HTTP_204_NO_CONTENT)


class OrderCreateView(APIView):
    def post(self, request):
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key or len(key) > 255:
            return Response(
                {
                    "detail": "Send an Idempotency-Key header: a fresh UUID for each checkout "
                    "attempt, reused only when retrying that same attempt.",
                    "code": "idempotency_key_required",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        incoming = CheckoutRequestSerializer(data=request.data)
        incoming.is_valid(raise_exception=True)
        data = incoming.validated_data

        def operation():
            try:
                order = inventory.checkout(data["hold"], data["email"])
            except Hold.DoesNotExist:
                return 404, {"detail": "No such hold.", "code": "hold_not_found"}
            except inventory.HoldGone as error:
                http_status = 410 if error.status == Hold.Status.EXPIRED else 409
                return http_status, {"detail": error.message, "code": error.code}
            return 201, OrderSerializer(order).data

        http_status, body, replayed = idempotency.run_once(
            key, idempotency.fingerprint(data), operation
        )
        response = Response(body, status=http_status)
        if replayed:
            response["Idempotent-Replayed"] = "true"
        return response


class OrderDetailView(APIView):
    def get(self, request, order_id):
        try:
            order = Order.objects.get(pk=order_id)
        except Order.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(OrderSerializer(order).data)


class PaymentWebhookView(APIView):
    """Where the payment provider tells us a payment succeeded or failed."""

    def post(self, request):
        # The signature is over the exact bytes received, so read the raw body
        # before anything parses it.
        body = request.body
        try:
            outcome = payments.handle(body, request.headers.get(payments.SIGNATURE_HEADER))
        except payments.InvalidSignature:
            return Response({"detail": "Bad signature."}, status=status.HTTP_400_BAD_REQUEST)
        except payments.InvalidEvent as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        except Order.DoesNotExist:
            return Response({"detail": "No such order."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"status": outcome})


class FakePayView(APIView):
    """The provider's payment page, reduced to one POST: pay, or be declined."""

    def post(self, request, order_id):
        incoming = FakePayRequestSerializer(data=request.data)
        incoming.is_valid(raise_exception=True)
        try:
            payment, created = fakepay.pay(order_id, incoming.validated_data["outcome"])
        except Order.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(
            {"order_id": str(payment.order_id), "outcome": payment.outcome},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class HealthView(APIView):
    def get(self, request):
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return Response({"status": "ok"})
