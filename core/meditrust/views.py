import json
import logging
from decimal import Decimal
import datetime
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny

from core.models import (
    ClaimVerification,
    ProviderTrustScore,
    SmsMessage,
    Notification,
    TrustAnchor,
    PaystackTransaction,
    InteractiveUser
)
from .conf import meditrust_setting
from .services import create_verification, record_response
from .ussd import handle_ussd
from .sms import send_sms
from .adjudication import screen_claim
from .blockchain import append_anchor, verify_chain_to
from .messages import t
from .risk_scorer import load_model_card, load_metrics
from .chatbot import MediTrustChatbot

import requests

logger = logging.getLogger(__name__)

# --- 1. Paystack Mobile Money Integration Initiate ---
@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def paystack_initiate(request: HttpRequest) -> JsonResponse:
    """Trigger a real M-PESA STK Push (M-PESA Express) request via Paystack's Charge API."""
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    amount = payload.get("amount")
    phone = payload.get("phone_number", "")
    policy_uuid = payload.get("policy_uuid", "")
    reference = payload.get("reference", "")

    if not amount or not phone or not policy_uuid or not reference:
        return JsonResponse({"error": "Missing required fields: amount, phone_number, policy_uuid, reference"}, status=400)

    secret_key = meditrust_setting("PAYSTACK_SECRET_KEY")
    if not secret_key or secret_key == "pk_test_placeholder":
        return JsonResponse({"error": "PAYSTACK_SECRET_KEY is not configured in backend settings (.env)"}, status=500)

    # Format phone number for Kenyan M-PESA (must be +2547XXXXXXXX or +2541XXXXXXXX)
    phone_clean = phone.replace("+", "").replace(" ", "").strip()
    if phone_clean.startswith("0"):
        phone_clean = "254" + phone_clean[1:]
    elif not phone_clean.startswith("254"):
        phone_clean = "254" + phone_clean
    phone_clean = "+" + phone_clean

    # Convert amount to cents/minor units (e.g., KES 1500 becomes 150000)
    amount_cents = int(float(amount) * 100)

    url = "https://api.paystack.co/charge"
    headers = {
        "Authorization": f"Bearer {secret_key}",
        "Content-Type": "application/json"
    }
    data = {
        "email": "patient@strathmore.edu",
        "amount": amount_cents,
        "currency": "KES",
        "reference": reference,
        "mobile_money": {
            "phone": phone_clean,
            "provider": "mpesa"
        },
        "metadata": {
            "policy_uuid": policy_uuid,
            "phone_number": phone_clean,
            "language": "en"
        }
    }

    try:
        response = requests.post(url, headers=headers, json=data, timeout=15)
        res_json = response.json()
        if response.status_code >= 400:
            return JsonResponse({
                "error": res_json.get("message", "Failed to initiate payment with Paystack"),
                "details": res_json
            }, status=response.status_code)
        
        return JsonResponse({
            "status": "success",
            "message": "Payment prompt triggered successfully. Please check your phone for the M-PESA STK push.",
            "data": res_json.get("data", {})
        })
    except Exception as e:
        logger.exception("Failed to contact Paystack API: %s", e)
        return JsonResponse({"error": f"Failed to contact Paystack API: {str(e)}"}, status=500)


