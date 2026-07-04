"""MediTrust test suite.

Covers the five pillars: the tamper-evident trust ledger, participatory
trust scoring, the ImaraClaim risk scorer, FHIR R4 serialization, the
Paystack webhook (HMAC + idempotency), the USSD verification loop, and
the GraphQL surface.
"""
import hashlib
import hmac
import json
from unittest.mock import patch

import graphene
from django.test import RequestFactory, TestCase, override_settings

from core.models import (
    ClaimVerification,
    InteractiveUser,
    Notification,
    PaystackTransaction,
    ProviderTrustScore,
    SmsMessage,
    TelegramSubscriber,
    TrustAnchor,
)
from core.meditrust import views
from core.meditrust.adjudication import screen_claim
from core.meditrust.blockchain import GENESIS_HASH, append_anchor, verify_chain_to
from core.meditrust.fhir import build_claim_response
from core.meditrust.risk_scorer import extract_features, predict_fraud_probability
from core.meditrust.schema import MediTrustMutation, MediTrustQuery
from core.meditrust.services import create_verification, record_response
from core.meditrust.trust import apply_response
from core.meditrust.ussd import handle_ussd


def make_verification(**overrides):
    defaults = dict(
        claim_reference="CL-2026-0001",
        phone_number="+254700000001",
        amount="1500.00",
        service_description="Malaria lab test",
        facility_name="Kibera Health Centre",
        provider_id="HF-001",
        language="en",
    )
    defaults.update(overrides)
    return create_verification(**defaults)


class TrustLedgerTestCase(TestCase):
    def test_genesis_link_chains_from_zero_hash(self):
        anchor = append_anchor("claim_screening", "CL-1", {"a": 1})
        self.assertEqual(anchor.chain_index, 1)
        self.assertEqual(anchor.previous_hash, GENESIS_HASH)
        self.assertEqual(
            anchor.chained_hash,
            TrustAnchor.compute_chained_hash(GENESIS_HASH, anchor.content_hash),
        )

    def test_chain_links_and_verifies(self):
        append_anchor("claim_screening", "CL-1", {"a": 1})
        append_anchor("contribution", "PAY-1", {"b": 2})
        tip = append_anchor("claim_verification", "CL-2", {"c": 3})
        self.assertEqual(tip.chain_index, 3)
        self.assertTrue(verify_chain_to(tip))

    def test_content_hash_is_canonical(self):
        a = append_anchor("claim_screening", "CL-1", {"x": 1, "y": 2})
        b = append_anchor("claim_screening", "CL-2", {"y": 2, "x": 1})
        self.assertEqual(a.content_hash, b.content_hash)

    def test_tampering_is_detected(self):
        append_anchor("claim_screening", "CL-1", {"amount": 1500})
        append_anchor("claim_screening", "CL-2", {"amount": 2500})
        tip = append_anchor("claim_screening", "CL-3", {"amount": 3500})

        # A corrupt insider retroactively edits a mid-chain record
        victim = TrustAnchor.objects.get(chain_index=2)
        victim.content_hash = hashlib.sha256(b"forged").hexdigest()
        victim.save()

        self.assertFalse(verify_chain_to(tip))

    def test_audit_ledger_endpoint_reports_tamper(self):
        append_anchor("claim_screening", "CL-1", {"amount": 1500})
        victim = TrustAnchor.objects.get(chain_index=1)
        victim.content_hash = hashlib.sha256(b"forged").hexdigest()
        victim.save()

        request = RequestFactory().get("/meditrust/audit-ledger/")
        response = views.audit_ledger(request)
        body = json.loads(response.content)
        self.assertFalse(body["ledger_intact"])
        self.assertEqual(body["chain_length"], 1)


class TrustScoreTestCase(TestCase):
    def test_confirmation_moves_score_toward_100(self):
        verification, _ = make_verification()
        row = apply_response(verification, "confirmed")
        self.assertEqual(row.score, 78.75)  # 75 + 0.15 * (100 - 75)
        self.assertEqual(row.confirmations, 1)
        self.assertEqual(row.trend, "up")

    def test_rejection_moves_score_toward_0(self):
        verification, _ = make_verification()
        row = apply_response(verification, "rejected")
        self.assertEqual(row.score, 63.75)  # 75 + 0.15 * (0 - 75)
        self.assertEqual(row.rejections, 1)
        self.assertEqual(row.trend, "down")

    def test_score_converges_with_repeated_rejections(self):
        verification, _ = make_verification()
        for _i in range(10):
            row = apply_response(verification, "rejected")
        self.assertLess(row.score, 20.0)
        self.assertEqual(row.rejections, 10)


