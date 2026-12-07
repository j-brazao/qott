import os
import tempfile
import unittest
from pathlib import Path
from queue import Queue
from unittest.mock import patch

from app import KeyedBudget, create_app


PASSWORD = "a local test password"
EMAIL = "dj@example.com"


class AccountsTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "QOTT_SECRET_KEY": "q" * 32,
            "QOTT_DATABASE": str(Path(directory) / "qott.sqlite3"),
            "RESEND_API_KEY": "test-key",
            "QOTT_MAIL_FROM": "qott@example.com",
            "QOTT_CONTACT_TO": "contact@example.com",
        }))
        self.mail = Queue()
        self.enterContext(patch("app.Resend.send", side_effect=lambda *args, **kwargs: self.mail.put((args, kwargs))))
        self.app = create_app()
        self.dj = self.app.test_client()
        self.guest = self.app.test_client()
        self.dj.environ_base["HTTP_ORIGIN"] = "http://127.0.0.1:8080"
        self.guest.environ_base["HTTP_ORIGIN"] = "http://127.0.0.1:8080"
        registration = self.dj.post("/api/dj/register", json={"name": "DJ", "email": EMAIL.upper(), "password": PASSWORD})
        self.assertEqual(registration.status_code, 201)

    def test_reset_is_single_use_and_revokes_old_login(self):
        unknown = self.guest.post("/api/dj/forgot-password", json={"email": "someone@example.com"})
        known = self.guest.post("/api/dj/forgot-password", json={"email": EMAIL})
        self.assertEqual(known.json, unknown.json)
        (recipient, subject, body), _ = self.mail.get(timeout=2)
        self.assertEqual((recipient, subject), (EMAIL, "Reset your qott password"))
        token = body.split("/reset-password?lang=en#", 1)[1].splitlines()[0]
        payload = {"token": token, "password": "a different password"}
        self.assertEqual(self.guest.post("/api/dj/reset-password", json=payload).status_code, 200)
        self.assertEqual(self.guest.get("/api/dj/state").status_code, 200)
        self.assertEqual(self.guest.post("/api/dj/reset-password", json=payload).status_code, 400)
        self.assertEqual(self.dj.get("/api/dj/state").status_code, 401)
        self.assertEqual(self.dj.post("/api/dj/login", json={"email": EMAIL, "password": PASSWORD}).status_code, 401)
        self.assertEqual(self.dj.post("/api/dj/login", json={"email": EMAIL, "password": payload["password"]}).status_code, 200)

    def test_reset_can_recover_from_account_login_throttling(self):
        take = KeyedBudget.take

        def account_is_throttled(budget, key):
            return 120 if key == EMAIL else take(budget, key)

        with patch.object(KeyedBudget, "take", account_is_throttled):
            login = self.guest.post("/api/dj/login", json={"email": EMAIL, "password": PASSWORD})
            self.assertEqual(login.status_code, 429)
            self.assertIn("reset your password", login.json["error"])
            self.assertEqual(self.guest.post("/api/dj/forgot-password", json={"email": EMAIL}).status_code, 200)
            (_, _, body), _ = self.mail.get(timeout=2)
            token = body.split("/reset-password?lang=en#", 1)[1].splitlines()[0]
            reset = self.guest.post("/api/dj/reset-password", json={"token": token, "password": "newpass"})
            self.assertEqual(reset.status_code, 200)
            self.assertEqual(self.guest.get("/api/dj/state").status_code, 200)

    def test_contact_hides_recipient_and_uses_reply_to(self):
        self.assertNotIn(b"contact@example.com", self.guest.get("/contact").data)
        payload = {"name": "DJ", "message": "Hello!", "email": EMAIL}
        self.assertEqual(self.guest.post("/api/contact", json=payload).json, {"ok": True})
        args, kwargs = self.mail.get(timeout=2)
        self.assertEqual(args[0], "contact@example.com")
        self.assertIn("Hello!", args[2])
        self.assertEqual(kwargs["reply_to"], EMAIL)

    def test_six_character_password_and_portuguese_reset(self):
        registration = {"name": "DJ", "email": "new-dj@example.com", "password": "abcdef"}
        self.assertEqual(self.guest.post("/api/dj/register", json=registration).status_code, 201)
        self.assertEqual(self.guest.post("/api/dj/logout", json={}).status_code, 200)
        self.assertEqual(self.guest.post("/api/dj/login", json=registration).status_code, 200)
        self.assertEqual(self.guest.post("/api/dj/forgot-password?lang=pt", json={"email": registration["email"]}).status_code, 200)
        (_, subject, body), _ = self.mail.get(timeout=2)
        self.assertEqual(subject, "Redefine a tua palavra-passe do qott")
        token = body.split("/reset-password?lang=pt#", 1)[1].splitlines()[0]
        response = self.guest.post("/api/dj/reset-password?lang=pt", json={"token": token, "password": "12345"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"], "Escolhe uma palavra-passe entre 6 e 128 caracteres.")
        self.assertEqual(self.guest.post("/api/dj/reset-password", json={"token": token, "password": "123456"}).status_code, 200)

    def test_language_preference_is_suggested_and_persisted(self):
        portuguese = self.guest.get("/contact", headers={"Accept-Language": "pt-PT,en;q=0.8"})
        self.assertEqual(portuguese.headers["Content-Language"], "pt-PT")
        self.assertIn(b"Contactar o qott", portuguese.data)
        english = self.guest.get("/contact?lang=en", headers={"Accept-Language": "pt-PT"})
        self.assertIn(b"Contact qott", english.data)
        self.assertEqual(self.guest.get("/register", headers={"Accept-Language": "pt-PT"}).headers["Content-Language"], "en")
