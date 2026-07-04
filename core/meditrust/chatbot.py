import logging
import re
from typing import Any
from django.db.models import Q
from core.models import ClaimVerification, ProviderTrustScore
from policy.models import Policy
from insuree.models import Insuree
from claim.models import Claim
from .icd10_mapper import ICD10Mapper

logger = logging.getLogger(__name__)

WELCOME_MSG_EN = (
    "🤖 *MediTrust Accessibility Assistant*\n"
    "Hello! I am here to help you navigate openIMIS. You can use standard keyboard shortcuts or type commands:\n\n"
    "• Type *'policy <CHF-ID>'* or *'bima <CHF-ID>'* to check policy coverage.\n"
    "• Type *'claim <ref>'* or *'dai <ref>'* to check status of a claim.\n"
    "• Type *'icd10 <diagnosis>'* to find the standard ICD-10 medical code.\n"
    "• Type *'voice'* to get tips on voice screen-readers & TTS support.\n"
    "• Type *'help'* to view this menu again."
)

WELCOME_MSG_SW = (
    "🤖 *Msaidizi wa MediTrust*\n"
    "Jambo! Nipo hapa kukusaidia kupata huduma za bima. Andika amri zifuatazo:\n\n"
    "• Andika *'policy <CHF-ID>'* au *'bima <CHF-ID>'* kuangalia hali ya bima yako.\n"
    "• Andika *'claim <ref>'* au *'dai <ref>'* kuangalia hali ya dai lako.\n"
    "• Andika *'icd10 <ugonjwa>'* kupata nambari ya ICD-10.\n"
    "• Andika *'saidia'* kuona orodha hii tena."
)

VOICE_TIPS = (
    "🔊 *Voice & Accessibility Screen-Reader Tips:*\n"
    "1. Our USSD menu (*384#) is compatible with all basic mobile screen-readers.\n"
    "2. High-contrast themes are enabled on the portal frontend.\n"
    "3. Web interface supports ARIA labels and full tab keyboard navigation.\n"
    "4. For voice confirmations, clinics can trigger interactive audio calls via Africa's Talking IVR."
)

class MediTrustChatbot:
    def __init__(self):
        self.icd_mapper = ICD10Mapper()

    def process_message(self, message_text: str, language: str = "en") -> str:
        text = message_text.strip().lower()
        
        if not text or text in ["help", "saidia", "menu", "habari", "hello", "hi"]:
            return WELCOME_MSG_SW if language == "sw" or "said" in text else WELCOME_MSG_EN

        if text in ["voice", "sauti", "disability", "accessibility"]:
            return VOICE_TIPS

        # 1. ICD-10 Code Helper
        if text.startswith("icd10") or text.startswith("code") or text.startswith("ugonjwa"):
            query = re.sub(r'^(icd10|code|ugonjwa)\s+', '', text)
            if not query:
                return "Please provide a diagnosis term. Example: *'icd10 malaria'*"
            
            mappings = self.icd_mapper.map_clinical_text(query)
            if not mappings:
                return f"🔍 No ICD-10 code found for '{query}'. Please try a general term (e.g. malaria, typhoid)."
            
            resp = "🔍 *ICD-10 Mapping Results:*\n"
            for m in mappings:
                resp += f"• *{m.icd10_code}*: {m.description} (Confidence: {m.confidence * 100:.0f}%)\n"
            return resp

        # 2. Policy Query
        if text.startswith("policy") or text.startswith("bima") or text.startswith("cover"):
            chf_id = re.sub(r'^(policy|bima|cover)\s+', '', text).upper().strip()
            if not chf_id:
                return "Please provide a CHF ID. Example: *'policy 12345'*"
            
            try:
                # Find the Insuree
                insuree = Insuree.objects.filter(chf_id=chf_id).first()
                if not insuree:
                    return f"❌ Insuree with CHF ID '{chf_id}' not found in openIMIS."
                
                # Find policies for this insuree
                policies = Policy.objects.filter(family__members__id=insuree.id).order_by("-expiry_date")
                if not policies.exists():
                    return f"ℹ️ Insuree {insuree.other_names} {insuree.last_name} has no policies registered."
                
                resp = f"📋 *Insurance Details for {insuree.other_names} {insuree.last_name}* (ID: {chf_id}):\n"
                for p in policies:
                    status = "✅ ACTIVE" if p.status == 2 else "❌ INACTIVE" # 2 represents active in openIMIS
                    expiry = p.expiry_date.strftime("%Y-%m-%d") if p.expiry_date else "N/A"
                    resp += f"• Policy UUID: `{p.uuid}`\n  Product: {p.product.name}\n  Status: {status}\n  Expiry: {expiry}\n"
                return resp
            except Exception as e:
                logger.exception("Chatbot policy lookup failed: %s", e)
                return f"❌ System error during policy lookup."

        # 3. Claims Query
        if text.startswith("claim") or text.startswith("dai"):
            ref = re.sub(r'^(claim|dai)\s+', '', text).strip()
            if not ref:
                return "Please provide a claim reference code. Example: *'claim CL-4402'*"
            
            try:
                # Check verification table first
                verif = ClaimVerification.objects.filter(claim_reference=ref).first()
                # Check core openIMIS Claim table
                claim = Claim.objects.filter(code=ref).first()
                
                if not verif and not claim:
                    return f"❌ Claim reference '{ref}' not found."
                
                resp = f"📁 *Claim Audit Status for {ref}:*\n"
                if claim:
                    # openIMIS claim statuses: 1: entered, 2: checked, 4: processed, 8: rejected, etc.
                    state_map = {1: "Entered", 2: "Checked", 4: "Processed", 8: "Rejected"}
                    claim_state = state_map.get(claim.status, "Under Review")
                    resp += f"• Core openIMIS Status: *{claim_state}*\n  Billed Amount: {claim.claimed:.2f} KES\n"
                    
                if verif:
                    resp += f"• Patient Verification Loop: *{verif.status.upper()}*\n  Verification Channel: {verif.channel or 'None'}\n"
                    
                return resp
            except Exception as e:
                logger.exception("Chatbot claim lookup failed: %s", e)
                return f"❌ System error during claim lookup."

        # Default fallback: check if the string contains a potential CHF ID or claim code
        if re.match(r'^\d+$', text):
            return self.process_message(f"policy {text}", language)

        # Natural language tolerance: catch intent keywords anywhere in the sentence
        id_match = re.search(r'\b(\d{4,})\b', text)
        if any(kw in text for kw in ["policy", "bima", "cover", "insurance", "premium"]):
            if id_match:
                return self.process_message(f"policy {id_match.group(1)}", language)
            return (
                "📋 To check policy coverage, please tell me the CHF ID. "
                "Example: *'policy 070707070'*"
            )
        if any(kw in text for kw in ["claim", "dai", "madai"]):
            ref_match = re.search(r'\b([A-Za-z]{2,}-[\w-]+|\d{4,})\b', message_text)
            if ref_match:
                return self.process_message(f"claim {ref_match.group(1)}", language)
            return (
                "📁 To check a claim, please tell me the claim reference. "
                "Example: *'claim CL-4402'*"
            )
        if any(kw in text for kw in ["diagnos", "icd", "disease", "ugonjwa"]):
            return "🔍 To look up a medical code, type *'icd10 <diagnosis>'*. Example: *'icd10 malaria'*"

        return "❓ I didn't quite catch that. Type *'help'* to see list of valid commands."
