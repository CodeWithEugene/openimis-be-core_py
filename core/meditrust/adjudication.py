"""Shared pre-adjudication screening pipeline.

One code path serves both surfaces: the REST endpoint
(/api/core/meditrust/ocr-process/) and the GraphQL scoreClaim mutation.
"""
import datetime
import logging
from typing import Any

from django.utils import timezone

from core.models import Notification
from .blockchain import append_anchor
from .fhir import build_claim_response
from .icd10_mapper import ICD10Mapper
from .risk_scorer import extract_features, predict_fraud_probability

logger = logging.getLogger(__name__)


def screen_claim(
    *,
    claim_amount: float,
    historical_avg_cost: float | None = None,
    service_dates: list[str] | None = None,
    clinical_text: str = "",
    claim_reference: str = "",
    chf_id: str = "",
    currency: str = "KES",
) -> dict[str, Any]:
    """Run the full ImaraClaim screening pipeline for one claim.

    Maps clinical text to ICD-10 codes, engineers features, scores fraud
    probability, derives explainable reasons, notarises the verdict on the
    trust ledger, raises a fraud notification when flagged, and packages
    the result as a FHIR R4 ClaimResponse.
    """
    if not service_dates:
        service_dates = [datetime.date.today().isoformat()]
    if not claim_reference:
        claim_reference = f"MOCK-CL-{timezone.now().timestamp():.0f}"

    mapper = ICD10Mapper()
    mappings = mapper.map_clinical_text(clinical_text)
    dx_codes = [m.icd10_code for m in mappings]

    features = extract_features(
        claim_amount=claim_amount,
        historical_avg_cost=historical_avg_cost,
        service_dates=service_dates,
        diagnosis_codes=dx_codes,
    )
    prediction = predict_fraud_probability(features)

    reasons = []
    ratio = claim_amount / historical_avg_cost if historical_avg_cost else 1.0
    if ratio > 1.5:
        reasons.append(
            f"Claim cost KES {claim_amount:,.2f} is {int((ratio - 1) * 100)}% "
            "higher than historical average."
        )
    if len(service_dates) != len(set(service_dates)):
        reasons.append("Duplicate service dates detected inside claim detail items.")
    if len(service_dates) > 5:
        reasons.append("Service date padding: abnormally high number of visit dates.")
    if not dx_codes:
        reasons.append("Clinical validation check failed: no diagnostic keywords found.")

    is_anomaly = prediction["probability"] >= 0.5

    anchor = None
    try:
        anchor = append_anchor(
            "claim_screening",
            claim_reference,
            {
                "claim_reference": claim_reference,
                "amount": claim_amount,
                "risk_score": prediction["probability"],
                "prediction": prediction["prediction"],
                "diagnostic_codes": dx_codes,
                "timestamp": timezone.now().isoformat(),
            },
        )
    except Exception as e:
        logger.exception("Failed to notarise claim screening: %s", e)

    if is_anomaly:
        Notification.objects.create(
            title="High Fraud Flag Alert",
            message=(
                f"Claim amount KES {claim_amount:,.2f} flagged as HIGH RISK "
                f"({prediction['probability'] * 100:.1f}% probability). "
                f"Reasons: {'; '.join(reasons)}"
            ),
            type="fraud_flag",
        )

    fhir_claim_response = build_claim_response(
        claim_reference=claim_reference,
        claim_amount=claim_amount,
        currency=currency,
        risk_score=prediction["probability"],
        prediction=prediction["prediction"],
        model_version=prediction["model_version"],
        reasons=reasons,
        icd10_codes=dx_codes,
        chf_id=chf_id,
    )

    return {
        "claim_reference": claim_reference,
        "risk_score": prediction["probability"],
        "prediction": prediction["prediction"],
        "icd10_mappings": mappings,
        "extracted_diagnoses": dx_codes,
        "explainable_reasons": reasons,
        "model_version": prediction["model_version"],
        "anchor": anchor,
        "fhir_claim_response": fhir_claim_response,
    }
