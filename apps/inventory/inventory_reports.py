
from io import BytesIO
from datetime import datetime, time, timedelta
from decimal import Decimal
from xml.sax.saxutils import escape

from django.db.models import Sum, Count, Q, F as models_f
from django.http import HttpResponse
from django.utils import timezone

from rest_framework.views import APIView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status

from openpyxl import Workbook
from openpyxl.styles import (
    Font,
    PatternFill,
    Alignment,
    Border,
    Side,
)
from openpyxl.utils import get_column_letter

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import (
    getSampleStyleSheet,
    ParagraphStyle,
)
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    PageBreak,
)

from .models import Stock, StockMovement


# ============================================================
# INVENTORY REPORT SERVICE
# ============================================================

class InventoryReportService:

    @staticmethod
    def get_filters(request):
        """
        Validate and retrieve report filters.

        Supported query parameters:
            branch
            branch_id
            from_date
            to_date
            movement_type
        """

        branch_value = (
            request.query_params.get("branch")
            or request.query_params.get("branch_id")
        )

        if not branch_value:
            return None, {
                "error": "A branch ID is required."
            }

        try:
            branch_id = int(branch_value)
        except (TypeError, ValueError):
            return None, {
                "error": "Branch ID must be a valid integer."
            }

        if branch_id <= 0:
            return None, {
                "error": "Branch ID must be greater than zero."
            }

        from_date = request.query_params.get("from_date")
        to_date = request.query_params.get("to_date")

        movement_type = request.query_params.get(
            "movement_type"
        )

        parsed_from_date = None
        parsed_to_date = None

        try:
            if from_date:
                parsed_from_date = datetime.strptime(
                    from_date,
                    "%Y-%m-%d"
                ).date()

            if to_date:
                parsed_to_date = datetime.strptime(
                    to_date,
                    "%Y-%m-%d"
                ).date()

        except ValueError:
            return None, {
                "error": "Dates must use YYYY-MM-DD format."
            }

        if (
            parsed_from_date
            and parsed_to_date
            and parsed_from_date > parsed_to_date
        ):
            return None, {
                "error": "from_date cannot be later than to_date."
            }

        valid_movement_types = dict(
            StockMovement.MOVEMENT_TYPES
        )

        if movement_type:
            movement_type = movement_type.upper()

            if movement_type not in valid_movement_types:
                return None, {
                    "error": "Invalid movement_type.",
                    "valid_types": list(
                        valid_movement_types.keys()
                    ),
                }

        return {
            "branch_id": branch_id,
            "from_date": parsed_from_date,
            "to_date": parsed_to_date,
            "movement_type": movement_type,
        }, None

    @staticmethod
    def get_report_data(filters):
        """
        Build inventory report data for the selected branch.
        """

        branch_id = filters["branch_id"]

        stocks = Stock.objects.select_related(
            "product",
            "product__category",
            "branch",
        ).filter(
            branch_id=branch_id
        ).order_by(
            "product__name"
        )

        movements = StockMovement.objects.select_related(
            "product",
            "branch",
            "created_by",
        ).filter(
            branch_id=branch_id
        )

        # Apply movement date filters.
        if filters["from_date"]:
            start_datetime = timezone.make_aware(
                datetime.combine(
                    filters["from_date"],
                    time.min
                )
            )

            movements = movements.filter(
                created_at__gte=start_datetime
            )

        if filters["to_date"]:
            end_datetime = timezone.make_aware(
                datetime.combine(
                    filters["to_date"] + timedelta(days=1),
                    time.min
                )
            )

            movements = movements.filter(
                created_at__lt=end_datetime
            )

        if filters["movement_type"]:
            movements = movements.filter(
                movement_type=filters["movement_type"]
            )

        movements = movements.order_by("-created_at")

        # Stock summary.
        summary = stocks.aggregate(
            total_products=Count("id"),
            total_quantity=Sum("quantity"),
            total_reserved=Sum("reserved_quantity"),
        )

        total_products = summary["total_products"] or 0
        total_quantity = summary["total_quantity"] or 0
        total_reserved = summary["total_reserved"] or 0

        total_available = max(
            0,
            total_quantity - total_reserved
        )

        low_stock = stocks.filter(
            quantity__gt=0,
            quantity__lte=models_f("min_quantity")
        ).count()

        out_of_stock = stocks.filter(
            quantity=0
        ).count()

        # Movement summary.
        movement_summary = movements.values(
            "movement_type"
        ).annotate(
            total_movements=Count("id"),
            total_quantity=Sum("quantity"),
        ).order_by(
            "movement_type"
        )

        movement_total = movements.aggregate(
            total_movements=Count("id"),
            total_quantity=Sum("quantity"),
        )

        return {
            "stocks": stocks,
            "movements": movements,
            "summary": {
                "total_products": total_products,
                "total_quantity": total_quantity,
                "total_reserved": total_reserved,
                "total_available": total_available,
                "low_stock": low_stock,
                "out_of_stock": out_of_stock,
            },
            "movement_summary": list(movement_summary),
            "movement_totals": {
                "total_movements": (
                    movement_total["total_movements"] or 0
                ),
                "total_quantity": (
                    movement_total["total_quantity"] or 0
                ),
            },
            "branch": (
                stocks.first().branch
                if stocks.exists()
                else None
            ),
            "filters": filters,
        }


