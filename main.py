"""
TikTok -> Telegram bot (single file, made for Render free tier)

What it does:
  1. Checks each TikTok account every CHECK_EVERY_SEC seconds.
  2. When a new video appears, sends the LINK to Telegram immediately,
     then downloads the video and uploads it as a follow-up.
     If the video can't be delivered, you still have the link.
  3. Every 10 minutes it re-checks videos it announced and tells you
     if any were deleted.

Required environment variables (Render -> Environment):
  BOT_TOKEN, CHAT_ID, ADMIN_KEY, TIKTOK_USERNAMES (comma separated)

Optional environment variables (change these instead of editing code):
  CHECK_EVERY_SEC     default 60   seconds between checks of each account
  CHECK_BATCH         default 12   how many latest videos to look at per check
  CHECK_CONCURRENCY   default 2    yt-dlp account checks running at once
  STAGGER_CHECKS      default 1    1 = spread checks across the interval
  BACKGROUND_CONCURRENCY default 1 yt-dlp downloads/deletion checks at once
  FLAT_PLAYLIST       default 1    1 = get the list in 1-2 TikTok requests.
                                   0 = old way, which also opens every video
                                   in the list (about 10 requests)
  MAX_NEW_VIDEO_AGE_HOURS default 24  never announce a "new" video older than
                                   this (0 = no limit). After downtime it
                                   looks back to the last good check instead
  STUCK_ALERT_HOURS   default 2    warn on Telegram when an account can't be
                                   checked for this many hours

Saved memory (so restarts do not forget anything) - optional, free:
  UPSTASH_REDIS_REST_URL     from your Upstash database page
  UPSTASH_REDIS_REST_TOKEN   from your Upstash database page
  Without these two the bot still works, but forgets everything on restart.

requirements.txt should contain:
  flask
  requests
  yt-dlp

Render start command must be:  python main.py
(not gunicorn, or the background workers never start)
"""

import io
import os
import time
import json
import re
import shutil
import hmac
import tempfile
import threading
import subprocess
import sys
import contextlib
from concurrent.futures import ThreadPoolExecutor


def ytdlp_worker_main():
    """
    Runs in its own process ("python main.py --ytdlp-worker"). Keeps yt-dlp
    loaded and runs one job per input line, because starting yt-dlp from
    scratch each time is most of the work on Render's slow free CPU.
    """
    import yt_dlp

    replies = os.fdopen(os.dup(1), "w", encoding="utf-8")

    for line in sys.stdin:
        out, err = io.StringIO(), io.StringIO()
        code = 0

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                yt_dlp.main(json.loads(line))
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else int(bool(e.code))
            except BaseException as e:
                code = 1
                err.write(f"ERROR: {type(e).__name__}: {e}")

        replies.write(json.dumps([code, out.getvalue(), err.getvalue()]) + "\n")
        replies.flush()


# Must be before the settings below, which the worker doesn't need.
if __name__ == "__main__" and "--ytdlp-worker" in sys.argv:
    ytdlp_worker_main()
    sys.exit(0)

import requests
from flask import Flask, request, jsonify


# ============================================================
# CONFIG
# ============================================================

def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
ADMIN_KEY = os.environ["ADMIN_KEY"]

USERNAMES = [
    u.strip().lstrip("@")
    for u in os.environ["TIKTOK_USERNAMES"].split(",")
    if u.strip()
]

# --- Checking for new videos ---
CHECK_EVERY_SEC = env_int("CHECK_EVERY_SEC", 60)
CHECK_BATCH = env_int("CHECK_BATCH", 12)
ACCOUNT_CHECK_TIMEOUT_SEC = 120
USE_FLAT_PLAYLIST = os.environ.get("FLAT_PLAYLIST", "1") == "1"

# 1 (default) = spread the checks evenly across the interval.
# 0 = all accounts are checked at the same moment each cycle.
STAGGER_CHECKS = os.environ.get("STAGGER_CHECKS", "1") == "1"

# If one check finds more "new" videos than this, it's almost
# certainly a backlog, not real fresh posts. Only the newest
# few are announced; the rest are silently recorded.
MAX_NEW_ITEMS_PER_CYCLE = 3

# Old videos can suddenly appear in the newest-8 list (creator pins an
# old video, or deletes a recent one so an older one moves up). They are
# not new posts, so anything made more than this many hours ago is
# recorded silently instead of announced. 0 turns the filter off.
MAX_NEW_VIDEO_AGE_HOURS = env_int("MAX_NEW_VIDEO_AGE_HOURS", 24)

# --- yt-dlp concurrency ---
# Account checks get their own slots so they never wait behind
# downloads or deletion checks (that's what keeps detection fast).
CHECK_CONCURRENCY = env_int("CHECK_CONCURRENCY", 2)
BACKGROUND_CONCURRENCY = env_int("BACKGROUND_CONCURRENCY", 1)

# --- Delivery of the actual video ---
DOWNLOAD_WORKERS = 2
UPLOAD_WORKERS = 2
DOWNLOAD_TIMEOUT_SEC = 60
DOWNLOAD_ATTEMPTS_PER_JOB = 2
DOWNLOAD_QUEUE_WAIT_TIMEOUT_SEC = 300
UPLOAD_TIMEOUT_SEC = 180
UPLOAD_ATTEMPTS_PER_JOB = 2
UPLOAD_QUEUE_WAIT_TIMEOUT_SEC = 300
DELIVERY_RETRY_DELAY_SEC = 30
DELIVERY_RETRY_SCAN_SEC = 30

# After this many failed full delivery attempts, stop retrying
# and just tell you the link is all you get for that video.
MAX_DELIVERY_ATTEMPTS = 5

# Telegram bots cannot upload files bigger than this.
TELEGRAM_MAX_UPLOAD_BYTES = 50 * 1024 * 1024

# --- Deletion checking ---
DELETE_CHECK_EVERY_SEC = 600
DELETE_CHECK_MAX_PER_CYCLE = 10
DELETE_CHECK_DELAY_SEC = 3
DELETE_FAIL_THRESHOLD = 3
# When a video looks deleted, re-check it this soon to confirm.
DELETE_CONFIRM_DELAY_SEC = 30
# A recent video missing from the account's list is checked right away,
# but the same video at most this often.
MISSING_RECHECK_SEC = 300

# --- Going easy on TikTok when it blocks us ---
# After repeated failed checks an account is checked less and less often,
# up to this long between tries. One good check returns it to normal.
MAX_BACKOFF_SEC = 900
UNKNOWN_FAIL_THRESHOLD = 30

# --- State ---
# NOTE: /tmp is wiped by Render on redeploy/restart/spin-down.
# When that happens the bot re-seeds silently (see process_account).
STATE_DIR = "/tmp/tiktok_bot_state"
STATE_MAX_ITEMS = 500

