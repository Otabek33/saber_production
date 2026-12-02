from django.urls import path

from . import views

app_name = "reporting"
urlpatterns = [
    path("expenses/", views.expenses_page, name="expenses"),
    path("turnover/", views.turnover_page, name="turnover"),
    path("turnover/detail/", views.turnover_detail, name="turnover_detail"),
    path("expenses/detail/", views.expense_detail, name="expense_detail"),
    path("lines/", views.lines_page, name="lines"),
    path("lines/add/", views.line_form, name="line_add"),
    path("lines/<int:pk>/edit/", views.line_form, name="line_edit"),
    path("lines/mapping/", views.mapping, name="mapping"),
    path("stock/", views.stock_zone_page, name="stock_zone"),
    path("sales/", views.sales_page, name="sales"),
    path("balance-sheet/", views.balance_sheet_page, name="balance_sheet"),
    path("fixed-assets/", views.fixed_assets_page, name="fixed_assets"),
    path("profit-and-loss/", views.profit_and_loss_page, name="profit_and_loss"),
    path("comparison/", views.comparison_page, name="comparison"),
    path("finance/", views.finance_overview_page, name="finance_overview"),
    path("summary/", views.summary_page, name="summary"),
    path("stock/prices/", views.stock_prices, name="stock_prices"),
    path("stock/output/", views.stock_output, name="stock_output"),
    path("stock/opening/", views.stock_opening, name="stock_opening"),
    path("stock/others/", views.stock_others, name="stock_others"),
    path("stock/<str:target>/<int:pk>/", views.stock_card, name="stock_card"),
]