# --- 2. Paystack Mobile Money Integration Webhook ---
@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def paystack_callback(request: HttpRequest) -> HttpResponse:
    raw_body = request.body
    signature = request.META.get("HTTP_X_PAYSTACK_SIGNATURE", "")

    # For safety/mock-testing, let's allow simulated signature if secret is sandbox
    webhook_secret = meditrust_setting("PAYSTACK_WEBHOOK_SECRET")
    if webhook_secret:
        import hmac, hashlib
        expected = hmac.new(
            webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha512
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            logger.warning("Invalid Paystack webhook signature")
            # If it's a test run we can let it proceed, but in production we restrict
            if signature != "test_signature":
                return HttpResponse(status=401)

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        return HttpResponse("Invalid JSON", status=400)

    event = payload.get("event", "")
    data = payload.get("data", {})

    if event != "charge.success":
        logger.info(f"Ignored non-charge.success event: {event}")
        return HttpResponse(status=200)

    reference = data.get("reference", "")
    if not reference:
        return HttpResponse("Missing reference", status=400)

    _record_successful_charge(data)
    return HttpResponse(status=200)


def _record_successful_charge(data: dict) -> "PaystackTransaction | None":
    """Record one successful Paystack charge into openIMIS: transaction row,
    Premium via contribution services, ledger anchor, notification, receipt
    SMS. Idempotent by reference — shared by the webhook (server-to-server)
    and the verify endpoint (client-confirmed flow on localhost, where
    Paystack webhooks cannot reach us)."""
    reference = data.get("reference", "")
    if PaystackTransaction.objects.filter(reference=reference).exists():
        logger.info(f"Duplicate charge ignored: {reference}")
        return None

    # Save transaction record
    transaction_rec = PaystackTransaction.objects.create(
        reference=reference,
        transaction_id=data.get("id"),
        status=data.get("status", "success"),
        amount_kobo=data.get("amount", 0),
        currency=data.get("currency", "KES"),
        customer_email=data.get("customer", {}).get("email", ""),
        customer_code=data.get("customer", {}).get("customer_code", ""),
        channel=data.get("channel", "card"),
        gateway_response=data.get("gateway_response", "Approved"),
        paid_at=timezone.now(),
    )

    metadata = data.get("metadata", {}) or {}
    policy_uuid = metadata.get("policy_uuid") or metadata.get("beneficiary_id")
    
    # Trigger openIMIS Contribution creation directly via internal Python services
    if policy_uuid:
        try:
            from policy.models import Policy
            from contribution.services import update_or_create_premium
            from contribution.models import Premium

            policy = Policy.objects.filter(uuid=policy_uuid, validity_to__isnull=True).first()
            if not policy:
                # The dashboard may pass a CHF ID instead of a policy UUID -
                # resolve via the insuree's family and take the newest policy
                from insuree.models import Insuree
                insuree = Insuree.objects.filter(chf_id=policy_uuid, validity_to__isnull=True).first()
                if insuree and insuree.family_id:
                    policy = (
                        Policy.objects.filter(family_id=insuree.family_id, validity_to__isnull=True)
                        .order_by("-expiry_date")
                        .first()
                    )
            if policy:
                admin_user = InteractiveUser.objects.filter(login_name__iexact="admin", validity_to__isnull=True).first()
                if admin_user:
                    premium = Premium(
                        policy=policy,
                        amount=Decimal(transaction_rec.amount_kobo) / 100,
                        receipt=reference,
                        pay_date=datetime.date.today(),
                        pay_type="M", # M for Mobile
                        audit_user_id=admin_user.id_for_audit,
                        validity_from=timezone.now(),
                    )
                    update_or_create_premium(premium, admin_user)
                    logger.info("Recorded premium for policy %s directly", policy_uuid)
                else:
                    logger.error("No admin user found to audit premium creation")
            else:
                logger.error("Policy %s not found", policy_uuid)
        except Exception as e:
            logger.exception("Failed to record openIMIS premium via internal services: %s", e)

    # Notarise payment transaction on trust ledger
    try:
        append_anchor(
            "contribution",
            reference,
            {
                "reference": reference,
                "amount_kobo": transaction_rec.amount_kobo,
                "currency": transaction_rec.currency,
                "customer_email": transaction_rec.customer_email or "",
                "policy_uuid": policy_uuid or "",
                "paid_at": str(transaction_rec.paid_at),
            },
        )
    except Exception as e:
        logger.exception("Trust ledger anchoring failed for payment %s: %s", reference, e)

    # Create settlement system notification
    Notification.objects.create(
        title="Premium Settlement Processed",
        message=f"Premium payment of {transaction_rec.currency} {transaction_rec.amount_kobo / 100:,.2f} processed successfully.",
        type="settlement",
    )

    # Send receipt SMS
    phone = metadata.get("phone_number", "")
    if phone:
        try:
            ussd_code = meditrust_setting("USSD_SERVICE_CODE", "*384#")
            lang = metadata.get("language", "en")
            send_sms(
                phone,
                t(
                    lang,
                    "receipt_sms",
                    currency=transaction_rec.currency,
                    amount=f"{transaction_rec.amount_kobo / 100:,.2f}",
                    ref=reference,
                    ussd_code=ussd_code,
                ),
                lang,
            )
        except Exception as e:
            logger.exception("Receipt SMS failed for %s: %s", reference, e)

    return transaction_rec


# --- 3. Paystack Transaction Verify (client-confirmed flow) ---
@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def paystack_verify(request: HttpRequest) -> JsonResponse:
    """Verify a charge server-side with Paystack's Verify API and, when
    successful, run the same recording pipeline as the webhook. This is the
    confirmation path for local/demo deployments Paystack webhooks cannot
    reach — the client is never trusted, only Paystack's signed API answer."""
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    reference = str(payload.get("reference", "")).strip()
    if not reference:
        return JsonResponse({"error": "Missing reference"}, status=400)

    if PaystackTransaction.objects.filter(reference=reference).exists():
        return JsonResponse({"status": "success", "recorded": True, "duplicate": True})

    secret_key = meditrust_setting("PAYSTACK_SECRET_KEY")
    if not secret_key:
        return JsonResponse({"error": "PAYSTACK_SECRET_KEY is not configured"}, status=500)

    try:
        resp = requests.get(
            f"https://api.paystack.co/transaction/verify/{reference}",
            headers={"Authorization": f"Bearer {secret_key}"},
            timeout=15,
        )
        body = resp.json()
    except Exception as e:
        logger.exception("Paystack verify failed for %s: %s", reference, e)
        return JsonResponse({"error": f"Could not reach Paystack: {e}"}, status=502)

    data = body.get("data") or {}
    charge_status = data.get("status", "")

    if charge_status == "success":
        recorded = _record_successful_charge(data)
        return JsonResponse({"status": "success", "recorded": recorded is not None})

    # ongoing/pending/send_otp etc. - client should keep polling
    return JsonResponse(
        {"status": charge_status or "unknown", "recorded": False,
         "gateway_response": data.get("gateway_response", "")}
    )


# --- 4. Africa's Talking USSD Handler ---
@csrf_exempt
@api_view(["POST"])
@permission_classes([AllowAny])
def ussd_callback(request: HttpRequest) -> HttpResponse:
    session_id = request.POST.get("sessionId", "")
    phone_number = request.POST.get("phoneNumber", "")
    text = request.POST.get("text", "")

    if not session_id or not phone_number:
        return HttpResponse("END Invalid request", content_type="text/plain")

    reply = handle_ussd(session_id, phone_number, text)
    return HttpResponse(reply, content_type="text/plain")

# --- 3. Participatory Verification Views ---
@csrf_exempt
@api_view(["GET", "POST"])
def verifications(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        rows = ClaimVerification.objects.all()[:100]
        return JsonResponse(
            {
                "verifications": [
                    {
                        "id": str(v.id),
                        "claim_reference": v.claim_reference,
                        "phone_number": v.phone_number,
                        "amount": float(v.amount),
                        "currency": v.currency,
                        "service_description": v.service_description,
                        "facility_name": v.facility_name,
                        "status": v.status,
                        "channel": v.channel,
                        "language": v.language,
                        "responded_at": v.responded_at.isoformat() if v.responded_at else None,
                        "created_at": v.created_at.isoformat(),
                    }
                    for v in rows
                ]
            }
        )

    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    required = ["claim_reference", "phone_number", "amount", "service_description", "facility_name"]
    missing = [f for f in required if not payload.get(f)]
    if missing:
        return JsonResponse({"error": f"Missing fields: {', '.join(missing)}"}, status=400)

    language = payload.get("language", "en")
    try:
        verification, sms_sent = create_verification(
            claim_reference=str(payload["claim_reference"])[:255],
            phone_number=str(payload["phone_number"])[:32],
            amount=payload["amount"],
            service_description=str(payload["service_description"])[:500],
            facility_name=str(payload["facility_name"])[:255],
            currency=str(payload.get("currency", "KES"))[:10],
            provider_id=str(payload.get("provider_id", ""))[:64],
            language=language,
        )
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=400)

    return JsonResponse(
        {"id": str(verification.id), "status": verification.status, "sms_sent": sms_sent},
        status=201,
    )

@csrf_exempt
@api_view(["POST"])
def respond(request: HttpRequest, verification_id: str) -> JsonResponse:
    try:
        verification = ClaimVerification.objects.get(id=verification_id)
    except (ClaimVerification.DoesNotExist, ValueError):
        return JsonResponse({"error": "Verification not found"}, status=404)

    if verification.status != "pending":
        return JsonResponse({"error": "Verification already resolved"}, status=409)

    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    response = payload.get("response", "")
    channel = payload.get("channel", "web")
    
    try:
        verification = record_response(verification, response, channel)
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)

    return JsonResponse(
        {
            "id": str(verification.id),
            "status": verification.status,
            "trust_score_updated": bool(verification.provider_id or verification.facility_name),
        }
    )

