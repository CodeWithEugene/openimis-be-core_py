"""MediTrust configuration lookup.

The openIMIS assembly settings module does not define MediTrust settings,
so each knob resolves from Django settings first (tests use
override_settings) and falls back to the container environment — which is
how the Docker distribution injects configuration.
"""
import os

from django.conf import settings


def meditrust_setting(name: str, default: str = "") -> str:
    value = getattr(settings, name, None)
    if value in (None, ""):
        value = os.environ.get(name, default)
    return value
