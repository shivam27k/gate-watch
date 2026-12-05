import os
from dataclasses import dataclass


@dataclass
class Config:
    nvr_host: str
    nvr_user: str
    nvr_pass: str
    tg_token: str
    tg_chat_id: str
    cameras_file: str = "/data/cameras.json"
    db_path: str = "/data/gatewatch.db"
    snapshot_dir: str = "/data/snapshots"
    heartbeat_url: str = ""             # optional: pinged every minute, so an outside service can raise the alarm
    spotify_client_id: str = ""         # optional: the alarm (see alarm.py)
    spotify_client_secret: str = ""
    spotify_refresh_token: str = ""
    views_dir: str = "/data/views"      # each camera's "home" picture, for noticing it being moved

    @classmethod
    def from_env(cls):
        e = os.environ
        return cls(e["NVR_HOST"], e["NVR_USER"], e["NVR_PASS"],
                   e["TG_TOKEN"], e["TG_CHAT_ID"], heartbeat_url=e.get("HEARTBEAT_URL", ""),
                   spotify_client_id=e.get("SPOTIFY_CLIENT_ID", ""),
                   spotify_client_secret=e.get("SPOTIFY_CLIENT_SECRET", ""),
                   spotify_refresh_token=e.get("SPOTIFY_REFRESH_TOKEN", ""))