# --- Saved memory (Upstash Redis) ---
# Local files above are the working copy. Changes are copied to
# Redis every few seconds, and restored from Redis at startup.
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip()
REDIS_ENABLED = bool(REDIS_URL and REDIS_TOKEN)
REDIS_KEY_PREFIX = os.environ.get("REDIS_KEY_PREFIX", "tiktokbot:state:")
REDIS_SYNC_EVERY_SEC = env_int("REDIS_SYNC_EVERY_SEC", 10)
# Routine deletion-check bookkeeping is low priority: it is copied to
# Redis at most this often per account. Real changes (new video,
# delivery result, deletion alert) are copied within seconds.
REDIS_LAZY_SYNC_SEC = env_int("REDIS_LAZY_SYNC_SEC", 1800)

# --- Catch-up and warnings ---
# The time of each account's last good check is saved, so posts made
# while the bot was off (or TikTok was blocking it) are still announced.
CATCH_UP_MARGIN_HOURS = 1
LAST_OK_SAVE_EVERY_SEC = 300
# Mention downtime in the startup message if it was longer than this.
OFFLINE_NOTICE_SEC = 1800
# Warn on Telegram if an account can't be checked for this long.
STUCK_ALERT_HOURS = env_int("STUCK_ALERT_HOURS", 2)

os.makedirs(STATE_DIR, exist_ok=True)


# ============================================================
# APP / LOCKS / EXECUTORS
# ============================================================

app = Flask(__name__)

# Only one normal check per account at a time.
ACCOUNT_LOCKS = {u: threading.Lock() for u in USERNAMES}

# Only one deletion sweep per account at a time. This is
# separate from ACCOUNT_LOCKS on purpose: a deletion sweep must
# never block new-video checks for that account.
DELETION_LOCKS = {u: threading.Lock() for u in USERNAMES}

# Protects reading/writing each account's state file.
STATE_LOCKS = {u: threading.RLock() for u in USERNAMES}

# delivery_job runs on its own thread and only submits the
# actual download/upload to these executors (avoids deadlock).
DOWNLOAD_EXECUTOR = ThreadPoolExecutor(
    max_workers=DOWNLOAD_WORKERS, thread_name_prefix="download"
)
UPLOAD_EXECUTOR = ThreadPoolExecutor(
    max_workers=UPLOAD_WORKERS, thread_name_prefix="upload"
)

DELIVERY_QUEUED = set()
DELIVERY_QUEUED_LOCK = threading.Lock()

CHECK_SEMAPHORE = threading.Semaphore(CHECK_CONCURRENCY)
BACKGROUND_SEMAPHORE = threading.Semaphore(BACKGROUND_CONCURRENCY)

# Saved-memory bookkeeping.
# STATE_READY: set once restore-from-Redis has finished; workers wait for it.
# STATE_DIRTY: accounts whose state changed and still needs copying to Redis
#   (value True = urgent, False = can wait up to REDIS_LAZY_SYNC_SEC).
# PUSH_BLOCKED: accounts we must NOT write to Redis (restore failed, so we
#   would risk overwriting good saved data with an empty start).
STATE_READY = threading.Event()
STATE_DIRTY = {}   # username -> True if urgent
LAST_PUSH = {}
STATE_DIRTY_LOCK = threading.Lock()
PUSH_BLOCKED = set()

# username -> time of the last successful check
LAST_OK = {}
LAST_OK_LOCK = threading.Lock()

# username -> failed checks in a row
FAILS = {}

# username -> TikTok's own account ID. Once known, a check skips loading
# the profile page, so it is a single request.
CHANNEL_IDS = {}

# username -> (newest list from the last good check: ids, urls)
LATEST = {}

# Deletion checks are paused until this time after a block is spotted.
DELETE_PAUSED_UNTIL = [0.0]
LAST_OK_BLOCKED = threading.Event()   # set if the saved times couldn't load
STARTED_AT = time.time()


# ============================================================
# TELEGRAM
# ============================================================

def hide_token(value):
    """Keeps the bot token out of the logs."""
    return str(value).replace(BOT_TOKEN, "***")


def tg_send_text(text):
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={
                "chat_id": CHAT_ID,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if not response.ok:
            print(
                f"[telegram] sendMessage HTTP {response.status_code}: "
                f"{response.text[:200]}",
                flush=True,
            )
        return response.ok
    except Exception as e:
        print(f"[telegram] send text failed: {hide_token(e)}", flush=True)
        return False


class StreamedVideoForm:
    """
    Telegram upload form that reads the video from disk in small pieces.
    requests' own files= option loads the whole video into memory twice,
    which can push the bot over Render's free memory limit.
    """

    def __init__(self, video_file, filename, fields):
        boundary = os.urandom(16).hex()
        self.content_type = f"multipart/form-data; boundary={boundary}"

        head = "".join(
            f'--{boundary}\r\nContent-Disposition: form-data; '
            f'name="{name}"\r\n\r\n{value}\r\n'
            for name, value in fields.items()
        )
        head += (
            f'--{boundary}\r\nContent-Disposition: form-data; '
            f'name="video"; filename="{filename}"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n'
        )
        head = head.encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode()

        self._parts = [io.BytesIO(head), video_file, io.BytesIO(tail)]
        self._length = (
            len(head) + os.fstat(video_file.fileno()).st_size + len(tail)
        )

    def __len__(self):
        return self._length

    def read(self, size=65536):
        if size is None or size < 0:
            size = 65536
        while self._parts:
            chunk = self._parts[0].read(size)
            if chunk:
                return chunk
            self._parts.pop(0)
        return b""

    def __iter__(self):
        return iter(self.read, b"")


def tg_send_video(path, caption=""):
    try:
        with open(path, "rb") as f:
            form = StreamedVideoForm(
                f, os.path.basename(path),
                {"chat_id": CHAT_ID, "caption": caption},
            )
            response = requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo",
                data=form,
                headers={"Content-Type": form.content_type},
                timeout=UPLOAD_TIMEOUT_SEC,
            )
        if not response.ok:
            print(
                f"[telegram] sendVideo HTTP {response.status_code}: "
                f"{response.text[:200]}",
                flush=True,
            )
        return response.ok
    except Exception as e:
        print(f"[telegram] send video failed: {hide_token(e)}", flush=True)
        return False


# ============================================================
# YT-DLP RUNNER
# ============================================================

# Each worker is replaced after this many jobs, to keep memory low.
WORKER_MAX_JOBS = 100
IDLE_WORKERS = []
IDLE_WORKERS_LOCK = threading.Lock()


class YtdlpWorker:
    def __init__(self):
        self.jobs = 0
        env = {k: v for k, v in os.environ.items()
               if k not in ("BOT_TOKEN", "ADMIN_KEY",
                            "UPSTASH_REDIS_REST_TOKEN")}
        self.process = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--ytdlp-worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", env=env,
        )

    def alive(self):
        return self.process.poll() is None

    def close(self):
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()

    def run(self, args, timeout):
        timed_out = threading.Event()

        def stop():
            timed_out.set()
            self.process.kill()

        timer = threading.Timer(timeout, stop)
        timer.daemon = True
        timer.start()
        try:
            self.process.stdin.write(json.dumps(args) + "\n")
            self.process.stdin.flush()
            reply = self.process.stdout.readline()
        finally:
            timer.cancel()

        if timed_out.is_set():
            raise subprocess.TimeoutExpired("yt-dlp", timeout)
        if not reply:
            raise RuntimeError("yt-dlp worker stopped unexpectedly")

        self.jobs += 1
        return json.loads(reply)


