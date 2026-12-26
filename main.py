"""
TikTok -> Telegram bot

  * Checks 7 accounts every 10 seconds, or fewer accounts even faster.
  * New post: sends the link straight away, then the video.
  * Deleted post: sends a message.
  * If TikTok pushes back it slows down by itself, then speeds up again.
  * After being off, it catches up on what it missed.
  * Counts the data it sends and slows down before Render's free limit.

Render settings (Environment):
  BOT_TOKEN, CHAT_ID, TIKTOK_USERNAMES (comma separated)
  UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN  (saved memory)
Optional:
  ADMIN_KEY                 turns on /check?key=... and /check_deletions?key=...
  MAX_NEW_VIDEO_AGE_HOURS   default 24
  CHECK_EVERY_SEC   leave out to let the bot pick (see below)

requirements.txt:  flask, requests, yt-dlp
Start command:     python main.py
"""

import calendar
import hmac
import io
import json
import os
import re
import shutil
import signal
import tempfile
import threading
import time
from collections import deque
from itertools import islice
from queue import Queue

import requests
import yt_dlp
from flask import Flask, jsonify, request

# ------------------------------------------------------------ settings

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
USERNAMES = list(dict.fromkeys(
    u.strip().lstrip("@")
    for u in os.environ["TIKTOK_USERNAMES"].split(",") if u.strip()
))
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip()
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "")   # set by Render
REDIS_PREFIX = os.environ.get("REDIS_KEY_PREFIX", "tiktokbot:state:")

TELEGRAM = f"https://api.telegram.org/bot{BOT_TOKEN}"

# Fewer accounts = faster checks, for the same total traffic to TikTok:
# 7 accounts every 10s, 5 every 7s, 4 every 6s, 3 or fewer every 5s.
AUTO_CHECK_EVERY = max(5, round(len(USERNAMES) * 10 / 7))
try:
    CHECK_EVERY = max(5, int(os.environ["CHECK_EVERY_SEC"]))
except (KeyError, ValueError):
    CHECK_EVERY = AUTO_CHECK_EVERY

CHECK_THREADS = 2
LIST_SIZE = 12              # newest videos looked at (fits in one request)
SLOWEST_PACE = 60           # slowest speed when TikTok refuses a lot
MAX_BACKOFF = 900           # longest wait for an account that keeps failing
try:                        # older "new" videos are pinned/reshuffled ones
    MAX_AGE_HOURS = int(os.environ["MAX_NEW_VIDEO_AGE_HOURS"]) or 10 ** 6
except (KeyError, ValueError):
    MAX_AGE_HOURS = 24
VIDEOS_PER_CATCH_UP = 3     # after downtime: all links, this many videos
KEEP_PER_ACCOUNT = 500

DATA_LIMIT_GB = 4.5         # Render's free plan includes 5 GB out a month
DATA_HARD_LIMIT_GB = 4.8    # past this, links only until next month

DOWNLOAD_TRIES = 5
DOWNLOAD_LIMIT_SEC = 120
TELEGRAM_MAX_BYTES = 50 * 1024 * 1024

SWEEP_EVERY = 600           # look through each account's older videos
SWEEP_DEPTH = 150           # this many back (15 videos per request)
DELETE_GAP = 30             # even older videos are opened one at a time
DELETE_REPEAT = 3600
LIKELY_AFTER = 30           # errors in a row before "likely deleted"
VANISHED_REPEAT = 300
CONFIRM_GAP = 30            # wait between the checks that confirm a deletion
CONFIRM_TIMES = 3

STUCK_AFTER = 2 * 3600      # warn when an account can't be checked this long
OFFLINE_NOTICE = 1800
FROZEN_AFTER = 1200         # restart if no check has finished for this long

# --------------------------------------------------------------- state

