"""Max the BL2 Badass Rank profile on the signed-in Xbox account's cloud save.
Run from the VaultSaveStudio source folder:  python badass_max.py [--dry]"""
import json, shutil, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from xsave_bridge.broker.manager import start_discovery_broker, ensure_broker, close_broker
from xsave_bridge.auth.session import finish_xbox_app_login
from xsave_bridge.cloud.titlehub import fetch_title_history
from xsave_bridge.cloud.download import download_title
from xsave_bridge.cloud.upload import preview_upload_changes, upload_title_dir
from xsave_bridge.games.bl2 import workspace as ws
from xsave_bridge.games.bl2.profile import max_all_changes
import httpx

BL2 = "1204533074"
RANK = 999_999_999
dry = "--dry" in sys.argv
log = lambda *a: print("[badass]", *a, flush=True)

broker = start_discovery_broker(on_progress=lambda s: log("broker:", s))
if not broker.xuid:
    sys.exit("Xbox app returned no account. Sign in to the Xbox app first.")
session = finish_xbox_app_login(xuid=broker.xuid, gamertag=broker.gamertag)
log("account:", session.gamertag, session.xuid)
with httpx.Client(timeout=120, follow_redirects=True) as http:
    b = ensure_broker("00000000-0000-0000-0000-000000000000", xuid=session.xuid)
    titles = fetch_title_history(http, xuid=session.xuid, broker=b)
    title = next((t.to_public() for t in titles if str(t.to_public().get("title_id")).lstrip("0") == BL2), None)
    if not title:
        sys.exit("Borderlands 2 not found on this account.")
    root = download_title(session, title_id=BL2, title_name=title["name"], scid=title["scid"],
                          pfn=title["pfn"], client=http, progress=lambda m, d=None: None)
backup = Path.home() / "Desktop" / ("bl2_backup_" + time.strftime("%Y%m%d_%H%M%S"))
shutil.copytree(root, backup)
log("BACKUP saved to", backup)
prof = ws.list_hub(root)["profile"]
log("before:", {k: prof.get(k) for k in ("badass_rank", "badass_tokens")})
manifest = ws._load_manifest(root)
data = ws._read_blob(root, ws._find_blob(manifest, "UserProfile.dat"))
changes = max_all_changes(data)
changes["badass_rank"] = RANK
res = ws.apply_profile(root, changes)
log("changed:", res.get("changed"))
log("after:", {k: res.get(k) for k in ("badass_rank", "badass_tokens")})
log("changes:", json.dumps(preview_upload_changes(root).get("changes"), default=str)[:400])
if dry:
    sys.exit("dry run, nothing uploaded")
result = upload_title_dir(session, root, progress=lambda m, d=None: log("upload:", m))
log("DONE uploaded =", result.get("uploaded"))
close_broker()