class RiskScorerTestCase(TestCase):
    def test_feature_extraction(self):
        features = extract_features(
            claim_amount=3000.0,
            historical_avg_cost=1500.0,
            service_dates=["2026-07-01", "2026-07-01", "2026-07-02"],
            diagnosis_codes=["B54"],
        )
        ratio, log_amt, has_dups, num_dates, num_dx = features
        self.assertEqual(ratio, 2.0)
        self.assertEqual(has_dups, 1.0)
        self.assertEqual(num_dates, 3.0)
        self.assertEqual(num_dx, 1.0)

    def test_missing_history_defaults_ratio_to_one(self):
        features = extract_features(
            claim_amount=3000.0,
            historical_avg_cost=None,
            service_dates=["2026-07-01"],
            diagnosis_codes=[],
        )
        self.assertEqual(features[0], 1.0)

    @patch("core.meditrust.risk_scorer._load_model", return_value=None)
    def test_rule_fallback_flags_inflated_duplicate_claim(self, _mock):
        features = extract_features(
            claim_amount=90000.0,
            historical_avg_cost=30000.0,
            service_dates=["2026-07-01", "2026-07-01"],
            diagnosis_codes=["B54"],
        )
        result = predict_fraud_probability(features)
        self.assertEqual(result["model_version"], "fallback-rules-1.0")
        self.assertGreaterEqual(result["probability"], 0.5)
        self.assertEqual(result["prediction"], "fraud")

    @patch("core.meditrust.risk_scorer._load_model", return_value=None)
    def test_rule_fallback_clears_ordinary_claim(self, _mock):
        features = extract_features(
            claim_amount=1500.0,
            historical_avg_cost=1400.0,
            service_dates=["2026-07-01"],
            diagnosis_codes=["B54"],
        )
        result = predict_fraud_probability(features)
        self.assertLess(result["probability"], 0.5)
        self.assertEqual(result["prediction"], "legitimate")

    def test_prediction_shape_with_available_model(self):
        features = extract_features(
            claim_amount=1500.0,
            historical_avg_cost=1400.0,
            service_dates=["2026-07-01"],
            diagnosis_codes=["B54"],
        )
        result = predict_fraud_probability(features)
        self.assertGreaterEqual(result["probability"], 0.0)
        self.assertLessEqual(result["probability"], 1.0)
        self.assertIn(result["prediction"], ("fraud", "legitimate"))


class FhirClaimResponseTestCase(TestCase):
    def build(self, prediction="fraud", **overrides):
        kwargs = dict(
            claim_reference="CL-2026-0001",
            claim_amount=90000.0,
            currency="KES",
            risk_score=0.87,
            prediction=prediction,
            model_version="imaraclaim-gb-1.0",
            reasons=["Cost 200% above average", "Duplicate service dates"],
            icd10_codes=["B54"],
            chf_id="070707070",
        )
        kwargs.update(overrides)
        return build_claim_response(**kwargs)

    def test_resource_shape(self):
        resource = self.build()
        self.assertEqual(resource["resourceType"], "ClaimResponse")
        self.assertEqual(resource["status"], "active")
        self.assertEqual(resource["use"], "preauthorization")
        self.assertEqual(resource["identifier"][0]["value"], "CL-2026-0001")
        self.assertEqual(resource["patient"]["reference"], "Patient/070707070")
        self.assertEqual(resource["total"][0]["amount"]["value"], 90000.0)
        self.assertEqual(resource["total"][0]["amount"]["currency"], "KES")

    def test_flagged_claim_maps_to_partial_outcome(self):
        self.assertEqual(self.build(prediction="fraud")["outcome"], "partial")
        self.assertEqual(self.build(prediction="legitimate")["outcome"], "complete")

    def test_extensions_carry_risk_verdict(self):
        by_url = {e["url"].rsplit("-", 1)[-1]: e for e in self.build()["extension"]}
        self.assertEqual(by_url["score"]["valueDecimal"], 0.87)
        self.assertEqual(by_url["prediction"]["valueString"], "fraud")
        self.assertEqual(by_url["version"]["valueString"], "imaraclaim-gb-1.0")
        diagnosis = by_url["diagnosis"]["valueCodeableConcept"]["coding"][0]
        self.assertEqual(diagnosis["code"], "B54")

    def test_reasons_become_process_notes(self):
        notes = self.build()["processNote"]
        self.assertEqual(len(notes), 2)
        self.assertEqual(notes[0]["number"], 1)
        self.assertIn("Cost 200%", notes[0]["text"])

    def test_created_carries_timezone_offset(self):
        # FHIR dateTime REQUIRES an offset when a time is present, even on
        # deployments running USE_TZ=False
        created = self.build()["created"]
        self.assertRegex(created, r"(\+\d{2}:\d{2}|Z)$")

    def test_validates_against_official_fhir_parser(self):
        """Parse both verdict shapes with fhir.resources — the same reference
        FHIR library openIMIS's api_fhir_r4 module is built on."""
        try:
            from fhir.resources.R4B.claimresponse import ClaimResponse
        except ImportError:
            self.skipTest("fhir.resources not installed in this environment")
        for prediction in ("fraud", "legitimate"):
            parsed = ClaimResponse.parse_obj(self.build(prediction=prediction))
            self.assertEqual(parsed.resource_type, "ClaimResponse")


