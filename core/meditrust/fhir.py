"""FHIR R4 serialization for MediTrust pre-adjudication results.

The risk engine's output is packaged as a standard FHIR R4 ClaimResponse
resource (https://hl7.org/fhir/R4/claimresponse.html) so downstream systems
that speak FHIR can consume MediTrust screening verdicts without any custom
integration. MediTrust-specific data points (risk score, model version,
explanations) ride in resource extensions under a stable canonical URL,
exactly as the FHIR spec intends for implementation-specific data.
"""
import datetime
from typing import Any

from django.utils import timezone

EXTENSION_BASE = "https://openimis.org/fhir/StructureDefinition/meditrust"
CLAIM_REFERENCE_SYSTEM = "https://openimis.org/meditrust/claim-reference"
ICD10_SYSTEM = "http://hl7.org/fhir/sid/icd-10"


def _fhir_now() -> str:
    """FHIR dateTime requires a timezone offset whenever a time is present;
    deployments running USE_TZ=False hand out naive datetimes, so pin UTC."""
    now = timezone.now()
    if timezone.is_naive(now):
        now = now.replace(tzinfo=datetime.timezone.utc)
    return now.isoformat()


def build_claim_response(
    *,
    claim_reference: str,
    claim_amount: float,
    currency: str = "KES",
    risk_score: float,
    prediction: str,
    model_version: str,
    reasons: list[str],
    icd10_codes: list[str] | None = None,
    chf_id: str = "",
) -> dict[str, Any]:
    """Build a FHIR R4 ClaimResponse for one pre-adjudication screening."""
    flagged = prediction == "fraud"

    patient_ref: dict[str, Any] = {"display": "Unidentified beneficiary"}
    if chf_id:
        patient_ref = {
            "reference": f"Patient/{chf_id}",
            "display": f"Beneficiary CHF {chf_id}",
        }

    extensions: list[dict[str, Any]] = [
        {"url": f"{EXTENSION_BASE}-risk-score", "valueDecimal": round(risk_score, 4)},
        {"url": f"{EXTENSION_BASE}-risk-prediction", "valueString": prediction},
        {"url": f"{EXTENSION_BASE}-model-version", "valueString": model_version},
    ]
    for code in icd10_codes or []:
        extensions.append(
            {
                "url": f"{EXTENSION_BASE}-diagnosis",
                "valueCodeableConcept": {
                    "coding": [{"system": ICD10_SYSTEM, "code": code}]
                },
            }
        )

    disposition = (
        f"Flagged for human review by ImaraClaim (risk {risk_score:.0%})."
        if flagged
        else f"Cleared by ImaraClaim pre-adjudication screening (risk {risk_score:.0%})."
    )

    return {
        "resourceType": "ClaimResponse",
        "identifier": [
            {"system": CLAIM_REFERENCE_SYSTEM, "value": claim_reference}
        ],
        "status": "active",
        "type": {
            "coding": [
                {
                    "system": "http://terminology.hl7.org/CodeSystem/claim-type",
                    "code": "institutional",
                }
            ]
        },
        "use": "preauthorization",
        "patient": patient_ref,
        "created": _fhir_now(),
        "insurer": {"display": "openIMIS MediTrust Pre-Adjudication Gateway"},
        "outcome": "partial" if flagged else "complete",
        "disposition": disposition,
        "preAuthRef": claim_reference,
        "extension": extensions,
        "processNote": [
            {"number": i, "type": "display", "text": reason}
            for i, reason in enumerate(reasons, start=1)
        ],
        "total": [
            {
                "category": {
                    "coding": [
                        {
                            "system": "http://terminology.hl7.org/CodeSystem/adjudication",
                            "code": "submitted",
                        }
                    ]
                },
                "amount": {"value": round(claim_amount, 2), "currency": currency},
            }
        ],
    }
