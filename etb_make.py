"""Add a NEW Escape the Backrooms story save (Nightmare, final main-route level) to the
signed-in Xbox account's cloud save, using VaultSaveStudio's own xsave_bridge code.

Run from the VaultSaveStudio source folder (C:\\Users\\Glizzy\\vsssrc\\VaultSaveStudio-main):

    python etb_make.py --list          # download + backup + print every container/save, then exit
    python etb_make.py --dry           # build the new save + MAINSAVE edit locally, show the diff, no upload
    python etb_make.py                 # same, then upload

APPROACH: REFERENCE-CLONE. The new save is a byte-level clone of one of the user's own story saves
(the Nightmare one when there is one, e.g. MULTIPLAYER__Nightmare). Every property, the GVAS header,
the save class, PlayerData and the trailer are kept exactly; only these are changed:
  * LevelsCompleted: every entry's HasCompleted_* (and HasUnlockedHub_*) bool set to true; all entries
    the save already records are kept, none are added.
  * CurrentLevel: the latest ETBSaveManager main-route level that EXISTS in that save's own
    LevelsCompleted key list (or --level KEY, which must be in that list).
  * Difficulty: Nightmare (E_Difficulty::NewEnumerator2).
  * FoundFirstKey: true, only when it is a plain BoolProperty. KeysFound / LaddersFound are printed
    and left as they are (their meaning is not known well enough to change safely).

Options:
    --name BASE        slot name part, no underscores (default Glizzy -> MULTIPLAYER_Glizzy_Nightmare)
    --display TEXT     display name, only written if MAINSAVE already has a SaveDisplayNamesLookup
    --level KEY        override CurrentLevel (must be a key in the reference save's LevelsCompleted)
    --difficulty D     Easy|Normal|Hard|Nightmare (default Nightmare; also the slot suffix)
    --ref CONTAINER    pick the reference story-save container explicitly
    --title-id ID      pick the ETB title explicitly if the name search is ambiguous
    --local DIR        skip Xbox login/download; work on an already-downloaded VSS title folder (never uploads)
    --force            continue past the "structure looks unusual" checks (still never overwrites a save)
    --selftest         offline checks (no Xbox, no files touched)

Existing saves are never deleted or rewritten; the only existing container that changes is MAINSAVE,
where the new slot is put at the front of SingleplayerSaves. Every other MAINSAVE property is kept
byte-for-byte (checked), and no SaveDisplayNamesLookup is created when MAINSAVE has none.
"""
from __future__ import annotations

import json
import re
import shutil
import struct
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

LOG_PREFIX = "[etb]"


def log(*a):
    print(LOG_PREFIX, *a, flush=True)


# ----------------------------------------------------------------------------------------------
# ETBSaveManager data (ported verbatim)
# ----------------------------------------------------------------------------------------------

# new_save.rs MAIN_STORYLINE_LEVELS (first 18 of ENDING_LEVELS[0])
MAIN_STORYLINE_LEVELS = [
    ("Level 0", "Level0"), ("Habitable Zone", "TopFloor"), ("Habitable Zone", "MiddleFloor"),
    ("Habitable Zone", "GarageLevel2"), ("Habitable Zone", "BottomFloor"), ("The Hub", "TheHub"),
    ("Pipe Dreams", "Pipes1"), ("Electrical Station", "ElectricalStation"), ("Abandoned Office", "Office"),
    ("Terror Hotel", "Hotel"), ("Terror Hotel", "Floor3"), ("Terror Hotel", "BoilerRoom"),
    ("Pipe Dreams", "Pipes2"), ("Level Fun", "LevelFun"), ("Afterparty", "L_AfterParty"),
    ("The Poolrooms", "Poolrooms"), ("Run for your Life!", "LevelRun"), ("The End", "TheEnd"),
]
# new_save.rs ALL_LEVELS == src/data/endingsData.ts ENDING_LEVELS[0] (full main route, in order)
ALL_LEVELS = MAIN_STORYLINE_LEVELS + [
    ("Level 94", "Level94"), ("Level 94", "AnimatedKingdom"), ("Lights Out", "LightsOut"),
    ("Thalassophobia", "OceanMap"), ("Cave System", "CaveLevel"), ("Level 188", "Level05"),
    ("Level 9", "Level9"), ("Level 9", "AbandonedBase"), ("Level 10", "Level10"),
    ("Level 3999", "Level3999"), ("Level 0.2", "Level07"), ("Snackrooms", "Snackrooms"),
    ("Level !~!", "LevelDash"), ("Level 188 Expanded", "Level188_Expanded"),
    ("The Poolrooms Expanded", "Poolrooms_Expanded"), ("The Poolrooms Expanded", "WaterPark_Level01_P"),
    ("The Poolrooms Expanded", "WaterPark_Level02_P"), ("The Poolrooms Expanded", "WaterPark_Level03_P"),
    ("Level Fun Expanded", "LevelFun_Expanded"), ("Level Fun Expanded", "Zone1_Modified"),
    ("Level Fun Expanded", "Zone2_Modified"), ("Level Fun Expanded", "Zone3_Baked"),
    ("Level Fun Expanded", "Zone4"), ("Level 298", "LD_WinterPark"),
    ("Level B25 - Furniture Store", "L_B25"), ("Level 52", "Level52"), ("Level 55.1", "TunnelLevel"),
]
FINAL_MAIN_LEVEL = ALL_LEVELS[-1][1]  # "TunnelLevel" (Level 55.1)
MEG_LOCKED_LEVELS = {"Level0", "TopFloor", "MiddleFloor", "GarageLevel2", "BottomFloor", "TheHub"}

DISPLAY_NAME_FIELD = "DisplayName_24_E62A59304187EE5783D725B3DCDE520C"
HAS_COMPLETED_FIELD = "HasCompleted_4_EA1ED1B4409DB7F46F5846B1CB695EF3"
HAS_UNLOCKED_HUB_FIELD = "HasUnlockedHub_21_7FD307464C90A6868642B3AEBCDA508D"
LEVEL_NAME_FIELD = "LevelName_8_4C45C1AA462CC6194F50ADAADFB106A8"
TIME_FIELD = "Time_2_59B2BD3A4F00EEBB9DEECCA10EEA1022"
WORLD_FIELD = "World_14_07F9F91140BC22FA10EDBA9F6EED48E9"
ITEMS_FIELD = "Items_19_783746F14C74611D03643BB2DF689058"
SANITY_LEVEL_FIELD = "SanityLevel_16_3DCC15864CC44BF25D86A09EED0B2065"

DIFFICULTY_LABELS = {  # save_shared.rs update_difficulty; Normal = no Difficulty property
    "Easy": "E_Difficulty::NewEnumerator0",
    "Hard": "E_Difficulty::NewEnumerator1",
    "Nightmare": "E_Difficulty::NewEnumerator2",
}
LABEL_TO_DIFFICULTY = {v: k for k, v in DIFFICULTY_LABELS.items()}

SINGLEPLAYER_SAVES_KEY = "SingleplayerSaves"
DISPLAY_NAMES_KEY = "SaveDisplayNamesLookup"

# public/BasicArchive.json header + struct GUIDs (uesave FGuid string form)
TEMPLATE_SAVE_TYPE = "/Game/SaveSystem/BP_New_SaveGame.BP_New_SaveGame_C"
TEMPLATE_HEADER = dict(save_game_version=2, ue4=522, major=4, minor=27, patch=2, build=0,
                       branch="++UE4+Release-4.27", custom_format=3)
