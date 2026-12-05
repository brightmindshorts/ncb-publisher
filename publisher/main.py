"""Approved-queue publisher for @nocontextbureau (Instagram API with Instagram Login).

Two kinds of queue items:
  form_reel  (default) Bureau form Reel rendered from the item spec; at most one per Istanbul day,
             never before 19:00 Istanbul time;
  asset      a finished, approved file committed under assets/<id>/ (media_type IMAGE, REELS or STORIES),
             published once its scheduled_at time has passed.

Modes:
  preview  render the next approved form Reel into preview/<id>/ (no API call, no git)
  status   check token + account identity and print the queue state (no publish)
  publish  resume any unfinished item, otherwise publish due items (up to ITEMS_PER_RUN per run)
  refresh  refresh the long-lived token and store it back as a repository secret

Safety rules:
  - only items with status "approved" AND approved_at are published;
  - one form Reel per Europe/Istanbul day and at most MAX_PER_DAY publications per day in total;
  - an asset item is never published before its scheduled_at;
  - creating a media container never publishes, so an interrupted creation is retried;
  - a "publishing" record whose result is uncertain is never retried blindly: the container
    status is checked and, if it is not PUBLISHED, the run stops for a human to look;
  - the account id and username must match the configured account before any write.
Environment: IG_ACCESS_TOKEN, IG_USER_ID, IG_USERNAME, GITHUB_REPOSITORY, (refresh) GH_SECRETS_TOKEN.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def render_reel(item: dict, out_dir: Path) -> dict:
    """Lazy import so the token-refresh job runs without Pillow/numpy/ffmpeg."""
    from render.reel import render_reel as _render

    return _render(item, out_dir)

QUEUE = ROOT / "queue" / "queue.json"
STATE = ROOT / "state" / "state.json"
MEDIA = ROOT / "media"
ASSETS = ROOT / "assets"
FORM_REEL_EARLIEST_HOUR = 19
MAX_PER_DAY = 4
ITEMS_PER_RUN = 3
TZ = ZoneInfo("Europe/Istanbul")
API_BASE = os.environ.get("IG_API_BASE", "https://graph.instagram.com/v25.0")
POLL_SECONDS, POLL_ATTEMPTS = 15, 40  # up to 10 minutes of video processing


class StopForReview(RuntimeError):
    """A situation a human must inspect; the workflow fails loudly and changes nothing else."""


# ---------------------------------------------------------------------------
# State and queue
# ---------------------------------------------------------------------------

def load_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def kind(obj: dict) -> str:
    return obj.get("kind", "form_reel")


def is_approved(item: dict) -> bool:
    return item.get("status") == "approved" and bool(item.get("approved_at"))


def next_approved(queue: dict, state: dict) -> dict | None:
    """Next approved Bureau form Reel (asset items are handled by next_due_asset)."""
    used = set(state["entries"])
    for item in queue["items"]:
        if kind(item) == "form_reel" and is_approved(item) and item["id"] not in used:
            return item
    return None


def next_due_asset(queue: dict, state: dict, now: datetime) -> dict | None:
    used = set(state["entries"])
    due = [i for i in queue["items"]
           if kind(i) == "asset" and is_approved(i) and i["id"] not in used
           and datetime.fromisoformat(i["scheduled_at"]) <= now]
    return min(due, key=lambda i: datetime.fromisoformat(i["scheduled_at"])) if due else None


def published_on_day(state: dict, now: datetime, which: str | None = None) -> list[str]:
    today = now.astimezone(TZ).date().isoformat()
    return [item_id for item_id, e in state["entries"].items()
            if e.get("status") == "done" and (e.get("published_at") or "")[:10] == today
            and (which is None or kind(e) == which)]


def published_today(state: dict, now: datetime) -> str | None:
    """Form Reel already published today (the one-per-day Bureau slot)."""
    done = published_on_day(state, now, "form_reel")
    return done[0] if done else None


def asset_files(item: dict) -> dict:
    """Validate an asset item and return repo-relative paths of its files."""
    base = f"assets/{item['id']}"
    mt = item.get("media_type")
    if mt in ("IMAGE", "STORIES"):
        files = {"image": f"{base}/image.jpg"}
    elif mt == "REELS":
        files = {"video": f"{base}/reel.mp4", "cover": f"{base}/cover.jpg"}
    else:
        raise StopForReview(f"{item['id']}: unsupported media_type {mt!r}")
    for rel in files.values():
        if not (ROOT / rel).is_file():
            raise StopForReview(f"{item['id']}: missing file {rel}")
    if mt != "STORIES" and (not item.get("caption") or len(item["caption"]) > 2200):
        raise StopForReview(f"{item['id']}: caption missing or longer than 2200 characters")
    datetime.fromisoformat(item["scheduled_at"])
    return files


def unfinished(state: dict) -> tuple[str, dict] | None:
    for item_id, e in state["entries"].items():
        if e.get("status") not in ("done", "abandoned"):
            return item_id, e
    return None


# ---------------------------------------------------------------------------
# Instagram API (injectable for tests)
# ---------------------------------------------------------------------------

def make_api(token: str):
    def api(path: str, data: dict | None = None, method: str | None = None) -> dict:
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(f"{API_BASE}/{path}", data=body, method=method,
                                     headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            try:
                detail = json.load(err).get("error", {})
            except Exception:
                detail = {}
            msg = str(detail.get("message", "request failed")).replace(token, "[REDACTED]")
            raise RuntimeError(f"Instagram API HTTP {err.code}: {msg}") from None
        except urllib.error.URLError as err:
            raise RuntimeError(f"Network error: {err.reason}") from None
    return api


def check_account(api, user_id: str, username: str) -> dict:
    me = api("me?fields=user_id,username,account_type")
    if str(me.get("user_id")) != str(user_id) or me.get("username", "").lower() != username.lower():
        raise StopForReview(f"Token belongs to @{me.get('username')} ({me.get('user_id')}), expected @{username} ({user_id})")
    return me


# ---------------------------------------------------------------------------
# Git (injectable for tests)
# ---------------------------------------------------------------------------

def git(*args: str) -> str:
    res = subprocess.run(["git", *args], cwd=ROOT, text=True, capture_output=True)
    if res.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip()[:400]}")
    return res.stdout.strip()


def commit_and_push(git_fn, paths: list[str], message: str) -> str:
    git_fn("add", "--", *paths)
    if git_fn("diff", "--cached", "--name-only"):
        git_fn("commit", "-m", message)
    for attempt in range(3):
        try:
            git_fn("push", "origin", "HEAD:main")
            break
        except RuntimeError:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))
            git_fn("pull", "--rebase", "origin", "main")
    return git_fn("rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# Publication state machine
# ---------------------------------------------------------------------------

def wait_for_container(api, container: str, sleep=time.sleep) -> str:
    for _ in range(POLL_ATTEMPTS):
        status = api(f"{container}?fields=status_code").get("status_code")
        if status in ("FINISHED", "PUBLISHED", "ERROR", "EXPIRED"):
            return status
        sleep(POLL_SECONDS)
    return "IN_PROGRESS"


def drive(api, git_fn, state: dict, item_id: str, entry: dict, now_fn, sleep=time.sleep) -> dict:
    """Advance one entry: created -> container -> publishing -> done. Saves after each step."""
    def persist(msg: str):
        save_state(state)
        commit_and_push(git_fn, ["state/state.json"], msg)

    if entry["status"] == "publishing":
        status = api(f"{entry['container']}?fields=status_code").get("status_code")
        if status == "PUBLISHED":
            entry.update(status="done", published_at=now_fn().isoformat(), note="confirmed after uncertain publish")
            persist(f"{item_id}: publication confirmed")
            return entry
        raise StopForReview(f"{item_id}: previous publish result uncertain (container {status}); check Instagram before retrying")

    if entry["status"] in ("rendered", "creating") or (entry["status"] == "failed" and entry.get("retries", 0) < 1):
        if entry["status"] == "failed":
            entry["retries"] = entry.get("retries", 0) + 1
        entry["status"] = "creating"
        persist(f"{item_id}: creating container")
        if entry.get("media_type", "REELS") == "IMAGE":
            payload = {"image_url": entry["image_url"], "caption": entry["caption"]}
        elif entry.get("media_type") == "STORIES":
            payload = {"media_type": "STORIES", "image_url": entry["image_url"]}
        else:
            payload = {"media_type": "REELS", "video_url": entry["video_url"], "cover_url": entry["cover_url"],
                       "caption": entry["caption"], "share_to_feed": "true"}
        res = api(f"{entry['ig_user_id']}/media", payload)
        if not res.get("id"):
            raise RuntimeError(f"{item_id}: no container id returned")
        entry.update(status="container", container=res["id"])
        persist(f"{item_id}: container {res['id']}")

    if entry["status"] == "container":
        status = wait_for_container(api, entry["container"], sleep)
        if status == "PUBLISHED":
            entry.update(status="done", published_at=now_fn().isoformat())
            persist(f"{item_id}: published")
            return entry
        if status in ("ERROR", "EXPIRED"):
            entry.update(status="failed", failure=f"container {status}")
            persist(f"{item_id}: container {status}")
            raise RuntimeError(f"{item_id}: container {status}; it will be recreated once on the next run")
        if status != "FINISHED":
            raise RuntimeError(f"{item_id}: still processing; the next run resumes it")
        entry["status"] = "publishing"
        persist(f"{item_id}: publishing")
        res = api(f"{entry['ig_user_id']}/media_publish", {"creation_id": entry["container"]})
        if not res.get("id"):
            raise StopForReview(f"{item_id}: media_publish returned no id; check Instagram")
        entry.update(status="done", media_id=res["id"], published_at=now_fn().isoformat())
        persist(f"{item_id}: published as {res['id']}")
        return entry

    if entry["status"] == "failed":
        raise StopForReview(f"{item_id}: failed twice ({entry.get('failure')}); inspect before retrying")
    return entry


def publish(api, git_fn, queue: dict, state: dict, env: dict, now_fn=lambda: datetime.now(TZ), sleep=time.sleep) -> str:
    check_account(api, env["IG_USER_ID"], env["IG_USERNAME"])
    pending = unfinished(state)
    if pending:
        item_id, entry = pending
        drive(api, git_fn, state, item_id, entry, now_fn, sleep)
        return f"resumed {item_id}: {entry['status']}"
    now = now_fn()
    today = published_on_day(state, now)
    if len(today) >= MAX_PER_DAY:
        return f"daily limit of {MAX_PER_DAY} reached ({', '.join(today)}); nothing to do"

    asset = next_due_asset(queue, state, now)
    if asset is not None:
        files = asset_files(asset)
        sha = git_fn("rev-parse", "HEAD")
        raw = f"https://raw.githubusercontent.com/{env['GITHUB_REPOSITORY']}/{sha}"
        entry = {"status": "rendered", "kind": "asset", "media_type": asset["media_type"], "ig_user_id": env["IG_USER_ID"],
                 "caption": asset.get("caption", ""), "scheduled_at": asset["scheduled_at"], "rendered_at": now.isoformat()}
        entry.update({f"{k}_url": f"{raw}/{v}" for k, v in files.items()})
        state["entries"][asset["id"]] = entry
        entry = drive(api, git_fn, state, asset["id"], entry, now_fn, sleep)
        return f"{asset['id']}: {entry['status']}"

    if now.astimezone(TZ).hour < FORM_REEL_EARLIEST_HOUR:
        return f"no asset due; form Reel slot opens at {FORM_REEL_EARLIEST_HOUR}:00 Istanbul time"
    already = published_today(state, now)
    if already:
        return f"form Reel already published today ({already}); nothing to do"
    item = next_approved(queue, state)
    if item is None:
        return "no approved items due"

    out = MEDIA / item["id"]
    render_reel(item, out)
    sha = commit_and_push(git_fn, [f"media/{item['id']}"], f"{item['id']}: rendered media")
    raw = f"https://raw.githubusercontent.com/{env['GITHUB_REPOSITORY']}/{sha}/media/{item['id']}"
    state["entries"][item["id"]] = {
        "status": "rendered",
        "kind": "form_reel",
        "ig_user_id": env["IG_USER_ID"],
        "video_url": f"{raw}/reel.mp4",
        "cover_url": f"{raw}/cover.jpg",
        "caption": item["caption"],
        "rendered_at": now_fn().isoformat(),
    }
    entry = drive(api, git_fn, state, item["id"], state["entries"][item["id"]], now_fn, sleep)
    return f"{item['id']}: {entry['status']}"


def refresh_token(token: str, repo: str, secrets_token: str) -> None:
    url = "https://graph.instagram.com/refresh_access_token?" + urllib.parse.urlencode(
        {"grant_type": "ig_refresh_token", "access_token": token})
    with urllib.request.urlopen(url, timeout=60) as resp:
        data = json.load(resp)
    new = data.get("access_token")
    if not new:
        raise RuntimeError("Token refresh returned no token")
    print(f"::add-mask::{new}", flush=True)
    res = subprocess.run(["gh", "secret", "set", "IG_ACCESS_TOKEN", "--repo", repo], input=new, text=True,
                         capture_output=True, env={**os.environ, "GH_TOKEN": secrets_token})
    if res.returncode:
        raise RuntimeError("Could not store the refreshed token: " + res.stderr.replace(new, "[REDACTED]")[:300])
    print(f"Token refreshed; valid for about {int(data.get('expires_in', 0)) // 86400} days.")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["preview", "status", "publish", "refresh"])
    args = p.parse_args()
    queue = load_json(QUEUE, {"items": []})
    state = load_json(STATE, {"entries": {}})

    if args.mode == "preview":
        item = next_approved(queue, state)
        if item is None:
            print("No approved item to preview.")
            return
        res = render_reel(item, ROOT / "preview" / item["id"])
        print(f"Preview {item['id']}: {res['video']} ({res['duration']:.2f}s)")
        return

    env = {k: os.environ.get(k, "").strip() for k in ("IG_ACCESS_TOKEN", "IG_USER_ID", "IG_USERNAME", "GITHUB_REPOSITORY", "GH_SECRETS_TOKEN")}
    missing = [k for k in ("IG_ACCESS_TOKEN", "IG_USER_ID", "IG_USERNAME") if not env[k]]
    if missing:
        raise SystemExit("Missing configuration: " + ", ".join(missing))
    print(f"::add-mask::{env['IG_ACCESS_TOKEN']}", flush=True)
    api = make_api(env["IG_ACCESS_TOKEN"])

    if args.mode == "status":
        me = check_account(api, env["IG_USER_ID"], env["IG_USERNAME"])
        approved = [i["id"] for i in queue["items"] if is_approved(i) and i["id"] not in state["entries"]]
        for i in queue["items"]:
            if kind(i) == "asset" and is_approved(i):
                asset_files(i)
        print(f"Account OK: @{me['username']} ({me.get('account_type')}). Approved & unpublished: {approved or 'none'}")
        return
    if args.mode == "refresh":
        if not env["GH_SECRETS_TOKEN"] or not env["GITHUB_REPOSITORY"]:
            raise SystemExit("refresh needs GH_SECRETS_TOKEN and GITHUB_REPOSITORY")
        refresh_token(env["IG_ACCESS_TOKEN"], env["GITHUB_REPOSITORY"], env["GH_SECRETS_TOKEN"])
        return
    if not env["GITHUB_REPOSITORY"]:
        raise SystemExit("publish needs GITHUB_REPOSITORY (set automatically in GitHub Actions)")
    # Up to ITEMS_PER_RUN due items per run (each still goes through every check in publish()).
    for _ in range(ITEMS_PER_RUN):
        msg = publish(api, git, queue, state, env)
        print(msg, flush=True)
        if not msg.endswith(": done"):
            break


if __name__ == "__main__":
    try:
        main()
    except StopForReview as stop:
        print(f"STOPPED FOR REVIEW: {stop}", file=sys.stderr)
        sys.exit(2)