# ============================================================
# REPORT HELPERS
# ============================================================

def get_product_category(stock):
    category = getattr(
        stock.product,
        "category",
        None
    )

    return getattr(category, "name", "") if category else ""


def get_product_sku(stock):
    return getattr(
        stock.product,
        "sku",
        ""
    ) or ""


def get_product_cost(stock):
    return getattr(
        stock.product,
        "cost_price",
        Decimal("0.00")
    ) or Decimal("0.00")


def get_product_selling_price(stock):
    return getattr(
        stock.product,
        "selling_price",
        Decimal("0.00")
    ) or Decimal("0.00")


def get_stock_status(stock):
    if stock.quantity <= 0:
        return "OUT OF STOCK"

    if stock.quantity <= stock.min_quantity:
        return "LOW STOCK"

    return "IN STOCK"


def get_report_filename(extension):
    timestamp = timezone.localtime().strftime(
        "%Y%m%d_%H%M%S"
    )

    return f"inventory_report_{timestamp}.{extension}"


# ============================================================
# PDF TEXT HELPERS
# ============================================================

def pdf_cell(value, style=None):
    """
    Convert text into a wrapping PDF table cell.

    Handles:
        Long product names
        Long SKUs
        Long categories
        Long references
        Long usernames
        Special HTML characters
    """

    if value is None:
        value = ""

    value = escape(str(value))

    return Paragraph(
        value,
        style or ParagraphStyle(
            "InventoryCell",
            fontName="Helvetica",
            fontSize=6.5,
            leading=8,
            alignment=TA_LEFT,
            wordWrap="CJK",
            splitLongWords=1,
        )
    )


# ============================================================
# BASE REPORT VIEW
# ============================================================

class BaseInventoryReportView(APIView):

    permission_classes = [AllowAny]

    def get_report(self, request):
        filters, error = InventoryReportService.get_filters(
            request
        )

        if error:
            return None, Response(
                error,
                status=status.HTTP_400_BAD_REQUEST
            )

        report_data = InventoryReportService.get_report_data(
            filters
        )

        return report_data, None


# ============================================================
# JSON INVENTORY REPORT
# GET /api/v1/inventory/reports/?branch=1
# ============================================================

