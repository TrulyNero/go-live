"""Posts to Instagram Stories and X once each time a Twitch stream starts.

All keys come from GitHub Secrets. Never type a key into this file.
"""
import base64, hashlib, json, os, sys, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from cryptography.fernet import Fernet, InvalidToken

# ---------- Things you can edit ----------
TWITCH_NAME = "trulynero"
# {date} is filled in for you, and you can add {game} too. X charges about 20 cents for a post
# with a link and 1.5 cents without. To go back to the cheaper one, replace
# https://twitch.tv/trulynero below with: Link in bio
# The date and time stay in so X doesn't reject the post as a duplicate of an old one.
X_TEXT = "I'm LIVE right now! 🔴 https://twitch.tv/trulynero ({date})"
TIMEZONE = "America/Toronto"
COOLDOWN_HOURS = 3    # a dropped and restarted stream won't be announced twice
MAX_LATE_HOURS = 2    # don't announce a stream that started longer ago than this
# -----------------------------------------

STATE_FILE = "state.json"
MAX_TRIES = 3


class ApiError(Exception):
    """maybe_posted: we can't tell whether the post went out, so don't retry."""
    def __init__(self, message, maybe_posted=False):
        super().__init__(message)
        self.maybe_posted = maybe_posted


def call(name, method, url, **kw):
    """HTTP call whose errors never include the URL, since logs are public."""
    try:
        r = requests.request(method, url, timeout=30, **kw)
    except requests.RequestException as e:
        raise ApiError(f"{name}: network problem ({type(e).__name__})", True) from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.ok:
        return body
    err = body.get("error") if isinstance(body, dict) else None
    msg = (err.get("message") if isinstance(err, dict) else None) or \
          (body.get("error_description") or body.get("detail") or body.get("message") or body.get("title") or "no details"
           if isinstance(body, dict) else "no details")
    raise ApiError(f"{name}: error {r.status_code}: {msg}", r.status_code >= 500)