def run_ytdlp(args, timeout, check=False):
    """Runs yt-dlp with these arguments, like subprocess.run would."""
    with IDLE_WORKERS_LOCK:
        worker = IDLE_WORKERS.pop() if IDLE_WORKERS else None

    if worker and not worker.alive():
        worker.close()
        worker = None

    worker = worker or YtdlpWorker()
    healthy = False

    try:
        code, out, err = worker.run(args, timeout)
        healthy = worker.jobs < WORKER_MAX_JOBS
    except OSError as e:
        if worker.alive():
            raise
        raise RuntimeError(f"yt-dlp worker stopped: {e}")
    finally:
        if healthy:
            with IDLE_WORKERS_LOCK:
                IDLE_WORKERS.append(worker)
        else:
            worker.close()

    if check and code:
        raise subprocess.CalledProcessError(code, "yt-dlp", out, err)

    return subprocess.CompletedProcess(args, code, out, err)


# ============================================================
# VIDEO DOWNLOAD
# ============================================================

def download_video(url):
    tmpdir = tempfile.mkdtemp()
    out = os.path.join(tmpdir, "%(id)s.%(ext)s")

    cmd = [
        "-o", out,
        "-f", "best[ext=mp4]/best",
        "--user-agent", "Mozilla/5.0",
        url,
    ]

    try:
        with BACKGROUND_SEMAPHORE:
            run_ytdlp(cmd, DOWNLOAD_TIMEOUT_SEC, check=True)

        for name in os.listdir(tmpdir):
            if name.lower().endswith((".mp4", ".webm", ".mkv")):
                return os.path.join(tmpdir, name)

    except subprocess.TimeoutExpired:
        print(f"[download] timeout after {DOWNLOAD_TIMEOUT_SEC}s", flush=True)
    except Exception as e:
        print(f"[download] failed: {e}", flush=True)

    shutil.rmtree(tmpdir, ignore_errors=True)
    return None


# ============================================================
# STATE
# ============================================================

def state_file(username):
    return os.path.join(STATE_DIR, f"{username}_sent.json")


def make_entry(video_id, url="", title="", video_sent=False,
               last_delete_check=0.0, announced=True):
    """
    announced=False means the video was recorded silently (seeded
    or overflow) and you were never told about it, so it is also
    excluded from deletion alerts.
    """
    return {
        "id": video_id,
        "url": url,
        "title": title,
        "deleted": False,
        "fail_count": 0,
        "unknown_count": 0,
        "video_sent": video_sent,
        "delivery_retry_after": 0,
        "delivery_attempts": 0,
        "last_delete_check": last_delete_check,
        "announced": announced,
    }


def _load_state_unlocked(username):
    try:
        with open(state_file(username), "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as e:
        print(f"[state] load failed for @{username}: {e}", flush=True)
        return []

    if not data:
        return []

    migrated = []

    for item in data:
        # Oldest format: just a list of id strings.
        if isinstance(item, str):
            migrated.append(make_entry(item, video_sent=True))
            continue

        if not isinstance(item, dict) or not item.get("id"):
            continue

        entry = make_entry(
            item["id"],
            item.get("url", ""),
            item.get("title", ""),
            video_sent=item.get("video_sent", True),
            last_delete_check=item.get("last_delete_check", 0),
            announced=item.get("announced", True),
        )

        for key in (
            "deleted", "fail_count", "unknown_count",
            "delivery_retry_after", "delivery_attempts",
        ):
            if key in item:
                entry[key] = item[key]

        migrated.append(entry)

    return migrated


def _save_state_unlocked(username, items, urgent=True):
    try:
        path = state_file(username)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items[-STATE_MAX_ITEMS:], f)
        os.replace(tmp, path)
        mark_state_dirty(username, urgent)
    except Exception as e:
        print(f"[state] save failed for @{username}: {e}", flush=True)


def get_entry(username, video_id):
    with STATE_LOCKS[username]:
        for entry in _load_state_unlocked(username):
            if entry.get("id") == video_id:
                return dict(entry)
    return None


# ============================================================
# SAVED MEMORY (Upstash Redis) - survives Render restarts
# ============================================================
#
# Uses only a few thousand Redis commands a month (free plan
# allows 500K). If the two UPSTASH_ variables are not set, all of
# this is skipped and the bot behaves as before.

def redis_key(username):
    return f"{REDIS_KEY_PREFIX}{username}"


def _redis_headers():
    return {"Authorization": f"Bearer {REDIS_TOKEN}"}


def _redis_check(response):
    if not response.ok:
        raise RuntimeError(
            f"HTTP {response.status_code}: {response.text[:200]}"
        )
    return response.json()


def redis_command(*args, timeout=8):
    response = requests.post(
        REDIS_URL,
        headers=_redis_headers(),
        json=list(args),
        timeout=timeout,
    )
    body = _redis_check(response)
    if isinstance(body, dict) and body.get("error"):
        raise RuntimeError(body["error"])
    return body.get("result")


def redis_pipeline(commands, timeout=8):
    response = requests.post(
        REDIS_URL + "/pipeline",
        headers=_redis_headers(),
        json=commands,
        timeout=timeout,
    )
    results = _redis_check(response)
    for item in results:
        if isinstance(item, dict) and item.get("error"):
            raise RuntimeError(item["error"])
    return [item.get("result") for item in results]


def mark_state_dirty(username, urgent=True):
    if not REDIS_ENABLED:
        return
    with STATE_DIRTY_LOCK:
        STATE_DIRTY[username] = STATE_DIRTY.get(username, False) or urgent


def _write_state_text(username, text):
    path = state_file(username)
    tmp = path + ".restore.tmp"
    with STATE_LOCKS[username]:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)


def restore_state_from_redis():
    """
    Runs once at startup, before any checking begins. For every
    account with no local state file, loads the saved copy from
    Redis. Returns a one-line summary for the startup message.
    """
    if not REDIS_ENABLED:
        return "💾 Saved memory: OFF (a restart forgets everything)"

    needed = [u for u in USERNAMES if not os.path.exists(state_file(u))]

    if not needed:
        return "💾 Saved memory: on (kept the local copy)"

    values = None

    for attempt in range(1, 4):
        try:
            values = redis_command("MGET", *[redis_key(u) for u in needed])
            break
        except Exception as e:
            print(f"[memory] restore attempt {attempt}/3 failed: {e}",
                  flush=True)
            time.sleep(2 * attempt)

    if not isinstance(values, list):
        # Couldn't read the saved copy. Run without it, and do NOT
        # write to Redis, or a fresh empty start could overwrite it.
        PUSH_BLOCKED.update(needed)
        return ("⚠️ Saved memory: couldn't reach Upstash. Running without "
                "it until the next restart")

    restored_accounts = 0
    restored_videos = 0

    for username, text in zip(needed, values):
        if not text:
            continue

        try:
            data = json.loads(text)
            if not isinstance(data, list):
                raise ValueError("not a list")
        except Exception as e:
            PUSH_BLOCKED.add(username)
            print(f"[memory] @{username}: saved data unreadable ({e}); "
                  f"leaving it alone", flush=True)
            continue

        _write_state_text(username, text)
        restored_accounts += 1
        restored_videos += len(data)

        print(f"[memory] @{username}: restored {len(data)} videos",
              flush=True)

    if restored_accounts == 0:
        return "💾 Saved memory: on (nothing saved yet, starting fresh)"

    return (f"💾 Saved memory: restored {restored_videos} videos "
            f"for {restored_accounts} accounts")