class InventoryJSONReportView(BaseInventoryReportView):

    def get(self, request):
        report, error_response = self.get_report(request)

        if error_response:
            return error_response

        stocks_data = []

        for stock in report["stocks"]:
            stocks_data.append({
                "id": stock.id,
                "product_id": stock.product_id,
                "product_name": stock.product.name,
                "product_sku": get_product_sku(stock),
                "category": get_product_category(stock),
                "branch_id": stock.branch_id,
                "branch_name": stock.branch.name,
                "quantity": stock.quantity,
                "reserved_quantity": stock.reserved_quantity,
                "available_quantity": stock.available_quantity,
                "min_quantity": stock.min_quantity,
                "max_quantity": stock.max_quantity,
                "cost_price": str(get_product_cost(stock)),
                "selling_price": str(
                    get_product_selling_price(stock)
                ),
                "status": get_stock_status(stock),
                "last_updated": stock.last_updated,
            })

        movements_data = []

        for movement in report["movements"]:
            movements_data.append({
                "id": movement.id,
                "product_id": movement.product_id,
                "product_name": movement.product.name,
                "product_sku": (
                    getattr(movement.product, "sku", "") or ""
                ),
                "branch_id": movement.branch_id,
                "branch_name": movement.branch.name,
                "quantity": movement.quantity,
                "previous_quantity": movement.previous_quantity,
                "new_quantity": movement.new_quantity,
                "movement_type": movement.movement_type,
                "reference": movement.reference,
                "notes": movement.notes,
                "created_by": (
                    str(movement.created_by)
                    if movement.created_by else None
                ),
                "created_at": movement.created_at,
            })

        return Response({
            "summary": report["summary"],
            "movement_totals": report["movement_totals"],
            "movement_summary": report["movement_summary"],
            "stocks": stocks_data,
            "movements": movements_data,
        })


# ============================================================
# PDF INVENTORY REPORT
# GET /api/v1/inventory/reports/pdf/?branch=1
# ============================================================