LOCK = threading.RLock()
READY = threading.Event()
VIDEOS = {u: [] for u in USERNAMES}   # what we know, oldest first
LAST_OK = {}                          # time of each account's last good check
LISTED = {u: set() for u in USERNAMES}
ACCOUNT_ID = {}
FAILS = {u: 0 for u in USERNAMES}
DUE = {}
BUSY = set()
UNSAVED = set()
CAN_SAVE = [False]
DELETE_PAUSED_UNTIL = [0.0]
VANISHED_CHECKED = {}
VANISHED = Queue()
DOWNLOADS = Queue()
RECENT = deque(maxlen=60)
DOUBLINGS = [0]
DATA = {"month": "", "bytes": 0.0, "slow": 0, "seen": None}
STARTED = time.time()
LAST_FINISHED = [time.time()]
SWEEP_NOW = threading.Event()
VISITED = [time.time()]
LAST_VIDEO = {}


def log(tag, text):
    text = str(text).replace(BOT_TOKEN, "***")
    if REDIS_TOKEN:
        text = text.replace(REDIS_TOKEN, "***")
    print(f"[{tag}] {text}", flush=True)


def forever(function):
    """Runs a function again and again; an error never stops the bot."""
    def loop():
        READY.wait()
        while True:
            try:
                function()
            except Exception as e:
                log("error", f"{function.__name__}: {type(e).__name__}: {e}")
                time.sleep(5)
    return loop


def new_entry(video_id, url, title, announced, video_sent=True):
    return {
        "id": video_id, "url": url, "title": title, "deleted": False,
        "announced": announced, "video_sent": video_sent,
        "delivery_attempts": 0, "last_delete_check": time.time(),
        "unknown_count": 0,
    }


# -------------------------------------------------------- saved memory

def redis(*command):
    reply = requests.post(
        REDIS_URL, json=list(command), timeout=10,
        headers={"Authorization": f"Bearer {REDIS_TOKEN}"},
    )
    reply.raise_for_status()
    return reply.json().get("result")


def load_memory():
    if not (REDIS_URL and REDIS_TOKEN):
        return "💾 Saved memory: OFF (a restart forgets everything)"

    for attempt in range(5):
        try:
            keys = [REDIS_PREFIX + u for u in USERNAMES]
            *saved, times, data = redis(
                "MGET", *keys, REDIS_PREFIX + "__last_ok__",
                REDIS_PREFIX + "__data__")
            loaded = {u: json.loads(t) for u, t in zip(USERNAMES, saved) if t}
            times = json.loads(times) if times else {}
            data = json.loads(data) if data else {}
            break
        except Exception as e:
            log("memory", f"load failed, try {attempt + 1}/5: {e}")
            time.sleep(3)
    else:
        # Never save now: it would overwrite the good copy with nothing.
        return "⚠️ Couldn't load saved memory. Running without it for now."

    with LOCK:
        for user, videos in loaded.items():
            for v in videos:
                if isinstance(v, str):
                    v = {"id": v}
                entry = new_entry(str(v["id"]), "", "", True)
                entry.update(v)
                VIDEOS[user].append(entry)
        DATA.update(data)
        LAST_OK.update({u: t for u, t in times.items() if u in VIDEOS})
        CAN_SAVE[0] = True

    total = sum(len(v) for v in VIDEOS.values())
    return f"💾 Remembered {total} videos"


def save_memory(everything=False):
    if not CAN_SAVE[0]:
        return
    with LOCK:
        users = list(USERNAMES) if everything else list(UNSAVED)
        UNSAVED.difference_update(users)
        pairs = []
        for u in users:
            del VIDEOS[u][:-KEEP_PER_ACCOUNT]
            if VIDEOS[u]:
                pairs += [REDIS_PREFIX + u, json.dumps(VIDEOS[u])]
        times = json.dumps(LAST_OK)
        data = json.dumps({k: DATA[k] for k in ("month", "bytes")})
    if not users and not everything:
        return
    try:
        redis("MSET", *pairs, REDIS_PREFIX + "__last_ok__", times,
              REDIS_PREFIX + "__data__", data)
    except Exception:
        with LOCK:
            UNSAVED.update(users)
        raise


# ------------------------------------------------------------ telegram

def telegram_ok(reply, what):
    if reply.ok:
        return True
    log("telegram", f"{what}: HTTP {reply.status_code} {reply.text[:200]}")
    if reply.status_code == 429:
        try:
            wait = reply.json()["parameters"]["retry_after"]
        except Exception:
            wait = 5
        time.sleep(min(wait, 60))
    return False