def secret(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ApiError(f"The GitHub secret {name} is missing or empty")
    return value


# ---------- Saved tokens ----------
# Renewed tokens are stored encrypted in state.json. Only the matching GitHub
# Secret unlocks them, and pasting a new secret starts fresh from that one.
def locker(name):
    key = hashlib.sha256(secret(name).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def load_token(state, name, prefix):
    saved = state.get(f"{prefix}_token_encrypted")
    if saved:
        try:
            return locker(name).decrypt(saved.encode()).decode()
        except InvalidToken:
            state.pop(f"{prefix}_token_encrypted")
            state.pop(f"{prefix}_renewed_at", None)
    return secret(name)


def save_token(state, name, prefix, token):
    state[f"{prefix}_token_encrypted"] = locker(name).encrypt(token.encode()).decode()
    state[f"{prefix}_renewed_at"] = time.time()


# ---------- Twitch ----------
def get_stream():
    cid = secret("TWITCH_CLIENT_ID")
    token = call("Twitch sign-in", "POST", "https://id.twitch.tv/oauth2/token", data={
        "client_id": cid, "client_secret": secret("TWITCH_CLIENT_SECRET"),
        "grant_type": "client_credentials"})["access_token"]
    data = call("Twitch", "GET", "https://api.twitch.tv/helix/streams",
                params={"user_login": TWITCH_NAME},
                headers={"Client-Id": cid, "Authorization": f"Bearer {token}"})["data"]
    return data[0] if data else None


# ---------- Instagram ----------
def old_style(token):
    """Tokens from the older "Instagram login" setup start with IG."""
    return token.startswith("IG")


def ig_host(token):
    return "https://graph.instagram.com" if old_style(token) else "https://graph.facebook.com/v26.0"


def ig_token(state):
    return load_token(state, "IG_TOKEN", "ig")


def renew_ig_token(state):
    """Older-style tokens last 60 days, so renew weekly. Unified ones can't renew this way."""
    token = ig_token(state)
    if not old_style(token):
        return
    last = state.get("ig_renewed_at")
    if last is None:
        state["ig_renewed_at"] = time.time()
        return
    if time.time() - last < 7 * 86400:
        return
    new = call("Instagram token renewal", "GET", f"{ig_host(token)}/refresh_access_token",
               params={"grant_type": "ig_refresh_token", "access_token": token})
    save_token(state, "IG_TOKEN", "ig", new["access_token"])
    print("Instagram token renewed")


def ig_account(token):
    """Returns (account id, username)."""
    auth = {"Authorization": f"Bearer {token}"}
    if old_style(token):
        me = call("Instagram account", "GET", f"{ig_host(token)}/me", headers=auth,
                  params={"fields": "user_id,username"})
        return me["user_id"], me["username"]
    found = call("Instagram account", "GET", f"{ig_host(token)}/me/assigned_instagram_accounts",
                 headers=auth, params={"fields": "id,username"}).get("data", [])
    if len(found) != 1:
        raise ApiError(f"Instagram: this token covers {len(found)} accounts, but it should be exactly 1")
    return found[0]["id"], found[0].get("username", found[0]["id"])


def post_instagram(state):
    token = ig_token(state)
    auth = {"Authorization": f"Bearer {token}"}
    image = (f"https://raw.githubusercontent.com/{os.environ['GITHUB_REPOSITORY']}/"
             f"{os.environ['GITHUB_REF_NAME']}/story.jpg")
    try:
        user = ig_account(token)[0]
        box = call("Instagram upload", "POST", f"{ig_host(token)}/{user}/media", headers=auth,
                   data={"media_type": "STORIES", "image_url": image})["id"]
        for _ in range(20):
            status = call("Instagram status", "GET", f"{ig_host(token)}/{box}", headers=auth,
                          params={"fields": "status_code"}).get("status_code")
            if status == "FINISHED":
                break
            if status in ("ERROR", "EXPIRED"):
                raise ApiError(f"Instagram could not process story.jpg ({status})")
            time.sleep(5)
        else:
            raise ApiError("Instagram took too long to process story.jpg")
    except ApiError as e:
        e.maybe_posted = False   # nothing is public until the publish step below
        raise
    call("Instagram publish", "POST", f"{ig_host(token)}/{user}/media_publish", headers=auth,
         data={"creation_id": box})


# ---------- X ----------
def x_auth(state):
    """Signs in to X. Each refresh token works once, so the new one is always saved."""
    old = load_token(state, "X_REFRESH_TOKEN", "x")
    try:
        new = call("X sign-in", "POST", "https://api.x.com/2/oauth2/token",
                   auth=(secret("X_CLIENT_ID"), secret("X_CLIENT_SECRET")),
                   data={"grant_type": "refresh_token", "refresh_token": old})
    except ApiError as e:
        e.maybe_posted = False
        raise
    save_token(state, "X_REFRESH_TOKEN", "x", new.get("refresh_token") or old)
    return {"Authorization": f"Bearer {new['access_token']}"}


def keep_x_alive(state):
    """Renews weekly so the sign-in doesn't lapse during a break from streaming."""
    if time.time() - state.get("x_renewed_at", 0) > 7 * 86400:
        x_auth(state)
        print("X sign-in renewed")


def x_text(game):
    # Dots are removed so a game like "Agar.io" isn't billed as a link.
    game = (game or "").replace(".", "").strip() or "games"
    now = datetime.now(ZoneInfo(TIMEZONE))
    return X_TEXT.format(game=game, date=f"{now:%b} {now.day}, {now.hour % 12 or 12}:{now:%M %p}")


def post_x(state, game):
    call("X post", "POST", "https://api.x.com/2/tweets", headers=x_auth(state),
         json={"text": x_text(game)})


# ---------- Modes ----------
def check_keys(state):
    """Tests every key without posting anything."""
    def twitch():
        s = get_stream()
        return f"{TWITCH_NAME} is {'LIVE' if s else 'offline'}"
    tests = {
        "Twitch": twitch,
        "Instagram": lambda: "connected to @" + ig_account(ig_token(state))[1],
        "X": lambda: "connected to @" + call("X account", "GET", "https://api.x.com/2/users/me",
                                             headers=x_auth(state))["data"]["username"],
    }
    ok = True
    for name, test in tests.items():
        try:
            print(f"OK    {name}: {test()}")
        except ApiError as e:
            ok = False
            print(f"FAIL  {e}")
    return ok


def announce(state, stream):
    now = time.time()
    if state.get("stream_id") != stream["id"]:
        started = datetime.fromisoformat(stream["started_at"].replace("Z", "+00:00"))
        late = (datetime.now(timezone.utc) - started).total_seconds() / 3600
        recent = now - state.get("announced_at", 0) < COOLDOWN_HOURS * 3600
        skip = recent or late > MAX_LATE_HOURS
        if skip:
            print("Skipping:", "already announced recently" if recent else "stream started too long ago")
        state.update(stream_id=stream["id"], tries={},
                     done=["instagram", "x"] if skip else [])
        if not skip:
            state["announced_at"] = now
    ok = True
    for name, post in (("instagram", lambda: post_instagram(state)),
                       ("x", lambda: post_x(state, stream.get("game_name")))):
        if name in state["done"]:
            continue
        try:
            post()
            state["done"].append(name)
            print(f"Posted to {name}")
        except ApiError as e:
            ok = False
            print(f"FAIL  {e}")
            state["tries"][name] = state["tries"].get(name, 0) + 1
            if e.maybe_posted or state["tries"][name] >= MAX_TRIES:
                state["done"].append(name)
                print(f"Not retrying {name} for this stream")
    return ok


def main():
    mode = os.environ.get("MODE") or "normal"
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            state = json.load(f)
    ok = True
    try:
        if mode == "check keys":
            ok = check_keys(state)
        elif mode == "real test post":
            test = {**state, "done": [], "tries": {}, "stream_id": "test"}
            try:
                ok = announce(test, {"id": "test", "game_name": "a test stream"})
            finally:   # X has issued a new token, so keep it
                state.update({k: v for k, v in test.items() if k.startswith("x_")})
        else:
            for renew in (renew_ig_token, keep_x_alive):
                try:
                    renew(state)
                except ApiError as e:
                    ok = False
                    print(f"FAIL  {e}")
            stream = get_stream()
            if stream:
                ok = announce(state, stream) and ok
            else:
                print(f"{TWITCH_NAME} is offline")
    except ApiError as e:
        ok = False
        print(f"FAIL  {e}")
    finally:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
