#!/usr/bin/env python3
"""Publish whatever is due in schedule.json.

Modes:
  publish     publish every entry whose time has come and was not published yet
  dry-run     check the token and show what would be published, publish nothing
  find-audio  search the Instagram music catalog (set AUDIO_QUERY)

Environment: IG_ACCESS_TOKEN, IG_USER_ID, IG_AUDIO_ID (optional),
IG_AUDIO_VOLUME (optional, 1-100), GRAPH_VERSION (optional).
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))
from ig import Instagram, IGError  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SCHEDULE = ROOT / "schedule.json"
STATE = ROOT / "published.json"
TZ = ZoneInfo("Asia/Jerusalem")
LATE_LIMIT = dt.timedelta(hours=24)  # older than this is skipped, not published


def load(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_state(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def when(entry):
    d = dt.date.fromisoformat(entry["date"])
    h, m = (int(x) for x in entry.get("time", "20:00").split(":"))
    return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)


def due_entries(schedule, state, now):
    due, late = [], []
    for e in schedule:
        if e["id"] in state:
            continue
        t = when(e)
        if t <= now:
            (late if now - t > LATE_LIMIT else due).append(e)
    due.sort(key=when)
    return due, late


WARNINGS = []


def warn(msg):
    print(msg)
    WARNINGS.append(msg.strip(" !"))


def notify(title, body):
    """Push to the phone via ntfy (topic in the NTFY_TOPIC secret). Never fails the run."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    try:
        import requests
        requests.post(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
                      headers={"Title": title.encode("utf-8"), "Tags": "warning"}, timeout=20)
    except Exception as err:
        print(f"(לא הצלחתי לשלוח התראה לטלפון: {err})")


def story_with_music(ig, video, audio_id):
    """Stories can't take Instagram music through the API, so mix the track into the file."""
    import subprocess, tempfile, requests
    url = ig.get(str(audio_id), fields="download_url", user_id=ig.user_id).get("download_url")
    if not url:  # fall back to the search results, which also carry the link
        for a in ig.search_audio("Focus"):
            if str(a.get("audio_id")) == str(audio_id):
                url = a.get("download_url")
    if not url:
        raise IGError("אין קישור הורדה לשיר")
    tmp = Path(tempfile.mkdtemp())
    track = tmp / "track.m4a"
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    track.write_bytes(r.content)
    out = tmp / "story.mp4"
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(video), "-i", str(track),
           "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
           "-af", "apad", "-shortest", "-t", "59", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True)
    return out


def push_public_copy(src, rel):
    """Commit a file to the public repo and wait until its raw link answers."""
    import shutil, subprocess, requests
    dst = ROOT / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dst)
    run = lambda *c: subprocess.run(list(c), cwd=ROOT, check=True, capture_output=True)
    run("git", "config", "user.name", "reels-bot")
    run("git", "config", "user.email", "reels-bot@users.noreply.github.com")
    run("git", "add", rel)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode != 0:
        run("git", "commit", "-m", f"Story file {Path(rel).name}")
        run("git", "pull", "--rebase")
        run("git", "push")
    url = os.environ.get("PUBLIC_VIDEO_BASE", "https://raw.githubusercontent.com/lihiye/lihi-math-reels/main/") + rel
    for _ in range(20):
        r = requests.head(url, timeout=20)
        if r.status_code == 200 and int(r.headers.get("content-length", 0)) == dst.stat().st_size:
            return url
        time.sleep(5)
    raise RuntimeError("הקישור הציבורי לא זמין")


