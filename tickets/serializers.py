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
            "created_at",
        ]