def sync_dirty_states():
    """Copies every changed account's state to Redis in one request."""
    if not REDIS_ENABLED:
        return

    now = time.time()
    pending = []

    with STATE_DIRTY_LOCK:
        for username, urgent in list(STATE_DIRTY.items()):
            if username in PUSH_BLOCKED:
                del STATE_DIRTY[username]
                continue

            due = now - LAST_PUSH.get(username, 0) >= REDIS_LAZY_SYNC_SEC

            if urgent or due:
                pending.append(username)
                del STATE_DIRTY[username]

    if not pending:
        return

    commands = []
    included = []

    for username in pending:
        try:
            with STATE_LOCKS[username]:
                with open(state_file(username), "r", encoding="utf-8") as f:
                    text = f.read()
        except Exception as e:
            print(f"[memory] @{username}: couldn't read state to save: {e}",
                  flush=True)
            continue

        commands.append(["SET", redis_key(username), text])
        included.append(username)

    if not commands:
        return

    try:
        redis_pipeline(commands)
    except Exception as e:
        print(f"[memory] save failed: {e}; will retry", flush=True)
        with STATE_DIRTY_LOCK:
            for username in included:
                STATE_DIRTY[username] = True
        return

    for username in included:
        LAST_PUSH[username] = time.time()


def last_ok_key():
    return f"{REDIS_KEY_PREFIX}__last_ok__"


def load_last_ok():
    """Loads the saved last-check times. Runs once at startup."""
    if not REDIS_ENABLED:
        return

    for attempt in range(1, 4):
        try:
            text = redis_command("GET", last_ok_key())
            saved = json.loads(text) if text else {}
            with LAST_OK_LOCK:
                for username in USERNAMES:
                    if username in saved:
                        LAST_OK[username] = float(saved[username])
            return
        except Exception as e:
            print(f"[memory] last-check times attempt {attempt}/3 "
                  f"failed: {e}", flush=True)
            time.sleep(2 * attempt)

    # Don't overwrite the saved times with an empty start.
    LAST_OK_BLOCKED.set()


def save_last_ok():
    if not REDIS_ENABLED or LAST_OK_BLOCKED.is_set():
        return
    with LAST_OK_LOCK:
        text = json.dumps(LAST_OK)
    redis_command("SET", last_ok_key(), text)


def format_duration(seconds):
    hours = seconds / 3600
    if hours >= 48:
        return f"{hours / 24:.0f} days"
    if hours >= 2:
        return f"{hours:.0f} hours"
    return f"{seconds / 60:.0f} minutes"


def stuck_accounts(now=None):
    """Accounts with no successful check for STUCK_ALERT_HOURS."""
    now = now or time.time()
    limit = STUCK_ALERT_HOURS * 3600
    with LAST_OK_LOCK:
        return {
            u for u in USERNAMES
            if now - max(LAST_OK.get(u, 0), STARTED_AT) > limit
        }


def stuck_message(new, recovered):
    lines = []
    if new:
        names = ", ".join("@" + u for u in sorted(new))
        lines.append(
            f"⚠️ I haven't been able to check {names} for over "
            f"{STUCK_ALERT_HOURS} hours."
        )
        if len(new) == len(USERNAMES):
            lines.append(
                "It's every account, so TikTok is probably blocking me or "
                "changed something. I've slowed down and will catch up when "
                "it works again. If it doesn't clear in a day, "
                "on Render try Manual Deploy > Clear build cache & deploy, "
                "which updates the TikTok tool."
            )
        else:
            lines.append("The account may be private, renamed or removed.")
    if recovered:
        names = ", ".join("@" + u for u in sorted(recovered))
        lines.append(f"✅ Checking {names} works again.")
    return "\n".join(lines)


def health_worker():
    """Saves last-check times and warns when accounts stop working."""
    STATE_READY.wait()
    alerted = set()

    while True:
        time.sleep(LAST_OK_SAVE_EVERY_SEC)

        try:
            save_last_ok()
        except Exception as e:
            print(f"[memory] saving last-check times failed: {e}", flush=True)

        try:
            stuck = stuck_accounts()
            if stuck != alerted and tg_send_text(
                stuck_message(stuck - alerted, alerted - stuck)
            ):
                alerted = stuck
        except Exception as e:
            print(f"[health] error: {e}", flush=True)


def state_sync_worker():
    STATE_READY.wait()

    while True:
        time.sleep(REDIS_SYNC_EVERY_SEC)

        try:
            sync_dirty_states()
        except Exception as e:
            print(f"[memory] sync error: {e}", flush=True)


# ============================================================
# TIKTOK LOOKUP
# ============================================================

def latest_items(username, timing=None):
    """
    Lists the newest videos for an account.

    If a dict is passed as `timing`, it is filled with:
      waited  - seconds spent queued for a yt-dlp slot
      ran     - seconds yt-dlp actually ran
      status  - "ok", "timeout" or "failed"
    """
    if timing is None:
        timing = {}

    channel_id = CHANNEL_IDS.get(username) if USE_FLAT_PLAYLIST else None

    if channel_id:
        url = f"tiktokuser:{channel_id}"
    else:
        url = f"https://www.tiktok.com/@{username}"

    cmd = ["-j"]
    if USE_FLAT_PLAYLIST:
        cmd.append("--flat-playlist")
    cmd += [
        "--playlist-end", str(CHECK_BATCH),
        "--user-agent", "Mozilla/5.0",
        url,
    ]

    queued_at = time.time()
    start = queued_at

    try:
        with CHECK_SEMAPHORE:
            start = time.time()
            timing["waited"] = start - queued_at

            p = run_ytdlp(cmd, ACCOUNT_CHECK_TIMEOUT_SEC, check=True)

        timing["ran"] = time.time() - start

        items = []

        for line in p.stdout.splitlines():
            try:
                obj = json.loads(line)
            except Exception:
                continue

            vid_id = obj.get("id")
            vid_url = f"https://www.tiktok.com/@{username}/video/{vid_id}"
            title = obj.get("title") or ""

            found_id = str(obj.get("channel_id") or "")
            if re.fullmatch(r"MS4wLjABAAAA[\w-]{64}", found_id):
                CHANNEL_IDS[username] = found_id

            if vid_id:
                items.append({
                    "id": str(vid_id),
                    "url": vid_url,
                    "title": title,
                })

        timing["status"] = "ok"

        print(
            f"[check] @{username}: {len(items)} videos, "
            f"waited {timing['waited']:.1f}s, ran {timing['ran']:.1f}s",
            flush=True,
        )

        return items

    except subprocess.TimeoutExpired:
        timing["ran"] = time.time() - start
        timing["status"] = "timeout"
        print(
            f"[check] @{username}: timeout after "
            f"{timing['ran']:.1f}s of running "
            f"(waited {timing.get('waited', 0):.1f}s)",
            flush=True,
        )
        return []

    except Exception as e:
        timing["ran"] = time.time() - start
        timing["status"] = "failed"

        detail = str(e)
        stderr = getattr(e, "stderr", "") or ""
        if stderr.strip():
            detail = stderr.strip().splitlines()[-1][:200]

        print(
            f"[check] @{username}: failed after "
            f"{timing['ran']:.1f}s: {detail}",
            flush=True,
        )
        return []


