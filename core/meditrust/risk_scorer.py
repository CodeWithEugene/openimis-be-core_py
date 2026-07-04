import json
import logging
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from django.conf import settings

logger = logging.getLogger(__name__)

MODEL_VERSION = "imaraclaim-gb-1.0"
FEATURE_NAMES = [
    "cost_ratio",          # claim amount / patient historical average
    "log_amount",          # log1p of claim amount
    "has_duplicate_dates", # same service date billed twice
    "num_service_dates",
    "num_diagnosis_codes",
]

_model_cache: Any | None = None

def _artifact_dir() -> Path:
    ml_dir = getattr(settings, "ML_MODEL_DIR", None)
    if not ml_dir:
        # Default next to this module so artifacts persist via the mounted volume
        ml_dir = Path(__file__).resolve().parent / "ml_artifacts"
    path = Path(ml_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path

def generate_synthetic_dataset(
    n_samples: int = 1000, seed: int = 42
) -> tuple[Any, Any]:
    """Generate synthetic claims dataset for training the ML classifier."""
    import numpy as np
    rng = np.random.default_rng(seed)
    n_fraud = int(n_samples * 0.18)
    n_legit = n_samples - n_fraud

    legit_ratio = rng.lognormal(mean=0.0, sigma=0.35, size=n_legit)
    legit_amount = rng.lognormal(mean=8.2, sigma=0.8, size=n_legit)
    legit_dup = (rng.random(n_legit) < 0.02).astype(float)
    legit_dates = rng.integers(1, 5, size=n_legit).astype(float)
    legit_dx = rng.integers(1, 4, size=n_legit).astype(float)

    fraud_ratio = rng.lognormal(mean=1.1, sigma=0.6, size=n_fraud)
    fraud_amount = rng.lognormal(mean=9.3, sigma=0.9, size=n_fraud)
    fraud_dup = (rng.random(n_fraud) < 0.45).astype(float)
    fraud_dates = rng.integers(2, 9, size=n_fraud).astype(float)
    fraud_dx = rng.integers(1, 7, size=n_fraud).astype(float)

    X = np.vstack(
        [
            np.column_stack(
                [legit_ratio, np.log1p(legit_amount), legit_dup, legit_dates, legit_dx]
            ),
            np.column_stack(
                [fraud_ratio, np.log1p(fraud_amount), fraud_dup, fraud_dates, fraud_dx]
            ),
        ]
    )
    y = np.concatenate([np.zeros(n_legit), np.ones(n_fraud)])

    shuffle = rng.permutation(n_samples)
    return X[shuffle], y[shuffle]

def train_model(seed: int = 42) -> dict[str, Any]:
    """Train, evaluate, and persist the model + metrics + model card."""
    try:
        import joblib
        import numpy as np
        from sklearn.ensemble import GradientBoostingClassifier
        from sklearn.metrics import confusion_matrix, f1_score, precision_score, recall_score
        from sklearn.model_selection import train_test_split
    except ImportError:
        logger.warning("ML libraries not available for training.")
        return {"status": "ML libraries missing"}

    X, y = generate_synthetic_dataset(seed=seed)
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.25, random_state=seed, stratify=y
    )

    model = GradientBoostingClassifier(random_state=seed)
    model.fit(X_train, y_train)

    y_pred = model.predict(X_test)
    metrics = {
        "model_version": MODEL_VERSION,
        "precision": round(float(precision_score(y_test, y_pred)), 4),
        "recall": round(float(recall_score(y_test, y_pred)), 4),
        "f1": round(float(f1_score(y_test, y_pred)), 4),
        "confusion_matrix": confusion_matrix(y_test, y_pred).tolist(),
        "training_samples": int(len(X_train)),
        "test_samples": int(len(X_test)),
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "feature_names": FEATURE_NAMES,
    }

    artifact_dir = _artifact_dir()
    joblib.dump(model, artifact_dir / "model.joblib")
    (artifact_dir / "metrics.json").write_text(json.dumps(metrics, indent=2))
    (artifact_dir / "model_card.json").write_text(
        json.dumps(build_model_card(metrics), indent=2)
    )

    global _model_cache
    _model_cache = model
    logger.info("Risk model trained successfully: %s", metrics)
    return metrics