def send_text(text):
    try:
        reply = requests.post(
            TELEGRAM + "/sendMessage", timeout=15,
            json={"chat_id": CHAT_ID, "text": text[:4000],
                  "disable_web_page_preview": True},
        )
        return telegram_ok(reply, "message")
    except Exception as e:
        log("telegram", f"message failed: {e}")
        return False


class VideoForm:
    """Upload form read from disk in pieces, so memory use stays small."""

    def __init__(self, file, fields):
        mark = os.urandom(16).hex()
        self.content_type = f"multipart/form-data; boundary={mark}"
        head = "".join(
            f'--{mark}\r\nContent-Disposition: form-data; name="{k}"'
            f'\r\n\r\n{v}\r\n' for k, v in fields.items()
        ) + (
            f'--{mark}\r\nContent-Disposition: form-data; name="video"; '
            f'filename="video.mp4"\r\nContent-Type: video/mp4\r\n\r\n'
        )
        head, tail = head.encode(), f"\r\n--{mark}--\r\n".encode()
        self.parts = [io.BytesIO(head), file, io.BytesIO(tail)]
        self.size = len(head) + os.fstat(file.fileno()).st_size + len(tail)

    def __len__(self):
        return self.size

    def read(self, size=65536):
        while self.parts:
            data = self.parts[0].read(size if size and size > 0 else 65536)
            if data:
                return data
            self.parts.pop(0)
        return b""

    def __iter__(self):
        return iter(self.read, b"")


def send_video(path, caption, details=None):
    try:
        with open(path, "rb") as f:
            form = VideoForm(f, {
                "chat_id": CHAT_ID, "caption": caption[:1000],
                "supports_streaming": "true", **(details or {}),
            })
            reply = requests.post(
                TELEGRAM + "/sendVideo", data=form, timeout=180,
                headers={"Content-Type": form.content_type},
            )
        return telegram_ok(reply, "video")
    except Exception as e:
        log("telegram", f"video failed: {e}")
        return False


# -------------------------------------------------------------- tiktok

class Quiet:
    def debug(self, message):
        pass
    info = warning = error = debug


class TikTok:
    """
    One yt-dlp session, kept open so checks are quick. Each thread has its
    own, and it is replaced after any error or 100 uses.
    """

    def __init__(self, **options):
        self.options = dict(
            quiet=True, no_warnings=True, logger=Quiet(), socket_timeout=15,
            noprogress=True, cachedir=False,
            http_headers={"User-Agent": "Mozilla/5.0"}, **options,
        )
        self.session = None
        self.uses = 0

    def run(self, action):
        if self.session is None or self.uses >= 100:
            self.close()
            self.session = yt_dlp.YoutubeDL(self.options)
        self.uses += 1
        try:
            return action(self.session)
        except Exception:
            self.close()
            raise

    def close(self):
        if self.session:
            try:
                self.session.close()
            except Exception:
                pass
        self.session, self.uses = None, 0

    def newest(self, user, size=LIST_SIZE):
        """The newest videos: 1 request per 15 (plus 1 the first time)."""
        known_id = ACCOUNT_ID.get(user)
        url = (f"tiktokuser:{known_id}" if known_id
               else f"https://www.tiktok.com/@{user}")
        entries = self.run(lambda s: list(islice(
            s.extract_info(url, download=False, process=False)["entries"],
            size,
        )))
        videos = []
        for e in entries:
            account = str(e.get("channel_id") or "")
            if re.fullmatch(r"MS4wLjABAAAA[\w-]{64}", account):
                ACCOUNT_ID[user] = account
            videos.append({
                "id": str(e["id"]), "title": e.get("title") or "",
                "url": f"https://www.tiktok.com/@{user}/video/{e['id']}",
            })
        return videos

    def look_at(self, url):
        """Returns "open", "refused", "private" or "unknown"."""
        try:
            self.run(lambda s: s.extract_info(
                url, download=False, process=False))
            return "open"
        except Exception as e:
            error = str(e).lower()
        if "permission to view" in error:
            return "private"
        if re.search(r"status code (0|-\d+)\b", error):
            return "unknown"
        # TikTok gives this same answer for deleted videos and for blocks.
        if "ip address is blocked" in error or "video not available" in error:
            return "refused"
        return "unknown"


