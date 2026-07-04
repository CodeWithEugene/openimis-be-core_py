from core import views
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from core.meditrust import views as views_meditrust

router = DefaultRouter()
router.register(r"users", views.UserViewSet)

urlpatterns = [
    path("", include(router.urls)),
    path("fetch_export", views.fetch_export),
    path("scheduled_jobs", views.get_scheduled_jobs),
    
    # MediTrust Endpoints
    path("meditrust/paystack-initiate/", views_meditrust.paystack_initiate),
    path("meditrust/paystack-verify/", views_meditrust.paystack_verify),
    path("meditrust/paystack-callback/", views_meditrust.paystack_callback),
    path("meditrust/ussd/", views_meditrust.ussd_callback),
    path("meditrust/verifications/", views_meditrust.verifications),
    path("meditrust/verifications/<str:verification_id>/respond/", views_meditrust.respond),
    path("meditrust/sms-outbox/", views_meditrust.sms_outbox),
    path("meditrust/trust-scores/", views_meditrust.trust_scores),
    path("meditrust/notifications/", views_meditrust.notifications),
    path("meditrust/notifications/<str:notification_id>/read/", views_meditrust.read_notification),
    path("meditrust/ocr-process/", views_meditrust.ocr_process),
    path("meditrust/chatbot/", views_meditrust.chatbot_message),
    path("meditrust/audit-ledger/", views_meditrust.audit_ledger),
    path("meditrust/dashboard/", views_meditrust.dashboard),
]