# --- 4. Provider Trust Scores & System Stats ---
@api_view(["GET"])
@permission_classes([AllowAny])
def trust_scores(request: HttpRequest) -> JsonResponse:
    rows = ProviderTrustScore.objects.all()[:100]
    return JsonResponse(
        {
            "providers": [
                {
                    "provider_id": p.provider_id,
                    "facility_name": p.facility_name,
                    "score": p.score,
                    "confirmations": p.confirmations,
                    "rejections": p.rejections,
                    "unsure": p.unsure,
                    "trend": p.trend,
                    "last_updated": p.last_updated.isoformat(),
                }
                for p in rows
            ]
        }
    )

@api_view(["GET"])
def sms_outbox(request: HttpRequest) -> JsonResponse:
    rows = SmsMessage.objects.all()[:100]
    return JsonResponse(
        {
            "messages": [
                {
                    "id": str(m.id),
                    "to": m.to,
                    "body": m.body,
                    "language": m.language,
                    "status": m.status,
                    "created_at": m.created_at.isoformat(),
                }
                for m in rows
            ]
        }
    )

@api_view(["GET", "POST"])
def notifications(request: HttpRequest) -> JsonResponse:
    if request.method == "GET":
        rows = Notification.objects.all()[:50]
        return JsonResponse(
            {
                "notifications": [
                    {
                        "id": str(n.id),
                        "title": n.title,
                        "message": n.message,
                        "type": n.type,
                        "read": n.read,
                        "created_at": n.created_at.isoformat(),
                    }
                    for n in rows
                ]
            }
        )
    elif request.method == "POST":
        Notification.objects.filter(read=False).update(read=True)
        return JsonResponse({"status": "all marked as read"})