# ---------------------------------------------------------------- pace

def pace():
    steps = max(DOUBLINGS[0], DATA["slow"])
    return min(max(CHECK_EVERY, SLOWEST_PACE), CHECK_EVERY * 2 ** steps)


def next_wait(user):
    if FAILS[user] < 2:
        return pace()
    return min(MAX_BACKOFF, pace() * 2 ** min(FAILS[user] - 1, 10))


def record(worked):
    """Slows every account when more than 1 in 5 checks is refused."""
    RECENT.append(worked)
    refused = RECENT.count(False) / len(RECENT)
    before = pace()
    if len(RECENT) >= 20 and refused > 0.2:
        if CHECK_EVERY * 2 ** DOUBLINGS[0] < SLOWEST_PACE:
            DOUBLINGS[0] += 1
        RECENT.clear()
    elif len(RECENT) == RECENT.maxlen and DOUBLINGS[0] and refused < 0.1:
        DOUBLINGS[0] -= 1
        RECENT.clear()
    if pace() != before:
        log("pace", f"{refused:.0%} of checks refused; now every {pace()}s")


def blocked():
    failing = sum(f >= 2 for f in FAILS.values())
    return (time.time() < DELETE_PAUSED_UNTIL[0]
            or failing * 2 >= len(USERNAMES))


# ---------------------------------------------------------- data limit

ESTIMATE = [0]      # used only if the real counter can't be read


def bytes_sent():
    """Everything this server has sent out, from Linux's own counter."""
    try:
        with open("/proc/net/dev") as f:
            total = sum(int(line.split(":")[1].split()[8])
                        for line in f if ":" in line
                        and line.split(":")[0].strip() != "lo")
        if total:
            return total
    except Exception:
        pass
    return ESTIMATE[0]


def month_now(now=None):
    """This month's name, and how much of it has gone (0 to 1)."""
    t = time.gmtime(now)
    days = calendar.monthrange(t.tm_year, t.tm_mon)[1]
    gone = (t.tm_mday - 1 + t.tm_hour / 24 + t.tm_min / 1440) / days
    return time.strftime("%Y-%m", t), gone


def count_data(now=None):
    """Full speed all month; slows only once the limit is nearly reached."""
    month, gone = month_now(now)
    limit = DATA_LIMIT_GB * 1e9
    sent = bytes_sent()
    with LOCK:
        if not DATA["month"]:
            # First ever run: a careful guess at what's been used so far.
            DATA.update(month=month, bytes=min(3e9, limit * gone))
        elif DATA["month"] != month:
            DATA.update(month=month, bytes=0.0)
        if DATA["seen"] is not None and sent >= DATA["seen"]:
            DATA["bytes"] += sent - DATA["seen"]
        elif DATA["seen"] is None:
            DATA["bytes"] += sent
        DATA["seen"] = sent

        before, old = pace(), DATA["slow"]
        DATA["slow"] = 4 if DATA["bytes"] > limit else 0
        after = pace()
    if DATA["slow"] != old and after != before:
        log("data", f"{DATA['bytes'] / 1e9:.2f} GB used this month; now "
                    f"checking every {after}s")


# ---------------------------------------------------------- new videos

def age_hours(video_id):
    """TikTok video IDs start with the time the video was made."""
    try:
        made = int(video_id) >> 32
    except ValueError:
        return 0
    return (time.time() - made) / 3600 if made > 1451606400 else 0


def caption_for(user, video):
    return f"🎬 New video from @{user}\n{video['title']}\n{video['url']}"


