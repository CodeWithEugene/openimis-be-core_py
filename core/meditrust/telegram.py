"""Telegram verification channel.

Patients who register with the MediTrust claims bot get an instant Telegram
message the moment a claim is filed in their name, with inline
Yes / No / Not sure buttons. Responses flow through the exact same
record_response() pipeline as USSD and web, so trust scores, follow-up SMS,
notifications, and ledger anchoring all behave identically.

Updates are consumed by long polling (see the meditrust_telegram_poll
management command) so the demo works without a public webhook URL.
"""
import logging
import re
from decimal import Decimal

import requests

from core.models import ClaimVerification, TelegramSubscriber
from .conf import meditrust_setting
from .messages import t

logger = logging.getLogger(__name__)

KENYAN_PHONE_RE = re.compile(r"(\+254|0)(7\d{8}|1\d{8})")


def get_telegram_api() -> str:
    token = meditrust_setting("TELEGRAM_BOT_TOKEN")
    return f"https://api.telegram.org/bot{token}/"


def send_verification_prompt(verification: ClaimVerification) -> bool:
    """Send a claim verification prompt with inline response buttons.

    Sends to the subscriber matching the verification's phone number, or to
    all subscribers when there is no match (demo mode). Never raises.
    """
    if not meditrust_setting("TELEGRAM_BOT_TOKEN"):
        logger.info("TELEGRAM_BOT_TOKEN not configured - skipping Telegram prompt")
        return False

    language = verification.language or "en"
    body = t(
        language,
        "verify_sms",
        facility=verification.facility_name,
        currency=verification.currency,
        amount=f"{Decimal(str(verification.amount)):,.2f}",
        service=verification.service_description,
        ussd_code=meditrust_setting("USSD_SERVICE_CODE", "*384#"),
        ref=verification.claim_reference,
    )
    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "✓ Yes", "callback_data": f"v:{verification.id}:yes"},
                {"text": "✗ No", "callback_data": f"v:{verification.id}:no"},
                {"text": "🤔 Not sure", "callback_data": f"v:{verification.id}:not_sure"},
            ]
        ]
    }

    subscribers = TelegramSubscriber.objects.all()
    if verification.phone_number:
        matching = subscribers.filter(phone_number=verification.phone_number)
        if matching.exists():
            subscribers = matching
        else:
            logger.info(
                "No Telegram subscriber for %s - sending to all (demo mode)",
                verification.phone_number,
            )
    if not subscribers.exists():
        logger.info("No Telegram subscribers registered - skipping prompt")
        return False

    api_url = get_telegram_api()
    sent = 0
    for sub in subscribers:
        try:
            resp = requests.post(
                f"{api_url}sendMessage",
                json={"chat_id": sub.chat_id, "text": body, "reply_markup": reply_markup},
                timeout=10,
            )
            if resp.status_code == 200:
                sent += 1
            else:
                logger.error("Telegram send failed for %s: %s", sub.chat_id, resp.text)
        except Exception:
            logger.exception("Telegram send errored for %s", sub.chat_id)
    return sent > 0


def handle_update(update: dict) -> None:
    """Process one polled Telegram update: registration, phone linking,
    or an inline-button claim response."""
    api_url = get_telegram_api()

    message = update.get("message")
    if message:
        _handle_message(api_url, message)
        return

    callback_query = update.get("callback_query")
    if callback_query:
        _handle_callback(api_url, callback_query)


def _handle_message(api_url: str, message: dict) -> None:
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    first_name = chat.get("first_name", "") or ""
    text = (message.get("text", "") or "").strip()

    phone = ""
    phone_match = KENYAN_PHONE_RE.search(text)
    if phone_match:
        _prefix, rest = phone_match.groups()
        phone = f"+254{rest}"

    defaults = {"username": chat.get("username", "") or "", "first_name": first_name}
    if phone:
        defaults["phone_number"] = phone
    sub, _created = TelegramSubscriber.objects.update_or_create(
        chat_id=chat_id, defaults=defaults
    )

    if phone:
        reply_text = (
            f"Welcome {first_name}! You will receive claim verifications "
            f"for phone number {phone} here."
        )
    else:
        linked = f" linked with {sub.phone_number}" if sub.phone_number else ""
        reply_text = (
            f"Welcome {first_name} to the MediTrust Claims Bot{linked}!\n\n"
            "Please send your registered phone number (e.g. +254700111222) "
            "to associate with your patient profile and receive real-time claim alerts."
        )
    try:
        requests.post(
            f"{api_url}sendMessage",
            json={"chat_id": chat_id, "text": reply_text},
            timeout=10,
        )
    except Exception as e:
        logger.error("Failed sending Telegram welcome: %s", e)


def _handle_callback(api_url: str, callback_query: dict) -> None:
    from .services import record_response

    callback_id = callback_query.get("id")
    data = callback_query.get("data", "")
    msg = callback_query.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    original_text = msg.get("text", "")

    if not data.startswith("v:"):
        return
    parts = data.split(":")
    if len(parts) != 3:
        return
    _, verification_id, response = parts

    try:
        verification = ClaimVerification.objects.get(id=verification_id)
    except (ClaimVerification.DoesNotExist, ValueError):
        requests.post(
            f"{api_url}answerCallbackQuery",
            json={"callback_query_id": callback_id, "text": "Verification not found"},
            timeout=10,
        )
        return

    try:
        if verification.status == "pending":
            record_response(verification, response, channel="telegram")
            requests.post(
                f"{api_url}answerCallbackQuery",
                json={"callback_query_id": callback_id, "text": "Response recorded successfully!"},
                timeout=10,
            )
            status_emoji = "✅" if response == "yes" else "❌" if response == "no" else "ℹ️"
            requests.post(
                f"{api_url}editMessageText",
                json={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": f"{original_text}\n\n{status_emoji} Response recorded: "
                    f"{response.upper()} (Locked)",
                },
                timeout=10,
            )
        else:
            requests.post(
                f"{api_url}answerCallbackQuery",
                json={
                    "callback_query_id": callback_id,
                    "text": "Already recorded",
                    "show_alert": True,
                },
                timeout=10,
            )
    except Exception as e:
        logger.exception("Error handling Telegram callback: %s", e)
