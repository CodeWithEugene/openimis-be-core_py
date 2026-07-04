import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

ICD10_INDEX: dict[str, tuple[str, str]] = {
    "malaria": ("B54.9", "Unspecified malaria"),
    "persistent malaria": ("B54.9", "Unspecified malaria"),
    "cerebral malaria": ("B50.0", "Plasmodium falciparum malaria with cerebral complications"),
    "typhoid": ("A01.0", "Typhoid fever"),
    "typhoid fever": ("A01.0", "Typhoid fever"),
    "diarrhea": ("A09", "Infectious gastroenteritis and colitis, unspecified"),
    "acute diarrhea": ("A09", "Infectious gastroenteritis and colitis, unspecified"),
    "cholera": ("A00.9", "Cholera, unspecified"),
    "tuberculosis": ("A15.0", "Tuberculosis of lung"),
    "pulmonary tb": ("A15.0", "Tuberculosis of lung"),
    "hiv": ("B20", "Human immunodeficiency virus disease"),
    "hiv/aids": ("B20", "Human immunodeficiency virus disease"),
    "aids": ("B20", "Human immunodeficiency virus disease"),
    "pneumonia": ("J18.9", "Pneumonia, unspecified organism"),
    "bronchial asthma": ("J45.9", "Asthma, unspecified"),
    "asthma": ("J45.9", "Asthma, unspecified"),
    "hypertension": ("I10", "Essential (primary) hypertension"),
    "high blood pressure": ("I10", "Essential (primary) hypertension"),
    "diabetes": ("E14.9", "Unspecified diabetes mellitus"),
    "diabetes mellitus": ("E14.9", "Unspecified diabetes mellitus"),
    "upper respiratory infection": ("J06.9", "Acute upper respiratory infection, unspecified"),
    "uri": ("J06.9", "Acute upper respiratory infection, unspecified"),
    "urinary tract infection": ("N39.0", "Urinary tract infection, site not specified"),
    "uti": ("N39.0", "Urinary tract infection, site not specified"),
    "anemia": ("D64.9", "Anemia, unspecified"),
    "severe anemia": ("D64.9", "Anemia, unspecified"),
    "malnutrition": ("E46", "Unspecified protein-energy malnutrition"),
    "severe acute malnutrition": ("E46", "Unspecified protein-energy malnutrition"),
    "sam": ("E46", "Unspecified protein-energy malnutrition"),
    "fracture": ("T14.2", "Fracture of unspecified body region"),
    "wound": ("T14.1", "Open wound of unspecified body region"),
    "burn": ("T30.0", "Burn of unspecified body region, unspecified degree"),
    "pregnancy": ("Z33", "Pregnant state, incidental"),
    "antenatal care": ("Z34.9", "Supervision of unspecified normal pregnancy"),
    "anc": ("Z34.9", "Supervision of unspecified normal pregnancy"),
    "immunization": ("Z23", "Encounter for immunization"),
    "vaccination": ("Z23", "Encounter for immunization"),
    "dysentery": ("A06.0", "Acute amebic dysentery"),
    "measles": ("B05.9", "Measles without complication"),
    "chickenpox": ("B01.9", "Varicella without complication"),
    "varicella": ("B01.9", "Varicella without complication"),
    "meningitis": ("G03.9", "Meningitis, unspecified"),
    "hepatitis": ("B19.9", "Unspecified viral hepatitis"),
    "yellow fever": ("A95.9", "Yellow fever, unspecified"),
    "dengue": ("A97", "Dengue"),
    "dengue fever": ("A97", "Dengue"),
    "ebola": ("A98.4", "Ebola virus disease"),
    "covid": ("U07.1", "COVID-19, virus identified"),
    "covid-19": ("U07.1", "COVID-19, virus identified"),
    "coronavirus": ("U07.1", "COVID-19, virus identified"),
}

@dataclass
class ICD10Mapping:
    original_text: str
    icd10_code: str
    description: str
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_text": self.original_text,
            "icd10_code": self.icd10_code,
            "description": self.description,
            "confidence": self.confidence,
        }

class ICD10Mapper:
    def __init__(self) -> None:
        self.index = ICD10_INDEX
        self.min_confidence = 0.5

        health_keywords = [
            "diagnosis", "impression", "assessment", "findings",
            "complaint", "condition", "illness",
        ]
        self.context_pattern = re.compile(
            r"\b(" + "|".join(health_keywords) + r")\s*[:;.-]\s*(.+)",
            re.IGNORECASE,
        )

    def map_clinical_text(self, text: str) -> list[ICD10Mapping]:
        text_lower = text.lower().strip()

        results: list[ICD10Mapping] = []
        seen_codes: set[str] = set()

        for phrase, (code, desc) in self.index.items():
            if phrase in text_lower:
                if code not in seen_codes:
                    results.append(
                        ICD10Mapping(
                            original_text=phrase,
                            icd10_code=code,
                            description=desc,
                            confidence=0.85,
                        )
                    )
                    seen_codes.add(code)

        matches = self.context_pattern.findall(text)
        for _, matched_text in matches:
            matched_lower = matched_text.strip().lower()
            for phrase, (code, desc) in self.index.items():
                if phrase in matched_lower and code not in seen_codes:
                    results.append(
                        ICD10Mapping(
                            original_text=phrase,
                            icd10_code=code,
                            description=desc,
                            confidence=0.75,
                        )
                    )
                    seen_codes.add(code)

        # Fuzzy matching for partial keyword matches
        words = set(re.findall(r"\b[a-z]{3,}\b", text_lower))
        for word in words:
            for phrase, (code, desc) in self.index.items():
                if code not in seen_codes and word in phrase:
                    results.append(
                        ICD10Mapping(
                            original_text=word,
                            icd10_code=code,
                            description=desc,
                            confidence=0.5,
                        )
                    )
                    seen_codes.add(code)

        logger.info(
            "ICD-10 mapping: %d codes found from %d-entry index",
            len(results),
            len(self.index),
        )

        return results