def handle_list(user, videos):
    """Announces anything new in an account's list."""
    now = time.time()
    with LOCK:
        known = {v["id"]: v for v in VIDEOS[user]}
        previous = LAST_OK.get(user)
        LISTED[user] = {v["id"] for v in videos}
        for v in videos:                    # listed = not deleted
            if v["id"] in known:
                known[v["id"]]["last_delete_check"] = now
        unseen = [v for v in videos if v["id"] not in known]

        # Look back to the last good check if that's longer than a day.
        limit = MAX_AGE_HOURS
        if previous:
            limit = max(limit, (now - previous) / 3600 + 1)

        fresh = [] if not known else [
            v for v in unseen if age_hours(v["id"]) <= limit]
        old = [v for v in unseen if v not in fresh]
        for v in reversed(old):
            VIDEOS[user].append(
                new_entry(v["id"], v["url"], v["title"], announced=False))
        if old:
            UNSAVED.add(user)
            log("new", f"@{user}: noted {len(old)} older videos silently")

    find_vanished(user, videos)

    all_sent = True
    for place, v in reversed(list(enumerate(fresh))):   # oldest first
        with_video = place < VIDEOS_PER_CATCH_UP
        entry = new_entry(v["id"], v["url"], v["title"], True, not with_video)
        job = {"user": user, "video": entry, "link": threading.Event(),
               "link_ok": False}
        if with_video:
            DOWNLOADS.put(job)              # don't wait for the link to send
        job["link_ok"] = send_text(caption_for(user, v))
        if job["link_ok"]:
            with LOCK:
                VIDEOS[user].append(entry)
                UNSAVED.add(user)
            log("new", f"@{user} {v['id']}: link sent, "
                       f"{age_hours(v['id']) * 3600:.0f}s after it was made")
        else:
            all_sent = False                # tried again on the next check
        job["link"].set()

    if all_sent:
        with LOCK:
            LAST_OK[user] = now


def check_loop():
    tiktok = TikTok()
    READY.wait()
    while True:
        with LOCK:
            waiting = [u for u in USERNAMES if u not in BUSY]
            user = min(waiting, key=DUE.get, default=None)
            wait = DUE[user] - time.time() if user else 1
            if wait <= 0:
                BUSY.add(user)
        if wait > 0:
            time.sleep(min(wait, 0.5))
            continue

        begun = time.time()
        videos = []
        try:
            videos = tiktok.newest(user)
            problem = "" if videos else "empty list"
        except Exception as e:
            problem = str(e).strip().splitlines()[0][:160] if str(e) else \
                type(e).__name__

        with LOCK:
            LAST_FINISHED[0] = time.time()
            FAILS[user] = 0 if videos else FAILS[user] + 1
            if FAILS[user] and FAILS[user] % 3 == 0:
                ACCOUNT_ID.pop(user, None)
            record(bool(videos))
            ESTIMATE[0] += 3000
            DUE[user] = max(begun + next_wait(user), time.time() + 1)

        if videos:
            log("check", f"@{user}: ok in {time.time() - begun:.1f}s")
            try:
                handle_list(user, videos)
            except Exception as e:
                log("error", f"@{user}: {type(e).__name__}: {e}")
        else:
            log("check", f"@{user}: refused or failed ({problem}); "
                         f"next try in {next_wait(user)}s")
        with LOCK:
            BUSY.discard(user)


# ----------------------------------------------------------- downloads

def download(url, folder):
    stop_at = time.time() + DOWNLOAD_LIMIT_SEC

    def give_up_if_slow(_):
        if time.time() > stop_at:
            raise RuntimeError("download took too long")

    tool = TikTok(
        outtmpl=os.path.join(folder, "video.%(ext)s"),
        format="best[ext=mp4]/best", progress_hooks=[give_up_if_slow],
    )
    try:
        info = tool.run(lambda s: s.extract_info(url, download=True)) or {}
    finally:
        tool.close()
    files = [f for f in os.listdir(folder)
             if f.endswith((".mp4", ".webm", ".mkv"))]
    if not files:
        raise RuntimeError("no video file (photo post?)")
    # Lets Telegram play it smoothly and in the right shape straight away.
    details = {k: int(info[k]) for k in ("duration", "width", "height")
               if info.get(k)}
    return os.path.join(folder, files[0]), details