class ScreenClaimTestCase(TestCase):
    @patch("core.meditrust.risk_scorer._load_model", return_value=None)
    def test_full_pipeline_for_suspicious_claim(self, _mock):
        result = screen_claim(
            claim_amount=90000.0,
            historical_avg_cost=30000.0,
            service_dates=["2026-07-01", "2026-07-01"],
            clinical_text="Patient treated for malaria",
            claim_reference="CL-2026-0009",
            chf_id="070707070",
        )
        self.assertEqual(result["prediction"], "fraud")
        reasons = " ".join(result["explainable_reasons"])
        self.assertIn("higher than historical average", reasons)
        self.assertIn("Duplicate service dates", reasons)

        # Verdict notarised on the ledger
        anchor = result["anchor"]
        self.assertIsNotNone(anchor)
        self.assertEqual(anchor.record_type, "claim_screening")
        self.assertTrue(verify_chain_to(anchor))

        # Fraud notification raised for reviewers
        self.assertTrue(
            Notification.objects.filter(type="fraud_flag").exists()
        )

        # FHIR resource embedded with matching verdict
        fhir = result["fhir_claim_response"]
        self.assertEqual(fhir["resourceType"], "ClaimResponse")
        self.assertEqual(fhir["outcome"], "partial")

    @patch("core.meditrust.risk_scorer._load_model", return_value=None)
    def test_clean_claim_raises_no_alert(self, _mock):
        result = screen_claim(
            claim_amount=1500.0,
            historical_avg_cost=1400.0,
            service_dates=["2026-07-01"],
            clinical_text="Patient treated for malaria",
            claim_reference="CL-2026-0010",
        )
        self.assertEqual(result["prediction"], "legitimate")
        self.assertFalse(Notification.objects.filter(type="fraud_flag").exists())
        self.assertEqual(result["fhir_claim_response"]["outcome"], "complete")


@override_settings(PAYSTACK_WEBHOOK_SECRET="whsec_test")
class PaystackWebhookTestCase(TestCase):
    def post_webhook(self, payload, signature=None):
        raw = json.dumps(payload).encode()
        if signature is None:
            signature = hmac.new(b"whsec_test", raw, hashlib.sha512).hexdigest()
        request = RequestFactory().post(
            "/meditrust/paystack-callback/",
            data=raw,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )
        return views.paystack_callback(request)

    def charge_payload(self, reference="PS-REF-001"):
        return {
            "event": "charge.success",
            "data": {
                "id": 12345,
                "reference": reference,
                "status": "success",
                "amount": 150000,
                "currency": "KES",
                "channel": "mobile_money",
                "gateway_response": "Approved",
                "customer": {"email": "joseph@example.com", "customer_code": "CUS_1"},
                "metadata": {},
            },
        }

    def test_valid_webhook_records_transaction_and_anchors_it(self):
        response = self.post_webhook(self.charge_payload())
        self.assertEqual(response.status_code, 200)
        tx = PaystackTransaction.objects.get(reference="PS-REF-001")
        self.assertEqual(tx.amount_kobo, 150000)
        self.assertTrue(
            TrustAnchor.objects.filter(
                record_type="contribution", record_id="PS-REF-001"
            ).exists()
        )
        self.assertTrue(Notification.objects.filter(type="settlement").exists())

    def test_replayed_webhook_is_idempotent(self):
        self.post_webhook(self.charge_payload())
        response = self.post_webhook(self.charge_payload())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaystackTransaction.objects.filter(reference="PS-REF-001").count(), 1
        )
        self.assertEqual(
            TrustAnchor.objects.filter(record_id="PS-REF-001").count(), 1
        )

    def test_invalid_signature_is_rejected(self):
        response = self.post_webhook(self.charge_payload(), signature="forged")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(PaystackTransaction.objects.exists())

    def test_non_charge_events_are_ignored(self):
        payload = self.charge_payload()
        payload["event"] = "transfer.success"
        response = self.post_webhook(payload)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PaystackTransaction.objects.exists())


