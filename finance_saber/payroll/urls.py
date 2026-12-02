from django.urls import path

from . import views

app_name = "payroll"
urlpatterns = [
    path("", views.month_page, name="month"),
    path("staff/", views.employees_page, name="employees"),
    path("staff/<int:pk>/", views.employee_page, name="employee"),
    path("departments/", views.departments_page, name="departments"),
    path("debts/", views.debts_page, name="debts"),
    path("upload/", views.upload_page, name="upload"),
]
