from django.urls import path

from . import views

app_name = "settlements"
urlpatterns = [
    path("", views.dtkt_page, name="dtkt"),
    path("rows/add/", views.dtkt_row_edit, name="dtkt_row_add"),
    path("rows/<int:pk>/", views.dtkt_row, name="dtkt_row"),
    path("rows/<int:pk>/edit/", views.dtkt_row_edit, name="dtkt_row_edit"),
    path("import/", views.dtkt_import, name="dtkt_import"),
    path("compensations/", views.compensations, name="compensations"),
    path("compensations/add/", views.compensation, name="compensation_add"),
    path("compensations/<int:pk>/", views.compensation, name="compensation"),
    path("compensations/<int:pk>/delete/", views.compensation_delete, name="compensation_delete"),
    path("partners/", views.balances, name="balances"),
    path("openings/export/", views.openings_export, name="openings_export"),
    path("openings/import/", views.openings_import, name="openings_import"),
    path("<int:pk>/", views.statement, name="statement"),
]
