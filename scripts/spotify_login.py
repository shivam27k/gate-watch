"""One-time Spotify login for the alarm. Run it on a computer with a browser:

    python scripts/spotify_login.py <client id> <client secret> [output file]

It opens Spotify's consent page; after you press Agree it writes the three SPOTIFY_* lines for the
server's .env to the output file (default: spotify.env). Your Spotify password never passes through
this script. The app's Redirect URI in the Spotify dashboard must be http://127.0.0.1:8888/callback"""
import base64
import http.server
import json
import secrets
import sys
import urllib.parse
import urllib.request
import webbrowser

REDIRECT = "http://127.0.0.1:8888/callback"
SCOPES = "user-read-playback-state user-modify-playback-state"


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    cid, secret = sys.argv[1], sys.argv[2]
    out = sys.argv[3] if len(sys.argv) > 3 else "spotify.env"
    state = secrets.token_urlsafe(16)
    url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode(
        {"client_id": cid, "response_type": "code", "redirect_uri": REDIRECT, "scope": SCOPES, "state": state})
    got = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            ok = q.get("state", [""])[0] == state and "code" in q
            if ok:
                got["code"] = q["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(("Done. You can close this tab." if ok else
                              "Login failed or was cancelled: " + q.get("error", ["unknown"])[0]).encode())

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 8888), Handler)
    print("Opening Spotify in your browser. If it doesn't open, visit:\n" + url, flush=True)
    webbrowser.open(url)
    while "code" not in got:
        server.handle_request()
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    req = urllib.request.Request("https://accounts.spotify.com/api/token", headers={"Authorization": f"Basic {basic}"},
                                 data=urllib.parse.urlencode({"grant_type": "authorization_code", "code": got["code"],
                                                              "redirect_uri": REDIRECT}).encode())
    tok = json.load(urllib.request.urlopen(req, timeout=20))
    with open(out, "w") as f:
        f.write(f"SPOTIFY_CLIENT_ID={cid}\nSPOTIFY_CLIENT_SECRET={secret}\nSPOTIFY_REFRESH_TOKEN={tok['refresh_token']}\n")
    print(f"Saved to {out}. Copy those three lines into the server's .env (never into git).")


if __name__ == "__main__":
    main()