def _load_model() -> Any:
    global _model_cache
    if _model_cache is not None:
        return _model_cache

    try:
        import joblib
    except ImportError:
        return None

    model_path = _artifact_dir() / "model.joblib"
    if not model_path.exists():
        logger.info("No model artifact found - training now")
        train_model()
    elif _model_cache is None:
        try:
            _model_cache = joblib.load(model_path)
        except Exception as e:
            # Artifact pickled under a different scikit-learn build -
            # retrain from scratch rather than crash the scoring pipeline
            logger.warning("Model artifact unreadable (%s) - retraining", e)
            train_model()
    return _model_cache

def extract_features(
    claim_amount: float,
    historical_avg_cost: float | None,
    service_dates: list[str],
    diagnosis_codes: list[str] | None,
) -> list[float]:
    ratio = (
        claim_amount / historical_avg_cost
        if historical_avg_cost and historical_avg_cost > 0
        else 1.0
    )
    has_duplicates = float(len(service_dates) != len(set(service_dates)))
    return [
        ratio,
        math.log1p(max(claim_amount, 0.0)),
        has_duplicates,
        float(len(service_dates)),
        float(len(diagnosis_codes or [])),
    ]

def predict_fraud_probability(features: list[float]) -> dict[str, Any]:
    model = _load_model()
    if model is None:
        # Fallback to rule-based risk prediction if ML is not loaded
        ratio, log_amt, has_dups, num_dates, num_dx = features
        probability = 0.1 # Base probability
        
        if ratio > 2.0:
            probability += 0.35
        elif ratio > 1.5:
            probability += 0.2
            
        if has_dups > 0.5:
            probability += 0.4
            
        if num_dates > 5:
            probability += 0.15
            
        if num_dx > 4:
            probability += 0.1
            
        probability = min(probability, 0.99)
        return {
            "probability": round(probability, 4),
            "prediction": "fraud" if probability >= 0.5 else "legitimate",
            "model_version": "fallback-rules-1.0",
        }

    try:
        import numpy as np
        probability = float(model.predict_proba(np.array([features]))[0][1])
        return {
            "probability": round(probability, 4),
            "prediction": "fraud" if probability >= 0.5 else "legitimate",
            "model_version": MODEL_VERSION,
        }
    except Exception as e:
        logger.error("ML model prediction failed: %s", e)
        # Final safety fallback
        return {
            "probability": 0.5,
            "prediction": "fraud",
            "model_version": "error-fallback",
        }

def load_metrics() -> dict[str, Any]:
    metrics_path = _artifact_dir() / "metrics.json"
    if not metrics_path.exists():
        return train_model()
    try:
        return json.loads(metrics_path.read_text())
    except Exception:
        return {"status": "error loading metrics"}

def load_model_card() -> dict[str, Any]:
    card_path = _artifact_dir() / "model_card.json"
    if not card_path.exists():
        train_model()
    try:
        return json.loads(card_path.read_text())
    except Exception:
        return {"status": "error loading model card"}

def build_model_card(metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_name": "ImaraClaim Fraud Screening Model",
        "model_version": MODEL_VERSION,
        "model_type": "GradientBoostingClassifier (scikit-learn)",
        "purpose": (
            "Pre-adjudication screening of health insurance claims to flag "
            "likely fraud for human review."
        ),
        "features": FEATURE_NAMES,
        "metrics": metrics,
        "explainability": (
            "Every score is returned with the exact rule-based reasons that "
            "contributed (cost deviation %, duplicate dates) plus the ML probability."
        ),
        "license": "GNU AGPL v3 (consistent with openIMIS)",
    }
