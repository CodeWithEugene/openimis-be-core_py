import logging
import sys
from decimal import Decimal
from django.utils import timezone
from .conf import meditrust_setting
from .messages import t
from core.models import ClaimVerification, Notification
from .sms import send_sms
from .trust import apply_response

logger = logging.getLogger(__name__)

RESPONSE_STATUS = {
    "yes": "confirmed",
    "no": "rejected",
    "not_sure": "unsure",
}

def create_verification(
    *,
    claim_reference: str,
    phone_number: str,
    amount: Decimal | float | str,
    service_description: str,
    facility_name: str,
    currency: str = "KES",
    provider_id: str = "",
    language: str = "en",
) -> tuple[ClaimVerification, bool]:
    """Create a verification request and send the patient prompt SMS.
    Returns (verification, sms_sent)."""
    verification = ClaimVerification.objects.create(
        claim_reference=claim_reference,
        phone_number=phone_number,
        amount=Decimal(str(amount)),
        currency=currency,
        service_description=service_description,
        facility_name=facility_name,
        provider_id=provider_id,
        language=language,
    )

    try:
        Notification.objects.create(
            title="Verification Triggered",
            message=f"Verification request sent to patient {phone_number} for {currency} {Decimal(str(amount)):,.2f} at {facility_name}.",
            type="verification_trigger",
        )
    except Exception as e:
        logger.exception("Failed to create verification triggered notification: %s", e)

    ussd_code = meditrust_setting("USSD_SERVICE_CODE", "*384#")
    body = t(
        language,
        "verify_sms",
        facility=facility_name,
        currency=currency,
        amount=f"{Decimal(str(amount)):,.2f}",
        service=service_description,
        ussd_code=ussd_code,
        ref=claim_reference,
    )
    message = send_sms(phone_number, body, language, verification)

    # Telegram is a best-effort parallel channel: registered patients get an
    # instant push with inline response buttons. Guarded out of the test
    # runner so the suite never touches the network.
    if "test" not in sys.argv:
        try:
            from .telegram import send_verification_prompt
            send_verification_prompt(verification)
        except Exception as e:
            logger.exception("Telegram verification prompt failed: %s", e)

    try:
        from .blockchain import append_anchor
        append_anchor(
            "claim_verification",
            claim_reference,
            {
                "claim_reference": claim_reference,
                "phone_number": phone_number,
                "amount": float(amount),
                "facility_name": facility_name,
                "status": "pending",
                "created_at": timezone.now().isoformat()
            }
        )
    except Exception as e:
        logger.exception("Failed to notarize verification creation on trust ledger: %s", e)

    return verification, message.status in ("sent", "dev-outbox")

def record_response(
    verification: ClaimVerification, response: str, channel: str
) -> ClaimVerification:
    """Record a patient response (yes / no / not_sure), update the provider
    trust score, and send the follow-up SMS."""
    status = RESPONSE_STATUS.get(response)
    if status is None:
        raise ValueError(f"Invalid response: {response}")

    verification.status = status
    verification.channel = channel
    verification.responded_at = timezone.now()
    verification.save(update_fields=["status", "channel", "responded_at"])

    apply_response(verification, status)

    try:
        Notification.objects.create(
            title="Verification Resolved",
            message=f"Claim {verification.claim_reference} resolved as {status.upper()} via {channel.upper()}.",
            type="verification_trigger",
        )
    except Exception as e:
        logger.exception("Failed to create verification resolved notification: %s", e)

    try:
        from .blockchain import append_anchor
        append_anchor(
            "claim_verification_resolution",
            verification.claim_reference,
            {
                "claim_reference": verification.claim_reference,
                "phone_number": verification.phone_number,
                "status": status,
                "channel": channel,
                "resolved_at": timezone.now().isoformat()
            }
        )
    except Exception as e:
        logger.exception("Failed to notarize resolution on trust ledger: %s", e)

    followup_key = "confirmed_sms" if status == "confirmed" else "rejected_sms"
    if status != "unsure":
        send_sms(
            verification.phone_number,
            t(verification.language, followup_key, ref=verification.claim_reference),
            verification.language,
            verification,
        )

    logger.info(
        "Verification %s resolved as %s via %s",
        verification.claim_reference,
        status,
        channel,
    )
    return verification
