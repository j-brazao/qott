import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as qott_app
from app import create_app


class SecurityHardeningTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "QOTT_SECRET_KEY": "q" * 32,
            "QOTT_ORIGIN": "https://qott.example.com",
            "QOTT_DATABASE": str(Path(directory) / "qott.sqlite3"),
            "QOTT_TRUSTED_PROXIES": "1",
        }))
        self.track_counter = 0

        def fake_search(_query):
            self.track_counter += 1
            return [{
                "spotify_id": f"{self.track_counter:022d}",
                "title": f"Track {self.track_counter}",
                "artists": "Artist",
                "art": "",
            }]

        self.enterContext(patch("app.Spotify.search", side_effect=fake_search))
        self.app = create_app()
        self.dj = self.app.test_client()
        self.dj.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        self.dj.environ_base["REMOTE_ADDR"] = "10.0.0.1"
        self.assertEqual(
            self.dj.post("/api/dj/register", json={"name": "DJ", "email": "dj@example.com", "password": "123456"}).status_code,
            201,
        )
        self.set_id = self.dj.post("/api/dj/sets", json={"title": "Private party"}).json["id"]

    def test_state_requires_explicit_set_id(self):
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/state").status_code, 404)
        self.assertEqual(anon.get(f"/api/state?set={self.set_id}").status_code, 200)

    def test_csrf_rejects_missing_or_wrong_origin_and_cross_site(self):
        client = self.app.test_client()
        # Missing Origin without Sec-Fetch-Site: same-origin -> 403
        self.assertEqual(client.post("/api/dj/logout", json={}).status_code, 403)
        # Wrong Origin -> 403
        self.assertEqual(
            client.post("/api/dj/logout", json={}, headers={"Origin": "https://evil.example"}).status_code,
            403,
        )
        # Cross-site Sec-Fetch-Site -> 403
        self.assertEqual(
            client.post(
                "/api/dj/logout",
                json={},
                headers={"Origin": "https://qott.example.com", "Sec-Fetch-Site": "cross-site"},
            ).status_code,
            403,
        )
        # Sec-Fetch-Site: same-origin without Origin -> allowed
        self.assertEqual(
            client.post("/api/dj/logout", json={}, headers={"Sec-Fetch-Site": "same-origin"}).status_code,
            200,
        )

    def test_logout_revokes_dj_session_server_side(self):
        # Copy the signed qott_dj cookie to a second client before logging out
        stolen = self.app.test_client()
        stolen.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        cookie = self.dj.get_cookie("qott_dj")
        self.assertIsNotNone(cookie)
        stolen.set_cookie("qott_dj", cookie.value)
        self.assertEqual(stolen.get("/api/dj/state").status_code, 200)

        # DJ logs out -> server increments auth_version -> stolen cookie immediately invalidated!
        self.assertEqual(self.dj.post("/api/dj/logout", json={}).status_code, 200)
        self.assertEqual(stolen.get("/api/dj/state").status_code, 401)

    def test_per_ip_rate_limit_isolates_attacker_from_legitimate_users(self):
        attacker = self.app.test_client()
        attacker.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        for _ in range(10):
            resp = attacker.post(
                "/api/dj/login",
                json={"email": "nobody@example.com", "password": "wrongpassword"},
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            self.assertEqual(resp.status_code, 401)
        # 11th attempt from attacker IP is throttled
        blocked = attacker.post(
            "/api/dj/login",
            json={"email": "nobody@example.com", "password": "wrongpassword"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        self.assertEqual(blocked.status_code, 429)

        # Legitimate DJ from a different IP can still log in cleanly!
        legit = self.app.test_client()
        legit.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        ok = legit.post(
            "/api/dj/login",
            json={"email": "dj@example.com", "password": "123456"},
            headers={"X-Forwarded-For": "198.51.100.25"},
        )
        self.assertEqual(ok.status_code, 200)

    def test_cookie_clearing_guest_is_throttled_by_ip_and_queue_cap(self):
        # Even if a guest clears cookies every time, per-IP request cap (6 per cooldown) blocks flooding
        for idx in range(6):
            fresh = self.app.test_client()
            fresh.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
            sel = fresh.get(
                f"/api/sets/{self.set_id}/search?q=song{idx}",
                headers={"X-Forwarded-For": "203.0.113.77"},
            ).json["tracks"][0]["selection"]
            resp = fresh.post(
                f"/api/sets/{self.set_id}/requests",
                json={"selection": sel},
                headers={"X-Forwarded-For": "203.0.113.77"},
            )
            self.assertEqual(resp.status_code, 201)

        flooder = self.app.test_client()
        flooder.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        sel = flooder.get(
            f"/api/sets/{self.set_id}/search?q=flood",
            headers={"X-Forwarded-For": "203.0.113.77"},
        ).json["tracks"][0]["selection"]
        throttled = flooder.post(
            f"/api/sets/{self.set_id}/requests",
            json={"selection": sel},
            headers={"X-Forwarded-For": "203.0.113.77"},
        )
        self.assertEqual(throttled.status_code, 429)

        # Queue cap enforcement (patch MAX_QUEUED_REQUESTS to 6 so next request from another IP hits 409)
        with patch.object(qott_app, "MAX_QUEUED_REQUESTS", 6):
            other = self.app.test_client()
            other.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
            sel2 = other.get(
                f"/api/sets/{self.set_id}/search?q=extra",
                headers={"X-Forwarded-For": "198.51.100.88"},
            ).json["tracks"][0]["selection"]
            full = other.post(
                f"/api/sets/{self.set_id}/requests",
                json={"selection": sel2},
                headers={"X-Forwarded-For": "198.51.100.88"},
            )
            self.assertEqual(full.status_code, 409)

    def test_security_headers_include_permissions_policy_and_hsts_on_https(self):
        resp = self.app.test_client().get("/")
        self.assertEqual(resp.headers.get("Permissions-Policy"), "geolocation=(), microphone=(), camera=()")
        self.assertEqual(
            resp.headers.get("Strict-Transport-Security"),
            "max-age=31536000; includeSubDomains",
        )


if __name__ == "__main__":
    unittest.main()
