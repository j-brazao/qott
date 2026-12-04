import base64
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


TRACK_ID = re.compile(r"[a-zA-Z0-9]{22}")


class SpotifyError(Exception):
    def __init__(self, message, status=503, retry_after=0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class Spotify:
    def __init__(self):
        self.client_id = os.getenv("SPOTIFY_CLIENT_ID")
        self.client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
        self.market = os.getenv("SPOTIFY_MARKET", "PT")
        self.token = ""
        self.expires = 0
        self.blocked_until = 0
        self.cache = OrderedDict()
        self.token_lock = threading.Lock()
        self.cache_lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(4)

    def fetch(self, url, authorization, data=None):
        wait = math.ceil(self.blocked_until - time.monotonic())
        if wait > 0:
            raise SpotifyError("Spotify is temporarily limiting searches.", 429, wait)
        try:
            request = Request(url, data=data, headers={"Authorization": authorization})
            with urlopen(request, timeout=5) as response:
                return json.load(response)
        except HTTPError as error:
            with error:
                if error.code == 429:
                    retry = error.headers.get("Retry-After", "")
                    wait = max(1, int(retry)) if retry.isdecimal() else 60
                    self.blocked_until = max(self.blocked_until, time.monotonic() + wait)
                    raise SpotifyError("Spotify is temporarily limiting searches.", 429, wait) from error
                if error.code in (401, 403):
                    raise SpotifyError("Spotify denied catalog access. Ask the DJ to check the connection.") from error
                raise SpotifyError("Spotify search is temporarily unavailable.") from error
        except (URLError, OSError, ValueError) as error:
            raise SpotifyError("Spotify search is temporarily unavailable.") from error

    def access_token(self):
        with self.token_lock:
            if time.monotonic() < self.expires:
                return self.token
            if not self.client_id or not self.client_secret:
                raise SpotifyError("Spotify is awaiting configuration.")
            credentials = f"{self.client_id}:{self.client_secret}".encode()
            payload = self.fetch(
                "https://accounts.spotify.com/api/token",
                "Basic " + base64.b64encode(credentials).decode(),
                b"grant_type=client_credentials",
            )
            self.token = payload.get("access_token")
            if not self.token:
                raise SpotifyError("Spotify did not return a catalog token.")
            self.expires = time.monotonic() + max(1, payload.get("expires_in", 3600) - 30)
            return self.token

    def search(self, query):
        key = query.casefold()
        with self.cache_lock:
            cached = self.cache.get(key)
            if cached and time.monotonic() < cached[0]:
                self.cache.move_to_end(key)
                return cached[1]
        if not self.slots.acquire(blocking=False):
            raise SpotifyError("Search is busy. Please try again in a moment.", 429, 2)
        try:
            params = urlencode({"q": query, "type": "track", "limit": 10, "market": self.market})
            payload = self.fetch("https://api.spotify.com/v1/search?" + params, "Bearer " + self.access_token())
            results = []
            for item in payload.get("tracks", {}).get("items", []):
                if not item or not TRACK_ID.fullmatch(item.get("id", "")) or not item.get("name"):
                    continue
                album = item.get("album") or {}
                images = [image["url"] for image in album.get("images", [])
                          if image.get("url", "").startswith("https://i.scdn.co/")]
                results.append({
                    "spotify_id": item["id"],
                    "title": item["name"],
                    "artists": ", ".join(artist["name"] for artist in item.get("artists", []) if artist.get("name")),
                    "art": images[-1] if images else "",
                })
            with self.cache_lock:
                self.cache[key] = (time.monotonic() + 600, results)
                self.cache.move_to_end(key)
                while len(self.cache) > 256:
                    self.cache.popitem(last=False)
            return results
        finally:
            self.slots.release()
