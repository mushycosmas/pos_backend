
from rest_framework import serializers

from .models import Stock, StockMovement


# =====================================================
# STOCK SERIALIZER
# =====================================================

class StockSerializer(serializers.ModelSerializer):

    # Product details
    product_name = serializers.CharField(
        source="product.name",
        read_only=True,
    )

    product_sku = serializers.CharField(
        source="product.sku",
        read_only=True,
    )

    # Brand details
    brand_id = serializers.IntegerField(
        source="product.brand.id",
        read_only=True,
        allow_null=True,
    )

    brand_name = serializers.CharField(
        source="product.brand.name",
        read_only=True,
        allow_null=True,
    )

    # Category details
    category_id = serializers.IntegerField(
        source="product.category.id",
        read_only=True,
        allow_null=True,
    )

    category_name = serializers.CharField(
        source="product.category.name",
        read_only=True,
        allow_null=True,
    )

    # Branch details
    branch_name = serializers.CharField(
        source="branch.name",
        read_only=True,
    )

    # Product pricing
    cost_price = serializers.DecimalField(
        source="product.cost_price",
        max_digits=15,
        decimal_places=2,
        read_only=True,
    )

    selling_price = serializers.DecimalField(
        source="product.selling_price",
        max_digits=15,
        decimal_places=2,
        read_only=True,
    )

    # Available stock after reservations
    available_quantity = serializers.SerializerMethodField()

    # Stock status
    stock_status = serializers.SerializerMethodField()

    def get_available_quantity(self, obj):
        return obj.available_quantity

    def get_stock_status(self, obj):

        if obj.quantity == 0:
            return "OUT_OF_STOCK"

        if obj.quantity <= obj.min_quantity:
            return "LOW_STOCK"

        if obj.quantity >= obj.max_quantity:
            return "MAX_STOCK"

        return "NORMAL"

    class Meta:
        model = Stock

        fields = [
            "id",
            "product",
            "product_name",
            "product_sku",

            "brand_id",
            "brand_name",

            "category_id",
            "category_name",

            "branch",
            "branch_name",

            "quantity",
            "reserved_quantity",
            "available_quantity",

            "min_quantity",
            "max_quantity",

            "stock_status",

            "cost_price",
            "selling_price",

            "last_updated",
            "created_at",
        ]

        read_only_fields = [
            "id",
            "last_updated",
            "created_at",
            "product_name",
            "product_sku",
            "brand_id",
            "brand_name",
            "category_id",
            "category_name",
            "branch_name",
            "available_quantity",
            "stock_status",
            "cost_price",
            "selling_price",
        ]

    def validate(self, attrs):

        product = attrs.get("product")
        branch = attrs.get("branch")

        if self.instance:
            product = product or self.instance.product
            branch = branch or self.instance.branch

        if product and branch:

            queryset = Stock.objects.filter(
                product=product,
                branch=branch,
            )

            if self.instance:
                queryset = queryset.exclude(
                    pk=self.instance.pk
                )

            if queryset.exists():
                raise serializers.ValidationError({
                    "product": (
                        "Stock already exists for this product "
                        "and branch."
                    )
                })

        quantity = attrs.get(
            "quantity",
            self.instance.quantity if self.instance else 0
        )

        reserved_quantity = attrs.get(
            "reserved_quantity",
            self.instance.reserved_quantity if self.instance else 0
        )

        min_quantity = attrs.get(
            "min_quantity",
            self.instance.min_quantity if self.instance else 5
        )

        max_quantity = attrs.get(
            "max_quantity",
            self.instance.max_quantity if self.instance else 1000
        )

        if reserved_quantity > quantity:
            raise serializers.ValidationError({
                "reserved_quantity": (
                    "Reserved quantity cannot exceed total stock."
                )
            })

        if min_quantity > max_quantity:
            raise serializers.ValidationError({
                "min_quantity": (
                    "Minimum stock cannot exceed maximum stock."
                )
            })

        return attrs


# =====================================================
# STOCK MOVEMENT SERIALIZER
# =====================================================

class StockMovementSerializer(serializers.ModelSerializer):

    # Product details
    product_name = serializers.CharField(
        source="product.name",
        read_only=True,
    )

    product_sku = serializers.CharField(
        source="product.sku",
        read_only=True,
    )

    # Branch details
    branch_name = serializers.CharField(
        source="branch.name",
        read_only=True,
    )

    # User details
    created_by_name = serializers.SerializerMethodField()

    def get_created_by_name(self, obj):

        if not obj.created_by:
            return None

        full_name = getattr(
            obj.created_by,
            "get_full_name",
            None,
        )

        if callable(full_name):
            name = full_name()

            if name:
                return name

        return (
            getattr(obj.created_by, "username", None)
            or str(obj.created_by)
        )

    class Meta:
        model = StockMovement

        fields = [
            "id",
            "product",
            "product_name",
            "product_sku",

            "branch",
            "branch_name",

            "quantity",
            "previous_quantity",
            "new_quantity",

            "movement_type",

            "reference",
            "notes",

            "created_by",
            "created_by_name",

            "created_at",
        ]

        read_only_fields = [
            "id",
            "product_name",
            "product_sku",
            "branch_name",
            "created_by",
            "created_by_name",
            "previous_quantity",
            "new_quantity",
            "created_at",
        ]


# =====================================================
# INVENTORY REPORT FILTER SERIALIZER
# =====================================================

class InventoryReportFilterSerializer(serializers.Serializer):

    branch = serializers.IntegerField(
        required=False,
        min_value=1,
    )

    branch_id = serializers.IntegerField(
        required=False,
        min_value=1,
    )

    from_date = serializers.DateField(
        required=False,
    )

    to_date = serializers.DateField(
        required=False,
    )

    movement_type = serializers.ChoiceField(
        choices=StockMovement.MOVEMENT_TYPES,
        required=False,
    )

    def validate(self, attrs):

        from_date = attrs.get("from_date")
        to_date = attrs.get("to_date")

        if from_date and to_date and from_date > to_date:
            raise serializers.ValidationError(
                "From date cannot be greater than to date."
            )

        if (
            attrs.get("branch")
            and attrs.get("branch_id")
            and attrs["branch"] != attrs["branch_id"]
        ):
            raise serializers.ValidationError({
                "branch": "Conflicting branch and branch_id values."
            })

        return attrs


# =====================================================
# INVENTORY REPORT SUMMARY SERIALIZER
# =====================================================

class InventoryReportSummarySerializer(serializers.Serializer):

    total_products = serializers.IntegerField()

    total_quantity = serializers.IntegerField()

    total_reserved = serializers.IntegerField()

    total_available = serializers.IntegerField()

    low_stock_count = serializers.IntegerField()

    out_of_stock_count = serializers.IntegerField()

    total_movements = serializers.IntegerField()

    total_movement_quantity = serializers.IntegerField()


# =====================================================
# INVENTORY MOVEMENT TYPE SUMMARY SERIALIZER
# =====================================================

class InventoryMovementTypeSummarySerializer(serializers.Serializer):

    movement_type = serializers.CharField()

    count = serializers.IntegerField()

    quantity = serializers.IntegerField(
        allow_null=True
    )


# =====================================================
# INVENTORY REPORT SERIALIZER
# =====================================================

class InventoryReportSerializer(serializers.Serializer):

    summary = InventoryReportSummarySerializer()

    movement_types = InventoryMovementTypeSummarySerializer(
        many=True
    )

    stocks = StockSerializer(many=True)

    movements = StockMovementSerializer(many=True)
