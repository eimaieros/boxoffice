from rest_framework import serializers

from .models import Event, Hold, Order, TicketType


class TicketTypeSerializer(serializers.ModelSerializer):
    available = serializers.IntegerField(read_only=True)

    class Meta:
        model = TicketType
        fields = ["id", "name", "price_cents", "currency", "capacity", "available", "max_per_order"]


class EventSerializer(serializers.ModelSerializer):
    ticket_types = TicketTypeSerializer(many=True, read_only=True)

    class Meta:
        model = Event
        fields = ["id", "name", "venue", "starts_at", "ticket_types"]


class HoldRequestSerializer(serializers.Serializer):
    ticket_type = serializers.PrimaryKeyRelatedField(
        queryset=TicketType.objects.select_related("event")
    )
    quantity = serializers.IntegerField(min_value=1)

    def validate(self, data):
        limit = data["ticket_type"].max_per_order
        if data["quantity"] > limit:
            raise serializers.ValidationError(
                {"quantity": f"At most {limit} tickets of this type per order."}
            )
        return data


class HoldSerializer(serializers.ModelSerializer):
    class Meta:
        model = Hold
        fields = ["id", "ticket_type", "quantity", "status", "expires_at"]


class CheckoutRequestSerializer(serializers.Serializer):
    hold = serializers.UUIDField()
    email = serializers.EmailField()


class OrderSerializer(serializers.ModelSerializer):
    pay_url = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            "id",
            "hold",
            "ticket_type",
            "quantity",
            "email",
            "amount_cents",
            "currency",
            "status",
            "expires_at",
            "paid_at",
            "refund_due",
            "created_at",
            "pay_url",
        ]

    def get_pay_url(self, order):
        # Where the customer would be sent to pay. With a real provider this
        # is the hosted payment page it returns when the payment is created.
        if order.status != Order.Status.PENDING:
            return None
        return f"/fakepay/orders/{order.pk}/pay/"


class FakePayRequestSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=["succeeded", "declined"])
