# qott

Quando O Telefone Toca brings the radio request line to a DJ set. Guests scan the set’s QR code, search Spotify, and send a track to the booth.

[Live site](https://qott.brazao.pt/)

## Running a set

1. Register with your name and email at `/register`, or sign in at `/dj`. Create a named set and download its QR code.
2. The new set accepts requests immediately. Guests can request one track every ten minutes per browser and per set. They can remove their own pending request or change their thumbs-up or thumbs-down vote on someone else’s.
3. Use **Mark played**, **Dismiss**, or **Restore to queue** to manage tracks. Requests are ordered by net votes, then arrival time. A track already in the queue can receive votes.
4. Choose **Open read-only** to show the queue while pausing guest actions. Choose **Closed** to hide it. Each DJ can have one set accepting requests and multiple sets in read-only mode. Opening another set switches the one currently accepting requests to read-only and keeps its QR code and queue accessible.

The language selector supports Portuguese and English and remembers your choice. Spotify suggestions appear as you type once you reach three characters.

Passwords require at least six characters. Use **Forgot your password?** for a one-time email link that expires after 30 minutes. Resetting the password signs you in on the current browser and ends your previous DJ sessions. **Sign out** ends only the current sign-in. The contact form forwards messages privately through Resend.

Guest IDs are derived from a signed random browser cookie. Guests on the same connection get separate IDs. Switching browsers or clearing cookies starts a new identity. Guests can search without signing in to Spotify.

## Local setup

Use Python 3.11 or later. Set the following variables in an ignored `.env` file, then export them to the local process.

| Variable | Value |
| --- | --- |
| `QOTT_SECRET_KEY` | Persistent random string of at least 32 characters |
| `QOTT_ORIGIN` | `http://127.0.0.1:8080` locally. Set the exact public HTTPS origin in production. |
| `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | Spotify catalog credentials, using the same API and client credentials flow as DJourney |
| `SPOTIFY_MARKET` | Spotify market, defaults to `PT` |
| `QOTT_DATABASE` | SQLite path, defaults to `data/qott.sqlite3` locally and `/data/qott.sqlite3` in Docker |
| `RESEND_API_KEY` | Resend sending key for password reset and contact |
| `QOTT_MAIL_FROM` | Sender address on a verified Resend domain |
| `QOTT_CONTACT_TO` | Contact form recipient. Defaults to the sender address. |
| `QOTT_TRUSTED_PROXIES` | Number of trusted reverse proxies that set `X-Forwarded-For`. Defaults to `0`. |
| `QOTT_SEARCHES_PER_MINUTE` | Spotify searches per minute across the app. Defaults to `90`. |
| `QOTT_SEARCHES_PER_IP_MINUTE` | Spotify searches per minute from one IP. Defaults to `60`. |
| `QOTT_REQUESTS_PER_IP_COOLDOWN` | New requests per session from one IP in ten minutes. Defaults to `60`. |
| `QOTT_VOTES_PER_IP_MINUTE` | Votes per session from one IP in one minute. Defaults to `300`. |

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
set -a
. ./.env
set +a
.venv/bin/python app.py
```

Run the request tests with `.venv/bin/python -m unittest discover -s tests -v`.

## Container

`compose.yaml` uses an external Docker network. Set `QOTT_INGRESS_NETWORK` to the network shared with your reverse proxy and `QOTT_ENV_FILE` to a protected runtime environment file. On the host, create the `data` bind mount with write access for UID 10001, then run `docker compose up -d --build --wait qott`. Configure the proxy to route the public origin to `qott:8080` and verify `/api/health`.

When Caddy is the only proxy in front of qott and clients cannot reach qott directly, set `QOTT_TRUSTED_PROXIES=1` in the runtime environment. Keep the default for direct deployments. Venue Wi-Fi often shares one public IP. Tune the shared ceilings for expected attendance and keep the global search quota above the per-IP quota if you want capacity for other venues.

Keep the environment file and database across releases. Use SQLite’s online backup API to take a consistent database snapshot. Restoring the signing key with the database preserves existing guest IDs.

## License

qott is licensed under the [GNU General Public License, version 3](LICENSE).

The [GitHub mark](https://brand.github.com/foundations/logo) is a GitHub trademark and identifies the link to the project repository.