TEMPLATE_CUSTOM_VERSIONS = [
    ("40d2fba7-4b48-4ce5-b038-5a75884e499e", 7), ("fcf57afa-5076-4283-b9a9-e658ffa02d32", 68),
    ("11310aed-2e55-4d61-af67-9aa3c5a1082c", 17), ("24bb7af3-5646-4f83-1f2f-2dc249ad96ff", 5),
    ("76a52329-0923-45b5-98ae-d841cf2f6ad8", 5), ("5fbc6907-55c8-40ae-8e67-f1845efff13f", 1),
    ("fb26e412-1f15-4b4d-9372-550a961d2f70", 3), ("82e77c4e-3323-43a5-b46b-13c597310df3", 0),
    ("9c54d522-a826-4fbe-9421-074661b482d0", 43), ("b0d832e4-1f89-4f0d-accf-7eb736fd4aa2", 10),
    ("e1c64328-a22c-4d53-a36c-8e866417bd8c", 0), ("375ec13c-06e4-48fb-b500-84f0262a717e", 4),
    ("e4b068ed-f494-42e9-a231-da0b2e46bb41", 40), ("cffc743f-43b0-4480-9391-14df171d2073", 37),
    ("b02b49b5-bb20-44e9-a304-32b752e40360", 3), ("a4e4105c-59a1-49b5-a7c5-40c4547edfee", 0),
    ("39c831c9-5ae6-47dc-9a44-9c173e1c8e7c", 0), ("78f01b33-ebea-4f98-b9b4-84eaccb95aa2", 14),
    ("6631380f-2d4d-43e0-8009-cf276956a95a", 0), ("12f88b9f-8875-4afc-a67c-d90c383abd29", 45),
    ("7b5ae74c-d270-4c10-a958-57980b212a5a", 13), ("d7296918-1dd6-4bdd-9de2-64a83cc13884", 3),
    ("c2a15278-bfe7-4afe-6c17-90ff531df755", 1), ("6eaca3d4-40ec-4cc1-b786-8bed09428fc5", 3),
    ("29e575dd-e0a3-4627-9d10-d276232cdcea", 17), ("af43a65d-7fd3-4947-9873-3e8ed9c1bb05", 15),
    ("6b266cec-1ec7-4b8f-a30b-e4d90942fc07", 1), ("0df73d61-a23f-47ea-b727-89e90c41499a", 1),
    ("601d1886-ac64-4f84-aa16-d3de0deac7d6", 47), ("e7086368-6b23-4c58-8439-1b7016265e91", 1),
    ("9dffbcd6-494f-0158-e221-12823c92a888", 10), ("f2aed0ac-9afe-416f-8664-aa7ffa26d6fc", 1),
    ("174f1f0b-b4c6-45a5-b13f-2ee8d0fb917d", 10), ("35f94a83-e258-406c-a318-09f59610247c", 41),
    ("b68fc16e-8b1b-42e2-b453-215c058844fe", 1), ("b2e18506-4273-cfc2-a54e-f4bb758bba07", 1),
    ("64f58936-fd1b-42ba-ba96-7289d5d0fa4e", 1), ("6f0ed827-a609-4895-9c91-998d90180ea4", 2),
    ("717f9ee7-e9b0-493a-88b3-91321b388107", 8), ("54683250-8099-48af-8bc8-9896fbadf9b7", 0),
    ("430c4d19-7154-4970-8769-9b69df90b0e5", 15), ("aafe32bd-5395-4c14-b66a-5e251032d1dd", 1),
    ("23afe18e-4ce1-4e58-8d61-c252b953beb7", 11), ("a462b7ea-f499-4e3a-99c1-ec1f8224e1b2", 4),
    ("2eb5fdbd-01ac-4d10-8136-f38f3393a5da", 5), ("509d354f-f6e6-492f-a749-85b2073c631c", 0),
    ("4a56eb40-10f5-11dc-92d3-347eb2c96ae7", 2), ("d78a4a00-e858-4697-baa8-19b5487d46b4", 18),
    ("5579f886-933a-4c1f-83ba-087b6361b92f", 2), ("612fbe52-da53-400b-910d-4f919fb1857c", 1),
    ("a4237a36-caea-41c9-8fa2-18f858681bf3", 4), ("804e3f75-7088-4b49-a4d6-8c063c7eb6dc", 5),
    ("fb680af2-59ef-4ba3-baa8-19b573c8443d", 2), ("9950b70e-b41a-4e17-bbcc-fa0d57817fd6", 1),
    ("ab965196-45d8-08fc-b7d7-228d78ad569e", 1),
]
GUID_S_LEVELSTATS = "06e675d4-4bbd-2e16-2f43-dbb447d5d692"
GUID_S_WORLDCOMMON = "40fb9965-4c4e-9edc-2fdf-a68d06fdf380"
GUID_S_DROPPEDITEM = "3cf48f27-4372-dcdb-d317-b89ae6cf0d83"
NIL_GUID = b"\0" * 16


def guid_bytes(s: str) -> bytes:
    """uesave FGuid string -> wire bytes (four u32, each parsed from 8 hex chars, written LE)."""
    h = s.replace("-", "")
    if len(h) != 32:
        raise ValueError("bad guid " + s)
    return b"".join(struct.pack("<I", int(h[i:i + 8], 16)) for i in range(0, 32, 8))


def guid_str(b: bytes) -> str:
    a, bb, c, d = struct.unpack("<4I", b)
    h = f"{a:08x}{bb:08x}{c:08x}{d:08x}"
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


# ----------------------------------------------------------------------------------------------
# Minimal UE4 GVAS reader/writer (UE 4.27 tagged properties). Top-level properties keep their
# exact bytes; only properties we rebuild are re-serialised.
# ----------------------------------------------------------------------------------------------

class GvasError(ValueError):
    pass


class Reader:
    def __init__(self, data: bytes, pos: int = 0, end: int | None = None):
        self.d = data
        self.p = pos
        self.end = len(data) if end is None else end

    def take(self, n: int) -> bytes:
        if n < 0 or self.p + n > self.end:
            raise GvasError(f"read past end at {self.p} (+{n}, end {self.end})")
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def u8(self):
        return self.take(1)[0]

    def i32(self):
        return struct.unpack("<i", self.take(4))[0]

    def u32(self):
        return struct.unpack("<I", self.take(4))[0]

    def u16(self):
        return struct.unpack("<H", self.take(2))[0]

    def f32(self):
        return struct.unpack("<f", self.take(4))[0]

    def fstr(self) -> str:
        n = self.i32()
        if n == 0:
            return ""
        if n > 0:
            if n > 1 << 24:
                raise GvasError("string too long")
            raw = self.take(n)
            if raw[-1:] != b"\0":
                raise GvasError("string not NUL terminated")
            return raw[:-1].decode("latin-1")
        n = -n
        if n > 1 << 24:
            raise GvasError("string too long")
        raw = self.take(n * 2)
        return raw[:-2].decode("utf-16-le")