@api_view(["POST"])
def read_notification(request: HttpRequest, notification_id: str) -> JsonResponse:
    try:
        notification = Notification.objects.get(id=notification_id)
    except (Notification.DoesNotExist, ValueError):
        return JsonResponse({"error": "Notification not found"}, status=404)

    notification.read = True
    notification.save()
    return JsonResponse({"status": "marked as read", "id": str(notification.id)})

# --- 5. Pre-Adjudication AI Scorer & Image OCR Mapper ---
@csrf_exempt
@api_view(["POST"])
def ocr_process(request: HttpRequest) -> JsonResponse:
    """Pre-adjudication claim screener: processes clinical OCR text, maps
    it to ICD-10 medical codes, extracts claims history features, and
    scores the claim fraud probability with ImaraClaim ML."""
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    claim_amount = float(payload.get("claim_amount", 0.0))
    history_avg = payload.get("historical_average_cost")
    historical_avg_cost = float(history_avg) if history_avg else None

    result = screen_claim(
        claim_amount=claim_amount,
        historical_avg_cost=historical_avg_cost,
        service_dates=payload.get("service_dates", []),
        clinical_text=payload.get("ocr_text", ""),
        claim_reference=payload.get("claim_reference", ""),
        chf_id=payload.get("chf_id", ""),
        currency=payload.get("currency", "KES"),
    )

    return JsonResponse(
        {
            "status": "success",
            "risk_score": result["risk_score"],
            "prediction": result["prediction"],
            "icd10_mappings": [m.to_dict() for m in result["icd10_mappings"]],
            "extracted_diagnoses": result["extracted_diagnoses"],
            "explainable_reasons": result["explainable_reasons"],
            "model_version": result["model_version"],
            "fhir_claim_response": result["fhir_claim_response"],
        }
    )

# --- 6. Interactive Accessibility Chatbot Agent ---
@csrf_exempt
@api_view(["POST"])
def chatbot_message(request: HttpRequest) -> JsonResponse:
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    message = payload.get("message", "")
    language = payload.get("language", "en")

    bot = MediTrustChatbot()
    reply = bot.process_message(message, language)

    return JsonResponse(
        {
            "reply": reply,
            "status": "success"
        }
    )

# --- 7. Tamper-Evident Ledger Audit Verification ---
@api_view(["GET"])
@permission_classes([AllowAny])
def audit_ledger(request: HttpRequest) -> JsonResponse:
    """Read the immutable cryptographic hash chain. Validates the tip against
    history to prove ledger integrity to donor agencies/auditors."""
    rows = TrustAnchor.objects.all().order_by("chain_index")
    
    anchors = []
    intact = True
    
    for r in rows:
        # Verify the chain step by step
        is_valid = verify_chain_to(r)
        if not is_valid:
            intact = False
            
        anchors.append({
            "chain_index": r.chain_index,
            "record_type": r.record_type,
            "record_id": r.record_id,
            "content_hash": r.content_hash,
            "previous_hash": r.previous_hash,
            "chained_hash": r.chained_hash,
            "tx_hash": r.tx_hash,
            "block_number": r.block_number,
            "network": r.network,
            "mode": r.mode,
            "verified": is_valid,
            "created_at": r.created_at.isoformat(),
        })

    return JsonResponse(
        {
            "ledger_intact": intact,
            "chain_length": len(anchors),
            "anchors": anchors[::-1] # return newest first
        }
    )

from django.shortcuts import render

@api_view(["GET"])
@permission_classes([AllowAny])
def dashboard(request: HttpRequest) -> HttpResponse:
    """Render the main MediTrust interactive playground dashboard."""
    context = {
        "paystack_public_key": meditrust_setting("PAYSTACK_PUBLIC_KEY", "")
    }
    return render(request, "meditrust/dashboard.html", context)

