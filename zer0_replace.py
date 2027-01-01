"""Replace the Borderlands 2 Zer0 on the signed-in Xbox account's cloud save.
Run from the VaultSaveStudio source folder:  python zer0_replace.py <path-to-Save_Zer0_modded.sav> [--slot SaveXXXX.sav] [--dry]
Uses VaultSaveStudio's own xsave_bridge code (Xbox app broker, current user, no elevation).
"""
import json, shutil, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from xsave_bridge.broker.manager import start_discovery_broker, ensure_broker, close_broker
from xsave_bridge.auth.session import finish_xbox_app_login
from xsave_bridge.cloud.titlehub import fetch_title_history
from xsave_bridge.cloud.download import download_title
from xsave_bridge.cloud.upload import preview_upload_changes, upload_title_dir
from xsave_bridge.games.bl2 import workspace as ws
from xsave_bridge.games.bl2.wsg import wrap_player, unwrap_player
from engines.willow_wire import decode_player, read_protobuf, write_protobuf
import httpx

BL2 = "1204533074"
args = sys.argv[1:]
src = Path(args[0]).resolve(strict=True)
slot_arg = args[args.index("--slot") + 1] if "--slot" in args else None
dry = "--dry" in args
log = lambda *a: print("[zer0]", *a, flush=True)

log("connecting to Xbox app (must be signed in)...")
broker = start_discovery_broker(on_progress=lambda s: log("broker:", s))
if not broker.xuid:
    sys.exit("Xbox app returned no account. Sign in to the Xbox app first.")
session = finish_xbox_app_login(xuid=broker.xuid, gamertag=broker.gamertag)
log("account:", session.gamertag, session.xuid)

with httpx.Client(timeout=120, follow_redirects=True) as http:
    b = ensure_broker("00000000-0000-0000-0000-000000000000", xuid=session.xuid)
    titles = fetch_title_history(http, xuid=session.xuid, broker=b)
    title = next((t.to_public() for t in titles if str(t.to_public().get("title_id")).lstrip("0") == BL2), None)
    if not title or not title.get("scid") or not title.get("pfn"):
        sys.exit("Borderlands 2 cloud save not found on this Xbox account.")
    log("title:", title["name"])
    root = download_title(session, title_id=BL2, title_name=title["name"], scid=title["scid"],
                          pfn=title["pfn"], client=http, progress=lambda m, d=None: None)
log("downloaded to", root)

backup = Path.home() / "Desktop" / ("bl2_backup_" + time.strftime("%Y%m%d_%H%M%S"))
shutil.copytree(root, backup)
log("BACKUP saved to", backup)

hub = ws.list_hub(root)
for c in hub["characters"]:
    log("slot", c["slot"], c.get("label"), c.get("class_path"))
if slot_arg:
    target = next((c for c in hub["characters"] if c["slot"].lower() == slot_arg.lower()), None)
else:
    zs = [c for c in hub["characters"] if "assassin" in str(c.get("class_path", "")).lower()
          or "assassin" in str(c.get("class_name", "")).lower()]
    if len(zs) != 1:
        sys.exit(f"Found {len(zs)} Zer0/Assassin characters; rerun with --slot SaveXXXX.sav")
    target = zs[0]
if not target:
    sys.exit("Slot not found.")
log("replacing", target["slot"], target.get("label"))

index = ws._slot_index(target["slot"])
player = read_protobuf(decode_player(src.read_bytes()))
player[20] = [[0, index]]
data = wrap_player(write_protobuf(player))
assert read_protobuf(unwrap_player(data)) == player
manifest = ws._load_manifest(root)
blob = ws._find_blob(manifest, target["slot"])
ws._write_blob(root, blob, data)
log("new character:", ws.read_character(root, target["slot"]).get("label", "ok"))

prev = preview_upload_changes(root)
log("changes:", json.dumps(prev.get("changes"), default=str)[:500])
if dry:
    sys.exit("dry run, nothing uploaded")
result = upload_title_dir(session, root, progress=lambda m, d=None: log("upload:", m))
log("RESULT:", json.dumps(result, default=str)[:1500])
log("DONE uploaded =", result.get("uploaded"))
close_broker()