@override_settings(PAYSTACK_SECRET_KEY="sk_test_key")
class PaystackInitiateTestCase(TestCase):
    def test_missing_fields_fail(self):
        request = RequestFactory().post(
            "/meditrust/paystack-initiate/",
            data=json.dumps({"amount": 1500}),
            content_type="application/json"
        )
        response = views.paystack_initiate(request)
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("Missing required fields", data["error"])

    @patch.dict("os.environ", {"PAYSTACK_SECRET_KEY": ""})
    def test_missing_settings_fail(self):
        with override_settings(PAYSTACK_SECRET_KEY=None):
            request = RequestFactory().post(
                "/meditrust/paystack-initiate/",
                data=json.dumps({
                    "amount": 1500,
                    "phone_number": "+254712345678",
                    "policy_uuid": "policy-123",
                    "reference": "ref-123"
                }),
                content_type="application/json"
            )
            response = views.paystack_initiate(request)
            self.assertEqual(response.status_code, 500)
            data = json.loads(response.content)
            self.assertIn("PAYSTACK_SECRET_KEY is not configured", data["error"])

    @patch("requests.post")
    def test_successful_initiation(self, mock_post):
        import unittest
        mock_response = unittest.mock.Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "status": True,
            "message": "Charge initiated",
            "data": {"status": "pending", "reference": "ref-123"}
        }
        mock_post.return_value = mock_response

        request = RequestFactory().post(
            "/meditrust/paystack-initiate/",
            data=json.dumps({
                "amount": 1500,
                "phone_number": "+254712345678",
                "policy_uuid": "policy-123",
                "reference": "ref-123"
            }),
            content_type="application/json"
        )
        response = views.paystack_initiate(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["status"], "success")
        
        # Verify Paystack API arguments
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], "https://api.paystack.co/charge")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sk_test_key")
        self.assertEqual(kwargs["json"]["mobile_money"]["phone"], "+254712345678")
        self.assertEqual(kwargs["json"]["amount"], 150000)


class UssdVerificationFlowTestCase(TestCase):
    def test_verification_creation_sends_prompt_and_notarises(self):
        verification, sms_sent = make_verification()
        self.assertEqual(verification.status, "pending")
        self.assertTrue(sms_sent)  # dev-outbox counts as delivered locally
        self.assertEqual(SmsMessage.objects.count(), 1)
        self.assertTrue(
            TrustAnchor.objects.filter(
                record_type="claim_verification", record_id="CL-2026-0001"
            ).exists()
        )

    def test_welcome_menu(self):
        reply = handle_ussd("sess-1", "+254700000001", "")
        self.assertTrue(reply.startswith("CON "))

    def test_full_confirmation_flow_updates_trust_score(self):
        make_verification()
        prompt = handle_ussd("sess-1", "+254700000001", "1")
        self.assertTrue(prompt.startswith("CON "))
        self.assertIn("Kibera Health Centre", prompt)

        final = handle_ussd("sess-1", "+254700000001", "1*1")
        self.assertTrue(final.startswith("END "))

        verification = ClaimVerification.objects.get(claim_reference="CL-2026-0001")
        self.assertEqual(verification.status, "confirmed")
        self.assertEqual(verification.channel, "ussd")

        score = ProviderTrustScore.objects.get(provider_id="HF-001")
        self.assertEqual(score.confirmations, 1)
        self.assertGreater(score.score, 75.0)

    def test_rejection_flow_lowers_trust_score(self):
        make_verification()
        handle_ussd("sess-1", "+254700000001", "1*2")
        verification = ClaimVerification.objects.get(claim_reference="CL-2026-0001")
        self.assertEqual(verification.status, "rejected")
        score = ProviderTrustScore.objects.get(provider_id="HF-001")
        self.assertEqual(score.rejections, 1)
        self.assertLess(score.score, 75.0)

    def test_claims_list_shows_recent_claims(self):
        make_verification()
        reply = handle_ussd("sess-1", "+254700000001", "2")
        self.assertTrue(reply.startswith("END "))
        self.assertIn("CL-2026-0001", reply)

    def test_no_pending_claims_ends_gracefully(self):
        reply = handle_ussd("sess-1", "+254799999999", "1")
        self.assertTrue(reply.startswith("END "))

    def test_double_response_is_blocked(self):
        verification, _ = make_verification()
        record_response(verification, "yes", "ussd")
        with self.assertRaises(ValueError):
            record_response(verification, "bogus", "ussd")


