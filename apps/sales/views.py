
from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Sum, F, Q
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date

from django_filters.rest_framework import DjangoFilterBackend

from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

from .models import Sale, SaleItem

from .serializers import (
    SaleListSerializer,
    SaleDetailSerializer,
    SaleCreateSerializer,
    SaleUpdateSerializer,
    SaleCancelSerializer,
    SaleReceiptSerializer,
    SaleSummarySerializer,
)

from apps.inventory.models import Stock, StockMovement


class SaleViewSet(viewsets.ModelViewSet):

    permission_classes = [IsAuthenticated]

    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]

    filterset_fields = [
        "branch",
        "status",
        "created_by",
        "customer",
        "payment_method",
        "created_at",
    ]

    search_fields = [
        "invoice_number",
        "customer_name",
        "customer_phone",
        "customer__name",
        "customer__phone",
        "created_by__username",
        "created_by__first_name",
        "created_by__last_name",
    ]

    ordering_fields = [
        "created_at",
        "total",
        "subtotal",
        "discount",
        "tax_amount",
    ]

    ordering = ["-created_at"]

    # =====================================================
    # SERIALIZERS
    # =====================================================

    def get_serializer_class(self):

        if self.action == "list":
            return SaleListSerializer

        if self.action == "create":
            return SaleCreateSerializer

        if self.action in ["update", "partial_update"]:
            return SaleUpdateSerializer

        if self.action == "cancel":
            return SaleCancelSerializer

        if self.action == "receipt":
            return SaleReceiptSerializer

        if self.action == "summary":
            return SaleSummarySerializer

        return SaleDetailSerializer

    # =====================================================
    # CASHIER CHECK
    # =====================================================

    def is_cashier(self):

        user = self.request.user

        if not user or not user.is_authenticated:
            return False

        role = getattr(user, "role", None)

        if isinstance(role, str):
            return role.strip().lower() == "cashier"

        if role:

            role_name = getattr(role, "name", "")
            role_code = getattr(role, "code", "")

            return (
                str(role_name).strip().lower() == "cashier"
                or str(role_code).strip().lower() == "cashier"
            )

        return False

    # =====================================================
    # QUERY PARAMETER VALIDATION
    # =====================================================

    def get_integer_param(self, name, aliases=None):

        params = self.request.query_params

        value = params.get(name)

        if not value and aliases:
            for alias in aliases:
                value = params.get(alias)
                if value:
                    break

        if not value:
            return None

        try:
            value = int(value)

            if value <= 0:
                raise ValueError

            return value

        except (TypeError, ValueError):

            raise ValidationError({
                name: "A valid positive integer is required."
            })

    # =====================================================
    # DATE FILTERS
    # =====================================================

    def get_date_filters(self):

        params = self.request.query_params

        date_from = (
            params.get("date_from")
            or params.get("from_date")
            or params.get("start_date")
        )

        date_to = (
            params.get("date_to")
            or params.get("to_date")
            or params.get("end_date")
        )

        parsed_from = parse_date(date_from) if date_from else None
        parsed_to = parse_date(date_to) if date_to else None

        if date_from and not parsed_from:
            raise ValidationError({
                "date_from": "Invalid date. Use YYYY-MM-DD."
            })

        if date_to and not parsed_to:
            raise ValidationError({
                "date_to": "Invalid date. Use YYYY-MM-DD."
            })

        if parsed_from and parsed_to and parsed_from > parsed_to:
            raise ValidationError({
                "date_to": "End date cannot be earlier than start date."
            })

        return parsed_from, parsed_to

    # =====================================================
    # DATE BOUNDARY
    # =====================================================

    def make_date_boundary(self, selected_date):

        boundary = datetime.combine(
            selected_date,
            time.min,
        )

        if settings.USE_TZ:
            boundary = timezone.make_aware(
                boundary,
                timezone.get_current_timezone(),
            )

        return boundary

    # =====================================================
    # APPLY DATE FILTERS
    # =====================================================

    def apply_date_filters(self, queryset):

        date_from, date_to = self.get_date_filters()

        if date_from:

            start_datetime = self.make_date_boundary(date_from)

            queryset = queryset.filter(
                created_at__gte=start_datetime
            )

        if date_to:

            next_day = date_to + timedelta(days=1)

            end_datetime = self.make_date_boundary(next_day)

            queryset = queryset.filter(
                created_at__lt=end_datetime
            )

        return queryset

    # =====================================================
    # PAYMENT STATUS FILTER
    # =====================================================

    def apply_payment_status_filter(self, queryset):

        payment_status = (
            self.request.query_params.get("payment_status", "")
            .strip()
            .upper()
        )

        if not payment_status or payment_status in ["ALL", "ANY"]:
            return queryset

        if payment_status == "PAID":

            queryset = queryset.filter(
                amount_paid__gte=F("total")
            )

        elif payment_status in ["PARTIAL", "PARTIALLY_PAID"]:

            queryset = queryset.filter(
                amount_paid__gt=Decimal("0.00"),
                amount_paid__lt=F("total"),
            )

        elif payment_status == "UNPAID":

            queryset = queryset.filter(
                Q(amount_paid__isnull=True)
                | Q(amount_paid__lte=Decimal("0.00"))
            )

        else:

            raise ValidationError({
                "payment_status": (
                    "Invalid payment status. "
                    "Use PAID, PARTIAL, UNPAID or ALL."
                )
            })

        return queryset

    # =====================================================
    # MAIN QUERYSET
    # =====================================================

    def get_queryset(self):

        queryset = (
            Sale.objects
            .select_related(
                "branch",
                "branch__company",
                "customer",
                "created_by",
                "payment_method",
            )
            .prefetch_related(
                "items__product",
            )
        )

        # -------------------------------------------------
        # COMPANY FILTER
        # -------------------------------------------------

        company_id = self.get_integer_param("company")

        # -------------------------------------------------
        # BRANCH FILTER
        # -------------------------------------------------

        branch_id = self.get_integer_param(
            "branch",
            aliases=["branch_id"],
        )

        # Do not return sales from every company or branch
        # when the frontend has not selected a branch/company.
        if not company_id and not branch_id:
            return queryset.none()

        if company_id:

            queryset = queryset.filter(
                branch__company_id=company_id
            )

        if branch_id:

            queryset = queryset.filter(
                branch_id=branch_id
            )

        # -------------------------------------------------
        # CASHIER RESTRICTION
        # -------------------------------------------------

        if self.is_cashier():

            queryset = queryset.filter(
                created_by=self.request.user
            )

        # -------------------------------------------------
        # DATE FILTER
        # -------------------------------------------------

        queryset = self.apply_date_filters(queryset)

        # -------------------------------------------------
        # PAYMENT STATUS
        # -------------------------------------------------

        queryset = self.apply_payment_status_filter(queryset)

        # -------------------------------------------------
        # RECENT SALES FIRST
        # -------------------------------------------------

        return queryset.order_by("-created_at", "-id")

    # =====================================================
    # LIST SALES
    # =====================================================

    def list(self, request, *args, **kwargs):

        queryset = self.filter_queryset(
            self.get_queryset()
        )

        page = self.paginate_queryset(queryset)

        if page is not None:

            serializer = SaleListSerializer(
                page,
                many=True,
                context=self.get_serializer_context(),
            )

            return self.get_paginated_response(
                serializer.data
            )

        serializer = SaleListSerializer(
            queryset,
            many=True,
            context=self.get_serializer_context(),
        )

        return Response({
            "success": True,
            "count": queryset.count(),
            "results": serializer.data,
        })

    # =====================================================
    # DISABLE DIRECT RETRIEVE
    # =====================================================

    def retrieve(self, request, *args, **kwargs):

        return Response(
            {
                "success": False,
                "detail": "Method not allowed.",
            },
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    # =====================================================
    # CREATE SALE
    # =====================================================

    @transaction.atomic
    def create(self, request, *args, **kwargs):

        serializer = SaleCreateSerializer(
            data=request.data,
            context={
                **self.get_serializer_context(),
                "payment_data": request.data.get("payment"),
            },
        )

        serializer.is_valid(raise_exception=True)

        sale = serializer.save()

        response_serializer = SaleDetailSerializer(
            sale,
            context=self.get_serializer_context(),
        )

        return Response(
            {
                "success": True,
                "message": "Sale completed successfully.",
                "data": response_serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )

    # =====================================================
    # UPDATE SALE
    # =====================================================

    @transaction.atomic
    def update(self, request, *args, **kwargs):

        return super().update(request, *args, **kwargs)

    # =====================================================
    # PARTIAL UPDATE SALE
    # =====================================================

    @transaction.atomic
    def partial_update(self, request, *args, **kwargs):

        return super().partial_update(request, *args, **kwargs)

    # =====================================================
    # CANCEL SALE
    # =====================================================

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def cancel(self, request, pk=None):

        sale = self.get_object()

        # Lock the sale row during cancellation.
        sale = (
            Sale.objects
            .select_for_update()
            .get(pk=sale.pk)
        )

        if sale.status == "CANCELLED":

            return Response(
                {
                    "success": False,
                    "message": "Sale is already cancelled.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SaleCancelSerializer(
            data=request.data,
            context={
                **self.get_serializer_context(),
                "sale": sale,
            },
        )

        serializer.is_valid(raise_exception=True)

        reason = serializer.validated_data.get("reason", "")

        # -------------------------------------------------
        # RESTORE STOCK
        # -------------------------------------------------

        sale_items = (
            sale.items
            .select_related("product")
            .all()
        )

        for item in sale_items:

            stock = (
                Stock.objects
                .select_for_update()
                .filter(
                    product=item.product,
                    branch=sale.branch,
                )
                .first()
            )

            if stock:

                old_quantity = stock.quantity

                stock.quantity += item.quantity

                stock.save(
                    update_fields=["quantity"]
                )

            else:

                old_quantity = 0

                stock = Stock.objects.create(
                    product=item.product,
                    branch=sale.branch,
                    quantity=item.quantity,
                )

            StockMovement.objects.create(
                product=item.product,
                branch=sale.branch,
                quantity=item.quantity,
                previous_quantity=old_quantity,
                new_quantity=stock.quantity,
                movement_type="RETURN",
                reference=f"Cancel Sale {sale.invoice_number}",
                created_by=request.user,
                notes=reason,
            )

        # -------------------------------------------------
        # UPDATE SALE STATUS
        # -------------------------------------------------

        sale.status = "CANCELLED"

        cancellation_note = (
            f"Cancelled: {reason}"
            if reason
            else "Sale cancelled."
        )

        existing_notes = (sale.notes or "").strip()

        sale.notes = (
            f"{existing_notes}\n{cancellation_note}"
            if existing_notes
            else cancellation_note
        )

        sale.save(
            update_fields=["status", "notes"]
        )

        # -------------------------------------------------
        # CANCEL RELATED PAYMENTS
        # -------------------------------------------------

        from apps.payments.models import Payment

        Payment.objects.filter(
            sale=sale
        ).exclude(
            status="CANCELLED"
        ).update(
            status="CANCELLED"
        )

        return Response(
            {
                "success": True,
                "message": "Sale cancelled successfully.",
                "data": SaleDetailSerializer(
                    sale,
                    context=self.get_serializer_context(),
                ).data,
            },
            status=status.HTTP_200_OK,
        )

    # =====================================================
    # RECEIPT
    # =====================================================

    @action(detail=True, methods=["get"])
    def receipt(self, request, pk=None):

        sale = self.get_object()

        serializer = SaleReceiptSerializer(
            sale,
            context=self.get_serializer_context(),
        )

        return Response(
            {
                "success": True,
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )

    # =====================================================
    # SALES SUMMARY
    # =====================================================

    @action(detail=False, methods=["get"])
    def summary(self, request):

        queryset = self.filter_queryset(
            self.get_queryset()
        )

        completed_sales = queryset.filter(
            status="COMPLETED"
        )

        summary = completed_sales.aggregate(
            total_sales=Sum("total"),
            total_orders=Count("id"),
            total_tax=Sum("tax_amount"),
            total_discount=Sum("discount"),
        )

        total_sales = (
            summary["total_sales"] or Decimal("0.00")
        )

        total_orders = summary["total_orders"] or 0

        total_tax = (
            summary["total_tax"] or Decimal("0.00")
        )

        total_discount = (
            summary["total_discount"] or Decimal("0.00")
        )

        average_order_value = (
            total_sales / total_orders
            if total_orders
            else Decimal("0.00")
        )

        # -------------------------------------------------
        # TOP PRODUCTS
        # -------------------------------------------------

        top_products = (
            SaleItem.objects
            .filter(sale__in=completed_sales)
            .values("product__name")
            .annotate(
                total_quantity=Sum("quantity"),
                total_revenue=Sum("total"),
            )
            .order_by("-total_revenue")[:10]
        )

        # -------------------------------------------------
        # SALES BY HOUR - LAST 7 DAYS
        # -------------------------------------------------

        seven_days_ago = timezone.now() - timedelta(days=7)

        hourly_sales = (
            completed_sales
            .filter(created_at__gte=seven_days_ago)
            .values("created_at", "total")
        )

        hourly_data = {}

        for sale in hourly_sales:

            created_at = sale["created_at"]

            if not created_at:
                continue

            local_created_at = (
                timezone.localtime(created_at)
                if settings.USE_TZ
                else created_at
            )

            hour_key = f"{local_created_at.hour:02d}:00"

            hourly_data[hour_key] = (
                hourly_data.get(hour_key, 0)
                + float(sale["total"] or 0)
            )

        # -------------------------------------------------
        # SALES BY DAY - LAST 30 DAYS
        # -------------------------------------------------

        thirty_days_ago = timezone.now() - timedelta(days=30)

        daily_sales = (
            completed_sales
            .filter(created_at__gte=thirty_days_ago)
            .values("created_at", "total")
        )

        daily_data = {}

        for sale in daily_sales:

            created_at = sale["created_at"]

            if not created_at:
                continue

            local_created_at = (
                timezone.localtime(created_at)
                if settings.USE_TZ
                else created_at
            )

            day_key = local_created_at.date().isoformat()

            daily_data[day_key] = (
                daily_data.get(day_key, 0)
                + float(sale["total"] or 0)
            )

        # -------------------------------------------------
        # PAYMENT METHODS
        # -------------------------------------------------

        payment_methods = (
            completed_sales
            .values("payment_method")
            .annotate(
                total=Sum("total"),
                count=Count("id"),
            )
            .order_by("-total")
        )

        payment_method_data = {
            str(item["payment_method"]): {
                "total": float(item["total"] or 0),
                "count": item["count"],
            }
            for item in payment_methods
        }

        return Response(
            {
                "success": True,
                "data": {
                    "total_sales": float(total_sales),
                    "total_orders": int(total_orders),
                    "average_order_value": float(
                        average_order_value
                    ),
                    "total_tax": float(total_tax),
                    "total_discount": float(total_discount),
                    "top_products": list(top_products),
                    "sales_by_hour": hourly_data,
                    "sales_by_day": daily_data,
                    "payment_methods": payment_method_data,
                },
            },
            status=status.HTTP_200_OK,
        )

    # =====================================================
    # EXPORT SALES PDF
    # =====================================================

    @action(
        detail=False,
        methods=["get"],
        url_path="export-pdf",
    )
    def export_pdf(self, request):

        queryset = self.filter_queryset(
            self.get_queryset()
        )

        sales = queryset.order_by(
            "-created_at",
            "-id",
        )

        buffer = BytesIO()

        document = SimpleDocTemplate(
            buffer,
            pagesize=landscape(A4),
            rightMargin=12 * mm,
            leftMargin=12 * mm,
            topMargin=12 * mm,
            bottomMargin=12 * mm,
        )

        styles = getSampleStyleSheet()

        title_style = ParagraphStyle(
            "SalesTitle",
            parent=styles["Title"],
            fontSize=16,
            leading=20,
            alignment=TA_CENTER,
            spaceAfter=5,
        )

        subtitle_style = ParagraphStyle(
            "SalesSubtitle",
            parent=styles["Normal"],
            fontSize=9,
            leading=12,
            alignment=TA_CENTER,
            textColor=colors.grey,
        )

        cell_style = ParagraphStyle(
            "SalesCell",
            parent=styles["Normal"],
            fontSize=7,
            leading=9,
            alignment=TA_LEFT,
            wordWrap="CJK",
        )

        right_cell_style = ParagraphStyle(
            "SalesRightCell",
            parent=cell_style,
            alignment=TA_RIGHT,
        )

        elements = []

        elements.append(
            Paragraph("SALES REPORT", title_style)
        )

        generated_at = timezone.localtime(
            timezone.now()
        ).strftime("%d %B %Y %H:%M")

        date_from, date_to = self.get_date_filters()

        period = "All available dates"

        if date_from and date_to:
            period = f"{date_from} to {date_to}"
        elif date_from:
            period = f"From {date_from}"
        elif date_to:
            period = f"Until {date_to}"

        elements.append(
            Paragraph(
                f"Period: {escape(period)} | "
                f"Generated: {escape(generated_at)}",
                subtitle_style,
            )
        )

        elements.append(Spacer(1, 8 * mm))

        headers = [
            "Date",
            "Invoice",
            "Customer",
            "Branch",
            "Total",
            "Paid",
            "Balance",
            "Status",
        ]

        table_data = [headers]

        total_amount = Decimal("0.00")
        total_paid = Decimal("0.00")
        total_balance = Decimal("0.00")

        for sale in sales:

            created_at = sale.created_at

            if created_at and settings.USE_TZ:
                created_at = timezone.localtime(created_at)

            sale_date = (
                created_at.strftime("%d/%m/%Y %H:%M")
                if created_at
                else "-"
            )

            invoice = escape(
                str(sale.invoice_number or "-")
            )

            customer = (
                getattr(sale, "customer_name", None)
                or getattr(sale.customer, "name", None)
                if sale.customer
                else getattr(sale, "customer_name", None)
            )

            customer = escape(str(customer or "Walk-in Customer"))

            branch_name = escape(
                str(sale.branch)
            )

            total = sale.total or Decimal("0.00")
            paid = sale.amount_paid or Decimal("0.00")
            balance = max(total - paid, Decimal("0.00"))

            total_amount += total
            total_paid += paid
            total_balance += balance

            table_data.append([
                Paragraph(escape(sale_date), cell_style),
                Paragraph(invoice, cell_style),
                Paragraph(customer, cell_style),
                Paragraph(branch_name, cell_style),
                Paragraph(f"{total:,.2f}", right_cell_style),
                Paragraph(f"{paid:,.2f}", right_cell_style),
                Paragraph(f"{balance:,.2f}", right_cell_style),
                Paragraph(
                    escape(str(sale.status or "-")),
                    cell_style,
                ),
            ])

        table_data.append([
            Paragraph("<b>TOTAL</b>", cell_style),
            "",
            "",
            "",
            Paragraph(
                f"<b>{total_amount:,.2f}</b>",
                right_cell_style,
            ),
            Paragraph(
                f"<b>{total_paid:,.2f}</b>",
                right_cell_style,
            ),
            Paragraph(
                f"<b>{total_balance:,.2f}</b>",
                right_cell_style,
            ),
            "",
        ])

        sales_table = Table(
            table_data,
            repeatRows=1,
            colWidths=[
                30 * mm,
                35 * mm,
                40 * mm,
                35 * mm,
                27 * mm,
                27 * mm,
                27 * mm,
                22 * mm,
            ],
        )

        sales_table.setStyle(
            TableStyle([
                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.HexColor("#243447"),
                ),
                (
                    "TEXTCOLOR",
                    (0, 0),
                    (-1, 0),
                    colors.white,
                ),
                (
                    "FONTNAME",
                    (0, 0),
                    (-1, 0),
                    "Helvetica-Bold",
                ),
                (
                    "FONTSIZE",
                    (0, 0),
                    (-1, 0),
                    8,
                ),
                (
                    "ALIGN",
                    (4, 1),
                    (6, -1),
                    "RIGHT",
                ),
                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "MIDDLE",
                ),
                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    0.3,
                    colors.HexColor("#CCCCCC"),
                ),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -2),
                    [
                        colors.white,
                        colors.HexColor("#F5F7FA"),
                    ],
                ),
                (
                    "BACKGROUND",
                    (0, -1),
                    (-1, -1),
                    colors.HexColor("#E8EDF2"),
                ),
                (
                    "FONTNAME",
                    (0, -1),
                    (-1, -1),
                    "Helvetica-Bold",
                ),
                (
                    "TOPPADDING",
                    (0, 0),
                    (-1, -1),
                    6,
                ),
                (
                    "BOTTOMPADDING",
                    (0, 0),
                    (-1, -1),
                    6,
                ),
            ])
        )

        elements.append(sales_table)

        elements.append(Spacer(1, 5 * mm))

        elements.append(
            Paragraph(
                f"Total transactions: {sales.count()}",
                styles["Normal"],
            )
        )

        document.build(elements)

        pdf = buffer.getvalue()
        buffer.close()

        response = HttpResponse(
            pdf,
            content_type="application/pdf",
        )

        response["Content-Disposition"] = (
            'attachment; filename="sales_report.pdf"'
        )

        return response