def w_fstr(s: str) -> bytes:
    if s == "":
        return struct.pack("<i", 0)
    if all(ord(c) < 128 for c in s):
        b = s.encode("ascii") + b"\0"
        return struct.pack("<i", len(b)) + b
    b = s.encode("utf-16-le") + b"\0\0"
    return struct.pack("<i", -(len(b) // 2)) + b


class Prop:
    """One tagged property. tag_extra = type-specific tag bytes (bool value / enum / struct name+guid /
    inner types). raw = the value bytes exactly as stored (size bytes)."""

    def __init__(self, name, ptype, index=0, tag_extra=b"", guid=None, raw=b"", meta=None):
        self.name, self.type, self.index = name, ptype, index
        self.tag_extra, self.guid, self.raw = tag_extra, guid, raw
        self.meta = meta or {}

    def to_bytes(self) -> bytes:
        out = w_fstr(self.name) + w_fstr(self.type) + struct.pack("<ii", len(self.raw), self.index)
        out += self.tag_extra
        out += (b"\x01" + self.guid) if self.guid else b"\x00"
        return out + self.raw

    def __repr__(self):
        return f"Prop({self.name!r}, {self.type}, meta={self.meta}, {len(self.raw)}B)"


def read_tag(r: Reader) -> Prop | None:
    name = r.fstr()
    if name == "None":
        return None
    ptype = r.fstr()
    size = r.i32()
    index = r.i32()
    start = r.p
    meta = {}
    if ptype == "BoolProperty":
        meta["bool"] = bool(r.u8())
    elif ptype in ("ByteProperty", "EnumProperty"):
        meta["enum"] = r.fstr()
    elif ptype == "StructProperty":
        meta["struct"] = r.fstr()
        meta["struct_guid"] = r.take(16)
    elif ptype in ("ArrayProperty", "SetProperty"):
        meta["inner"] = r.fstr()
    elif ptype == "MapProperty":
        meta["key"] = r.fstr()
        meta["value"] = r.fstr()
    tag_extra = r.d[start:r.p]
    guid = r.take(16) if r.u8() else None
    raw = r.take(size)
    return Prop(name, ptype, index, tag_extra, guid, raw, meta)


def read_props(r: Reader) -> list[Prop]:
    props = []
    while True:
        p = read_tag(r)
        if p is None:
            return props
        props.append(p)


def write_props(props) -> bytes:
    return b"".join(p.to_bytes() for p in props) + w_fstr("None")


class Gvas:
    def __init__(self, header: bytes, save_type: str, props: list[Prop], trailer: bytes, info: dict):
        self.header, self.save_type, self.props, self.trailer, self.info = header, save_type, props, trailer, info

    @classmethod
    def parse(cls, data: bytes) -> "Gvas":
        r = Reader(data)
        if r.take(4) != b"GVAS":
            raise GvasError("not a GVAS file")
        sgv = r.u32()
        ue4 = r.u32()
        ue5 = r.u32() if (sgv >= 3 and sgv != 34) else None
        major, minor, patch = r.u16(), r.u16(), r.u16()
        build = r.u32()
        branch = r.fstr()
        customs = []
        cfmt = None
        if (major, minor) >= (4, 12):
            cfmt = r.u32()
            for _ in range(r.u32()):
                customs.append((guid_str(r.take(16)), r.i32()))
        header = data[:r.p]
        if ue5 is not None and ue5 >= 1012:
            raise GvasError("UE5.4+ property tags are not supported by this script")
        save_type = r.fstr()
        props = read_props(r)
        trailer = data[r.p:]
        info = dict(save_game_version=sgv, ue4=ue4, ue5=ue5, engine=f"{major}.{minor}.{patch}",
                    build=build, branch=branch, custom_format=cfmt, custom_versions=customs)
        return cls(header, save_type, props, trailer, info)

    def to_bytes(self) -> bytes:
        return self.header + w_fstr(self.save_type) + write_props(self.props) + self.trailer

    def get(self, name: str) -> Prop | None:
        return next((p for p in self.props if p.name == name and p.index == 0), None)

    def names(self):
        return [p.name for p in self.props]


def template_header_bytes() -> bytes:
    h = TEMPLATE_HEADER
    out = b"GVAS" + struct.pack("<II", h["save_game_version"], h["ue4"])
    out += struct.pack("<HHHI", h["major"], h["minor"], h["patch"], h["build"]) + w_fstr(h["branch"])
    out += struct.pack("<II", h["custom_format"], len(TEMPLATE_CUSTOM_VERSIONS))
    for g, v in TEMPLATE_CUSTOM_VERSIONS:
        out += guid_bytes(g) + struct.pack("<i", v)
    return out


# ---- value decoders (for summaries and checks) ----

def dec_str(p: Prop) -> str:
    return Reader(p.raw).fstr()


def dec_float(p: Prop) -> float:
    return struct.unpack("<f", p.raw)[0]


def dec_byte(p: Prop):
    if p.meta.get("enum", "None") == "None" and p.type == "ByteProperty":
        return p.raw[0]
    return Reader(p.raw).fstr()


def dec_str_array(p: Prop) -> list[str]:
    if p.type != "ArrayProperty" or p.meta.get("inner") not in ("StrProperty", "NameProperty"):
        raise GvasError(f"{p.name} is not a string array ({p.type}/{p.meta.get('inner')})")
    r = Reader(p.raw)
    out = [r.fstr() for _ in range(r.i32())]
    if r.p != len(p.raw):
        raise GvasError(f"{p.name}: trailing bytes")
    return out


def dec_struct_array(p: Prop):
    """-> (inner_tag_info, [list[Prop] per element])"""
    if p.type != "ArrayProperty" or p.meta.get("inner") != "StructProperty":
        raise GvasError(f"{p.name} is not a struct array")
    r = Reader(p.raw)
    n = r.i32()
    inner = read_tag_header_only(r)
    elems = [read_props(r) for _ in range(n)]
    if r.p != len(p.raw):
        raise GvasError(f"{p.name}: trailing bytes")
    return inner, elems


def read_tag_header_only(r: Reader) -> dict:
    name = r.fstr()
    ptype = r.fstr()
    size = r.i32()
    index = r.i32()
    if ptype != "StructProperty":
        raise GvasError("expected StructProperty inner tag, got " + ptype)
    sname = r.fstr()
    sguid = r.take(16)
    has = r.u8()
    if has:
        r.take(16)
    return dict(name=name, size=size, index=index, struct=sname, guid=sguid)


def dec_str_map(p: Prop) -> list[tuple[str, str]]:
    if p.type != "MapProperty" or p.meta.get("key") != "StrProperty" or p.meta.get("value") != "StrProperty":
        raise GvasError(f"{p.name} is not Map<Str,Str>")
    r = Reader(p.raw)
    removed = r.i32()
    if removed != 0:
        raise GvasError(f"{p.name}: keys-to-remove = {removed}, unsupported")
    out = [(r.fstr(), r.fstr()) for _ in range(r.i32())]
    if r.p != len(p.raw):
        raise GvasError(f"{p.name}: trailing bytes")
    return out


# ---- property builders ----

def P_bool(name, v):
    return Prop(name, "BoolProperty", tag_extra=bytes([1 if v else 0]), raw=b"", meta={"bool": bool(v)})


def P_str(name, v):
    return Prop(name, "StrProperty", raw=w_fstr(v))


def P_name(name, v):
    return Prop(name, "NameProperty", raw=w_fstr(v))


def P_float(name, v):
    return Prop(name, "FloatProperty", raw=struct.pack("<f", v))


def P_enum_byte(name, enum, label):
    return Prop(name, "ByteProperty", tag_extra=w_fstr(enum), raw=w_fstr(label), meta={"enum": enum})


def P_struct(name, struct_name, guid: bytes, props):
    return Prop(name, "StructProperty", tag_extra=w_fstr(struct_name) + guid, raw=write_props(props),
                meta={"struct": struct_name})


def P_struct_array(name, struct_name, guid: bytes, elements):
    body = b"".join(write_props(e) for e in elements)
    inner = (w_fstr(name) + w_fstr("StructProperty") + struct.pack("<ii", len(body), 0)
             + w_fstr(struct_name) + guid + b"\x00")
    return Prop(name, "ArrayProperty", tag_extra=w_fstr("StructProperty"),
                raw=struct.pack("<i", len(elements)) + inner + body, meta={"inner": "StructProperty"})


def P_str_array(name, values, inner="StrProperty"):
    raw = struct.pack("<i", len(values)) + b"".join(w_fstr(v) for v in values)
    return Prop(name, "ArrayProperty", tag_extra=w_fstr(inner), raw=raw, meta={"inner": inner})


def P_str_map(name, pairs):
    raw = struct.pack("<ii", 0, len(pairs)) + b"".join(w_fstr(k) + w_fstr(v) for k, v in pairs)
    return Prop(name, "MapProperty", tag_extra=w_fstr("StrProperty") + w_fstr("StrProperty"), raw=raw,
                meta={"key": "StrProperty", "value": "StrProperty"})


# ----------------------------------------------------------------------------------------------
# Template builder (port of new_save.rs create_new_save). NOT used for the upload any more
# (the upload clones the user's own save); kept for test fixtures and comparison.
# ----------------------------------------------------------------------------------------------

def levels_to_generate(level: str):
    """new_save.rs generate_levels_completed with the frontend's flags (creation.ts):
    side storyline == level not in the first 18 -> all ALL_LEVELS completed."""
    main_keys = [k for _, k in MAIN_STORYLINE_LEVELS]
    if level not in main_keys:
        return [(d, k, True) for d, k in ALL_LEVELS]
    i = main_keys.index(level)
    return [(d, k, j < i) for j, (d, k) in enumerate(MAIN_STORYLINE_LEVELS[: i + 1])]


def build_story_save(level: str, difficulty: str, *, header: bytes | None = None,
                     save_type: str = TEMPLATE_SAVE_TYPE, trailer: bytes = b"\0\0\0\0",
                     guids: dict | None = None, player_prop: Prop | None = None) -> bytes:
    all_keys = [k for _, k in ALL_LEVELS]
    if level not in all_keys:
        raise ValueError(f"level {level!r} is not in ETBSaveManager's main-route table")
    if difficulty not in ("Easy", "Normal", "Hard", "Nightmare"):
        raise ValueError("difficulty must be Easy/Normal/Hard/Nightmare")
    g = {"S_LevelStats": guid_bytes(GUID_S_LEVELSTATS), "S_WorldCommon": guid_bytes(GUID_S_WORLDCOMMON),
         "S_DroppedItem": guid_bytes(GUID_S_DROPPEDITEM)}
    g.update(guids or {})
    side = level not in [k for _, k in MAIN_STORYLINE_LEVELS]     # creation.ts isSideStoryline
    meg = (level not in MEG_LOCKED_LEVELS) or side                # creation.ts megUnlocked
    processed = "Pipes" if level in ("Pipes1", "Pipes2") else level

    elems = []
    for disp, key, done in levels_to_generate(level):
        world = P_struct(WORLD_FIELD, "S_WorldCommon", g["S_WorldCommon"], [
            P_struct_array(ITEMS_FIELD, "S_DroppedItem", g["S_DroppedItem"], []),
            P_float(SANITY_LEVEL_FIELD, 100.0),
        ])
        elems.append([
            P_str(DISPLAY_NAME_FIELD, disp), P_bool(HAS_COMPLETED_FIELD, done),
            P_bool(HAS_UNLOCKED_HUB_FIELD, done), P_name(LEVEL_NAME_FIELD, key),
            P_float(TIME_FIELD, -1.0), world,
        ])

    # Property order = BasicArchive.json order after ETBSaveManager's edits
    # (PlayerData removed when no players are given; Difficulty removed and re-appended last).
    props = []
    if player_prop is not None:
        props.append(player_prop)
    props += [P_bool("IsMEGUnlocked", meg), P_bool("IsMEGPowerOn", meg), P_bool("IsMEGSecurityUnlocked", meg)]
    if processed != "Level0":
        props.append(P_name("CurrentLevel", processed))
    props.append(P_bool("HasCompletedMainEnding", side))
    props.append(P_struct_array("LevelsCompleted", "S_LevelStats", g["S_LevelStats"], elems))
    if level == "Pipes2":
        props.append(P_bool("UnlockedFun", True))
    if difficulty != "Normal":
        props.append(P_enum_byte("Difficulty", "E_Difficulty", DIFFICULTY_LABELS[difficulty]))
    gv = Gvas(header or template_header_bytes(), save_type, props, trailer, {})
    return gv.to_bytes()




# ----------------------------------------------------------------------------------------------
# Reference-clone (the approach used for the real upload)
# ----------------------------------------------------------------------------------------------

MAIN_ROUTE_KEYS = [k for _, k in ALL_LEVELS]
LEVEL_DISPLAY = {k: d for d, k in ALL_LEVELS}
HAS_COMPLETED_PREFIX = "HasCompleted_"
HAS_UNLOCKED_HUB_PREFIX = "HasUnlockedHub_"
LEVEL_NAME_PREFIX = "LevelName_"
# <KIND>_<Name>_<Difficulty>; Name may be empty (the real account has MULTIPLAYER__Nightmare)
SLOT_RE = re.compile(r"^([A-Za-z]+)_(.*)_([A-Za-z]+)$")
# top-level story-save props the clone may change; everything else must stay byte-identical
CLONE_MUTABLE = {"LevelsCompleted", "CurrentLevel", "Difficulty", "FoundFirstKey"}


def field(elem: list[Prop], prefix: str) -> Prop | None:
    """Struct member by name prefix (member names carry a per-build _N_GUID suffix)."""
    return next((q for q in elem if q.name == prefix.rstrip("_") or q.name.startswith(prefix)), None)


def split_struct_array(p: Prop):
    """-> (header dict that rebuilds the inner tag exactly, [list[Prop] per element])."""
    if p.type != "ArrayProperty" or p.meta.get("inner") != "StructProperty":
        raise GvasError(f"{p.name} is not a struct array ({p.type}/{p.meta.get('inner')})")
    r = Reader(p.raw)
    n = r.i32()
    h0 = r.p
    r.fstr()
    ptype = r.fstr()
    size_pos = r.p
    size = r.i32()
    r.i32()
    if ptype != "StructProperty":
        raise GvasError(f"{p.name}: inner tag type {ptype}")
    sname = r.fstr()
    sguid = r.take(16)
    if r.u8():
        r.take(16)
    hdr = dict(pre=p.raw[h0:size_pos], post=p.raw[size_pos + 4:r.p], struct=sname, guid=sguid)
    body_start = r.p
    elems = [read_props(r) for _ in range(n)]
    if r.p != len(p.raw):
        raise GvasError(f"{p.name}: trailing bytes")
    if size != len(p.raw) - body_start:
        raise GvasError(f"{p.name}: inner size {size} != body {len(p.raw) - body_start}")
    return hdr, elems


def join_struct_array(p: Prop, hdr: dict, elems) -> Prop:
    body = b"".join(write_props(e) for e in elems)
    raw = struct.pack("<i", len(elems)) + hdr["pre"] + struct.pack("<i", len(body)) + hdr["post"] + body
    return Prop(p.name, p.type, p.index, p.tag_extra, p.guid, raw, dict(p.meta))


def with_bool(p: Prop, v: bool) -> Prop:
    return Prop(p.name, p.type, p.index, bytes([1 if v else 0]), p.guid, b"", {**p.meta, "bool": bool(v)})


def describe_prop(p: Prop) -> str:
    """Short human description of a top-level property (for --list and the dry-run report)."""
    try:
        t = p.type
        if t == "BoolProperty":
            return f"Bool {p.meta.get('bool')}"
        if t == "IntProperty" and len(p.raw) == 4:
            return f"Int {struct.unpack('<i', p.raw)[0]}"
        if t == "FloatProperty" and len(p.raw) == 4:
            return f"Float {struct.unpack('<f', p.raw)[0]:g}"
        if t in ("StrProperty", "NameProperty"):
            return f"{t[:-8]} {dec_str(p)!r}"
        if t in ("ByteProperty", "EnumProperty"):
            return f"{t[:-8]}<{p.meta.get('enum')}> {dec_byte(p)!r}"
        if t in ("ArrayProperty", "SetProperty"):
            inner = p.meta.get("inner")
            r = Reader(p.raw)
            if t == "SetProperty":
                r.i32()
            n = r.i32()
            s = f"{t[:-8]}<{inner}> x{n}"
            if inner in ("StrProperty", "NameProperty") and n <= 40:
                s += " " + repr([r.fstr() for _ in range(n)])
            elif inner == "IntProperty" and n <= 40:
                s += " " + repr([r.i32() for _ in range(n)])
            elif inner == "BoolProperty" and n <= 60:
                s += " " + repr([bool(r.u8()) for _ in range(n)])
            elif inner == "StructProperty" and t == "ArrayProperty":
                hdr, elems = split_struct_array(p)
                s += f" struct={hdr['struct']} fields={[q.name for q in elems[0]] if elems else []}"
            return s
        if t == "MapProperty":
            r = Reader(p.raw)
            r.i32()
            return f"Map<{p.meta.get('key')},{p.meta.get('value')}> x{r.i32()} ({len(p.raw)}B)"
        if t == "StructProperty":
            return f"Struct<{p.meta.get('struct')}> ({len(p.raw)}B)"
        return f"{t} ({len(p.raw)}B)"
    except Exception as e:  # noqa: BLE001
        return f"{p.type} ({len(p.raw)}B, undecoded: {e})"


def level_keys(gv: Gvas) -> list[str]:
    p = gv.get("LevelsCompleted")
    if not p:
        return []
    _, elems = split_struct_array(p)
    out = []
    for e in elems:
        q = field(e, LEVEL_NAME_PREFIX)
        if q is None or q.type not in ("NameProperty", "StrProperty"):
            raise GvasError("a LevelsCompleted entry has no LevelName_* Name/Str field")
        out.append(dec_str(q))
    return out


def choose_final_level(keys: list[str]) -> str | None:
    """Latest ETBSaveManager main-route level that exists in this save's own key list."""
    present = [k for k in MAIN_ROUTE_KEYS if k in keys]
    return present[-1] if present else None


def clone_story(ref: Gvas, *, difficulty: str = "Nightmare", level: str | None = None, verbose=True):
    """Clone a real story save and make it a finished Nightmare save. -> (bytes, report dict)."""
    say = log if verbose else (lambda *a: None)
    if difficulty not in ("Easy", "Normal", "Hard", "Nightmare"):
        raise ValueError("difficulty must be Easy/Normal/Hard/Nightmare")
    if not ref.get("LevelsCompleted"):
        raise GvasError("reference save has no LevelsCompleted")
    rep = {"notes": []}
    props = list(ref.props)

    def put(name, newp):
        i = next(i for i, q in enumerate(props) if q.name == name and q.index == 0)
        props[i] = newp

    # ---- LevelsCompleted: everything completed ----
    lp = ref.get("LevelsCompleted")
    hdr, elems = split_struct_array(lp)
    if join_struct_array(lp, hdr, elems).raw != lp.raw:
        raise GvasError("LevelsCompleted does not re-encode byte-identically")
    keys = level_keys(ref)
    tmpl = {}
    for pref in (HAS_COMPLETED_PREFIX, HAS_UNLOCKED_HUB_PREFIX):
        for e in elems:
            q = field(e, pref)
            if q is not None:
                if q.type != "BoolProperty":
                    raise GvasError(f"{q.name} is {q.type}, expected BoolProperty")
                tmpl[pref] = (q, e.index(q))
                break
    if HAS_COMPLETED_PREFIX not in tmpl:
        raise GvasError("no HasCompleted_* field in any LevelsCompleted entry; cannot mark levels completed")
    new_elems, inserted = [], 0
    for e in elems:
        e = list(e)
        for pref, (tq, tpos) in tmpl.items():
            q = field(e, pref)
            if q is None:  # UE may omit a member equal to its default (false) -> add it
                e.insert(min(tpos, len(e)), with_bool(tq, True))
                inserted += 1
            else:
                e[e.index(q)] = with_bool(q, True)
        new_elems.append(e)
    put("LevelsCompleted", join_struct_array(lp, hdr, new_elems))
    rep["levels_struct"] = hdr["struct"]
    rep["level_fields"] = [q.name for q in elems[0]] if elems else []
    rep["level_keys"] = keys
    rep["completed_fields_set"] = [tmpl[p][0].name for p in tmpl]
    if inserted:
        rep["notes"].append(f"{inserted} missing HasCompleted/HasUnlockedHub member(s) added (value true)")

    # ---- CurrentLevel ----
    main_present = [k for k in MAIN_ROUTE_KEYS if k in keys]
    not_main = [k for k in keys if k not in MAIN_ROUTE_KEYS]
    main_missing = [k for k in MAIN_ROUTE_KEYS if k not in keys]
    auto = choose_final_level(keys)
    if level is None:
        if auto is None:
            raise GvasError("none of the save's LevelsCompleted keys are on ETBSaveManager's main route")
        level = auto
    elif level not in keys:
        raise GvasError(f"--level {level!r} is not in this save's LevelsCompleted keys {keys}")
    rep.update(level=level, level_auto=auto, main_route_present=main_present,
               keys_not_on_main_route=not_main, main_route_missing=main_missing)
    processed = "Pipes" if level in ("Pipes1", "Pipes2") else level  # creation.ts processedLevel
    cl = ref.get("CurrentLevel")
    if cl is not None:
        if cl.type not in ("NameProperty", "StrProperty"):
            raise GvasError(f"CurrentLevel is {cl.type}")
        put("CurrentLevel", Prop(cl.name, cl.type, cl.index, cl.tag_extra, cl.guid, w_fstr(processed), dict(cl.meta)))
    else:
        props.append(P_name("CurrentLevel", processed))
        rep["notes"].append("reference had no CurrentLevel; added one")
    rep["current_level_value"] = processed

    # ---- Difficulty ----
    dp = ref.get("Difficulty")
    if difficulty == "Normal":
        if dp is not None:
            props = [q for q in props if not (q.name == "Difficulty" and q.index == 0)]
    else:
        label = DIFFICULTY_LABELS[difficulty]
        if dp is None:
            props.append(P_enum_byte("Difficulty", "E_Difficulty", label))
            rep["notes"].append("reference had no Difficulty; added E_Difficulty byte")
        else:
            if dp.type not in ("ByteProperty", "EnumProperty") or dp.meta.get("enum", "None") == "None":
                raise GvasError(f"Difficulty has unexpected shape {dp.type}/{dp.meta}")
            if dec_byte(dp) != label:
                put("Difficulty", Prop(dp.name, dp.type, dp.index, dp.tag_extra, dp.guid, w_fstr(label), dict(dp.meta)))

    # ---- keys / ladders ----
    fk = ref.get("FoundFirstKey")
    if fk is not None:
        if fk.type == "BoolProperty":
            put("FoundFirstKey", with_bool(fk, True))
        else:
            rep["notes"].append(f"FoundFirstKey is {fk.type}; left unchanged")
    for n in ("KeysFound", "LaddersFound"):
        q = ref.get(n)
        if q is not None:
            rep["notes"].append(f"{n} left unchanged: {describe_prop(q)}")

    new = Gvas(ref.header, ref.save_type, props, ref.trailer, ref.info)
    data = new.to_bytes()

    # ---- verification ----
    chk = Gvas.parse(data)
    if chk.to_bytes() != data or chk.header != ref.header or chk.trailer != ref.trailer or chk.save_type != ref.save_type:
        raise GvasError("clone failed header/trailer/round-trip check")
    refmap = {(q.name, q.index): q.to_bytes() for q in ref.props}
    newmap = {(q.name, q.index): q.to_bytes() for q in chk.props}
    changed = sorted(k[0] for k in newmap if k in refmap and refmap[k] != newmap[k])
    added = sorted(k[0] for k in newmap if k not in refmap)
    removed = sorted(k[0] for k in refmap if k not in newmap)
    if set(changed + added + removed) - CLONE_MUTABLE:
        raise GvasError(f"clone touched unexpected properties: changed={changed} added={added} removed={removed}")
    if [q.name for q in chk.props if (q.name, q.index) in refmap] != [q.name for q in ref.props if (q.name, q.index) in newmap]:
        raise GvasError("clone changed property order")
    if "PlayerData" in refmap and newmap.get(("PlayerData", 0)) != refmap[("PlayerData", 0)]:
        raise GvasError("PlayerData changed")
    s = summarize_story(chk)
    if s["current_level"] != processed or s["difficulty"] != difficulty:
        raise GvasError(f"self-check failed: {s}")
    if s.get("levels_recorded") != len(keys) or s.get("levels_completed") != len(keys):
        raise GvasError(f"self-check failed: levels {s.get('levels_completed')}/{s.get('levels_recorded')} of {len(keys)}")
    if level_keys(chk) != keys:
        raise GvasError("level key list changed")
    rep.update(changed=changed, added=added, removed=removed, summary=s)
    say(f"reference LevelsCompleted keys ({len(keys)}, in save order): {keys}")
    say(f"  on ETBSaveManager main route: {main_present}")
    say(f"  not on main route: {not_main}")
    say(f"  main-route levels this save does not know: {main_missing}")
    say(f"CurrentLevel choice: {level!r} ({LEVEL_DISPLAY.get(level, '?')})"
        + ("" if level == auto else f" [--level override; automatic choice was {auto!r}]"))
    return data, rep


def summarize_story(gv: Gvas, slot_name: str = "") -> dict:
    out = {"save_type": gv.save_type}
    p = gv.get("CurrentLevel")
    out["current_level"] = dec_str(p) if p else "Level0 (no CurrentLevel)"
    p = gv.get("Difficulty")
    out["difficulty"] = LABEL_TO_DIFFICULTY.get(dec_byte(p), str(dec_byte(p))) if p else "Normal (no Difficulty)"
    m = SLOT_RE.match(slot_name.split("/")[-1]) if slot_name else None
    if m:
        out["name_from_slot"], out["difficulty_from_slot"] = m.group(2), m.group(3)
    for b in ("HasCompletedMainEnding", "IsMEGUnlocked", "FoundFirstKey"):
        q = gv.get(b)
        if q and q.type == "BoolProperty":
            out[b] = q.meta.get("bool")
    p = gv.get("LevelsCompleted")
    if p:
        try:
            hdr, elems = split_struct_array(p)
            out["levels_recorded"] = len(elems)
            out["levels_completed"] = sum(1 for e in elems for q in e
                                          if q.name.startswith(HAS_COMPLETED_PREFIX) and q.meta.get("bool"))
            out["levels_struct"] = hdr["struct"]
        except GvasError as e:
            out["levels_error"] = str(e)
    p = gv.get("PlayerData")
    if p:
        out["player_data_bytes"] = len(p.raw)
    out["properties"] = gv.names()
    return out


def is_story_save(gv: Gvas) -> bool:
    n = set(gv.names())
    return bool(n & {"LevelsCompleted", "CurrentLevel"}) and SINGLEPLAYER_SAVES_KEY not in n


def is_mainsave(gv: Gvas, container: str) -> bool:
    return SINGLEPLAYER_SAVES_KEY in gv.names() or container.split("/")[-1].upper() == "MAINSAVE"


def story_difficulty(gv: Gvas) -> str:
    p = gv.get("Difficulty")
    if p is None:
        return "Normal"
    try:
        return LABEL_TO_DIFFICULTY.get(dec_byte(p), str(dec_byte(p)))
    except Exception:  # noqa: BLE001
        return "?"


def register_in_mainsave(ms: Gvas, slot: str, display: str | None) -> Gvas:
    """common.rs add_save_to_mainsave: SingleplayerSaves upsert at front. A display name is added only when
    MAINSAVE already has a SaveDisplayNamesLookup (the real Xbox MAINSAVE has none). Every other property
    keeps its exact bytes."""
    props = list(ms.props)
    idx = next((i for i, p in enumerate(props) if p.name == SINGLEPLAYER_SAVES_KEY and p.index == 0), None)
    if idx is None:
        props.append(P_str_array(SINGLEPLAYER_SAVES_KEY, [slot]))
    else:
        old = props[idx]
        names = [s for s in dec_str_array(old) if s != slot]
        new = P_str_array(SINGLEPLAYER_SAVES_KEY, [slot] + names, inner=old.meta["inner"])
        new.guid = old.guid
        new.index = old.index
        props[idx] = new
    idx = next((i for i, p in enumerate(props) if p.name == DISPLAY_NAMES_KEY and p.index == 0), None)
    if idx is not None and display:
        old = props[idx]
        pairs = dec_str_map(old)
        if not any(k == slot for k, _ in pairs):
            pairs.append((slot, display))
        new = P_str_map(DISPLAY_NAMES_KEY, pairs)
        new.guid = old.guid
        props[idx] = new
    return Gvas(ms.header, ms.save_type, props, ms.trailer, ms.info)


# ----------------------------------------------------------------------------------------------
# Title-folder handling (VSS download layout)
# ----------------------------------------------------------------------------------------------

def container_of(file_name: str) -> str:
    return file_name[: -len(",savedgame")] if file_name.lower().endswith(",savedgame") else file_name


def atom_path(root: Path, blob: dict, atom: dict) -> Path:
    from xsave_bridge.util import sanitize_segment
    parts = [sanitize_segment(p, fallback="blob") for p in container_of(blob["file_name"]).replace("\\", "/").split("/")
             if p and p not in {".", ".."}] or ["blob"]
    recon = root.joinpath("reconstructed", *parts, sanitize_segment(atom["atom_name"], fallback="atom"))
    raw = root / atom["raw_relative_path"]
    return recon if recon.is_file() else raw


def inventory(root: Path):
    manifest = json.loads((root / "export_manifest.json").read_text(encoding="utf-8"))
    rows = []
    for blob in manifest.get("blobs") or []:
        container = container_of(str(blob.get("file_name") or ""))
        for atom in blob.get("atoms") or []:
            path = atom_path(root, blob, atom)
            data = path.read_bytes() if path.is_file() else b""
            row = dict(blob=blob, atom=atom, container=container, path=path, data=data, gvas=None, err=None)
            if data.startswith(b"GVAS"):
                try:
                    row["gvas"] = Gvas.parse(data)
                    if row["gvas"].to_bytes() != data:
                        row["err"] = "GVAS round-trip mismatch"
                except Exception as e:  # noqa: BLE001
                    row["err"] = f"{type(e).__name__}: {e}"
            rows.append(row)
    return manifest, rows




def print_inventory(manifest, rows):
    log(f"title: {manifest.get('title_name')} id={manifest.get('title_id')} scid={manifest.get('scid')}")
    log(f"{len(manifest.get('blobs') or [])} container(s):")
    for blob in manifest.get("blobs") or []:
        atoms = ", ".join(f"{a.get('atom_name')}={a.get('size_bytes')}B" for a in blob.get("atoms") or [])
        log(f"  container {blob.get('file_name')!r} display={blob.get('display_name')!r} "
            f"etag={'yes' if blob.get('etag') else 'no'}{' LOCAL_NEW' if blob.get('local_new') else ''} atoms: {atoms}")
    for row in rows:
        gv = row["gvas"]
        tag = f"{row['container']} / {row['atom']['atom_name']}"
        if row["err"]:
            log(f"  [{tag}] PARSE PROBLEM: {row['err']}")
            continue
        if gv is None:
            log(f"  [{tag}] not GVAS ({row['data'][:8].hex()}, {len(row['data'])}B)")
            continue
        if is_mainsave(gv, row["container"]):
            log(f"  [{tag}] MAINSAVE type={gv.save_type} engine={gv.info['engine']} props={gv.names()}")
            for p in gv.props:
                if p.name == SINGLEPLAYER_SAVES_KEY:
                    log(f"      SingleplayerSaves = {dec_str_array(p)}")
                elif p.name == DISPLAY_NAMES_KEY:
                    try:
                        log(f"      SaveDisplayNamesLookup = {dec_str_map(p)}")
                    except GvasError as e:
                        log(f"      SaveDisplayNamesLookup: {e}")
                else:
                    log(f"      {p.name}: {describe_prop(p)}")
        elif is_story_save(gv):
            log(f"  [{tag}] STORY SAVE {json.dumps(summarize_story(gv, row['container']))}")
            for p in gv.props:
                if p.name not in ("LevelsCompleted", "PlayerData"):
                    log(f"      {p.name}: {describe_prop(p)}")
            try:
                log(f"      LevelsCompleted keys: {level_keys(gv)}")
                lp = gv.get("LevelsCompleted")
                if lp:
                    _, el = split_struct_array(lp)
                    if el:
                        log(f"      LevelsCompleted entry fields: {[q.name for q in el[0]]}")
            except GvasError as e:
                log(f"      LevelsCompleted: {e}")
        else:
            log(f"  [{tag}] other GVAS type={gv.save_type} props={gv.names()}")


def pick_reference(stories, registry, want: str | None):
    """Prefer an explicit --ref; else a Nightmare story save (registry order first); else registry order."""
    def cname(r):
        return r["container"].split("/")[-1]
    if want:
        hit = [r for r in stories if cname(r).casefold() == want.casefold() or r["container"].casefold() == want.casefold()]
        if not hit:
            raise SystemExit(f"ABORT: --ref {want!r} is not a story-save container: {[cname(r) for r in stories]}")
        return hit[0], "--ref"
    order = sorted(stories, key=lambda r: registry.index(cname(r)) if cname(r) in registry else len(registry))
    nm = [r for r in order if story_difficulty(r["gvas"]) == "Nightmare"]
    if nm:
        return nm[0], "Nightmare story save"
    nm = [r for r in order if cname(r).lower().endswith("_nightmare")]
    if nm:
        return nm[0], "slot name ends _Nightmare"
    return (order[0], "first registered story save (no Nightmare save found)") if order else (None, "")


def plan_and_stage(root: Path, *, base: str, display: str, level: str | None, difficulty: str, force: bool,
                   ref_name: str | None = None) -> list[str]:
    """Validate the layout, clone the reference save, stage it as a local_new container and register it in
    MAINSAVE. Returns ordered change keys for upload (new save first, MAINSAVE last)."""
    from xsave_bridge.util import atomic_write_bytes, atomic_write_json, sanitize_segment
    from xsave_bridge.wgs.export import export_wgs_from_raw

    manifest, rows = inventory(root)
    problems = []
    bad = [r for r in rows if r["err"]]
    if bad:
        problems.append("some GVAS atoms did not parse/round-trip: " + ", ".join(r["container"] for r in bad))
    mains = [r for r in rows if r["gvas"] and is_mainsave(r["gvas"], r["container"])]
    stories = [r for r in rows if r["gvas"] and not r["err"] and is_story_save(r["gvas"])]
    if len(mains) != 1:
        raise SystemExit(f"ABORT: expected exactly one MAINSAVE, found {len(mains)}: {[r['container'] for r in mains]}")
    main = mains[0]
    ms = main["gvas"]
    if len(main["blob"]["atoms"]) != 1:
        problems.append("MAINSAVE container has more than one atom")
    sp = ms.get(SINGLEPLAYER_SAVES_KEY)
    registry = dec_str_array(sp) if sp else []
    if not sp:
        problems.append("MAINSAVE has no SingleplayerSaves list")
    has_lookup = ms.get(DISPLAY_NAMES_KEY) is not None
    if has_lookup:
        dec_str_map(ms.get(DISPLAY_NAMES_KEY))  # raises if shape is unexpected
    conts = {r["container"].split("/")[-1].casefold() for r in rows}
    missing = [n for n in registry if n.casefold() not in conts]
    if missing:
        problems.append(f"SingleplayerSaves names with no matching container: {missing}")

    ref, why = pick_reference(stories, registry, ref_name)
    if ref is None:
        raise SystemExit("ABORT: no existing story save to clone. Nothing changed.")
    rc = ref["container"]
    rname = rc.split("/")[-1]
    log(f"REFERENCE: {rname!r} ({why}), {len(ref['data'])} bytes, difficulty={story_difficulty(ref['gvas'])}")
    if len(ref["blob"]["atoms"]) != 1:
        problems.append(f"reference container {rname!r} has {len(ref['blob']['atoms'])} atoms (expected 1)")
    m = SLOT_RE.match(rname)
    if not m:
        problems.append(f"reference container name {rname!r} is not KIND_<name>_DIFFICULTY")
    kind = m.group(1) if m else "MULTIPLAYER"
    if rname not in registry:
        problems.append(f"reference {rname!r} is not listed in SingleplayerSaves")
    prefix_path = rc.rsplit("/", 1)[0] + "/" if "/" in rc else ""
    suffix = ",savedgame" if ref["blob"]["file_name"].lower().endswith(",savedgame") else ""
    atom_name = ref["atom"]["atom_name"]
    ref_disp = ref["blob"].get("display_name")
    disp_mode = "same" if ref_disp in (rname, rc) else ("none" if ref_disp in (None, "") else "other")
    if disp_mode == "other":
        problems.append(f"reference container display name {ref_disp!r} differs from its name; new one will use its slot name")

    if problems:
        log("STRUCTURE CHECK found issues:")
        for p in problems:
            log("   -", p)
        if not force:
            raise SystemExit("ABORT: nothing changed, nothing uploaded. Re-run with --force only if the issues above are understood.")
        log("--force given: continuing")

    slot = f"{kind}_{base}_{difficulty}"
    container = prefix_path + slot
    file_name = container + suffix
    taken = {r["container"].casefold() for r in rows} | {r["container"].split("/")[-1].casefold() for r in rows} \
        | {n.casefold() for n in registry} | {str(b.get("file_name", "")).casefold() for b in manifest.get("blobs") or []}
    if container.casefold() in taken or slot.casefold() in taken or file_name.casefold() in taken:
        raise SystemExit(f"ABORT: a save named {slot!r} already exists; choose another --name. Nothing changed.")

    try:
        data, rep = clone_story(ref["gvas"], difficulty=difficulty, level=level)
    except GvasError as e:
        raise SystemExit(f"ABORT: could not build the clone: {e}. Nothing changed.")
    for n in rep["notes"]:
        log("note:", n)
    log(f"clone changed {rep['changed']} added {rep['added']} removed {rep['removed']}; "
        f"all other properties (incl. PlayerData) byte-identical to {rname!r}")
    log("NEW SAVE:", json.dumps({k: v for k, v in rep["summary"].items() if k != "properties"}))

    # register in MAINSAVE
    new_ms = register_in_mainsave(ms, slot, display if has_lookup else None)
    ms_bytes = new_ms.to_bytes()
    re_ms = Gvas.parse(ms_bytes)
    old_by = {(p.name, p.index): p.to_bytes() for p in ms.props}
    new_by = {(p.name, p.index): p.to_bytes() for p in re_ms.props}
    changed = [k[0] for k in new_by if k in old_by and old_by[k] != new_by[k]]
    added = [k[0] for k in new_by if k not in old_by]
    removed = [k[0] for k in old_by if k not in new_by]
    allowed_changed = {SINGLEPLAYER_SAVES_KEY} | ({DISPLAY_NAMES_KEY} if has_lookup else set())
    allowed_added = set() if sp else {SINGLEPLAYER_SAVES_KEY}
    if (set(changed) - allowed_changed or set(added) - allowed_added or removed
            or ms.header != re_ms.header or ms.trailer != re_ms.trailer or ms.save_type != re_ms.save_type):
        raise SystemExit(f"ABORT: MAINSAVE edit touched unexpected data: changed={changed} added={added} removed={removed}")
    if dec_str_array(re_ms.get(SINGLEPLAYER_SAVES_KEY)) != [slot] + [n for n in registry if n != slot]:
        raise SystemExit("ABORT: SingleplayerSaves self-check failed")
    log(f"MAINSAVE: changed {changed} added {added}; SingleplayerSaves now {dec_str_array(re_ms.get(SINGLEPLAYER_SAVES_KEY))}"
        + ("" if has_lookup else " (no SaveDisplayNamesLookup in MAINSAVE; none added)"))

    # stage new container (same layout as VSS add_save / oak_slots.stage)
    safe = sanitize_segment(container.replace("/", "_").replace("\\", "_"), fallback="blob")
    raw_rel = Path("raw_atoms") / safe / sanitize_segment(atom_name, fallback="atom")
    parts = [sanitize_segment(p, fallback="blob") for p in container.split("/") if p]
    recon_rel = Path("reconstructed", *parts, sanitize_segment(atom_name, fallback="atom"))
    for rel in (raw_rel, recon_rel):
        if (root / rel).exists():
            raise SystemExit(f"ABORT: {rel} already exists in the download folder")
    display_name = None if disp_mode == "none" else slot
    main_recon = atom_path(root, main["blob"], main["atom"])
    main_raw = root / main["atom"]["raw_relative_path"]
    atomic_write_bytes(root / raw_rel, data)
    atomic_write_bytes(root / recon_rel, data)
    atomic_write_bytes(main_recon, ms_bytes)
    if main_raw.resolve() != main_recon.resolve():
        atomic_write_bytes(main_raw, ms_bytes)
    manifest.setdefault("blobs", []).append({
        "file_name": file_name, "display_name": display_name, "reported_size": len(data),
        "client_file_time": None, "etag": None, "local_new": True,
        "atoms": [{"atom_name": atom_name, "atom_id": "", "raw_relative_path": raw_rel.as_posix(),
                   "size_bytes": len(data), "sha256": "pending-local-save"}],
    })
    atomic_write_json(root / "export_manifest.json", manifest)
    try:
        export_wgs_from_raw(root)
    except Exception as e:  # noqa: BLE001  (WGS mirror is cosmetic for upload)
        log("note: WGS mirror refresh failed:", e)
    log(f"staged new container {file_name!r} (atom {atom_name!r}, {len(data)} bytes, display={display_name!r})")
    return [f"{file_name}/{atom_name}", f"{main['blob']['file_name']}/{main['atom']['atom_name']}"]


def verify_changes(root: Path, expected_keys: list[str]) -> dict:
    from xsave_bridge.cloud.upload import preview_upload_changes
    prev = preview_upload_changes(root)
    got = [c["id"] for c in prev["changes"]]
    for c in prev["changes"]:
        log(f"  will upload {c['id']} ({c['size']} bytes) {c['expected_sha_short'] or 'new'} -> {c['sha_short']}")
    if sorted(got) != sorted(expected_keys):
        raise SystemExit(f"ABORT: unexpected change set {got} (expected {expected_keys}); nothing uploaded")
    return {c["id"]: Path(c["path"]) for c in prev["changes"]}




# ----------------------------------------------------------------------------------------------
# Self test (fake data shaped like the real Xbox account, 2027-01-01 --list output)
# ----------------------------------------------------------------------------------------------

# 38 keys, not in route order, including keys that are not on ETBSaveManager's route and without the
# 7 newest route levels (Zone2_Modified .. TunnelLevel), like an older game build.
FAKE_REAL_KEYS = ([k for _, k in ALL_LEVELS[:18]][::-1] + ["Grassrooms", "Level974"]
                  + [k for _, k in ALL_LEVELS[18:36]])
FAKE_FIELD_SUFFIX = "_99_ABCDEF0123456789ABCDEF0123456789"  # Xbox build may use different member GUIDs


def fake_real_story(difficulty: str | None, current: str, completed=2, omit_false=False, player=b"P" * 200) -> bytes:
    assert len(FAKE_REAL_KEYS) == 38
    hc, hub = "HasCompleted" + FAKE_FIELD_SUFFIX, "HasUnlockedHub" + FAKE_FIELD_SUFFIX
    elems = []
    for i, k in enumerate(FAKE_REAL_KEYS):
        done = i < completed
        world = P_struct(WORLD_FIELD, "S_WorldCommon", guid_bytes(GUID_S_WORLDCOMMON), [
            P_struct_array(ITEMS_FIELD, "S_DroppedItem", guid_bytes(GUID_S_DROPPEDITEM), []),
            P_float(SANITY_LEVEL_FIELD, 87.5)])
        e = [P_str(DISPLAY_NAME_FIELD, LEVEL_DISPLAY.get(k, k))]
        if done or not omit_false:
            e += [P_bool(hc, done), P_bool(hub, done)]
        e += [P_name(LEVEL_NAME_FIELD, k), P_float(TIME_FIELD, 12.5 * i), world]
        elems.append(e)
    props = [P_struct_array("LevelsCompleted", "S_LevelStats", guid_bytes(GUID_S_LEVELSTATS), elems),
             P_str_array("LaddersFound", ["Ladder_A", "Ladder_B"], inner="NameProperty")]
    if difficulty:
        props.append(P_enum_byte("Difficulty", "E_Difficulty", DIFFICULTY_LABELS[difficulty]))
    props.append(Prop("PlayerData", "MapProperty", tag_extra=w_fstr("StrProperty") + w_fstr("StructProperty"),
                      raw=struct.pack("<ii", 0, 1) + w_fstr("2535409586666654_+_|0000") + player + w_fstr("None")))
    props.append(P_bool("FoundFirstKey", False))
    if difficulty:
        props.append(Prop("KeysFound", "IntProperty", raw=struct.pack("<i", 1)))
    props.append(P_name("CurrentLevel", current))
    return Gvas(template_header_bytes(), TEMPLATE_SAVE_TYPE, props, b"\0\0\0\0", {}).to_bytes()


def fake_real_mainsave(registry) -> bytes:
    return Gvas(template_header_bytes(), "/Game/SaveSystem/Update/BP_MySaveGame.BP_MySaveGame_C", [
        P_str_array(SINGLEPLAYER_SAVES_KEY, registry),
        P_bool("HubUnlocked", True),
        Prop("MissionData", "StructProperty", tag_extra=w_fstr("S_MissionData") + NIL_GUID,
             raw=write_props([P_float("Progress_1_X", 0.25)]) + bytes(range(256)) * 200, meta={"struct": "S_MissionData"}),
    ], b"\0\0\0\0", {}).to_bytes()


def selftest():
    # 1) reference-clone on a real-shaped Nightmare save
    ref_bytes = fake_real_story("Nightmare", "MiddleFloor")
    ref = Gvas.parse(ref_bytes)
    assert ref.to_bytes() == ref_bytes
    data, rep = clone_story(ref, verbose=False)
    g = Gvas.parse(data)
    s = summarize_story(g)
    assert rep["level"] == "WaterPark_Level03_P", rep["level"]  # latest route level present in the 38
    assert s["current_level"] == "WaterPark_Level03_P" and s["difficulty"] == "Nightmare", s
    assert s["levels_recorded"] == 38 == s["levels_completed"], s
    assert s["FoundFirstKey"] is True
    assert rep["changed"] == ["CurrentLevel", "FoundFirstKey", "LevelsCompleted"] and not rep["added"] and not rep["removed"], rep
    assert g.header == ref.header and g.trailer == ref.trailer and g.names() == ref.names()
    for n in ("PlayerData", "LaddersFound", "KeysFound", "Difficulty"):
        assert g.get(n).to_bytes() == ref.get(n).to_bytes(), n
    assert level_keys(g) == FAKE_REAL_KEYS
    _, re_el = split_struct_array(g.get("LevelsCompleted"))
    _, rf_el = split_struct_array(ref.get("LevelsCompleted"))
    for a, b in zip(re_el, rf_el):  # only the two bools differ, member order kept
        assert [q.name for q in a] == [q.name for q in b]
        for qa, qb in zip(a, b):
            if not (qa.name.startswith(HAS_COMPLETED_PREFIX) or qa.name.startswith(HAS_UNLOCKED_HUB_PREFIX)):
                assert qa.to_bytes() == qb.to_bytes(), qa.name
            else:
                assert qa.meta["bool"] is True
    # 2) --level override must be in the save's own list
    d2, r2 = clone_story(ref, level="TheEnd", verbose=False)
    assert summarize_story(Gvas.parse(d2))["current_level"] == "TheEnd"
    for badlvl in ("TunnelLevel", "Nope"):
        try:
            clone_story(ref, level=badlvl, verbose=False)
            raise AssertionError("accepted missing level " + badlvl)
        except GvasError:
            pass
    # 3) Normal reference without Difficulty -> Difficulty added; omitted false bools get inserted
    n_ref = Gvas.parse(fake_real_story(None, "TopFloor", omit_false=True))
    d3, r3 = clone_story(n_ref, verbose=False)
    s3 = summarize_story(Gvas.parse(d3))
    assert s3["difficulty"] == "Nightmare" and s3["levels_completed"] == 38, s3
    assert r3["added"] == ["Difficulty"], r3
    # 4) slot regex accepts empty names
    assert SLOT_RE.match("MULTIPLAYER__Nightmare").groups() == ("MULTIPLAYER", "", "Nightmare")
    assert SLOT_RE.match("MULTIPLAYER_Y_Normal").groups() == ("MULTIPLAYER", "Y", "Normal")
    # 5) MAINSAVE without a display lookup: only SingleplayerSaves changes, nothing added
    msb = fake_real_mainsave(["MULTIPLAYER__Nightmare", "MULTIPLAYER_Y_Normal"])
    ms = Gvas.parse(msb)
    ms2 = Gvas.parse(register_in_mainsave(ms, "MULTIPLAYER_Glizzy_Nightmare", None).to_bytes())
    assert ms2.names() == ["SingleplayerSaves", "HubUnlocked", "MissionData"]
    assert dec_str_array(ms2.get(SINGLEPLAYER_SAVES_KEY)) == ["MULTIPLAYER_Glizzy_Nightmare", "MULTIPLAYER__Nightmare", "MULTIPLAYER_Y_Normal"]
    for n in ("HubUnlocked", "MissionData"):
        assert ms2.get(n).to_bytes() == ms.get(n).to_bytes()
    assert ms2.header == ms.header and ms2.trailer == ms.trailer
    # 6) MAINSAVE with a lookup still gets the display entry (old ETBSaveManager behaviour)
    ms3 = Gvas(template_header_bytes(), "x", [P_str_array(SINGLEPLAYER_SAVES_KEY, ["A_B_Hard"]),
                                             P_str_map(DISPLAY_NAMES_KEY, [("A_B_Hard", "B")])], b"\0\0\0\0", {})
    ms4 = Gvas.parse(register_in_mainsave(Gvas.parse(ms3.to_bytes()), "A_X_Nightmare", "X").to_bytes())
    assert dec_str_map(ms4.get(DISPLAY_NAMES_KEY))[-1] == ("A_X_Nightmare", "X")
    assert guid_str(guid_bytes(GUID_S_LEVELSTATS)) == GUID_S_LEVELSTATS
    log("selftest OK:", json.dumps({"level": rep["level"], **{k: v for k, v in s.items() if k != "properties"}}))


# ----------------------------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------------------------

def arg(args, flag, default=None):
    return args[args.index(flag) + 1] if flag in args else default


def main(argv):
    if "--selftest" in argv:
        selftest()
        return
    base = arg(argv, "--name", "Glizzy")
    display = arg(argv, "--display", "Glizzy")
    level = arg(argv, "--level")
    difficulty = arg(argv, "--difficulty", "Nightmare").capitalize()
    ref_name = arg(argv, "--ref")
    force = "--force" in argv
    dry = "--dry" in argv
    only_list = "--list" in argv
    local = arg(argv, "--local")
    if not re.fullmatch(r"[A-Za-z0-9 ()\-]+", base) or "_" in base:
        raise SystemExit("--name: letters, digits, spaces, hyphens, parentheses only (no underscores)")
    if difficulty not in ("Easy", "Normal", "Hard", "Nightmare"):
        raise SystemExit("--difficulty must be Easy, Normal, Hard or Nightmare")
    log(f"target: slot=<KIND>_{base}_{difficulty} (reference-clone) level={level or 'auto: latest main-route level in the reference save'} "
        f"difficulty={difficulty}")

    session = None
    if local:
        root = Path(local).resolve(strict=True)
        dry = True
        log("LOCAL mode (no Xbox, never uploads):", root)
    else:
        import httpx
        from xsave_bridge.broker.manager import start_discovery_broker, ensure_broker
        from xsave_bridge.auth.session import finish_xbox_app_login
        from xsave_bridge.cloud.titlehub import fetch_title_history
        from xsave_bridge.cloud.download import download_title

        log("connecting to Xbox app (must be signed in)...")
        broker = start_discovery_broker(on_progress=lambda s: log("broker:", s))
        if not broker.xuid:
            raise SystemExit("Xbox app returned no account. Sign in to the Xbox app first.")
        session = finish_xbox_app_login(xuid=broker.xuid, gamertag=broker.gamertag)
        log("account:", session.gamertag, session.xuid)
        with httpx.Client(timeout=120, follow_redirects=True) as http:
            b = ensure_broker("00000000-0000-0000-0000-000000000000", xuid=session.xuid)
            titles = [t.to_public() for t in fetch_title_history(http, xuid=session.xuid, broker=b)]
            want_id = arg(argv, "--title-id")
            if want_id:
                cands = [t for t in titles if str(t.get("title_id")).lstrip("0") == want_id.lstrip("0")]
            else:
                cands = [t for t in titles if "escape the backrooms" in str(t.get("name") or "").casefold()]
            cands = [t for t in cands if t.get("scid") and t.get("pfn")] or cands
            for t in cands:
                log("candidate title:", t.get("name"), t.get("title_id"), t.get("scid"), t.get("pfn"), t.get("devices"))
            if len(cands) != 1 or not cands[0].get("scid") or not cands[0].get("pfn"):
                raise SystemExit("Could not pick exactly one Escape the Backrooms title with cloud saves; "
                                 "re-run with --title-id <id> from the candidates above.")
            title = cands[0]
            root = download_title(session, title_id=str(title["title_id"]), title_name=title["name"],
                                  scid=title["scid"], pfn=title["pfn"], client=http,
                                  progress=lambda m, d=None: None)
        log("downloaded to", root)
        backup = Path.home() / "Desktop" / ("etb_backup_" + time.strftime("%Y%m%d_%H%M%S"))
        shutil.copytree(root, backup)
        log("BACKUP saved to", backup)

    manifest, rows = inventory(root)
    print_inventory(manifest, rows)
    if only_list:
        log("--list: done, nothing changed")
        return

    keys = plan_and_stage(root, base=base, display=display, level=level, difficulty=difficulty, force=force,
                          ref_name=ref_name)
    changes = verify_changes(root, keys)
    if dry:
        log("DRY RUN: staged locally in", root, "- nothing uploaded")
        return
    from xsave_bridge.cloud.upload import upload_title_dir
    from xsave_bridge.broker.manager import close_broker
    ordered = {k: changes[k] for k in keys}  # new save first, MAINSAVE registration last
    result = upload_title_dir(session, root, atom_replacements=ordered,
                              progress=lambda m, d=None: log("upload:", m))
    log("RESULT:", json.dumps(result, default=str)[:1500])
    log("DONE uploaded =", result.get("uploaded"))
    close_broker()


if __name__ == "__main__":
    main(sys.argv[1:])