# ============================================================
# DELETION CHECK
# ============================================================

REMOVED_PHRASES = [
    "video currently unavailable",
    "this post is unavailable",
    "content isn't available",
    "content unavailable",
    "video not available",
    "removed by the creator",
]


def video_still_exists(url):
    """
    Returns "exists", "refused" or "unknown".

    "refused" means TikTok wouldn't show this video. That can be a deleted
    video OR a block: TikTok uses the same answer (status 10204, which
    yt-dlp words as "Your IP address is blocked") for both, so
    confirm_deletion has to work out which one it is.
    """
    cmd = [
        "-j",
        "--user-agent", "Mozilla/5.0",
        url,
    ]

    try:
        with BACKGROUND_SEMAPHORE:
            p = run_ytdlp(cmd, 30)
    except Exception:
        return "unknown"

    if p.returncode == 0:
        return "exists"

    err = ((p.stderr or "") + "\n" + (p.stdout or "")).lower()

    # Status 0 or below is a broken answer, not a missing video.
    if re.search(r"status code (0|-\d+)\b", err):
        return "unknown"

    if "ip address is blocked" in err or any(
        phrase in err for phrase in REMOVED_PHRASES
    ):
        return "refused"

    # Private accounts, rate limits, blocks, etc. are not proof
    # that the video was deleted.
    return "unknown"


