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
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError

from reportlab.lib import colors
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

    queryset = (
        Sale.objects
        .select_related(
            "branch",
            "customer",
            "created_by",
            "payment_method",
        )
        .prefetch_related("items__product")
        .all()
    )

    # =====================================================
    # FILTERING / SEARCH / ORDERING
    # =====================================================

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
    # SERIALIZER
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
                "date_from": "Invalid start date. Use YYYY-MM-DD."
            })

        if date_to and not parsed_to:
            raise ValidationError({
                "date_to": "Invalid end date. Use YYYY-MM-DD."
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

            start_datetime = self.make_date_boundary(
                date_from
            )

            queryset = queryset.filter(
                created_at__gte=start_datetime
            )

        if date_to:

            next_day = date_to + timedelta(days=1)

            end_datetime = self.make_date_boundary(
                next_day
            )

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
    # QUERYSET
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
            .prefetch_related("items__product")
        )

        # -------------------------------------------------
        # SELECTED COMPANY
        # -------------------------------------------------

        company_id = self.request.query_params.get("company")

        if not company_id:
            return queryset.none()

        try:
            company_id = int(company_id)
        except (TypeError, ValueError):
            raise ValidationError({
                "company": "Invalid company ID."
            })

        # -------------------------------------------------
        # COMPANY FILTER
        # -------------------------------------------------

        queryset = queryset.filter(
            branch__company_id=company_id
        )

        # -------------------------------------------------
        # CASHIER FILTER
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

        queryset = self.apply_payment_status_filter(
            queryset
        )

        return queryset
    # =====================================================
    # RETRIEVE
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

        serializer = self.get_serializer(
            data=request.data,
            context={
                **self.get_serializer_context(),
                "payment_data": request.data.get("payment"),
            },
        )

        serializer.is_valid(raise_exception=True)

        sale = serializer.save()

        return Response(
            {
                "success": True,
                "message": "Sale completed successfully.",
                "data": SaleDetailSerializer(
                    sale,
                    context=self.get_serializer_context(),
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )

    # =====================================================
    # CANCEL SALE
    # =====================================================

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def cancel(self, request, pk=None):

        sale = self.get_object()

        if sale.status == "CANCELLED":

            return Response(
                {
                    "success": False,
                    "message": "Sale is already cancelled.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(
            data=request.data,
            context={
                "request": request,
                "sale": sale,
            },
        )

        serializer.is_valid(raise_exception=True)

        reason = serializer.validated_data.get("reason", "")

        # -------------------------------------------------
        # RESTORE STOCK
        # -------------------------------------------------

        sale_items = sale.items.select_related("product").all()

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

                stock.save(update_fields=["quantity"])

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

        sale.save(update_fields=["status", "notes"])

        # -------------------------------------------------
        # CANCEL RELATED PAYMENTS
        # -------------------------------------------------

        from apps.payments.models import Payment

        Payment.objects.filter(sale=sale).update(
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

        serializer = self.get_serializer(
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

        total_sales = summary["total_sales"] or Decimal("0.00")
        total_orders = summary["total_orders"] or 0
        total_tax = summary["total_tax"] or Decimal("0.00")
        total_discount = summary["total_discount"] or Decimal("0.00")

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
                    "average_order_value": float(average_order_value),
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

        # -------------------------------------------------
        # VALIDATE DATE FILTERS
        # -------------------------------------------------

        date_from, date_to = self.get_date_filters()

        if not date_from and not date_to:

            return Response(
                {
                    "success": False,
                    "message": "Please provide at least one date filter.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # GET FILTERED SALES
        # -------------------------------------------------

        sales = list(
            self.filter_queryset(
                self.get_queryset()
            ).order_by("-created_at")
        )

        # -------------------------------------------------
        # PDF CONFIGURATION
        # -------------------------------------------------

        buffer = BytesIO()

        page_size = landscape(A4)

        document = SimpleDocTemplate(
            buffer,
            pagesize=page_size,
            rightMargin=10 * mm,
            leftMargin=10 * mm,
            topMargin=12 * mm,
            bottomMargin=15 * mm,
        )

        styles = getSampleStyleSheet()

        title_style = ParagraphStyle(
            "SalesReportTitle",
            parent=styles["Title"],
            fontSize=18,
            alignment=1,
            spaceAfter=6,
        )

        normal_style = ParagraphStyle(
            "SalesReportNormal",
            parent=styles["Normal"],
            fontSize=8,
        )

        # Product names can be longer, so use a wrapping style.
        product_style = ParagraphStyle(
            "SalesReportProducts",
            parent=styles["Normal"],
            fontSize=7,
            leading=9,
            wordWrap="CJK",
        )

        elements = []

        # -------------------------------------------------
        # REPORT HEADER
        # -------------------------------------------------

        elements.append(
            Paragraph("SALES REPORT", title_style)
        )

        period = (
            f"{date_from.isoformat() if date_from else 'Beginning'} "
            f"to "
            f"{date_to.isoformat() if date_to else 'Present'}"
        )

        elements.append(
            Paragraph(
                f"<b>Reporting Period:</b> {period}",
                normal_style,
            )
        )

        generated_at = (
            timezone.localtime()
            if settings.USE_TZ
            else timezone.now()
        )

        elements.append(
            Paragraph(
                f"<b>Generated:</b> "
                f"{generated_at.strftime('%d-%m-%Y %H:%M')}",
                normal_style,
            )
        )

        elements.append(
            Paragraph(
                f"<b>Total Transactions:</b> {len(sales)}",
                normal_style,
            )
        )

        elements.append(Spacer(1, 8 * mm))

        # -------------------------------------------------
        # TABLE HEADER - INCLUDING PRODUCT NAMES
        # -------------------------------------------------

        table_data = [[
            "Date",
            "Invoice",
            "Customer",
            "Products",
            "Branch",
            "Sold By",
            "Payment",
            "Status",
            "Subtotal",
            "Discount",
            "Total",
        ]]

        completed_count = 0
        cancelled_count = 0

        completed_subtotal = Decimal("0.00")
        completed_discount = Decimal("0.00")
        completed_total = Decimal("0.00")

        # -------------------------------------------------
        # BUILD SALES ROWS
        # -------------------------------------------------

        for sale in sales:

            customer = (
                getattr(sale.customer, "name", None)
                if sale.customer
                else None
            ) or getattr(sale, "customer_name", None) or "Walk-in Customer"

            branch = (
                getattr(sale.branch, "name", "N/A")
                if sale.branch
                else "N/A"
            )

            created_by = sale.created_by

            sold_by = (
                created_by.get_full_name() or created_by.username
                if created_by
                else "N/A"
            )

            payment_method = (
                getattr(sale.payment_method, "name", None)
                or str(sale.payment_method)
                if sale.payment_method
                else "N/A"
            )

            subtotal = Decimal(str(sale.subtotal or 0))
            discount = Decimal(str(sale.discount or 0))
            total = Decimal(str(sale.total or 0))

            if sale.status == "COMPLETED":

                completed_count += 1
                completed_subtotal += subtotal
                completed_discount += discount
                completed_total += total

            elif sale.status == "CANCELLED":

                cancelled_count += 1

            # -------------------------------------------------
            # GET ALL PRODUCT NAMES FOR THIS SALE
            # -------------------------------------------------

            sale_items = sale.items.all()

            product_names = []

            for item in sale_items:

                product_name = (
                    getattr(item.product, "name", None)
                    if item.product
                    else None
                )

                if product_name:
                    product_names.append(str(product_name))
                else:
                    product_names.append("Unknown Product")

            if product_names:

                products_html = "<br/>".join(
                    escape(name)
                    for name in product_names
                )

                products_cell = Paragraph(
                    products_html,
                    product_style,
                )

            else:

                products_cell = Paragraph(
                    "No products",
                    product_style,
                )

            # -------------------------------------------------
            # DATE
            # -------------------------------------------------

            created_at = sale.created_at

            if created_at and settings.USE_TZ:
                created_at = timezone.localtime(created_at)

            formatted_date = (
                created_at.strftime("%d-%m-%Y %H:%M")
                if created_at
                else "N/A"
            )

            # -------------------------------------------------
            # APPEND SALE ROW
            # -------------------------------------------------

            table_data.append([
                formatted_date,
                str(sale.invoice_number or "N/A"),
                Paragraph(
                    escape(str(customer)[:60]),
                    product_style,
                ),
                products_cell,
                str(branch)[:25],
                str(sold_by)[:25],
                str(payment_method)[:20],
                str(sale.status or "N/A"),
                f"{subtotal:,.2f}",
                f"{discount:,.2f}",
                f"{total:,.2f}",
            ])

        # -------------------------------------------------
        # SALES TABLE
        # -------------------------------------------------

        col_widths = [
            26 * mm,  # Date
            21 * mm,  # Invoice
            29 * mm,  # Customer
            48 * mm,  # Products
            22 * mm,  # Branch
            22 * mm,  # Sold By
            18 * mm,  # Payment
            18 * mm,  # Status
            22 * mm,  # Subtotal
            22 * mm,  # Discount
            22 * mm,  # Total
        ]

        sales_table = Table(
            table_data,
            colWidths=col_widths,
            repeatRows=1,
        )

        sales_table.setStyle(
            TableStyle([
                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.HexColor("#1F2937"),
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
                    (-1, -1),
                    7,
                ),
                (
                    "ALIGN",
                    (8, 1),
                    (-1, -1),
                    "RIGHT",
                ),
                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    0.3,
                    colors.grey,
                ),
                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "TOP",
                ),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -1),
                    [
                        colors.white,
                        colors.HexColor("#F3F4F6"),
                    ],
                ),
                (
                    "TOPPADDING",
                    (0, 0),
                    (-1, -1),
                    5,
                ),
                (
                    "BOTTOMPADDING",
                    (0, 0),
                    (-1, -1),
                    5,
                ),
                (
                    "LEFTPADDING",
                    (0, 0),
                    (-1, -1),
                    4,
                ),
                (
                    "RIGHTPADDING",
                    (0, 0),
                    (-1, -1),
                    4,
                ),
            ])
        )

        elements.append(sales_table)

        # -------------------------------------------------
        # FINANCIAL SUMMARY
        # -------------------------------------------------

        elements.append(Spacer(1, 10 * mm))

        elements.append(
            Paragraph(
                "FINANCIAL SUMMARY",
                styles["Heading2"],
            )
        )

        summary_data = [
            ["Metric", "Amount / Count"],
            ["Completed Transactions", str(completed_count)],
            ["Cancelled Transactions", str(cancelled_count)],
            [
                "Completed Sales Subtotal",
                f"TSh {completed_subtotal:,.2f}",
            ],
            [
                "Completed Sales Discount",
                f"TSh {completed_discount:,.2f}",
            ],
            [
                "Completed Sales Total",
                f"TSh {completed_total:,.2f}",
            ],
        ]

        summary_table = Table(
            summary_data,
            colWidths=[85 * mm, 65 * mm],
        )

        summary_table.setStyle(
            TableStyle([
                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.HexColor("#1F2937"),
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
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    0.4,
                    colors.grey,
                ),
                (
                    "ALIGN",
                    (1, 1),
                    (1, -1),
                    "RIGHT",
                ),
                (
                    "FONTSIZE",
                    (0, 0),
                    (-1, -1),
                    9,
                ),
                (
                    "LEFTPADDING",
                    (0, 0),
                    (-1, -1),
                    6,
                ),
                (
                    "RIGHTPADDING",
                    (0, 0),
                    (-1, -1),
                    6,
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

        elements.append(summary_table)

        # -------------------------------------------------
        # PAGE FOOTER
        # -------------------------------------------------

        def add_page_number(canvas, doc):

            canvas.saveState()

            canvas.setFont("Helvetica", 8)

            canvas.drawRightString(
                page_size[0] - 10 * mm,
                7 * mm,
                f"Page {doc.page}",
            )

            canvas.restoreState()

        # -------------------------------------------------
        # GENERATE PDF
        # -------------------------------------------------

        document.build(
            elements,
            onFirstPage=add_page_number,
            onLaterPages=add_page_number,
        )

        buffer.seek(0)

        filename = (
            f"Sales_Report_"
            f"{date_from.isoformat() if date_from else 'all'}_to_"
            f"{date_to.isoformat() if date_to else 'all'}.pdf"
        )

        # -------------------------------------------------
        # STREAM PDF IN BROWSER
        # -------------------------------------------------

        response = HttpResponse(
            buffer.getvalue(),
            content_type="application/pdf",
        )

        response["Content-Disposition"] = (
            f'inline; filename="{filename}"'
        )

        return response