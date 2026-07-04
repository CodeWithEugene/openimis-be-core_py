import logging
from django.db import transaction
from core.models import ClaimVerification, ProviderTrustScore

logger = logging.getLogger(__name__)

DECAY_ALPHA = 0.15

RESPONSE_TARGETS = {
    "confirmed": 100.0,
    "rejected": 0.0,
    "unsure": 50.0,
}

@transaction.atomic
def apply_response(verification: ClaimVerification, status: str) -> ProviderTrustScore | None:
    """Update the facility's trust score for a patient response."""
    provider_id = verification.provider_id or verification.facility_name
    if not provider_id:
        return None

    score_row, _ = ProviderTrustScore.objects.select_for_update().get_or_create(
        provider_id=provider_id,
        defaults={"facility_name": verification.facility_name},
    )

    target = RESPONSE_TARGETS.get(status)
    if target is None:
        return score_row

    score_row.previous_score = score_row.score
    score_row.score = round(
        score_row.score + DECAY_ALPHA * (target - score_row.score), 2
    )

    if status == "confirmed":
        score_row.confirmations += 1
    elif status == "rejected":
        score_row.rejections += 1
    else:
        score_row.unsure += 1

    score_row.facility_name = verification.facility_name or score_row.facility_name
    score_row.save()

    logger.info(
        "Trust score %s: %.2f -> %.2f (%s)",
        provider_id,
        score_row.previous_score,
        score_row.score,
        status,
    )
    return score_row
