import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app import create_app


TRACK = {"spotify_id": "A" * 22, "title": "Played track", "artists": "Test artist", "art": ""}
PASSWORD = "a local test password"


class RequestsTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "QOTT_SECRET_KEY": "q" * 32,
            "QOTT_DATABASE": str(Path(directory) / "qott.sqlite3"),
        }))
        self.enterContext(patch("app.Spotify.search", return_value=[TRACK]))
        self.app = create_app()
        self.dj = self.app.test_client()
        self.alice = self.app.test_client()
        self.bob = self.app.test_client()
        for client in (self.dj, self.alice, self.bob):
            client.environ_base["HTTP_ORIGIN"] = "http://127.0.0.1:8080"
        self.assertEqual(self.dj.post("/api/dj/register", json={
            "name": "Test DJ", "email": "dj@example.com", "password": PASSWORD,
        }).status_code, 201)
        self.set_id = self.dj.post("/api/dj/sets", json={"title": "Late set"}).json["id"]
        self.url = "/api/sets/" + self.set_id
        self.dj_url = "/api/dj/sets/" + self.set_id
        self.alice.get("/s/" + self.set_id)
        self.bob.get("/s/" + self.set_id)
        self.assertEqual(self.alice.get("/api/state?set=" + self.set_id).json["session"]["mode"], "open")

    def selection(self, guest):
        response = guest.get(self.url + "/search?q=test")
        return response.json["tracks"][0]["selection"]

    def test_vote_withdraw_and_cooldown(self):
        selection = self.selection(self.alice)
        response = self.alice.post(self.url + "/requests", json={"selection": selection})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.alice.post(self.url + "/requests", json={"selection": selection}).status_code, 429)
        request = self.bob.get("/api/state?set=" + self.set_id).json["requests"][0]
        self.assertEqual(request["own"], 0)
        endpoint = self.url + "/requests/" + str(request["id"])
        self.assertEqual(self.alice.post(endpoint + "/vote", json={"value": 1}).status_code, 403)
        self.assertEqual(self.bob.post(endpoint + "/withdraw", json={}).status_code, 403)
        for value in (1, -1, 0):
            self.assertEqual(self.bob.post(endpoint + "/vote", json={"value": value}).status_code, 200)
            row = self.bob.get("/api/state?set=" + self.set_id).json["requests"][0]
            self.assertEqual((row["up"], row["down"], row["my_vote"]), (int(value == 1), int(value == -1), value))
        self.assertEqual(self.alice.post(endpoint + "/withdraw", json={}).status_code, 200)
        self.assertEqual(self.alice.get("/api/state?set=" + self.set_id).json["requests"], [])
        self.assertEqual(self.alice.post(self.url + "/requests", json={"selection": selection}).status_code, 429)
        self.assertEqual(self.bob.post(self.url + "/requests", json={"selection": self.selection(self.bob)}).status_code, 201)

    def test_mode_guards_and_qr(self):
        selection = self.selection(self.alice)
        self.alice.post(self.url + "/requests", json={"selection": selection})
        request_id = self.alice.get("/api/state?set=" + self.set_id).json["requests"][0]["id"]
        endpoint = self.url + f"/requests/{request_id}"
        self.assertEqual(self.bob.get(self.dj_url + "/qr.png").status_code, 401)
        qr = self.dj.get(self.dj_url + "/qr.png")
        self.assertEqual(qr.mimetype, "image/png")
        self.assertTrue(qr.data.startswith(b"\x89PNG"))
        self.dj.post(self.dj_url + "/mode", json={"mode": "readonly"})
        self.assertEqual(len(self.alice.get("/api/state?set=" + self.set_id).json["requests"]), 1)
        self.assertEqual(self.bob.post(endpoint + "/vote", json={"value": 1}).status_code, 409)
        self.assertEqual(self.alice.post(endpoint + "/withdraw", json={}).status_code, 409)
        self.assertEqual(self.bob.get(self.url + "/search?q=test").status_code, 409)
        self.dj.post(self.dj_url + "/mode", json={"mode": "closed"})
        self.assertEqual(self.alice.get("/api/state?set=" + self.set_id).json["requests"], [])
        self.assertEqual(self.dj.post(self.dj_url + f"/requests/{request_id}", json={"status": "played"}).status_code, 200)
        self.assertEqual(self.dj.get("/api/dj/state").json["requests"][0]["status"], "played")

    def test_concurrent_duplicate_track_does_not_spend_second_cooldown(self):
        clients = [self.alice, self.bob]
        selections = [self.selection(client) for client in clients]

        def submit(index):
            return clients[index].post(self.url + "/requests", json={"selection": selections[index]}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, range(2)))
        self.assertCountEqual(results, [201, 409])
        rejected = clients[results.index(409)].get("/api/state?set=" + self.set_id).json
        self.assertEqual(rejected["next_at"], 0)
        self.assertEqual(len(rejected["requests"]), 1)

    def test_account_boundaries_and_new_sessions(self):
        response = self.bob.post("/api/dj/register", json={
            "name": "Other DJ", "email": "other@example.com", "password": PASSWORD,
        })
        self.assertEqual(response.status_code, 201)
        other_set = self.bob.post("/api/dj/sets", json={"title": "Another set"}).json["id"]
        self.assertEqual(self.bob.get("/api/dj/state?set=" + self.set_id).status_code, 404)
        self.assertEqual(self.bob.get(self.dj_url + "/qr.png").status_code, 404)
        self.assertEqual(self.bob.post(self.dj_url + "/mode", json={"mode": "closed"}).status_code, 404)
        self.assertEqual(self.bob.post(self.dj_url + "/requests/1", json={"status": "dismissed"}).status_code, 404)
        self.assertEqual(self.alice.get("/api/state?set=" + self.set_id).json["session"]["mode"], "open")

        self.assertEqual(self.dj.post("/api/dj/sets", json={"title": "Next set"}).status_code, 201)
        self.assertEqual(self.alice.get("/api/state?set=" + self.set_id).json["session"]["mode"], "readonly")
        self.assertEqual(self.alice.get("/api/state?set=" + other_set).json["session"]["mode"], "open")
        self.assertEqual(len(self.dj.get("/api/dj/state").json["sets"]), 2)

    def test_multiple_readonly_sets_keep_their_queues(self):
        selection = self.selection(self.alice)
        self.assertEqual(self.alice.post(self.url + "/requests", json={"selection": selection}).status_code, 201)
        second = self.dj.post("/api/dj/sets", json={"title": "Second set"}).json["id"]
        third = self.dj.post("/api/dj/sets", json={"title": "Third set"}).json["id"]
        state = self.dj.get("/api/dj/state").json
        self.assertEqual([item["mode"] for item in state["sets"]], ["open", "readonly", "readonly"])
        audience = self.alice.get("/api/state?set=" + self.set_id).json
        self.assertEqual(audience["session"]["mode"], "readonly")
        self.assertEqual(len(audience["requests"]), 1)

        self.assertEqual(self.dj.post(self.dj_url + "/mode", json={"mode": "open"}).status_code, 200)
        state = self.dj.get("/api/dj/state").json
        self.assertEqual(state["session"]["id"], self.set_id)
        self.assertEqual([item["mode"] for item in state["sets"]], ["readonly", "readonly", "open"])
        self.assertEqual(self.dj.post(f"/api/dj/sets/{second}/mode", json={"mode": "closed"}).status_code, 200)
        self.assertEqual(self.alice.get("/api/state?set=" + third).json["session"]["mode"], "readonly")

    def test_concurrent_session_creation_keeps_one_open(self):
        other_client = self.app.test_client()
        other_client.environ_base["HTTP_ORIGIN"] = "http://127.0.0.1:8080"
        self.assertEqual(other_client.post("/api/dj/login", json={
            "email": "dj@example.com", "password": PASSWORD,
        }).status_code, 200)
        clients = [self.dj, other_client]

        def create(index):
            return clients[index].post("/api/dj/sets", json={"title": f"Set {index}"}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(create, range(2))), [201, 201])
        sets = self.dj.get("/api/dj/state").json["sets"]
        self.assertCountEqual([item["mode"] for item in sets], ["open", "readonly", "readonly"])

    def test_homepage_introduces_the_service_and_qr_route_stays_available(self):
        client = self.app.test_client()
        home = client.get("/")
        self.assertIn(b'Sign in or create an account', home.data)
        self.assertIn(b'href="/dj"', home.data)
        self.assertNotIn(b'id="search-form"', home.data)
        self.assertIsNone(client.get_cookie("qott_guest"))
        portuguese = client.get("/?lang=pt")
        self.assertIn(b'Iniciar sess\xc3\xa3o ou criar conta', portuguese.data)
        self.assertIn(b'id="search-form"', client.get("/s/" + self.set_id).data)
