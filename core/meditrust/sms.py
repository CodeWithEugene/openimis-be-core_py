import logging
import requests
from core.models import ClaimVerification, SmsMessage
from .conf import meditrust_setting

logger = logging.getLogger(__name__)

AT_SMS_URL = "https://api.africastalking.com/version1/messaging"
AT_SANDBOX_SMS_URL = "https://api.sandbox.africastalking.com/version1/messaging"

def send_sms(
    to: str,
    body: str,
    language: str = "en",
    verification: ClaimVerification | None = None,
) -> SmsMessage:
    """Dispatch an SMS and persist the attempt. Never raises: delivery
    problems degrade to the dev outbox so caller flows keep working."""
    api_key = meditrust_setting("AFRICASTALKING_API_KEY")

    if not api_key:
        message = SmsMessage.objects.create(
            to=to,
            body=body,
            language=language,
            status="dev-outbox",
            verification=verification,
        )
        logger.info("SMS stored in dev outbox for %s", to)
        return message

    username = meditrust_setting("AFRICASTALKING_USERNAME", "sandbox")
    url = AT_SANDBOX_SMS_URL if username == "sandbox" else AT_SMS_URL

    try:
        response = requests.post(
            url,
            headers={
                "apiKey": api_key,
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "username": username,
                "to": to,
                "message": body,
                "from": meditrust_setting("AFRICASTALKING_SMS_SENDER"),
            },
            timeout=15,
        )
        response.raise_for_status()
        recipients = (
            response.json().get("SMSMessageData", {}).get("Recipients", [])
        )
        message_id = recipients[0].get("messageId", "") if recipients else ""
        return SmsMessage.objects.create(
            to=to,
            body=body,
            language=language,
            status="sent",
            provider_message_id=message_id,
            verification=verification,
        )
    except requests.RequestException as e:
        logger.error("Africa's Talking SMS failed for %s: %s", to, e)
        return SmsMessage.objects.create(
            to=to,
            body=body,
            language=language,
            status="failed",
            verification=verification,
        )
