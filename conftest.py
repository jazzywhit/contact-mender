"""Tests must never reach the real Contacts app, so any attempt fails the test."""
import subprocess

import pytest


@pytest.fixture(autouse=True)
def no_real_contacts_app(monkeypatch):
    real = subprocess.Popen

    class Guarded(real):
        def __init__(self, args, *rest, **kw):
            words = [args] if isinstance(args, str) else [str(a) for a in args]
            if words[0].endswith("open") or any("Application('Contacts')" in w for w in words):
                pytest.fail("A test tried to use the real Contacts app")
            super().__init__(args, *rest, **kw)
    monkeypatch.setattr(subprocess, "Popen", Guarded)

    def permission(ask):
        pytest.fail("A test asked macOS about the real Contacts app")
    monkeypatch.setattr("contact_mender_app.contacts_app.permission", permission)
