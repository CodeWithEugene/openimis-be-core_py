import logging
import time

import requests
from django.core.management.base import BaseCommand

from core.meditrust.conf import meditrust_setting
from core.meditrust.telegram import get_telegram_api, handle_update

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Long-poll the Telegram Bot API and route updates to the MediTrust verification pipeline"

    def handle(self, *args, **options):
        if not meditrust_setting("TELEGRAM_BOT_TOKEN"):
            self.stderr.write("TELEGRAM_BOT_TOKEN not configured. Exiting.")
            return

        api_url = get_telegram_api()
        # Polling and webhooks are mutually exclusive on the Bot API
        try:
            requests.post(f"{api_url}deleteWebhook", json={}, timeout=10)
        except Exception:
            pass

        self.stdout.write("MediTrust Telegram bot polling started")
        offset = 0
        while True:
            try:
                resp = requests.get(
                    f"{api_url}getUpdates",
                    params={"timeout": 50, "offset": offset},
                    timeout=60,
                )
                if resp.status_code == 200:
                    for update in resp.json().get("result", []):
                        offset = max(offset, update.get("update_id", 0) + 1)
                        handle_update(update)
                else:
                    self.stderr.write(f"getUpdates failed: {resp.status_code}")
                    time.sleep(5)
            except KeyboardInterrupt:
                self.stdout.write("Poller stopped.")
                break
            except Exception as e:
                logger.exception("Telegram poller loop error: %s", e)
                time.sleep(5)
