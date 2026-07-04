TEMPLATES = {
    "en": {
        "verify_sms": (
            "MediTrust: {facility} filed a {currency} {amount} claim for "
            "{service} in your name. Did you receive this service? Dial "
            "{ussd_code} and choose: 1. Yes  2. No  3. Not sure. Ref: {ref}"
        ),
        "receipt_sms": (
            "MediTrust: Your premium payment of {currency} {amount} was "
            "received and your coverage is now active. Receipt: {ref}. "
            "Verify anytime at {ussd_code}."
        ),
        "confirmed_sms": (
            "MediTrust: Thank you. Claim {ref} was confirmed. Your feedback "
            "protects the health fund."
        ),
        "rejected_sms": (
            "MediTrust: Thank you. Claim {ref} was flagged and routed to "
            "investigators. No money will move until it is cleared."
        ),
        "ussd_welcome": "Welcome to MediTrust\n1. Verify a claim\n2. Check my claims\n3. Lugha: Kiswahili",
        "ussd_no_pending": "You have no pending claim verifications.",
        "ussd_claim_prompt": (
            "{facility} filed a {currency} {amount} claim for {service}. "
            "Did you receive this service?\n1. Yes\n2. No\n3. Not sure"
        ),
        "ussd_thanks_yes": "Thank you. The claim is confirmed. Your participation keeps the fund honest.",
        "ussd_thanks_no": "Thank you. The claim is now locked and routed to investigators.",
        "ussd_thanks_unsure": "Thank you. The claim will be manually reviewed.",
        "ussd_claims_list": "Your recent claims:\n{claims}",
        "ussd_invalid": "Invalid choice. Please try again.",
    },
    "sw": {
        "verify_sms": (
            "MediTrust: {facility} imewasilisha dai la {currency} {amount} "
            "kwa {service} kwa jina lako. Je, ulipokea huduma hii? Piga "
            "{ussd_code} na uchague: 1. Ndiyo  2. Hapana  3. Sina uhakika. Kumb: {ref}"
        ),
        "receipt_sms": (
            "MediTrust: Malipo yako ya bima ya {currency} {amount} "
            "yamepokelewa na bima yako sasa inatumika. Risiti: {ref}. "
            "Thibitisha wakati wowote kupitia {ussd_code}."
        ),
        "confirmed_sms": (
            "MediTrust: Asante. Dai {ref} limethibitishwa. Maoni yako "
            "yanalinda mfuko wa afya."
        ),
        "rejected_sms": (
            "MediTrust: Asante. Dai {ref} limesimamishwa na kupelekwa kwa "
            "wachunguzi. Hakuna pesa itakayotoka mpaka lithibitishwe."
        ),
        "ussd_welcome": "Karibu MediTrust\n1. Thibitisha dai\n2. Angalia madai myangu\n3. Language: English",
        "ussd_no_pending": "Huna madai yanayosubiri uthibitisho.",
        "ussd_claim_prompt": (
            "{facility} imewasilisha dai la {currency} {amount} kwa "
            "{service}. Je, ulipokea huduma hii?\n1. Ndiyo\n2. Hapana\n3. Sina uhakika"
        ),
        "ussd_thanks_yes": "Asante. Dai limethibitishwa. Ushiriki wako unalinda mfuko.",
        "ussd_thanks_no": "Asante. Dai limefungwa na kupelekwa kwa wachunguzi.",
        "ussd_thanks_unsure": "Asante. Dai litakaguliwa na wataalamu.",
        "ussd_claims_list": "Madai yako ya hivi karibuni:\n{claims}",
        "ussd_invalid": "Chaguo si sahihi. Tafadhali jaribu tena.",
    },
}

def t(language: str, key: str, **kwargs: object) -> str:
    lang = language if language in TEMPLATES else "en"
    template = TEMPLATES[lang].get(key) or TEMPLATES["en"][key]
    return template.format(**kwargs) if kwargs else template
