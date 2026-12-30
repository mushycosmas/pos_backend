
from rest_framework.routers import DefaultRouter
from django.urls import path

from .views import (
    StockViewSet,
    StockMovementViewSet,
)

from .inventory_reports import (
    InventoryPDFReportView,
    InventoryExcelReportView,
)

router = DefaultRouter()

router.register(
    r"stocks",
    StockViewSet,
    basename="stocks"
)

router.register(
    r"stock-movements",
    StockMovementViewSet,
    basename="stock-movements"
)

urlpatterns = router.urls + [
    path(
        "reports/pdf/",
        InventoryPDFReportView.as_view(),
        name="inventory-report-pdf"
    ),
    path(
        "reports/excel/",
        InventoryExcelReportView.as_view(),
        name="inventory-report-excel"
    ),
]
