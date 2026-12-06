from django.urls import path

from . import views

urlpatterns = [
    path("", views.home),
    path("health", views.health),
    path("kiosk", views.kiosk),
    path("enroll", views.enroll_page),
    path("admin", views.admin_dashboard),
    path("admin/login", views.admin_login),
    path("admin/logout", views.admin_logout),
    path("api/verify", views.api_verify),
    path("api/enroll", views.api_enroll),
    path("api/admin/summary", views.api_summary),
    path("api/employees", views.api_employees),
    path("api/employees/<int:employee_id>/deactivate", views.api_deactivate),
]
