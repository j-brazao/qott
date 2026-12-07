import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import request
from itsdangerous import URLSafeTimedSerializer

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
            "QOTT_SEARCHES_PER_MINUTE": "90",
            "QOTT_SEARCHES_PER_IP_MINUTE": "60",
            "QOTT_REQUESTS_PER_IP_COOLDOWN": "60",
            "QOTT_VOTES_PER_IP_MINUTE": "300",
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
        other_device = self.app.test_client()
        other_device.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        self.assertEqual(other_device.post(
            "/api/dj/login", json={"email": "dj@example.com", "password": "123456"}
        ).status_code, 200)

        stolen = self.app.test_client()
        stolen.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        cookie = self.dj.get_cookie("qott_dj")
        self.assertIsNotNone(cookie)
        stolen.set_cookie("qott_dj", cookie.value)
        self.assertEqual(stolen.get("/api/dj/state").status_code, 200)

        self.assertEqual(self.dj.post("/api/dj/logout", json={}).status_code, 200)
        self.assertEqual(stolen.get("/api/dj/state").status_code, 401)
        self.assertEqual(other_device.get("/api/dj/state").status_code, 200)

    def test_existing_dj_cookie_works_until_signed_out(self):
        signer = URLSafeTimedSerializer(os.environ["QOTT_SECRET_KEY"], salt="dj-account")
        previous_cookie = signer.dumps([1, 0])
        client = self.app.test_client()
        client.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        client.set_cookie("qott_dj", previous_cookie)
        self.assertEqual(client.get("/api/dj/state").status_code, 200)
        self.assertEqual(client.post("/api/dj/logout", json={}).status_code, 200)
        client.set_cookie("qott_dj", previous_cookie)
        self.assertEqual(client.get("/api/dj/state").status_code, 401)

    def test_proxy_trust_is_opt_in_and_only_uses_forwarded_ip(self):
        proxied = create_app()
        with patch.dict(os.environ):
            del os.environ["QOTT_TRUSTED_PROXIES"]
            direct = create_app()

        def client_address():
            return {"address": request.remote_addr, "host": request.host, "scheme": request.scheme}

        headers = {"X-Forwarded-For": "203.0.113.10", "X-Forwarded-Host": "proxy.example.com",
                   "X-Forwarded-Proto": "https"}
        for app, address in ((direct, "127.0.0.1"), (proxied, "203.0.113.10")):
            app.add_url_rule("/test-client-address", view_func=client_address)
            self.assertEqual(app.test_client().get("/test-client-address", headers=headers).json, {
                "address": address, "host": "localhost", "scheme": "http",
            })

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

    def test_configured_connection_ceiling_and_queue_cap(self):
        with patch.dict(os.environ, {"QOTT_REQUESTS_PER_IP_COOLDOWN": "6"}):
            self.app = create_app()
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

    def test_shared_venue_wifi_can_search_request_and_vote(self):
        origin = "https://qott.example.com"
        endpoint = f"/api/sets/{self.set_id}"
        guests = [self.app.test_client() for _ in range(24)]
        for index, guest in enumerate(guests):
            guest.environ_base.update(HTTP_ORIGIN=origin, HTTP_X_FORWARDED_FOR="203.0.113.77")
            for query in (f"song {index}", f"song {index} artist"):
                search = guest.get(endpoint + "/search", query_string={"q": query})
                self.assertEqual(search.status_code, 200)
            track = search.json["tracks"][0]
            self.assertEqual(guest.post(endpoint + "/requests", json={"selection": track["selection"]}).status_code, 201)
        queued = guests[0].get("/api/state", query_string={"set": self.set_id}).json["requests"]
        queued_ids = [item["id"] for item in queued]
        self.assertEqual(len(queued_ids), len(guests))
        for index, guest in enumerate(guests):
            for offset in (1, 2):
                request_id = queued_ids[(index + offset) % len(guests)]
                vote = guest.post(f"{endpoint}/requests/{request_id}/vote", json={"value": 1})
                self.assertEqual(vote.status_code, 200)

    def test_vote_budgets_are_used_only_for_known_open_requests(self):
        guest = self.app.test_client()
        guest.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        with patch.object(qott_app.KeyedBudget, "take") as take:
            for set_id in ("unknown-set", self.set_id):
                response = guest.post(f"/api/sets/{set_id}/requests/1/vote", json={"value": 1})
                self.assertEqual(response.status_code, 404)
            take.assert_not_called()

    def test_reset_password_has_independent_per_ip_throttle(self):
        attacker = self.app.test_client()
        attacker.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        for _ in range(10):
            resp = attacker.post(
                "/api/dj/reset-password",
                json={"token": "x" * 43, "password": "newpassword"},
                headers={"X-Forwarded-For": "203.0.113.55"},
            )
            self.assertEqual(resp.status_code, 400)
        blocked = attacker.post(
            "/api/dj/reset-password",
            json={"token": "x" * 43, "password": "newpassword"},
            headers={"X-Forwarded-For": "203.0.113.55"},
        )
        self.assertEqual(blocked.status_code, 429)

        # Different IP is unaffected (and forgot-password throttle is separate)
        other = self.app.test_client()
        other.environ_base["HTTP_ORIGIN"] = "https://qott.example.com"
        resp_other = other.post(
            "/api/dj/reset-password",
            json={"token": "x" * 43, "password": "newpassword"},
            headers={"X-Forwarded-For": "198.51.100.55"},
        )
        self.assertEqual(resp_other.status_code, 400)

    def test_security_headers_include_permissions_policy_and_hsts_on_https(self):
        resp = self.app.test_client().get("/")
        self.assertEqual(resp.headers.get("Permissions-Policy"), "geolocation=(), microphone=(), camera=()")
        self.assertEqual(
            resp.headers.get("Strict-Transport-Security"),
            "max-age=31536000; includeSubDomains",
        )


if __name__ == "__main__":
    unittest.main()