def deliver_next():
    job = DOWNLOADS.get()
    user, video = job["user"], job["video"]
    if video["deleted"] or video["video_sent"]:
        return
    video["delivery_attempts"] += 1
    tries = video["delivery_attempts"]

    begun, folder, reason, final = time.time(), tempfile.mkdtemp(), "", False
    try:
        path, details = download(video["url"], folder)
        downloaded = time.time() - begun
        size = os.path.getsize(path)
        ESTIMATE[0] += size
        job["link"].wait(90)
        if not job["link_ok"]:
            return                          # the next check starts again
        if size > TELEGRAM_MAX_BYTES:
            reason = f"it's {size / 1048576:.0f} MB, over Telegram's 50 MB limit"
            final = True
        elif DATA["bytes"] + size > DATA_HARD_LIMIT_GB * 1e9:
            reason = "this month's free data is nearly used up"
            final = True
        elif not send_video(path, caption_for(user, video), details):
            reason = "Telegram didn't accept it"
    except Exception as e:
        reason = str(e).strip().splitlines()[0][:160] if str(e) else "error"
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    if not reason:
        total = age_hours(video["id"]) * 3600
        LAST_VIDEO.update(
            account=user, size_mb=round(size / 1e6, 1),
            download_sec=round(downloaded, 1),
            download_and_send_sec=round(time.time() - begun, 1),
            seconds_after_it_was_made=round(total))
        log("video", f"@{user} {video['id']}: {size / 1e6:.1f} MB, downloaded "
                     f"in {downloaded:.1f}s, sent by {time.time() - begun:.1f}s"
                     f"; {total:.0f}s after it was made")
    else:
        log("video", f"@{user} {video['id']}: try {tries} failed: {reason}")

    if reason and not final and tries < DOWNLOAD_TRIES:
        timer = threading.Timer(5 * tries, DOWNLOADS.put, [job])
        timer.daemon = True
        timer.start()
        return
    if reason:
        job["link"].wait(90)
        if job["link_ok"]:
            send_text(f"⚠️ Couldn't send the video from @{user} ({reason}). "
                      f"Here's the link:\n{video['url']}")
    with LOCK:
        video["video_sent"] = True
        UNSAVED.add(user)


# ----------------------------------------------------------- deletions

def find_vanished(user, videos):
    """Queues announced videos that should be in the list but aren't."""
    ids = sorted((int(v["id"]) for v in videos), reverse=True)
    if len(ids) < 5 or blocked():
        return
    # Up to 3 listed videos may be old pinned ones, so ignore the oldest 3.
    reach, now = ids[-4], time.time()
    with LOCK:
        for v in VIDEOS[user]:
            if (v["announced"] and not v["deleted"] and v["url"]
                    and int(v["id"]) > reach and v["id"] not in LISTED[user]
                    and now - VANISHED_CHECKED.get(v["id"], 0)
                    > VANISHED_REPEAT):
                VANISHED_CHECKED[v["id"]] = now
                VANISHED.put((user, v))
                log("delete", f"@{user} {v['id']}: gone from the list; "
                              f"checking")


def judge(tiktok, user, video):
    """
    Returns "gone", "there", "blocked" or "unknown".

    Gone = refused several times while another video from the same account
    opens fine, because TikTok refuses blocked visitors the same way.
    """
    answer = tiktok.look_at(video["url"])
    if answer == "open" or video["id"] in LISTED[user]:
        return "there"
    if answer == "unknown":
        return "unknown"
    if not LISTED[user]:
        return "blocked"
    other = max(LISTED[user], key=int)
    if tiktok.look_at(f"https://www.tiktok.com/@{user}/video/{other}") \
            != "open":
        DELETE_PAUSED_UNTIL[0] = time.time() + MAX_BACKOFF
        log("delete", "other videos are refused too, so it's a block; "
                      "pausing deletion checks")
        return "blocked"
    for _ in range(CONFIRM_TIMES - 1):
        time.sleep(CONFIRM_GAP)
        answer = tiktok.look_at(video["url"])
        if answer not in ("refused", "private"):
            return "there" if answer == "open" else "unknown"
    return "there" if video["id"] in LISTED[user] else "gone"


