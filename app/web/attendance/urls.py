from django.urls import path

from . import views

# Both spellings are registered on purpose: /admin/ used to 404 because the route was
# only declared without the trailing slash, and that is the URL people type.
urlpatterns = [
    path("", views.home),
    path("health", views.health),
    path("health/", views.health),
    path("kiosk", views.kiosk),
    path("kiosk/", views.kiosk),
    path("enroll", views.enroll_page),
    path("enroll/", views.enroll_page),
    path("admin", views.admin_dashboard),
    path("admin/", views.admin_dashboard),
    path("login", views.employee_login),
    path("login/", views.employee_login),
    path("admin/login", views.admin_login),
    path("admin/login/", views.admin_login),
    path("admin/archive", views.archive_page),
    path("admin/archive/", views.archive_page),
    path("admin/archive/<int:employee_id>", views.archive_employee),
    path("admin/archive/<int:employee_id>/", views.archive_employee),
    path("admin/logout", views.admin_logout),
    path("admin/logout/", views.admin_logout),
    path("schedule", views.schedule_page),
    path("schedule/", views.schedule_page),
    path("me", views.me_page),
    path("me/", views.me_page),
    path("api/verify", views.api_verify),
    path("api/enroll", views.api_enroll),
    path("api/schedule", views.api_schedule),
    path("api/leave", views.api_leave),
    path("api/leave/<int:leave_id>/decide", views.api_leave_decide),
    path("api/admin/summary", views.api_summary),
    path("api/employees", views.api_employees),
    path("api/employees/<int:employee_id>/deactivate", views.api_deactivate),
    path("api/employees/<int:employee_id>/activate", views.api_activate),
    path("api/employees/<int:employee_id>/rename", views.api_rename),
    path("api/employees/<int:employee_id>/delete", views.api_delete),
    path("api/employees/<int:employee_id>/reset-password", views.api_reset_password),
]
