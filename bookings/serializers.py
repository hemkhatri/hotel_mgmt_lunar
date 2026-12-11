from django.db import transaction
from rest_framework import serializers

from .models import Booking, BookingRoom


class BookingRoomInputSerializer(serializers.Serializer):
    """Input payload for each room inside a booking request."""

    room_id = serializers.IntegerField()
    number_of_guest = serializers.IntegerField(min_value=1, default=1)
    number_of_nights = serializers.IntegerField(
        min_value=1, max_value=365, required=False, allow_null=True
    )


class BookingRoomOutputSerializer(serializers.ModelSerializer):
    """Read-only representation of a booked room line item."""

    room_number = serializers.CharField(source="room.room_number", read_only=True)

    class Meta:
        model = BookingRoom
        fields = [
            "id",
            "room",
            "room_number",
            "number_of_nights",
            "number_of_guest",
            "booked_price",
            "subtotal_room",
        ]
        read_only_fields = fields


class BookingCreateSerializer(serializers.ModelSerializer):
    """Creates a Booking and its nested BookingRoom records atomically."""

    rooms = BookingRoomInputSerializer(many=True, write_only=True)
    booking_rooms = BookingRoomOutputSerializer(many=True, read_only=True)
    total_nights = serializers.IntegerField(read_only=True)
    total_guests = serializers.IntegerField(read_only=True)

    class Meta:
        model = Booking
        fields = [
            "id",
            "user",
            "hotel",
            "booking_source",
            "special_request",
            "check_in",
            "check_out",
            "status",
            "subtotal",
            "order_total",
            "discount_percentage",
            "discount",
            "tax_percentage",
            "tax",
            "total",
            "total_nights",
            "total_guests",
            "rooms",
            "booking_rooms",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "status",
            "subtotal",
            "order_total",
            "discount",
            "tax",
            "total",
            "total_nights",
            "total_guests",
            "booking_rooms",
            "created_at",
        ]

    def validate(self, attrs):
        check_in = attrs.get("check_in")
        check_out = attrs.get("check_out")
        rooms_data = attrs.get("rooms", [])

        if check_in and check_out and check_in >= check_out:
            raise serializers.ValidationError(
                {"check_out": "The check-out date must be after the check-in date."}
            )

        if not rooms_data:
            raise serializers.ValidationError(
                {"rooms": "At least one room is required to create a booking."}
            )

        seen_room_ids = set()
        for item in rooms_data:
            room_id = item["room_id"]
            if room_id in seen_room_ids:
                raise serializers.ValidationError(
                    {"rooms": f"Duplicate room ID {room_id} in the same booking."}
                )
            seen_room_ids.add(room_id)

        return attrs

    def create(self, validated_data):
        rooms_data = validated_data.pop("rooms")
        request = self.context.get("request")
        user = validated_data.get("user") or getattr(request, "user", None)

        if not user or not user.is_authenticated:
            raise serializers.ValidationError(
                {"user": "Authenticated user is required to create a booking."}
            )

        from rooms.models import Room

        active_statuses = [
            Booking.StatusChoices.PENDING,
            Booking.StatusChoices.CONFIRMED,
            Booking.StatusChoices.CHECKED_IN,
        ]
        stay_nights = (validated_data["check_out"] - validated_data["check_in"]).days

        with transaction.atomic():
            # Lock target rooms to reduce race conditions during concurrent bookings
            room_ids = [item["room_id"] for item in rooms_data]
            rooms_by_id = {
                room.id: room
                for room in Room.objects.select_for_update()
                .select_related("category", "hotel")
                .filter(id__in=room_ids)
            }

            if len(rooms_by_id) != len(room_ids):
                missing = set(room_ids) - set(rooms_by_id.keys())
                raise serializers.ValidationError(
                    {"rooms": f"Invalid room IDs: {sorted(missing)}"}
                )

            for item in rooms_data:
                room = rooms_by_id[item["room_id"]]
                nights = item.get("number_of_nights") or stay_nights or 1
                guests = item["number_of_guest"]

                if room.hotel_id != validated_data["hotel"].id:
                    raise serializers.ValidationError(
                        {
                            "rooms": (
                                f"Room {room.room_number} does not belong to "
                                f"hotel #{validated_data['hotel'].id}."
                            )
                        }
                    )

                max_occ = getattr(getattr(room, "category", None), "max_occupancy", None)
                if max_occ is not None and guests > max_occ:
                    raise serializers.ValidationError(
                        {
                            "rooms": (
                                f"Room {room.room_number} allows at most "
                                f"{max_occ} guests."
                            )
                        }
                    )

                overlapping = BookingRoom.objects.filter(
                    room=room,
                    booking__status__in=active_statuses,
                    booking__check_in__lt=validated_data["check_out"],
                    booking__check_out__gt=validated_data["check_in"],
                ).exists()

                if overlapping:
                    raise serializers.ValidationError(
                        {
                            "rooms": (
                                f"Room {room.room_number} is already reserved for "
                                f"these dates."
                            )
                        }
                    )

            booking = Booking.objects.create(user=user, **validated_data)

            for item in rooms_data:
                room = rooms_by_id[item["room_id"]]
                BookingRoom.objects.create(
                    booking=booking,
                    room=room,
                    number_of_guest=item["number_of_guest"],
                    number_of_nights=item.get("number_of_nights"),
                )

            booking.refresh_from_db()
            return booking