class InventoryPDFReportView(BaseInventoryReportView):

    def get(self, request):
        report, error_response = self.get_report(request)

        if error_response:
            return error_response

        buffer = BytesIO()

        document = SimpleDocTemplate(
            buffer,
            pagesize=landscape(A4),
            rightMargin=10 * mm,
            leftMargin=10 * mm,
            topMargin=12 * mm,
            bottomMargin=12 * mm,
        )

        styles = getSampleStyleSheet()

        # ----------------------------------------------------
        # PDF STYLES
        # ----------------------------------------------------

        title_style = ParagraphStyle(
            "InventoryTitle",
            parent=styles["Title"],
            alignment=TA_CENTER,
            fontSize=18,
            leading=22,
            spaceAfter=8,
        )

        subtitle_style = ParagraphStyle(
            "InventorySubtitle",
            parent=styles["Normal"],
            alignment=TA_CENTER,
            fontSize=9,
            leading=12,
            textColor=colors.grey,
            spaceAfter=12,
        )

        section_style = ParagraphStyle(
            "InventorySection",
            parent=styles["Heading2"],
            fontSize=12,
            leading=15,
            spaceBefore=10,
            spaceAfter=6,
        )

        pdf_cell_style = ParagraphStyle(
            "InventoryTableCell",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=6.5,
            leading=8,
            alignment=TA_LEFT,
            wordWrap="CJK",
            splitLongWords=1,
        )

        pdf_header_style = ParagraphStyle(
            "InventoryTableHeader",
            parent=styles["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7,
            leading=8,
            alignment=TA_CENTER,
            textColor=colors.white,
            wordWrap="CJK",
            splitLongWords=1,
        )

        pdf_small_style = ParagraphStyle(
            "InventorySmallCell",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=6,
            leading=7,
            alignment=TA_LEFT,
            wordWrap="CJK",
            splitLongWords=1,
        )

        story = []

        # ----------------------------------------------------
        # REPORT TITLE
        # ----------------------------------------------------

        story.append(
            Paragraph(
                "INVENTORY REPORT",
                title_style
            )
        )

        branch = report["branch"]

        branch_name = (
            branch.name if branch else
            f"Branch ID: {report['filters']['branch_id']}"
        )

        generated_at = timezone.localtime().strftime(
            "%d %B %Y %H:%M"
        )

        story.append(
            Paragraph(
                f"Branch: {escape(str(branch_name))} | "
                f"Generated: {generated_at}",
                subtitle_style
            )
        )

        # ----------------------------------------------------
        # REPORT FILTERS
        # ----------------------------------------------------

        filter_parts = []

        if report["filters"]["from_date"]:
            filter_parts.append(
                f"From: {report['filters']['from_date']}"
            )

        if report["filters"]["to_date"]:
            filter_parts.append(
                f"To: {report['filters']['to_date']}"
            )

        if report["filters"]["movement_type"]:
            filter_parts.append(
                f"Movement: {report['filters']['movement_type']}"
            )

        if filter_parts:
            story.append(
                Paragraph(
                    escape(" | ".join(filter_parts)),
                    subtitle_style
                )
            )

        # ----------------------------------------------------
        # INVENTORY SUMMARY
        # ----------------------------------------------------

        story.append(
            Paragraph(
                "Inventory Summary",
                section_style
            )
        )

        summary = report["summary"]

        summary_data = [
            ["Metric", "Value"],
            ["Total Products", summary["total_products"]],
            ["Total Stock Quantity", summary["total_quantity"]],
            ["Reserved Quantity", summary["total_reserved"]],
            ["Available Quantity", summary["total_available"]],
            ["Low Stock Products", summary["low_stock"]],
            ["Out of Stock Products", summary["out_of_stock"]],
            [
                "Total Movements",
                report["movement_totals"]["total_movements"]
            ],
            [
                "Movement Quantity",
                report["movement_totals"]["total_quantity"]
            ],
        ]

        summary_table = Table(
            summary_data,
            colWidths=[
                85 * mm,
                45 * mm
            ],
            repeatRows=1,
        )

        summary_table.setStyle(
            TableStyle([
                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.HexColor("#1F4E78")
                ),
                (
                    "TEXTCOLOR",
                    (0, 0),
                    (-1, 0),
                    colors.white
                ),
                (
                    "FONTNAME",
                    (0, 0),
                    (-1, 0),
                    "Helvetica-Bold"
                ),
                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    0.4,
                    colors.grey
                ),
                (
                    "FONTSIZE",
                    (0, 0),
                    (-1, -1),
                    8
                ),
                (
                    "PADDING",
                    (0, 0),
                    (-1, -1),
                    6
                ),
                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "MIDDLE"
                ),
            ])
        )

        story.append(summary_table)

        # ----------------------------------------------------
        # STOCK DETAILS
        # ----------------------------------------------------

        story.append(
            Paragraph(
                "Stock Details",
                section_style
            )
        )

        stock_data = [[
            pdf_cell("Product", pdf_header_style),
            pdf_cell("SKU", pdf_header_style),
            pdf_cell("Category", pdf_header_style),
            pdf_cell("Quantity", pdf_header_style),
            pdf_cell("Reserved", pdf_header_style),
            pdf_cell("Available", pdf_header_style),
            pdf_cell("Min", pdf_header_style),
            pdf_cell("Cost Price", pdf_header_style),
            pdf_cell("Selling Price", pdf_header_style),
            pdf_cell("Status", pdf_header_style),
        ]]

        for stock in report["stocks"]:
            stock_data.append([
                pdf_cell(
                    stock.product.name,
                    pdf_cell_style
                ),
                pdf_cell(
                    get_product_sku(stock),
                    pdf_cell_style
                ),
                pdf_cell(
                    get_product_category(stock),
                    pdf_cell_style
                ),
                stock.quantity,
                stock.reserved_quantity,
                stock.available_quantity,
                stock.min_quantity,
                pdf_cell(
                    get_product_cost(stock),
                    pdf_cell_style
                ),
                pdf_cell(
                    get_product_selling_price(stock),
                    pdf_cell_style
                ),
                pdf_cell(
                    get_stock_status(stock),
                    pdf_cell_style
                ),
            ])

        if len(stock_data) == 1:
            stock_data.append([
                pdf_cell(
                    "No inventory records",
                    pdf_cell_style
                ),
                "", "", "", "", "", "", "", "", ""
            ])

        stock_table = Table(
            stock_data,
            repeatRows=1,
            colWidths=[
                38 * mm,
                22 * mm,
                30 * mm,
                13 * mm,
                13 * mm,
                14 * mm,
                10 * mm,
                22 * mm,
                22 * mm,
                18 * mm,
            ],
            hAlign="LEFT",
        )

        stock_table.setStyle(
            TableStyle([
                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.HexColor("#1F4E78")
                ),
                (
                    "TEXTCOLOR",
                    (0, 0),
                    (-1, 0),
                    colors.white
                ),
                (
                    "FONTNAME",
                    (0, 0),
                    (-1, 0),
                    "Helvetica-Bold"
                ),
                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    0.3,
                    colors.grey
                ),
                (
                    "LEFTPADDING",
                    (0, 0),
                    (-1, -1),
                    4
                ),
                (
                    "RIGHTPADDING",
                    (0, 0),
                    (-1, -1),
                    4
                ),
                (
                    "TOPPADDING",
                    (0, 0),
                    (-1, -1),
                    5
                ),
                (
                    "BOTTOMPADDING",
                    (0, 0),
                    (-1, -1),
                    5
                ),
                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "MIDDLE"
                ),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -1),
                    [
                        colors.white,
                        colors.HexColor("#F2F6FA")
                    ]
                ),
            ])
        )

        story.append(stock_table)

        # ----------------------------------------------------
        # STOCK MOVEMENT SUMMARY
        # ----------------------------------------------------

        story.append(
            Paragraph(
                "Stock Movement Summary",
                section_style
            )
        )

        movement_summary_data = [[
            pdf_cell("Movement Type", pdf_header_style),
            pdf_cell("Number of Movements", pdf_header_style),
            pdf_cell("Total Quantity", pdf_header_style),
        ]]

        for item in report["movement_summary"]:
            movement_summary_data.append([
                pdf_cell(
                    item["movement_type"],
                    pdf_cell_style
                ),
                item["total_movements"],
                item["total_quantity"] or 0,
            ])

        if len(movement_summary_data) == 1:
            movement_summary_data.append([
                pdf_cell("No movements", pdf_cell_style),
                0,
                0,
            ])

        movement_summary_table = Table(
            movement_summary_data,
            repeatRows=1,
            colWidths=[
                55 * mm,
                55 * mm,
                55 * mm,
            ]
        )

        movement_summary_table.setStyle(
            TableStyle([
                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.HexColor("#1F4E78")
                ),
                (
                    "TEXTCOLOR",
                    (0, 0),
                    (-1, 0),
                    colors.white
                ),
                (
                    "FONTNAME",
                    (0, 0),
                    (-1, 0),
                    "Helvetica-Bold"
                ),
                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    0.4,
                    colors.grey
                ),
                (
                    "FONTSIZE",
                    (0, 0),
                    (-1, -1),
                    8
                ),
                (
                    "PADDING",
                    (0, 0),
                    (-1, -1),
                    5
                ),
                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "MIDDLE"
                ),
            ])
        )

        story.append(movement_summary_table)

        # ----------------------------------------------------
        # STOCK MOVEMENT HISTORY
        # ----------------------------------------------------

        story.append(
            Paragraph(
                "Stock Movement History",
                section_style
            )
        )

        movement_data = [[
            pdf_cell("Date", pdf_header_style),
            pdf_cell("Product", pdf_header_style),
            pdf_cell("Type", pdf_header_style),
            pdf_cell("Quantity", pdf_header_style),
            pdf_cell("Previous", pdf_header_style),
            pdf_cell("New", pdf_header_style),
            pdf_cell("Reference", pdf_header_style),
            pdf_cell("Created By", pdf_header_style),
        ]]

        for movement in report["movements"]:
            movement_data.append([
                pdf_cell(
                    timezone.localtime(
                        movement.created_at
                    ).strftime("%Y-%m-%d %H:%M"),
                    pdf_small_style
                ),
                pdf_cell(
                    movement.product.name,
                    pdf_cell_style
                ),
                pdf_cell(
                    movement.movement_type,
                    pdf_cell_style
                ),
                movement.quantity,
                movement.previous_quantity,
                movement.new_quantity,
                pdf_cell(
                    movement.reference or "",
                    pdf_cell_style
                ),
                pdf_cell(
                    movement.created_by or "",
                    pdf_cell_style
                ),
            ])

        if len(movement_data) == 1:
            movement_data.append([
                pdf_cell("No movements", pdf_cell_style),
                "", "", "", "", "", "", ""
            ])

        movement_table = Table(
            movement_data,
            repeatRows=1,
            colWidths=[
                30 * mm,
                48 * mm,
                20 * mm,
                15 * mm,
                17 * mm,
                15 * mm,
                32 * mm,
                30 * mm,
            ],
            hAlign="LEFT",
        )

        movement_table.setStyle(
            TableStyle([
                (
                    "BACKGROUND",
                    (0, 0),
                    (-1, 0),
                    colors.HexColor("#1F4E78")
                ),
                (
                    "TEXTCOLOR",
                    (0, 0),
                    (-1, 0),
                    colors.white
                ),
                (
                    "FONTNAME",
                    (0, 0),
                    (-1, 0),
                    "Helvetica-Bold"
                ),
                (
                    "GRID",
                    (0, 0),
                    (-1, -1),
                    0.3,
                    colors.grey
                ),
                (
                    "LEFTPADDING",
                    (0, 0),
                    (-1, -1),
                    4
                ),
                (
                    "RIGHTPADDING",
                    (0, 0),
                    (-1, -1),
                    4
                ),
                (
                    "TOPPADDING",
                    (0, 0),
                    (-1, -1),
                    5
                ),
                (
                    "BOTTOMPADDING",
                    (0, 0),
                    (-1, -1),
                    5
                ),
                (
                    "VALIGN",
                    (0, 0),
                    (-1, -1),
                    "MIDDLE"
                ),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -1),
                    [
                        colors.white,
                        colors.HexColor("#F2F6FA")
                    ]
                ),
            ])
        )

        story.append(movement_table)

        # ----------------------------------------------------
        # GENERATE PDF
        # ----------------------------------------------------

        document.build(story)

        buffer.seek(0)

        response = HttpResponse(
            buffer.getvalue(),
            content_type="application/pdf"
        )

        response["Content-Disposition"] = (
            f'attachment; filename="{get_report_filename("pdf")}"'
        )

        return response