class GraphQLSurfaceTestCase(TestCase):
    """Exercises the MediTrust GraphQL mixins through a real graphene schema,
    exactly as they are mounted on /api/graphql by core.schema."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schema = graphene.Schema(
            query=type("Query", (MediTrustQuery, graphene.ObjectType), {}),
            mutation=type("Mutation", (MediTrustMutation, graphene.ObjectType), {}),
        )

    @patch("core.meditrust.risk_scorer._load_model", return_value=None)
    def test_score_claim_mutation_returns_fhir_verdict(self, _mock):
        result = self.schema.execute(
            """
            mutation {
              scoreClaim(
                claimAmount: 90000,
                historicalAverageCost: 30000,
                serviceDates: ["2026-07-01", "2026-07-01"],
                clinicalText: "malaria treatment",
                claimReference: "CL-GQL-1",
                chfId: "070707070"
              ) {
                riskScore prediction modelVersion explainableReasons
                anchored chainIndex fhirClaimResponse
              }
            }
            """
        )
        self.assertIsNone(result.errors)
        data = result.data["scoreClaim"]
        self.assertGreaterEqual(data["riskScore"], 0.5)
        self.assertEqual(data["prediction"], "fraud")
        self.assertTrue(data["anchored"])
        self.assertEqual(data["fhirClaimResponse"]["resourceType"], "ClaimResponse")
        self.assertEqual(
            data["fhirClaimResponse"]["patient"]["reference"], "Patient/070707070"
        )

    def test_create_claim_verification_mutation(self):
        result = self.schema.execute(
            """
            mutation {
              createClaimVerification(
                claimReference: "CL-GQL-2",
                phoneNumber: "+254700000002",
                amount: 1500,
                serviceDescription: "Lab test",
                facilityName: "Kibera Health Centre"
              ) { id status smsSent }
            }
            """
        )
        self.assertIsNone(result.errors)
        data = result.data["createClaimVerification"]
        self.assertEqual(data["status"], "pending")
        self.assertTrue(data["smsSent"])
        self.assertTrue(
            ClaimVerification.objects.filter(claim_reference="CL-GQL-2").exists()
        )

    def test_ledger_status_query(self):
        append_anchor("claim_screening", "CL-1", {"a": 1})
        result = self.schema.execute(
            "{ meditrustLedgerStatus { ledgerIntact chainLength tip { recordId mode } } }"
        )
        self.assertIsNone(result.errors)
        status = result.data["meditrustLedgerStatus"]
        self.assertTrue(status["ledgerIntact"])
        self.assertEqual(status["chainLength"], 1)
        self.assertEqual(status["tip"]["recordId"], "CL-1")

    def test_trust_scores_query(self):
        verification, _ = make_verification()
        apply_response(verification, "confirmed")
        result = self.schema.execute(
            "{ meditrustTrustScores { providerId facilityName score trend } }"
        )
        self.assertIsNone(result.errors)
        rows = result.data["meditrustTrustScores"]
        self.assertEqual(rows[0]["providerId"], "HF-001")
        self.assertEqual(rows[0]["trend"], "up")


@override_settings(TELEGRAM_BOT_TOKEN="123456:test-token")
class TelegramChannelTestCase(TestCase):
    """Telegram verification channel with the Bot API fully mocked."""

    def _ok_response(self):
        response = type("R", (), {})()
        response.status_code = 200
        return response

    @patch("core.meditrust.telegram.requests.post")
    def test_start_registers_subscriber_and_asks_for_phone(self, mock_post):
        from core.meditrust.telegram import handle_update

        mock_post.return_value = self._ok_response()
        handle_update(
            {"message": {"chat": {"id": 111, "first_name": "Joseph", "username": "jm"},
                         "text": "/start"}}
        )
        sub = TelegramSubscriber.objects.get(chat_id=111)
        self.assertEqual(sub.first_name, "Joseph")
        self.assertEqual(sub.phone_number, "")
        welcome = mock_post.call_args.kwargs["json"]["text"]
        self.assertIn("send your registered phone number", welcome)

    @patch("core.meditrust.telegram.requests.post")
    def test_sending_phone_links_subscriber(self, mock_post):
        from core.meditrust.telegram import handle_update

        mock_post.return_value = self._ok_response()
        handle_update(
            {"message": {"chat": {"id": 111, "first_name": "Joseph"},
                         "text": "my number is 0700000001"}}
        )
        sub = TelegramSubscriber.objects.get(chat_id=111)
        self.assertEqual(sub.phone_number, "+254700000001")

    @patch("core.meditrust.telegram.requests.post")
    def test_prompt_targets_matching_subscriber(self, mock_post):
        from core.meditrust.telegram import send_verification_prompt

        mock_post.return_value = self._ok_response()
        TelegramSubscriber.objects.create(chat_id=111, phone_number="+254700000001")
        TelegramSubscriber.objects.create(chat_id=222, phone_number="+254799999999")
        verification, _ = make_verification()  # phone +254700000001

        self.assertTrue(send_verification_prompt(verification))
        send_calls = [
            c for c in mock_post.call_args_list if "sendMessage" in c.args[0]
        ]
        self.assertEqual(len(send_calls), 1)
        payload = send_calls[0].kwargs["json"]
        self.assertEqual(payload["chat_id"], 111)
        buttons = payload["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(
            [b["callback_data"].split(":")[2] for b in buttons],
            ["yes", "no", "not_sure"],
        )

    @patch("core.meditrust.telegram.requests.post")
    def test_button_tap_resolves_verification_and_locks_message(self, mock_post):
        from core.meditrust.telegram import handle_update

        mock_post.return_value = self._ok_response()
        verification, _ = make_verification()
        handle_update(
            {"callback_query": {
                "id": "cb1",
                "data": f"v:{verification.id}:yes",
                "message": {"chat": {"id": 111}, "message_id": 9, "text": "Prompt"},
            }}
        )
        verification.refresh_from_db()
        self.assertEqual(verification.status, "confirmed")
        self.assertEqual(verification.channel, "telegram")
        score = ProviderTrustScore.objects.get(provider_id="HF-001")
        self.assertEqual(score.confirmations, 1)
        edited = [c for c in mock_post.call_args_list if "editMessageText" in c.args[0]]
        self.assertIn("Response recorded: YES (Locked)", edited[0].kwargs["json"]["text"])

    @patch("core.meditrust.telegram.requests.post")
    def test_second_tap_is_rejected(self, mock_post):
        from core.meditrust.telegram import handle_update

        mock_post.return_value = self._ok_response()
        verification, _ = make_verification()
        callback = {"callback_query": {
            "id": "cb1",
            "data": f"v:{verification.id}:yes",
            "message": {"chat": {"id": 111}, "message_id": 9, "text": "Prompt"},
        }}
        handle_update(callback)
        handle_update(callback)
        verification.refresh_from_db()
        self.assertEqual(verification.status, "confirmed")
        alerts = [
            c for c in mock_post.call_args_list
            if "answerCallbackQuery" in c.args[0]
            and c.kwargs["json"].get("text") == "Already recorded"
        ]
        self.assertEqual(len(alerts), 1)

    @override_settings(TELEGRAM_BOT_TOKEN="")
    @patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": ""})
    def test_no_token_skips_gracefully(self):
        from core.meditrust.telegram import send_verification_prompt

        verification, _ = make_verification()
        self.assertFalse(send_verification_prompt(verification))


class UpstreamAuditBugFixTestCase(TestCase):
    """Regression test for the upstream openIMIS bug we found and fixed:
    InteractiveUser.id_for_audit returned Python's built-in `id` function
    instead of self.id, crashing every service that stamps audit_user_id."""

    def test_id_for_audit_returns_the_actual_id(self):
        user = InteractiveUser(id=42)
        self.assertEqual(user.id_for_audit, 42)
        self.assertNotEqual(user.id_for_audit, id)
