import hashlib
import uuid
from django.db import models

class ClaimVerification(models.Model):
    """A participatory verification request sent to a patient after a
    facility files a claim in their name."""

    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("confirmed", "Confirmed"),
        ("rejected", "Rejected"),
        ("unsure", "Unsure"),
    ]
    CHANNEL_CHOICES = [
        ("ussd", "USSD"),
        ("sms", "SMS"),
        ("web", "Web"),
        ("telegram", "Telegram"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    claim_reference = models.CharField(max_length=255)
    phone_number = models.CharField(max_length=32)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=10, default="KES")
    service_description = models.CharField(max_length=500)
    facility_name = models.CharField(max_length=255)
    provider_id = models.CharField(max_length=64, blank=True, default="")
    language = models.CharField(max_length=8, default="en")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="pending")
    channel = models.CharField(
        max_length=8, choices=CHANNEL_CHOICES, null=True, blank=True
    )
    responded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "claim_verifications"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["phone_number", "status"]),
            models.Index(fields=["claim_reference"]),
        ]

    def __str__(self) -> str:
        return f"ClaimVerification({self.claim_reference}, {self.status})"


class ProviderTrustScore(models.Model):
    """Live trust rating for a facility, updated on every patient response
    with a weighted-decay algorithm (recent responses weigh more)."""

    provider_id = models.CharField(max_length=64, unique=True)
    facility_name = models.CharField(max_length=255)
    score = models.FloatField(default=75.0)
    confirmations = models.IntegerField(default=0)
    rejections = models.IntegerField(default=0)
    unsure = models.IntegerField(default=0)
    previous_score = models.FloatField(default=75.0)
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "provider_trust_scores"
        ordering = ["-score"]

    @property
    def trend(self) -> str:
        if self.score > self.previous_score + 0.5:
            return "up"
        if self.score < self.previous_score - 0.5:
            return "down"
        return "flat"

    def __str__(self) -> str:
        return f"TrustScore({self.facility_name}, {self.score:.1f})"


class SmsMessage(models.Model):
    """Outbound SMS. In dev-outbox mode (no Africa's Talking API key) the
    message is persisted here instead of hitting the network, so the demo
    remains fully self-contained and honest about delivery."""

    STATUS_CHOICES = [
        ("sent", "Sent via Africa's Talking"),
        ("dev-outbox", "Stored in dev outbox"),
        ("failed", "Failed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    to = models.CharField(max_length=32)
    body = models.TextField()
    language = models.CharField(max_length=8, default="en")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES)
    provider_message_id = models.CharField(max_length=255, blank=True, default="")
    verification = models.ForeignKey(
        ClaimVerification,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="messages",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sms_messages"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"SmsMessage({self.to}, {self.status})"


class UssdSession(models.Model):
    """Tracks in-flight USSD sessions so the menu state machine can resume
    on every Africa's Talking callback hop."""

    session_id = models.CharField(max_length=128, unique=True)
    phone_number = models.CharField(max_length=32)
    language = models.CharField(max_length=8, default="en")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ussd_sessions"


class Notification(models.Model):
    """System and security notifications (e.g. fraud alerts, verification status triggers, settlements)."""

    TYPE_CHOICES = [
        ("fraud_flag", "Fraud Flag Alert"),
        ("verification_trigger", "Verification Trigger"),
        ("settlement", "Settlement Completed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=255)
    message = models.TextField()
    type = models.CharField(max_length=32, choices=TYPE_CHOICES)
    read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notifications"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Notification({self.title}, read={self.read})"


class TelegramSubscriber(models.Model):
    """Tracks patients who subscribed to the Telegram bot for verification prompts."""

    chat_id = models.BigIntegerField(unique=True)
    username = models.CharField(max_length=255, blank=True, default="")
    first_name = models.CharField(max_length=255, blank=True, default="")
    phone_number = models.CharField(max_length=32, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "telegram_subscribers"

    def __str__(self) -> str:
        return f"TelegramSubscriber({self.chat_id}, {self.username}, {self.phone_number})"


class TrustAnchor(models.Model):
    """One link in the MediTrust tamper-evident ledger."""

    MODE_CHOICES = [
        ("on-chain", "Anchored on public chain"),
        ("local-chain", "Local tamper-evident hash chain"),
    ]

    chain_index = models.PositiveIntegerField(unique=True)
    record_type = models.CharField(max_length=64)
    record_id = models.CharField(max_length=255)
    content_hash = models.CharField(max_length=64)
    previous_hash = models.CharField(max_length=64)
    chained_hash = models.CharField(max_length=64)
    tx_hash = models.CharField(max_length=128, blank=True, default="")
    block_number = models.BigIntegerField(null=True, blank=True)
    network = models.CharField(max_length=64)
    mode = models.CharField(max_length=16, choices=MODE_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "trust_anchors"
        ordering = ["-chain_index"]
        indexes = [
            models.Index(fields=["content_hash"]),
            models.Index(fields=["record_type", "record_id"]),
        ]

    @staticmethod
    def compute_chained_hash(previous_hash: str, content_hash: str) -> str:
        return hashlib.sha256(f"{previous_hash}{content_hash}".encode()).hexdigest()

    def __str__(self) -> str:
        return f"TrustAnchor(#{self.chain_index}, {self.record_type}:{self.record_id})"


class PaystackTransaction(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reference = models.CharField(max_length=255, unique=True)
    transaction_id = models.BigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=50)
    amount_kobo = models.IntegerField()
    currency = models.CharField(max_length=10, default="NGN")
    customer_email = models.EmailField(max_length=255, null=True, blank=True)
    customer_code = models.CharField(max_length=255, null=True, blank=True)
    channel = models.CharField(max_length=50, null=True, blank=True)
    gateway_response = models.CharField(max_length=500, null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "paystack_transactions"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["reference"]),
            models.Index(fields=["status"]),
        ]

    def __str__(self) -> str:
        return f"PaystackTransaction({self.reference}, {self.status})"

