"""MediTrust GraphQL surface.

Exposed through the standard openIMIS /api/graphql endpoint by mixing
MediTrustQuery / MediTrustMutation into the core module's Query and
Mutation root types (see core/schema.py). No monkey-patching — plain
graphene composition, the same mechanism openIMIS uses to assemble
module schemas.
"""
import logging

import graphene
from graphene.types.generic import GenericScalar

from core.models import ProviderTrustScore, TrustAnchor

logger = logging.getLogger(__name__)


class Icd10MappingGQLType(graphene.ObjectType):
    original_text = graphene.String()
    icd10_code = graphene.String()
    description = graphene.String()
    confidence = graphene.Float()


class ProviderTrustScoreGQLType(graphene.ObjectType):
    provider_id = graphene.String()
    facility_name = graphene.String()
    score = graphene.Float()
    confirmations = graphene.Int()
    rejections = graphene.Int()
    unsure = graphene.Int()
    trend = graphene.String()


class TrustAnchorGQLType(graphene.ObjectType):
    chain_index = graphene.Int()
    record_type = graphene.String()
    record_id = graphene.String()
    content_hash = graphene.String()
    previous_hash = graphene.String()
    chained_hash = graphene.String()
    tx_hash = graphene.String()
    network = graphene.String()
    mode = graphene.String()


class LedgerStatusGQLType(graphene.ObjectType):
    ledger_intact = graphene.Boolean()
    chain_length = graphene.Int()
    tip = graphene.Field(TrustAnchorGQLType)


class ScoreClaimMutation(graphene.Mutation):
    """Run ImaraClaim pre-adjudication screening on a claim.

    Returns the explainable risk verdict plus the same result serialized
    as a FHIR R4 ClaimResponse resource, and notarises the verdict on the
    MediTrust tamper-evident ledger.
    """

    class Arguments:
        claim_amount = graphene.Float(required=True)
        claim_reference = graphene.String()
        historical_average_cost = graphene.Float()
        service_dates = graphene.List(graphene.String)
        clinical_text = graphene.String(
            description="Free-form clinical/OCR text to map to ICD-10 codes"
        )
        chf_id = graphene.String(description="Beneficiary CHF ID for the FHIR Patient reference")
        currency = graphene.String()

    claim_reference = graphene.String()
    risk_score = graphene.Float()
    prediction = graphene.String()
    model_version = graphene.String()
    explainable_reasons = graphene.List(graphene.String)
    icd10_mappings = graphene.List(Icd10MappingGQLType)
    fhir_claim_response = GenericScalar(
        description="FHIR R4 ClaimResponse resource carrying the verdict"
    )
    anchored = graphene.Boolean()
    chain_index = graphene.Int()

    @classmethod
    def mutate(
        cls,
        root,
        info,
        claim_amount,
        claim_reference="",
        historical_average_cost=None,
        service_dates=None,
        clinical_text="",
        chf_id="",
        currency="KES",
    ):
        from .adjudication import screen_claim

        result = screen_claim(
            claim_amount=claim_amount,
            historical_avg_cost=historical_average_cost,
            service_dates=service_dates or [],
            clinical_text=clinical_text,
            claim_reference=claim_reference,
            chf_id=chf_id,
            currency=currency,
        )
        anchor = result["anchor"]
        return cls(
            claim_reference=result["claim_reference"],
            risk_score=result["risk_score"],
            prediction=result["prediction"],
            model_version=result["model_version"],
            explainable_reasons=result["explainable_reasons"],
            icd10_mappings=[
                Icd10MappingGQLType(**m.to_dict()) for m in result["icd10_mappings"]
            ],
            fhir_claim_response=result["fhir_claim_response"],
            anchored=anchor is not None,
            chain_index=anchor.chain_index if anchor else None,
        )


class CreateClaimVerificationMutation(graphene.Mutation):
    """Trigger the participatory patient verification loop for a claim.

    Creates the verification record, sends the USSD/SMS prompt to the
    patient, and notarises the request on the trust ledger.
    """

    class Arguments:
        claim_reference = graphene.String(required=True)
        phone_number = graphene.String(required=True)
        amount = graphene.Float(required=True)
        service_description = graphene.String(required=True)
        facility_name = graphene.String(required=True)
        currency = graphene.String()
        provider_id = graphene.String()
        language = graphene.String()

    id = graphene.String()
    status = graphene.String()
    sms_sent = graphene.Boolean()

    @classmethod
    def mutate(
        cls,
        root,
        info,
        claim_reference,
        phone_number,
        amount,
        service_description,
        facility_name,
        currency="KES",
        provider_id="",
        language="en",
    ):
        from .services import create_verification

        verification, sms_sent = create_verification(
            claim_reference=claim_reference[:255],
            phone_number=phone_number[:32],
            amount=amount,
            service_description=service_description[:500],
            facility_name=facility_name[:255],
            currency=currency[:10],
            provider_id=provider_id[:64],
            language=language,
        )
        return cls(id=str(verification.id), status=verification.status, sms_sent=sms_sent)


class MediTrustQuery(graphene.ObjectType):
    meditrust_trust_scores = graphene.List(
        ProviderTrustScoreGQLType,
        description="Live participatory trust scores per facility",
    )
    meditrust_ledger_status = graphene.Field(
        LedgerStatusGQLType,
        description="Tamper-evident ledger integrity check and tip",
    )
    meditrust_model_card = GenericScalar(
        description="ImaraClaim model card with honest evaluation metrics"
    )

    def resolve_meditrust_trust_scores(self, info):
        return [
            ProviderTrustScoreGQLType(
                provider_id=p.provider_id,
                facility_name=p.facility_name,
                score=p.score,
                confirmations=p.confirmations,
                rejections=p.rejections,
                unsure=p.unsure,
                trend=p.trend,
            )
            for p in ProviderTrustScore.objects.all()[:100]
        ]

    def resolve_meditrust_ledger_status(self, info):
        from .blockchain import verify_chain_to

        tip = TrustAnchor.objects.order_by("-chain_index").first()
        intact = verify_chain_to(tip) if tip else True
        tip_gql = (
            TrustAnchorGQLType(
                chain_index=tip.chain_index,
                record_type=tip.record_type,
                record_id=tip.record_id,
                content_hash=tip.content_hash,
                previous_hash=tip.previous_hash,
                chained_hash=tip.chained_hash,
                tx_hash=tip.tx_hash,
                network=tip.network,
                mode=tip.mode,
            )
            if tip
            else None
        )
        return LedgerStatusGQLType(
            ledger_intact=intact,
            chain_length=tip.chain_index if tip else 0,
            tip=tip_gql,
        )

    def resolve_meditrust_model_card(self, info):
        from .risk_scorer import load_model_card

        return load_model_card()


class MediTrustMutation(graphene.ObjectType):
    score_claim = ScoreClaimMutation.Field()
    create_claim_verification = CreateClaimVerificationMutation.Field()