def check_deletion(tiktok, user, video):
    video["last_delete_check"] = time.time()
    if video["deleted"]:
        return
    verdict = judge(tiktok, user, video)
    errors = video.get("unknown_count", 0)
    if verdict == "there":
        video["unknown_count"] = 0
        return
    if verdict == "unknown" and not blocked():
        video["unknown_count"] = errors + 1
    if verdict == "gone":
        message = f"🗑️ Video deleted by @{user} (or made private)"
    elif video["unknown_count"] >= LIKELY_AFTER:
        message = (f"🗑️ Video likely deleted by @{user} (not confirmed, it "
                   f"just keeps giving errors)")
    else:
        return
    with LOCK:
        if video["deleted"]:
            return
        video["deleted"] = True             # stops a second message
    if send_text(f"{message}\n{video['title']}\n{video['url']}"):
        with LOCK:
            UNSAVED.add(user)
        log("delete", f"@{user} {video['id']}: {verdict}, message sent")
    else:
        video["deleted"] = False            # tried again later


def sweep_next():
    """
    Compares everything announced with the account's own list. One request
    covers 15 videos, so this is far lighter than opening each one.
    """
    for user in USERNAMES:
        SWEEP_NOW.wait(SWEEP_EVERY / len(USERNAMES))
        with LOCK:
            watched = [v for v in VIDEOS[user] if v["announced"]
                       and not v["deleted"] and v["url"] and v["id"].isdigit()]
            if not watched:
                continue
            oldest = min(int(v["id"]) for v in watched)
            newer = sum(v["id"].isdigit() and int(v["id"]) >= oldest
                        for v in VIDEOS[user])
        if blocked():
            continue
        try:
            listed = {v["id"] for v in SWEEP_TOOL.newest(
                user, min(SWEEP_DEPTH, newer + 15))}
        except Exception as e:
            log("delete", f"@{user}: couldn't look back ({str(e)[:100]})")
            continue
        if len(listed) < 5:
            continue
        reach = sorted(map(int, listed), reverse=True)[-4]
        missing, now = [], time.time()
        for v in watched:
            if v["id"] in listed:
                v["last_delete_check"], v["unknown_count"] = now, 0
            elif int(v["id"]) > reach:
                missing.append(v)
        log("delete", f"@{user}: looked back over {len(listed)} videos, "
                      f"{len(missing)} missing")
        for v in missing[-5:]:
            check_deletion(SWEEP_TOOL, user, v)
    SWEEP_NOW.clear()


SWEEP_TOOL = TikTok(sleep_interval_requests=1)
VANISHED_TOOL, ROUTINE_TOOL = TikTok(), TikTok()


def vanished_next():
    user, video = VANISHED.get()
    if not blocked():
        check_deletion(VANISHED_TOOL, user, video)


def routine_next():
    """Slowly goes round older videos that are no longer in the list."""
    time.sleep(DELETE_GAP)
    if blocked():
        return
    with LOCK:
        waiting = [
            (v["last_delete_check"], v["id"], u, v)
            for u in USERNAMES for v in VIDEOS[u]
            if v["announced"] and not v["deleted"] and v["url"]
            and time.time() - v["last_delete_check"] > DELETE_REPEAT
        ]
    if waiting:
        _, _, user, video = min(waiting, key=lambda w: w[:2])
        check_deletion(ROUTINE_TOOL, user, video)


# -------------------------------------------------------- housekeeping

SAVED_AT = {"all": time.time(), "times": time.time()}
WARNED = set()


def save_next():
    time.sleep(3)
    now = time.time()
    if now - SAVED_AT["all"] > 3600:
        save_memory(everything=True)
        SAVED_AT["all"] = SAVED_AT["times"] = now
    elif UNSAVED:
        save_memory()
    elif CAN_SAVE[0] and now - SAVED_AT["times"] > 300:
        with LOCK:
            times = json.dumps(LAST_OK)
            data = json.dumps({k: DATA[k] for k in ("month", "bytes")})
        redis("MSET", REDIS_PREFIX + "__last_ok__", times,
              REDIS_PREFIX + "__data__", data)
        SAVED_AT["times"] = now