def tiktok_blocking():
    """True after a spotted block, or when half the accounts keep failing."""
    if time.time() < DELETE_PAUSED_UNTIL[0]:
        return True
    failing = sum(1 for u in USERNAMES if FAILS.get(u, 0) >= 2)
    return failing >= max(1, (len(USERNAMES) + 1) // 2)


def next_interval(username):
    """Seconds until the next check; grows while checks keep failing."""
    fails = FAILS.get(username, 0)
    if fails < 2:
        return CHECK_EVERY_SEC
    return max(
        CHECK_EVERY_SEC,
        min(MAX_BACKOFF_SEC, CHECK_EVERY_SEC * 2 ** min(fails - 1, 10)),
    )


def confirm_deletion(username, video_id, url):
    """
    Returns "exists", "deleted", "blocked" or "unknown".

    A refused video only counts as deleted if another video from the same
    account still opens (so we aren't blocked), it isn't in the account's
    newest list, and it is refused DELETE_FAIL_THRESHOLD times in a row.
    """
    result = video_still_exists(url)
    if result != "refused":
        return result

    latest = LATEST.get(username, {})
    if video_id in latest:
        return "exists"

    # The newest video that isn't this one.
    others = sorted((i for i in latest if i.isdigit()), key=int, reverse=True)
    if not others:
        return "blocked"

    if video_still_exists(latest[others[0]]) != "exists":
        DELETE_PAUSED_UNTIL[0] = time.time() + MAX_BACKOFF_SEC
        print(f"[delete] @{username}: other videos are refused too, so this "
              f"looks like a block; pausing deletion checks", flush=True)
        return "blocked"

    for _ in range(DELETE_FAIL_THRESHOLD - 1):
        time.sleep(DELETE_CONFIRM_DELAY_SEC)
        result = video_still_exists(url)
        if result != "refused":
            return result

    return "deleted"


def check_one_deletion(username, video_id, url):
    """Checks one video and sends the alert if it is gone."""
    result = confirm_deletion(username, video_id, url)
    alert = None

    with STATE_LOCKS[username]:
        state = _load_state_unlocked(username)

        for entry in state:
            if entry.get("id") == video_id:
                if entry.get("deleted"):
                    return
                alert = apply_deletion_result(entry, result, username)
                _save_state_unlocked(username, state, urgent=bool(alert))
                break

    # If Telegram didn't get the alert, undo it so it is tried again.
    if alert and not tg_send_text(alert):
        with STATE_LOCKS[username]:
            state = _load_state_unlocked(username)
            for entry in state:
                if entry.get("id") == video_id:
                    entry["deleted"] = False
                    _save_state_unlocked(username, state)
                    break


MISSING_CHECKED = {}   # video id -> time of its last quick check


def find_missing_videos(items, state):
    """
    Announced videos that should be in the newest list but aren't.
    Up to 3 listed videos can be old pinned ones, so those are ignored
    when working out how far back the list goes.
    """
    listed = set()
    for item in items:
        try:
            listed.add(int(item["id"]))
        except ValueError:
            return []

    if len(listed) < 5:
        return []

    oldest = sorted(listed, reverse=True)[len(listed) - 4]

    return [
        e for e in state
        if e.get("announced", True) and not e.get("deleted")
        and e.get("url") and str(e.get("id")).isdigit()
        and int(e["id"]) > oldest and int(e["id"]) not in listed
    ]


def check_missing_videos(username, items):
    """Quickly checks videos that vanished from the account's list."""
    if tiktok_blocking():
        return

    now = time.time()

    with STATE_LOCKS[username]:
        missing = find_missing_videos(items, _load_state_unlocked(username))

    for video_id, checked in list(MISSING_CHECKED.items()):
        if now - checked > MISSING_RECHECK_SEC:
            MISSING_CHECKED.pop(video_id, None)

    due = [e for e in missing if e["id"] not in MISSING_CHECKED]

    if not due:
        return

    for entry in due:
        MISSING_CHECKED[entry["id"]] = now

    def run():
        for entry in due:
            print(f"[delete] @{username} {entry['id']}: missing from the "
                  f"list; checking now", flush=True)
            try:
                check_one_deletion(username, entry["id"], entry["url"])
            except Exception as e:
                print(f"[delete] @{username}: error: {e}", flush=True)

    threading.Thread(
        target=run, daemon=True, name=f"missing-{username}"
    ).start()


def apply_deletion_result(entry, result, username):
    """Updates the entry in place. Returns an alert message or None."""
    entry["last_delete_check"] = time.time()

    title = entry.get("title", "")
    url = entry.get("url", "")

    if result == "exists":
        entry["fail_count"] = 0
        entry["unknown_count"] = 0
        return None

    if result == "deleted":
        # confirm_deletion has already re-checked this.
        entry["deleted"] = True
        print(f"[delete] @{username} {entry['id']}: confirmed deleted",
              flush=True)
        return f"🗑️ Video deleted by @{username}\n{title}\n{url}"

    # A block says nothing about the video, so it never counts.
    if result == "blocked" or tiktok_blocking():
        return None

    # result == "unknown"
    entry["unknown_count"] = entry.get("unknown_count", 0) + 1

    if entry["unknown_count"] >= UNKNOWN_FAIL_THRESHOLD:
        entry["deleted"] = True
        print(f"[delete] @{username} {entry['id']}: marked likely deleted "
              f"after repeated unknown errors", flush=True)
        return (
            f"🗑️ Video likely deleted by @{username} "
            f"(unconfirmed - repeated errors, not a direct removal "
            f"message)\n{title}\n{url}"
        )

    return None


# ============================================================
# DELIVERY
# ============================================================

def queue_delivery(username, video_id):
    key = (username, video_id)

    with DELIVERY_QUEUED_LOCK:
        if key in DELIVERY_QUEUED:
            return False
        DELIVERY_QUEUED.add(key)

    try:
        threading.Thread(
            target=delivery_job,
            args=(username, video_id),
            daemon=True,
            name=f"delivery-{username}-{video_id}",
        ).start()
        return True
    except Exception:
        with DELIVERY_QUEUED_LOCK:
            DELIVERY_QUEUED.discard(key)
        return False


def record_delivery_failure(username, video_id, permanent=False):
    """
    Records a failed delivery. Returns one of:
      "deleted"  - video was deleted, nothing more to do
      "gave_up"  - too many failures (or permanent); stop retrying
      "retry"    - a retry has been scheduled
      "missing"  - state entry not found
    """
    with STATE_LOCKS[username]:
        state = _load_state_unlocked(username)

        for entry in state:
            if entry.get("id") != video_id:
                continue

            if entry.get("deleted"):
                return "deleted"

            entry["delivery_attempts"] = entry.get("delivery_attempts", 0) + 1

            if permanent or entry["delivery_attempts"] >= MAX_DELIVERY_ATTEMPTS:
                # video_sent=True just means "stop retrying".
                entry["video_sent"] = True
                entry["delivery_retry_after"] = 0
                outcome = "gave_up"
            else:
                entry["video_sent"] = False
                entry["delivery_retry_after"] = (
                    time.time() + DELIVERY_RETRY_DELAY_SEC
                )
                outcome = "retry"

            _save_state_unlocked(username, state)
            return outcome

    return "missing"


def handle_delivery_failure(username, video_id, url, reason, permanent=False):
    outcome = record_delivery_failure(username, video_id, permanent)

    if outcome == "deleted":
        print(f"[delivery] @{username} {video_id}: deleted; delivery stopped",
              flush=True)

    elif outcome == "gave_up":
        print(f"[delivery] @{username} {video_id}: giving up ({reason})",
              flush=True)
        tg_send_text(
            f"⚠️ Couldn't deliver the video from @{username} ({reason}). "
            f"You have the link:\n{url}"
        )

    elif outcome == "retry":
        print(f"[delivery] @{username} {video_id}: {reason}; retry scheduled",
              flush=True)

    else:
        print(f"[delivery] @{username} {video_id}: state entry missing",
              flush=True)


def mark_delivered(username, video_id):
    with STATE_LOCKS[username]:
        state = _load_state_unlocked(username)

        for entry in state:
            if entry.get("id") == video_id:
                if entry.get("deleted"):
                    return False
                entry["video_sent"] = True
                entry["delivery_retry_after"] = 0
                _save_state_unlocked(username, state)
                return True

    return False


def delivery_job(username, video_id):
    key = (username, video_id)
    path = None

    try:
        item = get_entry(username, video_id)

        if item is None:
            print(f"[delivery] @{username} {video_id}: state entry missing",
                  flush=True)
            return

        if item.get("deleted"):
            print(f"[delivery] @{username} {video_id}: deleted; "
                  f"delivery stopped", flush=True)
            return

        if item.get("video_sent"):
            return

        url = item.get("url", "")
        title = item.get("title", "")

        if not url:
            print(f"[delivery] @{username} {video_id}: no URL", flush=True)
            return

        # ---------------- Download ----------------
        for attempt in range(1, DOWNLOAD_ATTEMPTS_PER_JOB + 1):
            start = time.time()

            print(f"[delivery] @{username} {video_id}: download attempt "
                  f"{attempt}/{DOWNLOAD_ATTEMPTS_PER_JOB}", flush=True)

            future = DOWNLOAD_EXECUTOR.submit(download_video, url)

            try:
                path = future.result(timeout=DOWNLOAD_QUEUE_WAIT_TIMEOUT_SEC)
            except Exception as e:
                print(f"[delivery] @{username} {video_id}: download "
                      f"exception: {type(e).__name__}: {e}", flush=True)
                path = None

            elapsed = time.time() - start

            if path:
                print(f"[delivery] @{username} {video_id}: download success "
                      f"in {elapsed:.1f}s", flush=True)
                break

            print(f"[delivery] @{username} {video_id}: download failed "
                  f"after {elapsed:.1f}s", flush=True)

            if attempt < DOWNLOAD_ATTEMPTS_PER_JOB:
                time.sleep(1)

        if not path:
            handle_delivery_failure(username, video_id, url,
                                    "download failed")
            return

        # Telegram bots can't upload files over 50 MB. Retrying
        # would never help, so stop right away.
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0

        if size > TELEGRAM_MAX_UPLOAD_BYTES:
            handle_delivery_failure(
                username, video_id, url,
                f"file is {size / 1024 / 1024:.0f} MB, over Telegram's "
                f"50 MB bot limit",
                permanent=True,
            )
            return

        # ---------------- Upload ----------------
        caption = (
            f"🎬 New video from @{username}\n"
            f"{title}\n"
            f"{url}"
        )

        uploaded = False

        for attempt in range(1, UPLOAD_ATTEMPTS_PER_JOB + 1):
            current = get_entry(username, video_id)

            if current is None or current.get("deleted"):
                print(f"[delivery] @{username} {video_id}: deleted or "
                      f"missing before upload; delivery stopped", flush=True)
                return

            start = time.time()

            print(f"[delivery] @{username} {video_id}: upload attempt "
                  f"{attempt}/{UPLOAD_ATTEMPTS_PER_JOB}", flush=True)

            future = UPLOAD_EXECUTOR.submit(tg_send_video, path, caption)

            try:
                uploaded = future.result(timeout=UPLOAD_QUEUE_WAIT_TIMEOUT_SEC)
            except Exception as e:
                print(f"[delivery] @{username} {video_id}: upload "
                      f"exception: {e}", flush=True)
                uploaded = False

            elapsed = time.time() - start

            if uploaded:
                print(f"[delivery] @{username} {video_id}: Telegram upload "
                      f"finished in {elapsed:.1f}s", flush=True)
                break

            print(f"[delivery] @{username} {video_id}: upload failed "
                  f"after {elapsed:.1f}s", flush=True)

            if attempt < UPLOAD_ATTEMPTS_PER_JOB:
                time.sleep(1)

        if not uploaded:
            handle_delivery_failure(username, video_id, url, "upload failed")
            return

        mark_delivered(username, video_id)

        print(f"[delivery] @{username} {video_id}: delivery complete",
              flush=True)

    except Exception as e:
        print(f"[delivery] @{username} {video_id}: unexpected error: {e}",
              flush=True)

    finally:
        if path:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)

        with DELIVERY_QUEUED_LOCK:
            DELIVERY_QUEUED.discard(key)