# ============================================================
# EXCEL INVENTORY REPORT
# GET /api/v1/inventory/reports/excel/?branch=1
# ============================================================

class InventoryExcelReportView(BaseInventoryReportView):

    def get(self, request):
        report, error_response = self.get_report(request)

        if error_response:
            return error_response

        workbook = Workbook()

        # ----------------------------------------------------
        # STYLES
        # ----------------------------------------------------

        header_fill = PatternFill(
            fill_type="solid",
            fgColor="1F4E78"
        )

        header_font = Font(
            bold=True,
            color="FFFFFF"
        )

        title_font = Font(
            bold=True,
            size=16
        )

        bold_font = Font(
            bold=True
        )

        thin_border = Border(
            bottom=Side(
                style="thin",
                color="D9E2F3"
            )
        )

        def style_header(sheet, row=1):
            for cell in sheet[row]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(
                    horizontal="center",
                    vertical="center",
                    wrap_text=True,
                )

        def auto_width(sheet):
            for column in sheet.columns:
                max_length = 0

                column_letter = get_column_letter(
                    column[0].column
                )

                for cell in column:
                    try:
                        value_length = len(
                            str(cell.value or "")
                        )

                        max_length = max(
                            max_length,
                            value_length
                        )

                    except Exception:
                        pass

                sheet.column_dimensions[
                    column_letter
                ].width = min(max_length + 3, 40)

        branch = report["branch"]

        branch_name = (
            branch.name if branch else
            f"Branch ID: {report['filters']['branch_id']}"
        )

        generated_at = timezone.localtime().strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        # ----------------------------------------------------
        # SHEET 1: SUMMARY
        # ----------------------------------------------------

        summary_sheet = workbook.active
        summary_sheet.title = "Summary"

        summary_sheet["A1"] = "INVENTORY REPORT"
        summary_sheet["A1"].font = title_font

        summary_sheet["A2"] = "Branch"
        summary_sheet["B2"] = branch_name

        summary_sheet["A3"] = "Generated At"
        summary_sheet["B3"] = generated_at

        summary_sheet["A5"] = "INVENTORY SUMMARY"
        summary_sheet["A5"].font = bold_font

        summary_sheet.append([])
        summary_sheet.append([
            "Metric",
            "Value",
        ])

        style_header(summary_sheet, 7)

        summary = report["summary"]

        summary_rows = [
            ("Total Products", summary["total_products"]),
            ("Total Stock Quantity", summary["total_quantity"]),
            ("Reserved Quantity", summary["total_reserved"]),
            ("Available Quantity", summary["total_available"]),
            ("Low Stock Products", summary["low_stock"]),
            ("Out of Stock Products", summary["out_of_stock"]),
            (
                "Total Movements",
                report["movement_totals"]["total_movements"]
            ),
            (
                "Movement Quantity",
                report["movement_totals"]["total_quantity"]
            ),
        ]

        for row in summary_rows:
            summary_sheet.append(list(row))

        summary_sheet["A17"] = "MOVEMENT SUMMARY"
        summary_sheet["A17"].font = bold_font

        summary_sheet.append([])
        summary_sheet.append([
            "Movement Type",
            "Number of Movements",
            "Total Quantity",
        ])

        style_header(summary_sheet, 19)

        for item in report["movement_summary"]:
            summary_sheet.append([
                item["movement_type"],
                item["total_movements"],
                item["total_quantity"] or 0,
            ])

        auto_width(summary_sheet)

        # ----------------------------------------------------
        # SHEET 2: STOCK REPORT
        # ----------------------------------------------------

        stock_sheet = workbook.create_sheet(
            title="Stock Report"
        )

        stock_headers = [
            "Stock ID",
            "Product",
            "SKU",
            "Category",
            "Branch",
            "Quantity",
            "Reserved Quantity",
            "Available Quantity",
            "Minimum Quantity",
            "Maximum Quantity",
            "Cost Price",
            "Selling Price",
            "Stock Value",
            "Status",
            "Last Updated",
        ]

        stock_sheet.append(stock_headers)
        style_header(stock_sheet)

        for stock in report["stocks"]:
            cost_price = get_product_cost(stock)
            selling_price = get_product_selling_price(stock)

            stock_value = (
                Decimal(stock.quantity) * cost_price
            )

            stock_sheet.append([
                stock.id,
                stock.product.name,
                get_product_sku(stock),
                get_product_category(stock),
                stock.branch.name,
                stock.quantity,
                stock.reserved_quantity,
                stock.available_quantity,
                stock.min_quantity,
                stock.max_quantity,
                float(cost_price),
                float(selling_price),
                float(stock_value),
                get_stock_status(stock),
                timezone.localtime(
                    stock.last_updated
                ).strftime("%Y-%m-%d %H:%M:%S"),
            ])

        for row in stock_sheet.iter_rows(
            min_row=2,
            max_row=stock_sheet.max_row
        ):
            for cell in row:
                cell.border = thin_border
                cell.alignment = Alignment(
                    vertical="top",
                    wrap_text=True,
                )

        auto_width(stock_sheet)

        stock_sheet.freeze_panes = "A2"
        stock_sheet.auto_filter.ref = (
            stock_sheet.dimensions
        )

        # ----------------------------------------------------
        # SHEET 3: STOCK MOVEMENTS
        # ----------------------------------------------------

        movement_sheet = workbook.create_sheet(
            title="Stock Movements"
        )

        movement_headers = [
            "Movement ID",
            "Date",
            "Product",
            "SKU",
            "Branch",
            "Movement Type",
            "Quantity",
            "Previous Quantity",
            "New Quantity",
            "Reference",
            "Notes",
            "Created By",
        ]

        movement_sheet.append(movement_headers)
        style_header(movement_sheet)

        for movement in report["movements"]:
            movement_sheet.append([
                movement.id,
                timezone.localtime(
                    movement.created_at
                ).strftime("%Y-%m-%d %H:%M:%S"),
                movement.product.name,
                getattr(movement.product, "sku", "") or "",
                movement.branch.name,
                movement.movement_type,
                movement.quantity,
                movement.previous_quantity,
                movement.new_quantity,
                movement.reference or "",
                movement.notes or "",
                str(movement.created_by or ""),
            ])

        for row in movement_sheet.iter_rows(
            min_row=2,
            max_row=movement_sheet.max_row
        ):
            for cell in row:
                cell.border = thin_border
                cell.alignment = Alignment(
                    vertical="top",
                    wrap_text=True,
                )

        auto_width(movement_sheet)

        movement_sheet.freeze_panes = "A2"
        movement_sheet.auto_filter.ref = (
            movement_sheet.dimensions
        )

        # ----------------------------------------------------
        # FINAL RESPONSE
        # ----------------------------------------------------

        output = BytesIO()

        workbook.save(output)
        output.seek(0)

        response = HttpResponse(
            output.getvalue(),
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            )
        )

        response["Content-Disposition"] = (
            f'attachment; filename="{get_report_filename("xlsx")}"'
        )

        return response