def watch_next():
    time.sleep(30)
    now = time.time()
    count_data()

    if now - LAST_FINISHED[0] > FROZEN_AFTER:
        log("error", "checks are frozen; restarting")
        try:
            save_memory(everything=True)
        finally:
            os._exit(1)                     # Render starts it again

    with LOCK:
        stuck = {u for u in USERNAMES
                 if now - max(LAST_OK.get(u, 0), STARTED) > STUCK_AFTER}
    if stuck == WARNED:
        return
    lines = []
    if stuck - WARNED:
        names = ", ".join("@" + u for u in sorted(stuck - WARNED))
        lines.append(f"⚠️ I haven't been able to check {names} for 2 hours. " + (
            "It's every account, so TikTok is probably blocking me. I've "
            "slowed down and will catch up when it works again."
            if len(stuck) == len(USERNAMES) else
            "It may be private, renamed or removed."))
    if WARNED - stuck:
        names = ", ".join("@" + u for u in sorted(WARNED - stuck))
        lines.append(f"✅ Checking {names} works again.")
    if send_text("\n".join(lines)):
        WARNED.clear()
        WARNED.update(stuck)


def stay_awake_next():
    """
    Render's free plan sleeps after 15 minutes without a visit. If
    cron-job.org hasn't come by for 9, the bot visits itself.
    """
    time.sleep(60)
    if PUBLIC_URL and time.time() - VISITED[0] > 540:
        requests.get(PUBLIC_URL, timeout=30)


def how_long(seconds):
    if seconds >= 172800:
        return f"{seconds / 86400:.0f} days"
    if seconds >= 7200:
        return f"{seconds / 3600:.0f} hours"
    return f"{seconds / 60:.0f} minutes"


def begin():
    summary = load_memory()
    off = time.time() - max(LAST_OK.values(), default=time.time())
    if off > OFFLINE_NOTICE:
        summary += (f"\n⏰ I was offline for about {how_long(off)}. "
                    f"Catching up on what you missed.")
    with LOCK:
        for i, u in enumerate(USERNAMES):    # spread the checks out
            DUE[u] = time.time() + i * CHECK_EVERY / len(USERNAMES)
            for v in VIDEOS[u]:              # unfinished downloads
                if (not v["video_sent"] and not v["deleted"]
                        and age_hours(v["id"]) < 72):
                    done = threading.Event()
                    done.set()
                    DOWNLOADS.put({"user": u, "video": v, "link": done,
                                   "link_ok": True})
    LAST_FINISHED[0] = time.time()
    READY.set()
    log("start", summary)
    send_text(f"👋 Bot online. Watching: "
              f"{', '.join('@' + u for u in USERNAMES)}\n{summary}")


def shut_down(*_):
    """Render sends this signal before a restart."""
    def finish():
        try:
            save_memory(everything=True)
        except Exception as e:
            log("memory", f"last save failed: {e}")
        os._exit(0)
    threading.Thread(target=finish, daemon=True).start()


# ------------------------------------------------------------ web page

app = Flask(__name__)


@app.get("/")
def home():
    VISITED[0] = time.time()
    return "ok"


def allowed():
    given = request.args.get("key", "")
    return ADMIN_KEY and hmac.compare_digest(given.encode(), ADMIN_KEY.encode())


@app.get("/check")
def check_now():
    if not allowed():
        return "forbidden", 403
    with LOCK:
        DUE.update({u: 0 for u in USERNAMES if FAILS[u] < 2})
    return jsonify({"status": "checking now", "accounts": USERNAMES})


@app.get("/check_deletions")
def check_deletions_now():
    if not allowed():
        return "forbidden", 403
    SWEEP_NOW.set()
    return jsonify({"status": "looking for deleted videos now"})


@app.get("/health")
def health():
    now = time.time()
    with LOCK:
        return jsonify({
            "checking_every_sec": pace(),
            "data_counted_this_month_gb": round(DATA["bytes"] / 1e9, 3),
            "data_sent_since_restart_mb": round(bytes_sent() / 1e6, 2),
            "last_video_sent": LAST_VIDEO,
            "running_for_minutes": round((now - STARTED) / 60),
            "seconds_since_last_good_check": {
                u: round(now - LAST_OK[u]) if u in LAST_OK else None
                for u in USERNAMES},
        })


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, shut_down)
    jobs = [check_loop] * CHECK_THREADS + [
        forever(f) for f in (deliver_next, deliver_next, vanished_next,
                             sweep_next, routine_next, save_next, watch_next,
                             stay_awake_next)]
    for job in jobs + [begin]:
        threading.Thread(target=job, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)),
            threaded=True)