def publish_entry(ig, e, audio_id, audio_volume, sleep=time.sleep):
    video = ROOT / e["video"]
    if not video.exists():
        raise IGError(f"קובץ הווידאו לא נמצא: {e['video']}")
    result = {"reel_id": None, "story_id": None, "audio": None}

    entry_audio = e.get("audio_id", audio_id)
    base = os.environ.get("PUBLIC_VIDEO_BASE", "https://raw.githubusercontent.com/lihiye/lihi-math-reels/main/")
    cover_ms = e.get("cover_ms", 2500)  # the frame where the question is fully on screen
    def story_file():
        if not entry_audio:
            return video
        try:
            return story_with_music(ig, video, entry_audio)
        except Exception as err:  # never lose the story over the music
            if e.get("require_music"):
                raise IGError(f"השיר לא שולב בסטורי, לא מפרסמים: {err}")
            warn(f"  ! {e.get('id', '')}: לא הצלחתי לשלב את השיר בסטורי ({err}). מעלה בלי.")
            return video

    def publish_story():
        """Stories fail when uploaded as a file, so hand Instagram a public link instead."""
        f = Path(story_file())
        url = None
        if f.resolve() == Path(video).resolve():
            url = base + e["video"]
        elif os.environ.get("GITHUB_ACTIONS"):
            try:
                url = push_public_copy(f, f"videos/stories/{Path(e['video']).stem}.mp4")
            except Exception as err:
                print(f"  (לא הצלחתי לפרסם עותק ציבורי של הסטורי: {err})")
        if url:
            try:
                return ig.post_video("STORIES", str(f), sleep=sleep, video_url=url)
            except IGError as err:
                print(f"  ! סטורי דרך קישור נכשל ({err}), מנסה בהעלאת קובץ")
        return ig.post_video("STORIES", str(f), sleep=sleep)

    if not e.get("reel", True):
        result["story_id"] = publish_story()
        return result
    try:
        result["reel_id"] = ig.post_video("REELS", str(video), sleep=sleep, caption=e.get("caption", ""),
                                          audio_id=entry_audio, audio_volume=audio_volume, thumb_offset=cover_ms,
                                          video_url=(base + e["video"]) if entry_audio else None)
        result["audio"] = entry_audio
        if entry_audio:
            try:
                kind = ig.get(result["reel_id"], fields="media_audio_type").get("media_audio_type")
                result["audio_type"] = kind
                print(f"  סוג השמע לפי אינסטגרם: {kind}")
            except IGError:
                pass
    except IGError as err:
        if not entry_audio:
            raise
        warn(f"  ! {e.get('id', '')}: העלאה עם מוזיקה נכשלה ({err}). מנסה שוב בלי מוזיקה.")
        result["reel_id"] = ig.post_video("REELS", str(video), sleep=sleep, caption=e.get("caption", ""),
                                          thumb_offset=cover_ms)
        result["audio"] = None

    if e.get("story", True):
        try:
            result["story_id"] = publish_story()
        except IGError as err:
            warn(f"  ! {e.get('id', '')}: הרילס עלה, אבל הסטורי נכשל: {err}")
            result["story_error"] = str(err)
    return result


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["publish", "dry-run", "find-audio", "inspect", "list-media", "test-story-music", "test-notify", "list-stories", "test-story-upload"])
    ap.add_argument("--now", help="override current time (ISO), for testing")
    args = ap.parse_args(argv)

    if args.mode == "test-notify":
        if not os.environ.get("NTFY_TOPIC"):
            print("NTFY_TOPIC לא מוגדר")
            return 1
        notify("בדיקת התראות ✅", "אם ההודעה הזו הגיעה, תקבלי התראה בכל פעם שמשהו בפרסום לאינסטגרם לא עובד.")
        print("נשלחה הודעת בדיקה")
        return 0

    if not os.environ.get("IG_ACCESS_TOKEN"):
        # Not set up yet: finish quietly so the hourly runs don't send failure emails.
        print("הכלי עדיין לא מחובר לאינסטגרם: חסר IG_ACCESS_TOKEN. ראו README, שלב 4.")
        return 0

    ig = Instagram(os.environ.get("IG_ACCESS_TOKEN"), os.environ.get("IG_USER_ID"))
    if not ig.user_id:
        # Find the Instagram account through the Facebook Page the token can see.
        pages = ig.get("me/accounts", fields="name,instagram_business_account{id,username}").get("data", [])
        found = [(p["name"], p["instagram_business_account"]) for p in pages if p.get("instagram_business_account")]
        if not found:
            print("לא נמצא חשבון אינסטגרם מחובר לדף. בדקו שהדף מחובר לאינסטגרם ושהבוט קיבל גישה לדף.")
            return 1
        name, acct = found[0]
        ig.user_id = acct["id"]
        print(f"נמצא חשבון אינסטגרם: @{acct.get('username')} (דרך הדף {name}), מזהה {ig.user_id}")

    if args.mode == "list-media":
        # Read-only: list everything on the account.
        rows = ig.get(f"{ig.user_id}/media", limit=50,
                      fields="id,media_product_type,media_type,media_audio_type,caption,timestamp,permalink,thumbnail_url,like_count,comments_count").get("data", [])
        print(json.dumps(rows, ensure_ascii=False))
        return 0

    if args.mode == "test-story-music":
        # Build the story file with music, upload nothing.
        import subprocess
        out = story_with_music(ig, ROOT / "videos/tip7.mp4", os.environ.get("IG_AUDIO_ID"))
        print(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration",
                              "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout)
        vol = subprocess.run(["ffmpeg", "-i", str(out), "-af", "volumedetect", "-f", "null", "-"],
                             capture_output=True, text=True).stderr
        print([l for l in vol.splitlines() if "mean_volume" in l or "max_volume" in l])
        return 0

    if args.mode == "test-story-upload":
        # Never publishes: compares story upload methods (containers only).
        base = "https://raw.githubusercontent.com/lihiye/lihi-math-reels/main/"
        mixed = story_with_music(ig, ROOT / "videos/tip15.mp4", os.environ.get("IG_AUDIO_ID"))
        trials = [("url-plain", None, base + "videos/tip15.mp4"), ("resumable-plain", ROOT / "videos/tip15.mp4", None),
                  ("resumable-mixed", mixed, None), ("url-plain-2", None, base + "videos/tip15.mp4"),
                  ("resumable-mixed-2", mixed, None)]
        for name, path, url in trials:
            try:
                cid = ig.create_container("STORIES", video_url=url)
                if path:
                    ig.upload(cid, path)
                st = ig.wait_ready(cid)
                print(f"OK   {name}: {st.get('status_code')}")
            except IGError as e:
                print(f"FAIL {name}: {str(e)[:120]}")
        return 0

    if args.mode == "list-stories":
        rows = ig.get(f"{ig.user_id}/stories", fields="id,media_type,timestamp,permalink").get("data", [])
        print(json.dumps(rows, ensure_ascii=False))
        return 0

    if args.mode == "inspect":
        # Read-only: show what Instagram reports about the published reels.
        for key, rec in load(STATE, {}).items():
            mid = rec.get("reel_id")
            try:
                info = ig.get(mid, fields="id,media_product_type,media_audio_type,permalink,timestamp")
                print(f"{key}: {info}")
            except IGError as e:
                print(f"{key} {mid}: {e}")
        return 0

    if args.mode == "find-audio":
        q = os.environ.get("AUDIO_QUERY", "Focus LAVLO")
        if q.strip() in ("-", "trending"):
            q = None
        rows = ig.search_audio(q)
        print(f"תוצאות עבור: {q}")
        for a in rows:
            print(f"  audio_id={a.get('audio_id')} | {a.get('title')} | {a.get('display_artist')} | "
                  f"{int(a.get('duration_in_ms', 0)) // 1000}s | download={'yes' if a.get('download_url') else 'no'}")
        if not rows:
            print("  לא נמצאו תוצאות. נסו מילות חיפוש אחרות.")
            print("  תשובה גולמית:", json.dumps(getattr(ig, "last_audio_response", {}), ensure_ascii=False)[:800])
        return 0

    who = ig.whoami()
    print(f"מחוברת לחשבון: @{who.get('username')}")

    now = dt.datetime.fromisoformat(args.now).astimezone(TZ) if args.now else dt.datetime.now(TZ)
    schedule = load(SCHEDULE, [])
    state = load(STATE, {})
    due, late = due_entries(schedule, state, now)
    audio_id = os.environ.get("IG_AUDIO_ID") or None
    vol = os.environ.get("IG_AUDIO_VOLUME") or None

    for e in late:
        print(f"דילוג (איחור של יותר מיממה): {e['id']} שתוכנן ל-{when(e):%d/%m %H:%M}")
    if not due:
        print("אין כרגע מה לפרסם.")
        upcoming = sorted((e for e in schedule if e["id"] not in state and when(e) > now), key=when)[:3]
        for e in upcoming:
            print(f"  הבא בתור: {e['id']} ב-{when(e):%d/%m %H:%M}")
        return 0

    if args.mode == "dry-run":
        for e in due:
            print(f"היה מתפרסם עכשיו: {e['id']} ({e['video']}), מוזיקה: {e.get('audio_id', audio_id) or 'בלי'}")
        return 0

    failed = False
    for e in due:
        print(f"מפרסם: {e['id']}")
        try:
            res = publish_entry(ig, e, audio_id, vol)
            res["published_at"] = dt.datetime.now(TZ).isoformat(timespec="seconds")
            state[e["id"]] = res
            save_state(state)
            print(f"  ✓ רילס {res['reel_id']}, סטורי {res['story_id']}, מוזיקה {res['audio'] or 'בלי'}")
        except IGError as err:
            failed = True
            print(f"  ✗ נכשל: {err}")
            WARNINGS.append(f"{e['id']} לא עלה: {err}")
    if WARNINGS:
        notify("תקלה בפרסום לאינסטגרם" if failed else "פרסום עם בעיה",
               "\n".join(WARNINGS)[:900])
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except IGError as err:
        print(f"שגיאה: {err}")
        notify("תקלה בכלי הפרסום", f"הכלי נעצר: {str(err)[:600]}")
        print("אם כתוב שהטוקן פג תוקף, צריך ליצור טוקן חדש ולעדכן את IG_ACCESS_TOKEN (ראו README).")
        sys.exit(2)