def video_age_hours(video_id):
    """
    TikTok video IDs start with the creation time (unix seconds) in
    their top 32 bits. Returns the video's age in hours, or None if
    it can't be worked out (then the video is treated as new).
    """
    try:
        created = int(video_id) >> 32
    except (TypeError, ValueError):
        return None

    now = time.time()

    # Sanity check: after 2016 and not in the future.
    if created < 1451606400 or created > now + 86400:
        return None

    return (now - created) / 3600


# ============================================================
# NORMAL ACCOUNT CHECK
# ============================================================

def process_account(username):
    if not ACCOUNT_LOCKS[username].acquire(blocking=False):
        print(f"[check] @{username}: previous check still running; "
              f"skipping this cycle", flush=True)
        return

    try:
        items = latest_items(username)

        if not items:
            FAILS[username] = FAILS.get(username, 0) + 1
            if FAILS[username] % 3 == 0:
                # In case the saved account ID is the problem.
                CHANNEL_IDS.pop(username, None)
            if FAILS[username] >= 2:
                print(f"[check] @{username}: {FAILS[username]} failed checks "
                      f"in a row; next try in "
                      f"{next_interval(username)}s", flush=True)
            return

        FAILS[username] = 0
        checked_at = time.time()
        LATEST[username] = {i["id"]: i["url"] for i in items}

        check_missing_videos(username, items)

        with LAST_OK_LOCK:
            previous_ok = LAST_OK.get(username)

        # Videos to announce with just the link (big catch-ups).
        link_only = set()

        with STATE_LOCKS[username]:
            state = _load_state_unlocked(username)

            # ------------------------------------------------
            # Empty state = first run for this account, or
            # Render wiped /tmp. Record what's already there
            # silently so a restart doesn't replay old videos.
            # (Anything posted while the bot was down is
            # skipped - that's the tradeoff.)
            # ------------------------------------------------
            if not state:
                now = time.time()

                for item in items:
                    state.append(make_entry(
                        item["id"], item["url"], item["title"],
                        video_sent=True,
                        last_delete_check=now,
                        announced=False,
                    ))

                _save_state_unlocked(username, state)

                print(f"[new] @{username}: no saved state; silently "
                      f"recorded {len(items)} existing videos, "
                      f"announced none", flush=True)

                with LAST_OK_LOCK:
                    LAST_OK[username] = checked_at
                return

            known = {str(e.get("id")) for e in state if e.get("id")}

            new_items = [i for i in items if i["id"] not in known]

            # Old-video guard: something made days ago that just showed
            # up in the list (pinned, or moved up after a deletion) is
            # not a new post. Record it silently.
            # If the last good check was longer ago than the limit, look
            # back to that check instead, so nothing is missed.
            max_age = MAX_NEW_VIDEO_AGE_HOURS
            if previous_ok:
                max_age = max(
                    max_age,
                    (checked_at - previous_ok) / 3600 + CATCH_UP_MARGIN_HOURS,
                )

            if MAX_NEW_VIDEO_AGE_HOURS > 0 and new_items:
                fresh = []
                stale = []

                for item in new_items:
                    age = video_age_hours(item["id"])

                    if age is not None and age > max_age:
                        stale.append((item, age))
                    else:
                        fresh.append(item)

                if stale:
                    now = time.time()

                    for item, age in stale:
                        print(f"[new] @{username} {item['id']}: made "
                              f"{age / 24:.1f} days ago, not a new post; "
                              f"recorded silently", flush=True)

                        state.append(make_entry(
                            item["id"], item["url"], item["title"],
                            video_sent=True,
                            last_delete_check=now,
                            announced=False,
                        ))

                    _save_state_unlocked(username, state)

                new_items = fresh

            # Catching up on several posts: send every link, but only
            # download the newest few so the bot isn't overloaded.
            if previous_ok and len(new_items) > MAX_NEW_ITEMS_PER_CYCLE:
                link_only = {
                    i["id"] for i in new_items[MAX_NEW_ITEMS_PER_CYCLE:]
                }

            # Backlog guard (no record of the last check): announce only
            # the newest few.
            elif len(new_items) > MAX_NEW_ITEMS_PER_CYCLE:
                overflow = new_items[MAX_NEW_ITEMS_PER_CYCLE:]
                new_items = new_items[:MAX_NEW_ITEMS_PER_CYCLE]

                print(f"[new] @{username}: {len(overflow) + len(new_items)} "
                      f"items appeared new at once (likely backlog); "
                      f"announcing only the {len(new_items)} newest",
                      flush=True)

                now = time.time()

                for item in overflow:
                    state.append(make_entry(
                        item["id"], item["url"], item["title"],
                        video_sent=True,
                        last_delete_check=now,
                        announced=False,
                    ))

                _save_state_unlocked(username, state)

        all_sent = True

        # Send links (oldest first). Network calls happen
        # outside the state lock.
        for item in reversed(new_items):
            video_id = item["id"]
            url = item["url"]
            title = item["title"]

            caption = (
                f"🎬 New video from @{username}\n"
                f"{title}\n"
                f"{url}"
            )

            t0 = time.time()

            if not tg_send_text(caption):
                print(f"[new] @{username} {video_id}: link send failed "
                      f"after {time.time() - t0:.1f}s; will retry",
                      flush=True)
                all_sent = False
                continue

            print(f"[new] @{username} {video_id}: link sent in "
                  f"{time.time() - t0:.1f}s", flush=True)

            already_saved = False

            with STATE_LOCKS[username]:
                state = _load_state_unlocked(username)

                if any(e.get("id") == video_id for e in state):
                    already_saved = True
                else:
                    state.append(make_entry(
                        video_id, url, title,
                        video_sent=video_id in link_only,
                        last_delete_check=time.time(),
                    ))
                    _save_state_unlocked(username, state)

            if already_saved or video_id in link_only:
                continue

            queue_delivery(username, video_id)

        # Only move the time forward once every link got through, so a
        # failed one is still picked up next time.
        if all_sent:
            with LAST_OK_LOCK:
                LAST_OK[username] = checked_at

    finally:
        ACCOUNT_LOCKS[username].release()


# ============================================================
# DELETION CHECK FOR ONE ACCOUNT
# ============================================================

def check_deletions_for_account(username):
    if not DELETION_LOCKS[username].acquire(blocking=False):
        print(f"[delete] @{username}: sweep already running; skipping",
              flush=True)
        return

    try:
        with STATE_LOCKS[username]:
            state = _load_state_unlocked(username)

            # Only videos you were actually told about.
            candidates = [
                dict(e) for e in state
                if not e.get("deleted")
                and e.get("url")
                and e.get("announced", True)
            ]

        candidates.sort(key=lambda e: e.get("last_delete_check", 0))
        candidates = candidates[:DELETE_CHECK_MAX_PER_CYCLE]

        for index, item in enumerate(candidates):
            if tiktok_blocking():
                print("[delete] TikTok is blocking checks; pausing deletion "
                      "checks", flush=True)
                break

            last = item.get("last_delete_check", 0)

            # Don't check a video that was only just posted/checked.
            if last and time.time() - last < 120:
                continue

            check_one_deletion(username, item["id"], item["url"])

            if index < len(candidates) - 1:
                time.sleep(DELETE_CHECK_DELAY_SEC)

    finally:
        DELETION_LOCKS[username].release()


