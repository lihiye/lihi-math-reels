"""Small client for the Instagram API with Facebook Login (Graph API).

Covers only what this project needs: resumable video upload for Reels and
Stories, attaching licensed audio to a Reel, and searching the audio catalog.
"""
import json
import os
import time

import requests

GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v26.0")
GRAPH = f"https://graph.facebook.com/{GRAPH_VERSION}"
RUPLOAD = f"https://rupload.facebook.com/ig-api-upload/{GRAPH_VERSION}"


class IGError(RuntimeError):
    pass


class Instagram:
    def __init__(self, token, user_id, session=None):
        if not token:
            raise IGError("IG_ACCESS_TOKEN חייב להיות מוגדר")
        self.token = token
        self.user_id = user_id
        self.http = session or requests.Session()

    # ---------- low level ----------
    def _check(self, r):
        try:
            data = r.json()
        except ValueError:
            data = {"raw": r.text[:500]}
        if r.status_code >= 400 or "error" in data:
            err = data.get("error", data)
            raise IGError(f"HTTP {r.status_code}: {json.dumps(err, ensure_ascii=False)}")
        return data

    def get(self, path, **params):
        params["access_token"] = self.token
        return self._check(self.http.get(f"{GRAPH}/{path}", params=params, timeout=60))

    def post(self, path, **params):
        params["access_token"] = self.token
        return self._check(self.http.post(f"{GRAPH}/{path}", data=params, timeout=60))

    # ---------- account ----------
    def whoami(self):
        return self.get(self.user_id, fields="id,username")

    def publishing_limit(self):
        return self.get(f"{self.user_id}/content_publishing_limit", fields="quota_usage,config")

    # ---------- audio ----------
    def search_audio(self, query=None):
        params = {"audio_type": "music", "user_id": self.user_id}
        if query:
            params["search_query"] = query
        resp = self.get("ig_audio", **params)
        self.last_audio_response = resp
        rows = resp.get("data")
        if rows is None:  # tolerate other list keys
            rows = next((v for v in resp.values() if isinstance(v, list)), [])
        return rows

    # ---------- publishing ----------
    def create_container(self, media_type, caption=None, audio_id=None,
                         audio_volume=None, share_to_feed=True, video_url=None, thumb_offset=None):
        params = {"media_type": media_type}
        if video_url:
            params["video_url"] = video_url  # Instagram downloads it; needed for music
        else:
            params["upload_type"] = "resumable"
        if media_type == "REELS":
            if caption:
                params["caption"] = caption
            params["share_to_feed"] = "true" if share_to_feed else "false"
            if thumb_offset is not None:
                params["thumb_offset"] = str(int(thumb_offset))  # cover frame, in ms
            if audio_id:
                cfg = {"audio_id": str(audio_id)}
                if audio_volume:
                    cfg["audio_volume"] = int(audio_volume)
                params["audio_configuration"] = json.dumps(cfg)
        data = self.post(f"{self.user_id}/media", **params)
        if "id" not in data:
            raise IGError(f"no container id: {data}")
        return data["id"]

    def upload(self, container_id, video_path):
        size = os.path.getsize(video_path)
        headers = {
            "Authorization": f"OAuth {self.token}",
            "offset": "0",
            "file_size": str(size),
        }
        with open(video_path, "rb") as f:
            r = self.http.post(f"{RUPLOAD}/{container_id}", headers=headers,
                               data=f.read(), timeout=600)
        data = self._check(r)
        if not data.get("success", False):
            raise IGError(f"upload failed: {data}")
        return data

    def wait_ready(self, container_id, timeout_s=900, every_s=10, sleep=time.sleep):
        waited = 0
        while True:
            st = self.get(container_id, fields="status_code,status")
            code = st.get("status_code")
            if code in ("FINISHED", "PUBLISHED"):
                return st
            if code in ("ERROR", "EXPIRED"):
                raise IGError(f"container {container_id} {code}: {st.get('status')}")
            if waited >= timeout_s:
                raise IGError(f"container {container_id} not ready after {timeout_s}s: {st}")
            sleep(every_s)
            waited += every_s

    def publish(self, container_id):
        data = self.post(f"{self.user_id}/media_publish", creation_id=container_id)
        if "id" not in data:
            raise IGError(f"publish returned no id: {data}")
        return data["id"]

    def post_video(self, media_type, video_path, sleep=time.sleep, attempts=3, video_url=None, **kw):
        last = None
        for i in range(attempts):
            try:
                cid = self.create_container(media_type, video_url=video_url, **kw)
                if not video_url:
                    self.upload(cid, video_path)
                self.wait_ready(cid, sleep=sleep)
                return self.publish(cid)
            except IGError as e:
                last = e
                if "ProcessingFailedError" not in str(e) and "not ready" not in str(e) and "ERROR" not in str(e):
                    raise
                print(f"  ! ניסיון {i + 1} נכשל, מנסה שוב: {e}")
                sleep(20)
        raise last
