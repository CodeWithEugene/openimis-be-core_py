import logging
from .messages import t
from core.models import ClaimVerification, UssdSession
from .services import record_response

logger = logging.getLogger(__name__)

CHOICE_RESPONSES = {"1": "yes", "2": "no", "3": "not_sure"}

def _pending_for(phone_number: str) -> ClaimVerification | None:
    return (
        ClaimVerification.objects.filter(phone_number=phone_number, status="pending")
        .order_by("created_at")
        .first()
    )

def handle_ussd(session_id: str, phone_number: str, text: str) -> str:
    """Resolve one USSD hop into a CON/END response string."""
    session, _ = UssdSession.objects.get_or_create(
        session_id=session_id, defaults={"phone_number": phone_number}
    )
    lang = session.language

    parts = [p for p in text.split("*") if p != ""] if text else []

    while parts and parts[0] == "3":
        lang = "sw" if lang == "en" else "en"
        parts.pop(0)
    if lang != session.language:
        session.language = lang
        session.save(update_fields=["language"])

    if not parts:
        return "CON " + t(lang, "ussd_welcome")

    choice, rest = parts[0], parts[1:]

    if choice == "1":
        return _verify_flow(phone_number, rest, lang)
    if choice == "2":
        return _claims_list(phone_number, lang)
    return "END " + t(lang, "ussd_invalid")

def _verify_flow(phone_number: str, rest: list[str], lang: str) -> str:
    verification = _pending_for(phone_number)
    if verification is None:
        return "END " + t(lang, "ussd_no_pending")

    if not rest:
        return "CON " + t(
            lang,
            "ussd_claim_prompt",
            facility=verification.facility_name,
            currency=verification.currency,
            amount=f"{verification.amount:,.2f}",
            service=verification.service_description,
        )

    response = CHOICE_RESPONSES.get(rest[0])
    if response is None:
        return "END " + t(lang, "ussd_invalid")

    record_response(verification, response, channel="ussd")
    thanks_key = {
        "yes": "ussd_thanks_yes",
        "no": "ussd_thanks_no",
        "not_sure": "ussd_thanks_unsure",
    }[response]
    return "END " + t(lang, thanks_key)

def _claims_list(phone_number: str, lang: str) -> str:
    recent = ClaimVerification.objects.filter(phone_number=phone_number).order_by(
        "-created_at"
    )[:3]
    if not recent:
        return "END " + t(lang, "ussd_no_pending")
    lines = "\n".join(
        f"{v.claim_reference}: {v.currency} {v.amount:,.2f} - {v.get_status_display()}"
        for v in recent
    )
    return "END " + t(lang, "ussd_claims_list", claims=lines)