# ============================================================
# BACKGROUND WORKERS
# ============================================================

def delivery_retry_worker():
    STATE_READY.wait()

    while True:
        try:
            now = time.time()

            for username in USERNAMES:
                with STATE_LOCKS[username]:
                    state = _load_state_unlocked(username)

                    to_retry = [
                        e["id"] for e in state
                        if e.get("id")
                        and not e.get("deleted")
                        and not e.get("video_sent")
                        and e.get("url")
                        and e.get("delivery_retry_after", 0) <= now
                    ]

                for video_id in to_retry:
                    queue_delivery(username, video_id)

        except Exception as e:
            print(f"[retry-worker] error: {e}", flush=True)

        time.sleep(DELIVERY_RETRY_SCAN_SEC)


def deletion_worker():
    STATE_READY.wait()

    # Let startup settle before the first sweep.
    time.sleep(DELETE_CHECK_EVERY_SEC)

    while True:
        cycle_start = time.time()

        for username in USERNAMES:
            try:
                check_deletions_for_account(username)
            except Exception as e:
                print(f"[delete] @{username}: error: {e}", flush=True)

        elapsed = time.time() - cycle_start
        time.sleep(max(1, DELETE_CHECK_EVERY_SEC - elapsed))


def account_worker(username):
    print(f"[worker] started for @{username}", flush=True)

    # Don't check anything until saved state has been restored.
    STATE_READY.wait()

    # Optional: spread accounts across the interval (STAGGER_CHECKS=1).
    # Default is off, so all accounts are checked at the same moment.
    if STAGGER_CHECKS:
        time.sleep(
            USERNAMES.index(username) * CHECK_EVERY_SEC / len(USERNAMES)
        )

    next_check = time.time()

    while True:
        try:
            if time.time() >= next_check:
                process_account(username)

                interval = next_interval(username)
                next_check += interval

                # If a check ran long, don't pile up catch-up checks.
                if next_check <= time.time():
                    next_check = time.time() + interval

        except Exception as e:
            print(f"[worker] @{username}: error: {e}", flush=True)
            next_check = time.time() + CHECK_EVERY_SEC

        time.sleep(min(max(0.2, next_check - time.time()), 1.0))


# ============================================================
# ADMIN AUTH
# ============================================================

def admin_authorized():
    supplied = request.args.get("key", "")
    return hmac.compare_digest(supplied.encode(), ADMIN_KEY.encode())


# ============================================================
# FLASK ROUTES
# ============================================================

@app.get("/")
def health():
    return "ok"


@app.get("/health")
def health_check():
    return jsonify({
        "status": "ok",
        "accounts": USERNAMES,
        "saved_memory": "on" if REDIS_ENABLED else "off",
    })


@app.get("/debug_check_speed")
def debug_check_speed():
    """
    Timing test only. Touches no state and sends nothing to Telegram.

      /debug_check_speed?key=KEY&account=USERNAME   (recommended)
      /debug_check_speed?key=KEY                    (all accounts, slow)

    Read "ran_sec" for the true yt-dlp time. "waited_sec" is just
    time spent queued behind other checks.
    """
    if not admin_authorized():
        return "forbidden", 403

    only_account = request.args.get("account")
    targets = [only_account] if only_account else USERNAMES

    results = []

    for username in targets:
        if username not in USERNAMES:
            results.append({
                "account": username,
                "error": "not a configured account",
            })
            continue

        timing = {}
        items = latest_items(username, timing)

        results.append({
            "account": username,
            "status": timing.get("status", "unknown"),
            "waited_sec": round(timing.get("waited", 0), 2),
            "ran_sec": round(timing.get("ran", 0), 2),
            "videos_found": len(items),
        })

    return jsonify({
        "check_concurrency": CHECK_CONCURRENCY,
        "background_concurrency": BACKGROUND_CONCURRENCY,
        "check_batch": CHECK_BATCH,
        "flat_playlist": USE_FLAT_PLAYLIST,
        "results": results,
    })


@app.get("/check")
def check_now():
    if not admin_authorized():
        return "forbidden", 403

    for username in USERNAMES:
        threading.Thread(
            target=process_account,
            args=(username,),
            daemon=True,
            name=f"manual-check-{username}",
        ).start()

    return jsonify({"status": "checks_started", "accounts": USERNAMES})


@app.get("/check_deletions")
def check_deletions_now():
    if not admin_authorized():
        return "forbidden", 403

    for username in USERNAMES:
        threading.Thread(
            target=check_deletions_for_account,
            args=(username,),
            daemon=True,
            name=f"manual-delete-{username}",
        ).start()

    return jsonify({
        "status": "deletion_checks_started",
        "accounts": USERNAMES,
    })


# ============================================================
# STARTUP
# ============================================================

def startup_sequence():
    try:
        summary = restore_state_from_redis()
    except Exception as e:
        PUSH_BLOCKED.update(USERNAMES)
        summary = "⚠️ Saved memory: restore failed, running without it"
        print(f"[memory] restore error: {e}", flush=True)

    load_last_ok()

    with LAST_OK_LOCK:
        last_seen = max(LAST_OK.values(), default=0)

    offline = time.time() - last_seen

    if last_seen and offline > OFFLINE_NOTICE_SEC:
        summary += (f"\n⏰ I was offline for about {format_duration(offline)}. "
                    f"Catching up on what you missed.")

    STATE_READY.set()

    print(f"[memory] {summary}", flush=True)

    tg_send_text(
        f"👋 Bot online. Watching: "
        f"{', '.join('@' + u for u in USERNAMES)}\n{summary}"
    )


def start_background_workers():
    for username in USERNAMES:
        threading.Thread(
            target=account_worker,
            args=(username,),
            daemon=True,
            name=f"account-{username}",
        ).start()

    threading.Thread(
        target=delivery_retry_worker, daemon=True, name="delivery-retry"
    ).start()

    threading.Thread(
        target=deletion_worker, daemon=True, name="deletion"
    ).start()

    # Copies changed state to Redis every few seconds.
    threading.Thread(
        target=state_sync_worker, daemon=True, name="state-sync"
    ).start()

    # Saves last-check times and warns if accounts stop working.
    threading.Thread(
        target=health_worker, daemon=True, name="health"
    ).start()

    # Restore saved state first, then let the workers start, then
    # send one line so you can tell when the bot (re)started.
    threading.Thread(
        target=startup_sequence, daemon=True, name="startup"
    ).start()

    print(f"[startup] started workers for {len(USERNAMES)} accounts",
          flush=True)


if __name__ == "__main__":
    start_background_workers()

    port = int(os.environ.get("PORT", "10000"))

    # threaded=True: without it, Flask's dev server handles one HTTP
    # request at a time. A slow request (e.g. /debug_check_speed with
    # no &account=, which checks all 7 accounts one by one) would
    # otherwise block the health-check ping and could make Render's
    # proxy think the service is down.
    app.run(host="0.0.0.0", port=port, threaded=True)
