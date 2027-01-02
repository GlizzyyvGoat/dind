"""Diablo III (Xbox, Eternal Collection) cloud-save modder, using VaultSaveStudio's own xsave_bridge code.

Run from the VaultSaveStudio source folder (C:\\Users\\Glizzy\\vsssrc\\VaultSaveStudio-main):

    python d3_make.py --list        # download + backup + print heroes/gold/paragon/stash, then stop
    python d3_make.py --dry         # build every change locally, verify, show what would upload, no upload
    python d3_make.py               # same, then upload (changed hero atoms first, account last)
    python d3_make.py --add-necro --dry   # also create a level-70 Necromancer when none exists

What it changes (everything else is kept byte-for-byte and checked):
  * every hero: level 70 (Hero digest.level + saved attribute -4016, the D3Edit method)
  * every account partition (softcore / hardcore / seasonal ...) the account file already has:
      gold (currency id 0) -> --gold (default 2,000,000,000)
      paragon (partition alt_level, + attribute -4093 and Digest.alt_levels when they agree) -> --paragon (10000)
      new legendary/set items (primal by default) appended to the shared STASH only, in free squares:
      per class the main BiS kit + 3 more top sets, each item with up to 10 affixes ("OP" stats, --stats);
      existing stash items are never moved or rewritten; hero equipment/inventory are never touched
      (byte-compared; any difference aborts).
  * --add-necro: if no Necromancer exists, a new one cloned from an existing hero, with empty gear,
    no skills, level 70 (stops if the layout makes that look unsafe).
  * --add-hero CLASS --hardcore: same for a new hardcore hero (default name GlizzyHC), plus the Hardcore partition.
  * new heroes are always ADDED as new files; the hero ids after a run must equal the ids before + the new ones.

Save format (public research): console account.dat / heroes/*.dat are protobuf (D3.Account.SavedDefinition /
D3.Hero.SavedDefinition) behind a rolling XOR (key 0x305F92D82EC9A01B, the ciphertext byte is shifted into the
key) - GoobyCorp/D3Edit, unixtreme/kartones D3Edit, Lucasifium universal-save-editor, SanctuaryPort.
This script parses protobuf at the wire level and keeps the original bytes of every field it does not change.

Options:
  --list  --dry  --local DIR (no Xbox, never uploads)  --selftest
  --gold N  --paragon N  --level N
  --partitions 0,2      only these partition ids (default: every partition in the account file)
  --classes all|present (default present: classes of your heroes + Necromancer)
  --quality primal|ancient|legendary (default primal)
  --stats op|max|none   op (default): best legit affixes + season ethereal / soul-shard affixes, max 10 per item;
                        max: legit level-70 affixes only (primal rolls them at the top); none: no affixes
                        (or copied from your own copy of the same item, the old behaviour)
  --extra-sets 0..3     extra top sets per class after the main kit (default 3); main kits are placed first
  --no-items  --no-gold  --no-paragon  --no-levels
  --max-mats N          also set existing crafting-material currencies (ids 1..20) to N (off by default)
  --unlock-stash / --no-unlock-stash   raise the stash-size attribute (-4096) when the new items need room
                        (default on, only when that attribute is present and consistent)
  --add-necro  --necro-name NAME (Glizzy)  --necro-template HEROID  --necro-female / --necro-male
  --add-hero CLASS --hardcore [--hero-name NAME (GlizzyHC)] [--hero-template HEROID]
                        new level-70 HARDCORE hero of CLASS (barbarian crusader demonhunter monk witchdoctor wizard
                        necromancer), cloned like --add-necro with player_flags bit 0x1 + hero_profile.hardcore set.
                        The Hardcore partition (1) gets gold/paragon and the OP sets of ALL classes in its stash; it is
                        created if missing (stops if that looks unsafe). Existing heroes are never replaced.
  --title-id ID  --force (continue past soft layout warnings; never past a failed byte check)
"""
from __future__ import annotations

import json
import random
import re
import shutil
import struct
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def log(*a):
    print("[d3]", *a, flush=True)


class Abort(SystemExit):
    def __init__(self, msg):
        super().__init__("ABORT: " + msg + "  (nothing uploaded)")


# ==============================================================================================
# Rolling XOR used by console Diablo III saves
# ==============================================================================================
XOR_KEY = 0x305F92D82EC9A01B
M64 = 0xFFFFFFFFFFFFFFFF


def d3_decode(data: bytes) -> bytes:
    key, out = XOR_KEY, bytearray(len(data))
    for i, c in enumerate(data):
        out[i] = c ^ (key & 0xFF)
        key = ((c << 56) | (key >> 8)) & M64
    return bytes(out)


def d3_encode(data: bytes) -> bytes:
    key, out = XOR_KEY, bytearray(len(data))
    for i, p in enumerate(data):
        c = p ^ (key & 0xFF)
        out[i] = c
        key = ((c << 56) | (key >> 8)) & M64
    return bytes(out)


# ==============================================================================================
# Lossless protobuf wire layer
# ==============================================================================================
class PbError(ValueError):
    pass


def rd_varint(b: bytes, i: int):
    v = s = 0
    start = i
    while True:
        if i >= len(b):
            raise PbError(f"truncated varint at {start}")
        x = b[i]
        i += 1
        v |= (x & 0x7F) << s
        if x < 0x80:
            return v, i
        s += 7
        if s > 63:
            raise PbError(f"varint too long at {start}")


def enc_varint(v: int) -> bytes:
    if v < 0:
        v &= M64
    out = bytearray()
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def zz_dec(v: int) -> int:
    return (v >> 1) ^ -(v & 1)


def zz_enc(v: int) -> int:
    return (v << 1) ^ (v >> 63) if v < 0 else v << 1


def to_i64(v: int) -> int:
    return v - (1 << 64) if v >= 1 << 63 else v


class F:
    """One protobuf field. raw = exact original bytes (tag + length + value); val = value bytes
    (varint bytes for wt0, payload for wt2, 4/8 bytes for wt5/wt1)."""
    __slots__ = ("num", "wt", "val", "raw")

    def __init__(self, num, wt, val, raw=None):
        self.num, self.wt, self.val = num, wt, val
        self.raw = raw if raw is not None else self._build()

    def _build(self):
        tag = enc_varint((self.num << 3) | self.wt)
        if self.wt == 2:
            return tag + enc_varint(len(self.val)) + self.val
        return tag + self.val

    # value accessors
    def u(self):
        if self.wt != 0:
            raise PbError(f"field {self.num} is wire type {self.wt}, expected varint")
        return rd_varint(self.val, 0)[0]

    def s(self):  # sint32/64 (zigzag)
        return zz_dec(self.u())

    def i(self):  # int32/int64 (two's complement)
        return to_i64(self.u())

    def f32(self):
        if self.wt != 5:
            raise PbError(f"field {self.num} is wire type {self.wt}, expected fixed32")
        return struct.unpack("<i", self.val)[0]

    def msg(self):
        if self.wt != 2:
            raise PbError(f"field {self.num} is wire type {self.wt}, expected length-delimited")
        return pb_parse(self.val)

    def text(self):
        return self.val.decode("utf-8", "replace")


def pb_parse(b: bytes) -> list:
    out, i, n = [], 0, len(b)
    while i < n:
        st = i
        tag, i = rd_varint(b, i)
        num, wt = tag >> 3, tag & 7
        if num == 0:
            raise PbError(f"field number 0 at {st}")
        if wt == 0:
            _, j = rd_varint(b, i)
            val = b[i:j]
        elif wt == 1:
            j = i + 8
            val = b[i:j]
        elif wt == 2:
            ln, k = rd_varint(b, i)
            j = k + ln
            val = b[k:j]
        elif wt == 5:
            j = i + 4
            val = b[i:j]
        else:
            raise PbError(f"unsupported wire type {wt} at {st}")
        if j > n:
            raise PbError(f"field {num} runs past end ({j} > {n})")
        out.append(F(num, wt, val, b[st:j]))
        i = j
    return out


def pb_ser(fields) -> bytes:
    return b"".join(f.raw for f in fields)


def get1(fields, num):
    hits = [f for f in fields if f.num == num]
    if len(hits) > 1:
        raise PbError(f"field {num} repeated where one was expected")
    return hits[0] if hits else None


def getall(fields, num):
    return [f for f in fields if f.num == num]


def fv(num, v):            # uint / int (negative -> 10-byte two's complement)
    return F(num, 0, enc_varint(v))


def fs(num, v):            # sint (zigzag)
    return F(num, 0, enc_varint(zz_enc(v)))


def ff32(num, v):          # sfixed32
    return F(num, 5, struct.pack("<i", v))


def fm(num, fields_or_bytes):
    b = fields_or_bytes if isinstance(fields_or_bytes, (bytes, bytearray)) else pb_ser(fields_or_bytes)
    return F(num, 2, bytes(b))


def replace_field(fields, old, new):
    return [new if f is old else f for f in fields]


def set_or_insert(fields, num, newf):
    """Replace the single field `num` in place, or insert it keeping field-number order."""
    cur = get1(fields, num)
    if cur is not None:
        return replace_field(fields, cur, newf), True
    out = list(fields)
    pos = next((k for k, f in enumerate(out) if f.num > num), len(out))
    out.insert(pos, newf)
    return out, False


def diff_fields(old, new, allowed: dict, path="") -> list:
    """Check `new` against `old`: fields not in `allowed` must be byte-identical and in the same order.
    allowed[num] = True (may change freely), or a dict (recurse into that sub-message with those rules),
    or 'append' (repeated field: old entries byte-identical, new ones only added at the end).
    Returns human-readable notes; raises Abort on any unexpected difference."""
    notes = []
    o_fixed = [f.raw for f in old if f.num not in allowed]
    n_fixed = [f.raw for f in new if f.num not in allowed]
    if o_fixed != n_fixed:
        raise Abort(f"byte check failed at {path or 'top'}: a field outside the allowed set changed")
    for num, rule in allowed.items():
        of, nf = getall(old, num), getall(new, num)
        if rule is True:
            if [f.raw for f in of] != [f.raw for f in nf]:
                notes.append(f"{path}/{num} changed")
        elif rule == "append":
            if [f.raw for f in nf[:len(of)]] != [f.raw for f in of]:
                raise Abort(f"byte check failed at {path}/{num}: an existing entry changed")
            if len(nf) > len(of):
                notes.append(f"{path}/{num} +{len(nf) - len(of)} appended")
        elif isinstance(rule, dict):
            if len(of) == 0 and len(nf) == 1:
                notes += diff_fields([], nf[0].msg(), rule, f"{path}/{num}[new]")
                continue
            if len(of) != len(nf):
                raise Abort(f"byte check failed at {path}/{num}: count {len(of)} -> {len(nf)}")
            for k, (a, b) in enumerate(zip(of, nf)):
                if a.raw != b.raw:
                    notes += diff_fields(a.msg(), b.msg(), rule, f"{path}/{num}[{k}]")
    return notes


# ==============================================================================================
# Game data
# ==============================================================================================
def gbid_hash(name: str) -> int:
    """GameBalance id = 33-multiplier hash of the lower-case internal name (verified against the
    published GBID list, e.g. Unique_Spear_001 -> -1980403711)."""
    x = 0
    for c in name.lower():
        x = (x * 33 + ord(c)) & 0xFFFFFFFF
    return x - (1 << 32) if x >= 1 << 31 else x


CLASS_NAMES = ["Barbarian", "Crusader", "DemonHunter", "Monk", "WitchDoctor", "Wizard", "Necromancer"]
CLASS_GBID = {n: gbid_hash(n) for n in CLASS_NAMES}          # Necromancer = -1924295443
GBID_CLASS = {v: k for k, v in CLASS_GBID.items()}

HERO_CLASS_ARGS = {"barbarian": "Barbarian", "berserker": "Barbarian", "crusader": "Crusader",
                   "demonhunter": "DemonHunter", "monk": "Monk", "witchdoctor": "WitchDoctor", "wizard": "Wizard",
                   "necromancer": "Necromancer"}
PARTITION_NAMES = {0: "Softcore", 1: "Hardcore", 2: "Softcore Seasonal", 3: "Hardcore Seasonal"}  # D3Edit order

ATTR_HERO_LEVEL = -4016      # D3Edit save_hero
ATTR_PARAGON = -4093         # D3Edit save_account
ATTR_STASH_SIZE = -4096      # D3Edit additem: number of shared-stash squares
STASH_SLOT = 544             # D3Edit slots table: Stash
INVENTORY_SLOT = 272
STASH_W, TAB_ROWS, TAB_SQ, MAX_TABS = 7, 10, 70, 13    # 7x10 per tab; 0..909 max (D3StudioFork)

FLAGS = {"legendary": 43273, "ancient": 44297, "primal": 59657}   # D3Edit generate_item / TheSixWings fork
QUALITY_LEGENDARY = 9

CURRENCY_NAMES = {0: "Gold", 1: "Blood Shards", 3: "Reusable Parts", 4: "Arcane Dust", 5: "Veiled Crystal",
                  6: "Death's Breath", 7: "Forgotten Soul", 8: "Khanduran Rune", 9: "Caldeum Nightshade",
                  10: "Arreat War Tapestry", 11: "Corrupted Angel Flesh", 12: "Westmarch Holy Water",
                  13: "Heart of Fright", 14: "Vial of Putridness", 15: "Idol of Terror", 16: "Leoric's Regret",
                  20: "Greater Rift Keystone"}

# Best-in-slot style kits (patch 2.7.x builds), one per class. GBIDs resolved from the D3StudioFork GBID list
# (god-jester/D3StudioFork GBIDs/full/GBID_List.txt); where an item has several patch versions the newest
# internal version (P6x_/P7x_ > _p2 > _x1; never the level-60 _104/_1xx legacy copies) was chosen.
KITS = {
    "Barbarian": [  # Wrath of the Wastes whirlwind
        ("Helm of the Wastes", -1993314872), ("Pauldrons of the Wastes", -1981911704),
        ("Cuirass of the Wastes", 258783385), ("Gauntlet of the Wastes", 2058249490),
        ("Tasset of the Wastes", 825865640), ("Sabaton of the Wastes", -801905303),
        ("Bul-Kathos's Solemn Vow", -1511400104), ("Bul-Kathos's Warrior Blood", -1511364167),
        ("Lamentation", -1502779804), ("Ancient Parthan Defenders", 962282719),
        ("Convention of Elements", 417069418), ("Obsidian Ring of the Zodiac", -1186500862),
        ("Squirt's Necklace", 1528310934)],
    "Crusader": [  # Armor of Akkhan
        ("Helm of Akkhan", -1992164625), ("Pauldrons of Akkhan", -1980761457),
        ("Breastplate of Akkhan", 259933632), ("Gauntlets of Akkhan", 2059399737),
        ("Cuisses of Akkhan", 827015887), ("Sabatons of Akkhan", -800755056),
        ("Blade of Prophecy", -1786063534), ("Akarat's Awakening", 820607285),
        ("The Witching Hour", 1771035933), ("Ancient Parthan Defenders", 962282719),
        ("Convention of Elements", 417069418), ("Stone of Jordan", -1495706243),
        ("Squirt's Necklace", 1528310934)],
    "DemonHunter": [  # Unhallowed Essence multishot
        ("Accursed Visage", -1993242998), ("Unsanctified Shoulders", -1981839830),
        ("Cage of the Hellborn", 258855259), ("Fiendish Grips", 2058321364),
        ("Unholy Plates", 825937514), ("Hell Walkers", -801833429),
        ("Yang's Recurve", 824617488), ("The Witching Hour", 1771035933),
        ("Ancient Parthan Defenders", 962282719), ("Convention of Elements", 417069418),
        ("Elusive Ring", 826688810), ("Squirt's Necklace", 1528310934)],
    "Monk": [  # Raiment of a Thousand Storms
        ("Mask of the Searing Sky", -1993063050), ("Mantle of the Upside-Down Sinners", -1981659882),
        ("Heart of the Crashing Wave", 259035207), ("Fists of Thunder", 2058501312),
        ("Scales of the Dancing Serpent", 826117462), ("Eight-Demon Boots", -801653481),
        ("Vengeful Wind", 2077255630), ("Kyoshiro's Soul", 1479591556),
        ("Ancient Parthan Defenders", 962282719), ("Convention of Elements", 417069418),
        ("Stone of Jordan", -1495706243), ("Squirt's Necklace", 1528310934)],
    "WitchDoctor": [  # Raiment of the Jade Harvester
        ("Jade Harvester's Wisdom", -1993027113), ("Jade Harvester's Joy", -1981623945),
        ("Jade Harvester's Peace", 259071144), ("Jade Harvester's Mercy", 2058537249),
        ("Jade Harvester's Courage", 826153399), ("Jade Harvester's Swiftness", -801617544),
        ("Sacred Harvester", 916911834), ("The Witching Hour", 1771035933),
        ("Lakumba's Ornament", 1877709487), ("Convention of Elements", 417069418),
        ("Ring of Emptiness", 1481522298), ("Squirt's Necklace", 1528310934)],
    "Wizard": [  # Firebird's Finery
        ("Firebird's Plume", -1993134924), ("Firebird's Pinions", -1981731756),
        ("Firebird's Breast", 258963333), ("Firebird's Talons", 2058429438),
        ("Firebird's Down", 826045588), ("Firebird's Tarsi", -801725355),
        ("Firebird's Eye", -777123311), ("Deathwish", 594732942),
        ("The Witching Hour", 1771035933), ("Ancient Parthan Defenders", 962282719),
        ("Convention of Elements", 417069418), ("Stone of Jordan", -1495706243),
        ("Squirt's Necklace", 1528310934)],
    "Necromancer": [  # Grace of Inarius
        ("Inarius's Understanding", -1667341666), ("Inarius's Martyrdom", 17560433),
        ("Inarius's Conviction", 806470767), ("Inarius's Will", 1005379048),
        ("Inarius's Reticence", 821646014), ("Inarius's Perseverance", 805547327),
        ("Funerary Pick", 2123052388), ("Dayntee's Binding", 400756499),
        ("Nemesis Bracers", 962426467), ("Convention of Elements", 417069418),
        ("Krysbin's Sentence", 1236308205), ("Squirt's Necklace", 1528310934)],
}


# ----------------------------------------------------------------------------------------------- extra sets
# 2-4 top sets per class (the KITS set + the three below). Newest patch version of each piece, resolved from the
# D3StudioFork GBID list by build_sets.py (extra_sets_table.json). Pieces without a resolved internal name are the
# "Console" entries of that list (Necromancer sets, Natalya's Touch/Leggings, Inna's Sandals/Hold, Tal Rasha's
# Grasp/Stride, Immortal King's Stature).
EXTRA_SETS = {
    'Barbarian': [
        ('Might of the Earth', [('Weight of the Earth', 827195572), ('Spirit of the Earth', 260113317), ('Pull of the Earth', 2059579422), ('Foundation of the Earth', -800575371), ('Eyes of the Earth', -1991984940), ('Spires of the Earth', -1980581772)]),
        ("Immortal King's Call", [("Immortal King's Tribal Binding", 924318868), ("Immortal King's Irons", 575465893), ("Immortal King's Boulder Breaker", 442912345), ("Immortal King's Triumph", 334413339), ("Immortal King's Stride", 1941323671), ("Immortal King's Eternal Reign", 1316810024), ("Immortal King's Stature", -184773474)]),
        ('The Legacy of Raekor', [("Raekor's Breeches", 826009651), ("Raekor's Heart", 258927396), ("Raekor's Wraps", 2058393501), ("Raekor's Striders", -801761292), ("Raekor's Will", -1993170861), ("Raekor's Burden", -1981767693)]),
    ],
    'Crusader': [
        ("Roland's Legacy", [("Roland's Determination", 825865639), ("Roland's Bearing", 258783384), ("Roland's Grasp", 2058249489), ("Roland's Stride", -801905304), ("Roland's Visage", -1993314873), ("Roland's Mantle", -1981911705)]),
        ('Seeker of the Light', [('Towers of the Light', 825937515), ('Heart of the Light', 258855260), ('Will of the Light', 2058321365), ('Foundation of the Light', -801833428), ('Crown of the Light', -1993242997), ('Mountain of the Light', -1981839829)]),
        ('Thorns of the Invoker', [('Renewal of the Invoker', 827087761), ('Pride of the Invoker', 2059471611), ('Shackles of the Invoker', 1786138490), ('Zeal of the Invoker', -800683182), ('Crown of the Invoker', -1992092751), ('Burden of the Invoker', -1980689583)]),
    ],
    'DemonHunter': [
        ('Embodiment of the Marauder', [("Marauder's Encasement", 826081525), ("Marauder's Carapace", 258999270), ("Marauder's Gloves", 2058465375), ("Marauder's Treads", -801689418), ("Marauder's Visage", -1993098987), ("Marauder's Spines", -1981695819)]),
        ("Natalya's Vengeance", [("Natalya's Sight", 334449276), ("Natalya's Embrace", 221809693), ("Natalya's Bloody Footprints", 1941287734), ("Natalya's Touch", -206156953), ("Natalya's Leggings", -184773475), ("Natalya's Reflection", -1187758657), ("Natalya's Slayer", -1153528981)]),
        ('Gears of Dreadlands', [('Gas Powered Automail Forearm', 538414804), ('Dystopian Goggles', 234558410), ('Mechanical Pauldrons', 1972287082), ('Cold Cathode Trousers', 138335082), ('Galvanized Vest', -2066590725), ('Antique Vintage Boots', -1442041141)]),
    ],
    'Monk': [
        ("Inna's Mantra", [("Inna's Radiance", 635867546), ("Inna's Reach", 446364369), ("Inna's Favor", 1770964059), ("Inna's Vast Expanse", 1316881898), ("Inna's Sandals", 1097296767), ("Inna's Temperance", -774237701), ("Inna's Hold", -206156950)]),
        ("Monkey King's Garb", [("Sunwuko's Leggings", 827051824), ("Sunwuko's Soul", 259969569), ("Sunwuko's Paws", 2059435674), ("Sunwuko's Crown", -1992128688), ("Sunwuko's Balance", -1980725520), ("Sunwuko's Shines", -1544505070)]),
        ("Uliana's Stratagem", [("Uliana's Burden", 825865641), ("Uliana's Heart", 258783386), ("Uliana's Fury", 2058249491), ("Uliana's Destiny", -801905302), ("Uliana's Spirit", -1993314871), ("Uliana's Strength", -1981911703)]),
    ],
    'WitchDoctor': [
        ('Helltooth Harness', [('Helltooth Leg Guards', 827231509), ('Helltooth Tunic', 260149254), ('Helltooth Gauntlets', 2059615359), ('Helltooth Greaves', -800539434), ('Helltooth Mask', -1991949003), ('Helltooth Mantle', -1980545835)]),
        ('Spirit of Arachyr', [("Arachyr's Legs", 825901578), ("Arachyr's Carapace", 258819323), ("Arachyr's Claws", 2058285428), ("Arachyr's Stride", -801869365), ("Arachyr's Visage", -1993278934), ("Arachyr's Mantle", -1981875766)]),
        ("Mundunugu's Regalia", [("Mundunugu's Robe", 868571512), ("Mundunugu's Dance", 1493121096), ("Mundunugu's Headdress", 1104405863), ("Mundunugu's Descendant", -1499119737), ("Mundunugu's Rhythm", -1385479119), ("Mundunugu's Decoration", -1221469977)]),
    ],
    'Wizard': [
        ("Tal Rasha's Elements", [("Tal Rasha's Guise of Wisdom", 335311764), ("Tal Rasha's Brace", 1770928122), ("Tal Rasha's Allegiance", 1527376572), ("Tal Rasha's Relentless Pursuit", 1316845961), ("Tal Rasha's Grasp", -206156952), ("Tal Rasha's Stride", -184773473), ("Tal Rasha's Unwavering Glare", -1518002477)]),
        ("Delsere's Magnum Opus", [('Leg Guards of Mystery', 825901577), ('Harness of Truth', 258819322), ('Fierce Gauntlets', 2058285427), ('Striders of Destiny', -801869366), ('Shrouded Mask', -1993278935), ('Dashing Pauldrons of Despair', -1981875767)]),
        ("Vyr's Amazing Arcana", [("Vyr's Fantastic Finery", 827123698), ("Vyr's Astonishing Aura", 260041443), ("Vyr's Grasping Gauntlets", 2059507548), ("Vyr's Swaggering Stance", -800647245), ("Vyr's Sightless Skull", -1992056814), ("Vyr's Proud Pauldrons", -1980653646)]),
    ],
    'Necromancer': [
        ('Bones of Rathma', [("Rathma's Macabre Vambraces", 1667839014), ("Rathma's Ossified Sabatons", -1777388611), ("Rathma's Ribcage Plate", -1776465171), ("Rathma's Skeletal Legplates", -1761289924), ("Rathma's Skull Helm", -1745612452), ("Rathma's Spikes", -162363153)]),
        ("Pestilence Master's Shroud", [('Pestilence Gloves', 674149065), ('Pestilence Incantations', 2113113983), ('Pestilence Robe', 2097938736), ('Pestilence Battle Boots', 2097015296), ('Pestilence Defense', -2039961422), ('Pestilence Mask', -1628206273)]),
        ("Trag'Oul's Avatar", [("Trag'Oul's Heart", 2075082288), ("Trag'Oul's Claws", 1336609031), ("Trag'Oul's Stalwart Greaves", -485920642), ("Trag'Oul's Scales", -484997202), ("Trag'Oul's Hide", -469821955), ("Trag'Oul's Guise", -1706477059)]),
    ],
}
ITEM_SLOT = {  # gbid -> slot kind (from the D3StudioFork GBID list category)
    -1993242998: 'helm',  # Accursed Visage
    820607285: 'offhand',  # Akarat's Awakening
    962282719: 'bracers',  # Ancient Parthan Defenders
    -1442041141: 'boots',  # Antique Vintage Boots
    258819323: 'chest',  # Arachyr's Carapace
    2058285428: 'gloves',  # Arachyr's Claws
    825901578: 'pants',  # Arachyr's Legs
    -1981875766: 'shoulders',  # Arachyr's Mantle
    -801869365: 'boots',  # Arachyr's Stride
    -1993278934: 'helm',  # Arachyr's Visage
    -1786063534: 'weapon2h',  # Blade of Prophecy
    259933632: 'chest',  # Breastplate of Akkhan
    -1511400104: 'weapon1h',  # Bul-Kathos's Solemn Vow
    -1511364167: 'weapon1h',  # Bul-Kathos's Warrior Blood
    -1980689583: 'shoulders',  # Burden of the Invoker
    258855259: 'chest',  # Cage of the Hellborn
    138335082: 'pants',  # Cold Cathode Trousers
    417069418: 'ring',  # Convention of Elements
    -1992092751: 'helm',  # Crown of the Invoker
    -1993242997: 'helm',  # Crown of the Light
    258783385: 'chest',  # Cuirass of the Wastes
    827015887: 'pants',  # Cuisses of Akkhan
    -1981875767: 'shoulders',  # Dashing Pauldrons of Despair
    400756499: 'belt',  # Dayntee's Binding
    594732942: 'weapon1h',  # Deathwish
    234558410: 'helm',  # Dystopian Goggles
    -801653481: 'boots',  # Eight-Demon Boots
    826688810: 'ring',  # Elusive Ring
    -1991984940: 'helm',  # Eyes of the Earth
    2058321364: 'gloves',  # Fiendish Grips
    2058285427: 'gloves',  # Fierce Gauntlets
    258963333: 'chest',  # Firebird's Breast
    826045588: 'pants',  # Firebird's Down
    -777123311: 'offhand',  # Firebird's Eye
    -1981731756: 'shoulders',  # Firebird's Pinions
    -1993134924: 'helm',  # Firebird's Plume
    2058429438: 'gloves',  # Firebird's Talons
    -801725355: 'boots',  # Firebird's Tarsi
    2058501312: 'gloves',  # Fists of Thunder
    -800575371: 'boots',  # Foundation of the Earth
    -801833428: 'boots',  # Foundation of the Light
    2123052388: 'weapon1h',  # Funerary Pick
    -2066590725: 'chest',  # Galvanized Vest
    538414804: 'gloves',  # Gas Powered Automail Forearm
    2058249490: 'gloves',  # Gauntlet of the Wastes
    2059399737: 'gloves',  # Gauntlets of Akkhan
    258819322: 'chest',  # Harness of Truth
    259035207: 'chest',  # Heart of the Crashing Wave
    258855260: 'chest',  # Heart of the Light
    -801833429: 'boots',  # Hell Walkers
    2059615359: 'gloves',  # Helltooth Gauntlets
    -800539434: 'boots',  # Helltooth Greaves
    827231509: 'pants',  # Helltooth Leg Guards
    -1980545835: 'shoulders',  # Helltooth Mantle
    -1991949003: 'helm',  # Helltooth Mask
    260149254: 'chest',  # Helltooth Tunic
    -1992164625: 'helm',  # Helm of Akkhan
    -1993314872: 'helm',  # Helm of the Wastes
    442912345: 'weapon2h',  # Immortal King's Boulder Breaker
    1316810024: 'chest',  # Immortal King's Eternal Reign
    575465893: 'gloves',  # Immortal King's Irons
    -184773474: 'pants',  # Immortal King's Stature
    1941323671: 'boots',  # Immortal King's Stride
    924318868: 'belt',  # Immortal King's Tribal Binding
    334413339: 'helm',  # Immortal King's Triumph
    806470767: 'chest',  # Inarius's Conviction
    17560433: 'shoulders',  # Inarius's Martyrdom
    805547327: 'boots',  # Inarius's Perseverance
    821646014: 'pants',  # Inarius's Reticence
    -1667341666: 'helm',  # Inarius's Understanding
    1005379048: 'gloves',  # Inarius's Will
    1770964059: 'belt',  # Inna's Favor
    -206156950: 'gloves',  # Inna's Hold
    635867546: 'helm',  # Inna's Radiance
    446364369: 'weapon2h',  # Inna's Reach
    1097296767: 'boots',  # Inna's Sandals
    -774237701: 'pants',  # Inna's Temperance
    1316881898: 'chest',  # Inna's Vast Expanse
    826153399: 'pants',  # Jade Harvester's Courage
    -1981623945: 'shoulders',  # Jade Harvester's Joy
    2058537249: 'gloves',  # Jade Harvester's Mercy
    259071144: 'chest',  # Jade Harvester's Peace
    -801617544: 'boots',  # Jade Harvester's Swiftness
    -1993027113: 'helm',  # Jade Harvester's Wisdom
    1236308205: 'ring',  # Krysbin's Sentence
    1479591556: 'belt',  # Kyoshiro's Soul
    1877709487: 'bracers',  # Lakumba's Ornament
    -1502779804: 'belt',  # Lamentation
    825901577: 'pants',  # Leg Guards of Mystery
    -1981659882: 'shoulders',  # Mantle of the Upside-Down Sinners
    258999270: 'chest',  # Marauder's Carapace
    826081525: 'pants',  # Marauder's Encasement
    2058465375: 'gloves',  # Marauder's Gloves
    -1981695819: 'shoulders',  # Marauder's Spines
    -801689418: 'boots',  # Marauder's Treads
    -1993098987: 'helm',  # Marauder's Visage
    -1993063050: 'helm',  # Mask of the Searing Sky
    1972287082: 'shoulders',  # Mechanical Pauldrons
    -1981839829: 'shoulders',  # Mountain of the Light
    1493121096: 'boots',  # Mundunugu's Dance
    -1221469977: 'pants',  # Mundunugu's Decoration
    -1499119737: 'shoulders',  # Mundunugu's Descendant
    1104405863: 'helm',  # Mundunugu's Headdress
    -1385479119: 'gloves',  # Mundunugu's Rhythm
    868571512: 'chest',  # Mundunugu's Robe
    1941287734: 'boots',  # Natalya's Bloody Footprints
    221809693: 'chest',  # Natalya's Embrace
    -184773475: 'pants',  # Natalya's Leggings
    -1187758657: 'ring',  # Natalya's Reflection
    334449276: 'helm',  # Natalya's Sight
    -1153528981: 'weapon1h',  # Natalya's Slayer
    -206156953: 'gloves',  # Natalya's Touch
    962426467: 'bracers',  # Nemesis Bracers
    -1186500862: 'ring',  # Obsidian Ring of the Zodiac
    -1980761457: 'shoulders',  # Pauldrons of Akkhan
    -1981911704: 'shoulders',  # Pauldrons of the Wastes
    2097015296: 'boots',  # Pestilence Battle Boots
    -2039961422: 'shoulders',  # Pestilence Defense
    674149065: 'gloves',  # Pestilence Gloves
    2113113983: 'pants',  # Pestilence Incantations
    -1628206273: 'helm',  # Pestilence Mask
    2097938736: 'chest',  # Pestilence Robe
    2059471611: 'gloves',  # Pride of the Invoker
    2059579422: 'gloves',  # Pull of the Earth
    826009651: 'pants',  # Raekor's Breeches
    -1981767693: 'shoulders',  # Raekor's Burden
    258927396: 'chest',  # Raekor's Heart
    -801761292: 'boots',  # Raekor's Striders
    -1993170861: 'helm',  # Raekor's Will
    2058393501: 'gloves',  # Raekor's Wraps
    1667839014: 'gloves',  # Rathma's Macabre Vambraces
    -1777388611: 'boots',  # Rathma's Ossified Sabatons
    -1776465171: 'chest',  # Rathma's Ribcage Plate
    -1761289924: 'pants',  # Rathma's Skeletal Legplates
    -1745612452: 'helm',  # Rathma's Skull Helm
    -162363153: 'shoulders',  # Rathma's Spikes
    827087761: 'pants',  # Renewal of the Invoker
    1481522298: 'ring',  # Ring of Emptiness
    258783384: 'chest',  # Roland's Bearing
    825865639: 'pants',  # Roland's Determination
    2058249489: 'gloves',  # Roland's Grasp
    -1981911705: 'shoulders',  # Roland's Mantle
    -801905304: 'boots',  # Roland's Stride
    -1993314873: 'helm',  # Roland's Visage
    -801905303: 'boots',  # Sabaton of the Wastes
    -800755056: 'boots',  # Sabatons of Akkhan
    916911834: 'weapon1h',  # Sacred Harvester
    826117462: 'pants',  # Scales of the Dancing Serpent
    1786138490: 'bracers',  # Shackles of the Invoker
    -1993278935: 'helm',  # Shrouded Mask
    -1980581772: 'shoulders',  # Spires of the Earth
    260113317: 'chest',  # Spirit of the Earth
    1528310934: 'amulet',  # Squirt's Necklace
    -1495706243: 'ring',  # Stone of Jordan
    -801869366: 'boots',  # Striders of Destiny
    -1980725520: 'shoulders',  # Sunwuko's Balance
    -1992128688: 'helm',  # Sunwuko's Crown
    827051824: 'pants',  # Sunwuko's Leggings
    2059435674: 'gloves',  # Sunwuko's Paws
    -1544505070: 'amulet',  # Sunwuko's Shines
    259969569: 'chest',  # Sunwuko's Soul
    1527376572: 'amulet',  # Tal Rasha's Allegiance
    1770928122: 'belt',  # Tal Rasha's Brace
    -206156952: 'gloves',  # Tal Rasha's Grasp
    335311764: 'helm',  # Tal Rasha's Guise of Wisdom
    1316845961: 'chest',  # Tal Rasha's Relentless Pursuit
    -184773473: 'pants',  # Tal Rasha's Stride
    -1518002477: 'offhand',  # Tal Rasha's Unwavering Glare
    825865640: 'pants',  # Tasset of the Wastes
    1771035933: 'belt',  # The Witching Hour
    825937515: 'pants',  # Towers of the Light
    1336609031: 'gloves',  # Trag'Oul's Claws
    -1706477059: 'helm',  # Trag'Oul's Guise
    2075082288: 'shoulders',  # Trag'Oul's Heart
    -469821955: 'pants',  # Trag'Oul's Hide
    -484997202: 'chest',  # Trag'Oul's Scales
    -485920642: 'boots',  # Trag'Oul's Stalwart Greaves
    825865641: 'pants',  # Uliana's Burden
    -801905302: 'boots',  # Uliana's Destiny
    2058249491: 'gloves',  # Uliana's Fury
    258783386: 'chest',  # Uliana's Heart
    -1993314871: 'helm',  # Uliana's Spirit
    -1981911703: 'shoulders',  # Uliana's Strength
    825937514: 'pants',  # Unholy Plates
    -1981839830: 'shoulders',  # Unsanctified Shoulders
    2077255630: 'weapon1h',  # Vengeful Wind
    260041443: 'chest',  # Vyr's Astonishing Aura
    827123698: 'pants',  # Vyr's Fantastic Finery
    2059507548: 'gloves',  # Vyr's Grasping Gauntlets
    -1980653646: 'shoulders',  # Vyr's Proud Pauldrons
    -1992056814: 'helm',  # Vyr's Sightless Skull
    -800647245: 'boots',  # Vyr's Swaggering Stance
    827195572: 'pants',  # Weight of the Earth
    2058321365: 'gloves',  # Will of the Light
    824617488: 'weapon2h',  # Yang's Recurve
    -800683182: 'boots',  # Zeal of the Invoker
}

# ----------------------------------------------------------------------------------------------- affixes
# How stats are stored (D3.Items.Generator, D3Edit's decompiled Items.proto): `base_affixes` is a list of affix
# GBIDs (sfixed32), nothing else. An affix's value is NOT stored: the game rolls it inside the affix's own range
# from the item seed, and primal items (flag 59657) roll every affix at the top of its range (ancient/primal
# scaling applies). So "max stats" = the right affix GBIDs + primal. There is no free-text name field on items.
# The legendary power of a legendary/set item is part of the item (GBID) itself, not an affix: the 7,458-affix
# D3StudioFork list has no affix for any of the kit's set/jewellery powers. It rolls from the seed like the rest.
#
# Affix ids and ranges: god-jester/D3StudioFork GBIDs/full/Affix_List.txt (names) cross-checked with the
# affix table in D3Edit's db/local.db (id -> range). "OP" affixes (Season 24 ethereal-weapon bundles, Season 25+
# soul-shard tier-2 affixes, ethereal legendary powers) are real game affixes (so no overflowing or invented
# values), but in the live game they only appear on those season items; their values come from the
# D3StudioFork labels only.
MAIN = {"Barbarian": "str", "Crusader": "str", "DemonHunter": "dex", "Monk": "dex",
        "WitchDoctor": "int", "Wizard": "int", "Necromancer": "int"}
AFX_MAIN750 = {"str": -993623679, "dex": -1598227767, "int": -1392021261}   # 626-750 main stat
AFX_MAIN500 = {"str": -1170857815, "dex": -714419215, "int": -487160165}    # 416-500 main stat
AFX_MAIN2H = {"str": 1901866878, "dex": -1832041018, "int": -335431120}     # 946-1125 main stat (2-handed)
AFX = {
    "VIT750": (-889190757, "626-750 Vitality"), "VIT500": (1363430979, "416-500 Vitality"),
    "VIT2H": (-620982138, "946-1125 Vitality"),
    "CHC6": (232461798, "4.5-6% Critical Hit Chance"), "CHC10": (783505022, "8-10% Critical Hit Chance"),
    "CHD100": (1913242032, "51-100% Critical Hit Damage"), "CHD50": (1385805855, "26-50% Critical Hit Damage"),
    "IAS7": (-1588234626, "5-7% Attack Speed"), "CDR8": (2048965816, "Cooldown Reduction 5-8%"),
    "RCR8": (-1985526412, "Resource Cost Reduction 5-8%"), "AREA20": (717893392, "10-20% Area Damage"),
    "RAE100": (611264315, "91-100 Resist All"), "LIFE15": (-454279577, "10-15% Life"),
    "MS12": (98886379, "10-12% Movement Speed"),
    "SOCK1": (1342579558, "1 socket"), "SOCK2": (-1327880078, "2 sockets"), "SOCK3": (1342579571, "3 sockets"),
}
AFX_ELEM = {  # 15-20% <element> skill damage (bracers / amulet), one per class build
    "Barbarian": (-1428872617, "15-20% Physical"), "Crusader": (275315798, "15-20% Holy"),
    "DemonHunter": (91845950, "15-20% Lightning"), "Monk": (91845950, "15-20% Lightning"),
    "WitchDoctor": (694702322, "15-20% Poison"), "Wizard": (190123328, "15-20% Fire"),
    "Necromancer": (-1428872617, "15-20% Physical")}
# OP tier
OP_ETHEREAL = {  # Season-24 ethereal weapon affix bundles, rank 16 (highest)
    "Barbarian": (1732043020, "The Grandfather 16: +15% Life, +1000 All Stats, 10% CDR"),
    "Crusader": (-651604804, "Khalim's Will 16: +1000 Str, +23,936 Life/Hit, +2 Wrath/s, 10% CDR"),
    "DemonHunter": (2025240201, "Doomslinger 16: +1000 Dex, +15% Life, 10% CDR, 24% Area Damage"),
    "Monk": (-1832400552, "Jade Talon 16: +1000 Dex, +130 Resist All, +23,936 Life/Hit, 7 Spirit/crit"),
    "WitchDoctor": (633292097, "The Gidbinn 16: +1000 Int, +100% Crit Damage, 10% CDR"),
    "Wizard": (305862593, "The Oculus 16: +1000 Int, +1125 Vit, +130 Resist All, 7 AP/crit"),
    "Necromancer": (-2083066658, "Blackhand Key 16: +1000 Int, +130 Resist All, +15% Life, 10% CDR")}
OP_SHARD_MAIN = {"str": (-265290222, "Soul Shard T2: +1125 Strength"), "dex": (-265307046, "Soul Shard T2: +1125 Dexterity"),
                 "int": (-265301308, "Soul Shard T2: +1125 Intelligence")}
OP_SHARD = [(1259866573, "Soul Shard T2: +10% Critical Hit Chance"), (741432866, "Soul Shard T2: +15% Attack Speed")]
OP_SHARD_DMG = (483055160, "Soul Shard T2: +15% Damage")
OP_POWER = {  # extra legendary power on weapons (ethereal power affixes)
    "Barbarian": (-1358453540, "Power: The Furnace (+50% damage to elites)"),
    "Crusader": (324641986, "Power: The Furnace (+50% damage to elites)"),
    "Wizard": (381457695, "Power: The Furnace (+50% damage to elites)"),
    "WitchDoctor": (-762134720, "Power: The Furnace (+50% damage to elites)"),
    "Monk": (-2021708313, "Power: In-geom (cooldowns -10 s for 15 s after an elite kill)"),
    "Necromancer": (752405513, "Power: In-geom (cooldowns -10 s for 15 s after an elite kill)"),
    "DemonHunter": (673308553, "Power: Dead Man's Legacy (Multishot hits twice below 60%, +200%)")}
# Affixes per slot, in priority order (kept first when the cap cuts). Sockets never exceed the legit maximum of the
# slot (helm/amulet/ring/weapon 1, pants 2, chest 3); more sockets than an item allows stops a hero from loading.
SLOT_CORE = {
    "helm": ["MAIN750", "VIT750", "CHC6", "SOCK1", "RAE100", "LIFE15"],
    "shoulders": ["MAIN500", "VIT500", "CDR8", "RCR8", "AREA20", "LIFE15"],
    "chest": ["MAIN750", "VIT750", "SOCK3", "LIFE15", "RAE100"],
    "gloves": ["MAIN750", "CHC10", "CHD50", "IAS7", "CDR8", "AREA20"],
    "pants": ["MAIN750", "VIT750", "SOCK2", "RAE100", "LIFE15"],
    "boots": ["MAIN750", "VIT750", "MS12", "RAE100", "LIFE15"],
    "bracers": ["MAIN500", "VIT500", "CHC6", "ELEM", "RAE100", "LIFE15"],
    "belt": ["MAIN500", "VIT500", "LIFE15", "RAE100"],
    "ring": ["MAIN500", "CHC6", "CHD50", "IAS7", "SOCK1", "CDR8"],
    "amulet": ["MAIN750", "CHC10", "CHD100", "ELEM", "SOCK1", "AREA20"],
    "weapon1h": ["MAIN750", "VIT750", "SOCK1", "CDR8", "AREA20"],
    "weapon2h": ["MAIN2H", "VIT2H", "SOCK1", "CDR8", "AREA20"],
    "offhand": ["MAIN750", "VIT750", "CHC10", "CDR8", "AREA20"],
}
MAX_AFFIXES_OP = 10     # PS4 modders report 8-10 affixes loading fine; old-gen saves with >6 got wiped after a patch
SOCKET_IDS = {AFX["SOCK1"][0], AFX["SOCK2"][0], AFX["SOCK3"][0]}


def item_affixes(cls, gbid, mode):
    """-> [(affix_gbid, label)] for one item. mode: op | max | none."""
    if mode == "none":
        return []
    slot = ITEM_SLOT[gbid]
    ms = MAIN[cls]
    core = []
    for k in SLOT_CORE[slot]:
        if k == "MAIN750":
            core.append((AFX_MAIN750[ms], f"626-750 {ms.upper()}"))
        elif k == "MAIN500":
            core.append((AFX_MAIN500[ms], f"416-500 {ms.upper()}"))
        elif k == "MAIN2H":
            core.append((AFX_MAIN2H[ms], f"946-1125 {ms.upper()}"))
        elif k == "ELEM":
            core.append(AFX_ELEM[cls])
        else:
            core.append(AFX[k])
    if mode == "max":
        out = core
    else:
        extra = [OP_ETHEREAL[cls], OP_SHARD_MAIN[ms]] + OP_SHARD
        if slot in ("weapon1h", "weapon2h"):
            extra += [OP_SHARD_DMG, OP_POWER[cls]]
        out = core[:max(2, MAX_AFFIXES_OP - len(extra))] + extra
        out = out[:MAX_AFFIXES_OP]
    ids = [a for a, _ in out]
    assert len(ids) == len(set(ids)) and sum(1 for a in ids if a in SOCKET_IDS) <= 1, (cls, gbid)
    return out


# ==============================================================================================
# Decoding / classifying save atoms
# ==============================================================================================
def try_decode(data: bytes):
    """-> (kind, plain, obfuscated) kind in account|hero|other|None. Tries the rolling XOR and plain."""
    for obf in (True, False):
        plain = d3_decode(data) if obf else data
        try:
            top = pb_parse(plain)
        except PbError:
            continue
        if pb_ser(top) != plain:
            continue
        k = classify(top)
        if k:
            return k, plain, obf, top
    return None, None, None, None


def classify(top):
    try:
        v = get1(top, 1)
        if v is None or v.wt != 0:
            return None
        parts = getall(top, 20)
        if parts and all(p.wt == 2 for p in parts):
            ok = True
            for p in parts:
                pid = get1(p.msg(), 1)
                if pid is None or pid.wt != 0 or not (0 <= pid.i() < 64):
                    ok = False
            if ok:
                return "account"
        dg = get1(top, 2)
        at = get1(top, 3)
        if dg is not None and dg.wt == 2 and at is not None and at.wt == 2:
            d = dg.msg()
            c = get1(d, 4)
            lv = get1(d, 5)
            if c is not None and c.wt == 5 and c.f32() in GBID_CLASS and lv is not None and lv.wt == 0:
                return "hero"
        if parts or dg is not None:
            return "other"
    except PbError:
        return None
    return None


def entity(fields):
    """EntityId/ItemId message -> (id_high, id_low)."""
    h, l = get1(fields, 1), get1(fields, 2)
    return (h.u() if h else 0, l.u() if l else 0)


def entity_bytes(hi, lo) -> bytes:
    return fv(1, hi).raw + fv(2, lo).raw


# ---------------------------------------------------------------------------------------------- account
def attrs_of(attr_msg_fields):
    """SavedAttributes -> [(key, value, F)]"""
    out = []
    for a in getall(attr_msg_fields, 2):
        af = a.msg()
        k, v = get1(af, 1), get1(af, 2)
        out.append((k.s() if k else None, v.s() if v else None, a))
    return out


def set_attr(attr_fields, key, value, add_if_missing=True):
    """-> (new SavedAttributes fields, old value or None, action)"""
    hits = [(k, v, f) for k, v, f in attrs_of(attr_fields) if k == key]
    if len(hits) > 1:
        raise Abort(f"attribute {key} appears {len(hits)} times")
    if hits:
        k, v, f = hits[0]
        inner = f.msg()
        vf = get1(inner, 2)
        inner = replace_field(inner, vf, fs(2, value))
        return replace_field(attr_fields, f, fm(2, inner)), v, "set"
    if not add_if_missing:
        return attr_fields, None, "absent"
    out = list(attr_fields) + [fm(2, [fs(1, key), fs(2, value)])]
    return out, None, "added"


def item_info(itf: F) -> dict:
    it = itf.msg()
    d = {"raw": itf.raw}
    idf = get1(it, 1)
    d["id"] = entity(idf.msg()) if idf else (0, 0)
    for name, num in (("hireling_class", 4), ("item_slot", 5), ("square_index", 6)):
        f = get1(it, num)
        d[name] = f.s() if f else None
    g = get1(it, 8)
    d["gbid"] = d["quality"] = d["flags"] = d["season"] = d["hardcore"] = None
    d["affixes"] = []
    if g is not None:
        gf = g.msg()
        gh = get1(gf, 2)
        if gh:
            gb = get1(gh.msg(), 2)
            d["gbid"] = gb.f32() if gb is not None and gb.wt == 5 else None
        q = get1(gf, 10)
        d["quality"] = q.s() if q else None
        fl = get1(gf, 6)
        d["flags"] = fl.u() if fl else None
        sc = get1(gf, 18)
        d["season"] = sc.u() if sc else None
        hc = get1(gf, 30)
        d["hardcore"] = bool(hc.u()) if hc else None
        d["affixes"] = [a.f32() for a in getall(gf, 3) if a.wt == 5]
        for a in getall(gf, 3):
            if a.wt == 2:  # packed (not expected in proto2 output, but accept)
                b = a.val
                d["affixes"] += list(struct.unpack(f"<{len(b) // 4}i", b))
        idh = idf.msg() if idf else []
        d["id_high"] = entity(idh)[0]
    return d


def read_account(top):
    acc = {"partitions": []}
    dg = get1(top, 2)
    acc["digest"] = None
    if dg is not None:
        d = dg.msg()
        lp = get1(d, 2)
        sid = get1(d, 7)
        alt = [f.u() for f in getall(d, 9) if f.wt == 0]
        acc["digest"] = {"last_played": entity(lp.msg()) if lp else None, "season_id": sid.u() if sid else None,
                         "alt_levels": alt}
    for p in getall(top, 20):
        pf = p.msg()
        pid = get1(pf, 1).i()
        info = {"id": pid, "name": PARTITION_NAMES.get(pid, f"partition {pid}")}
        al = get1(pf, 8)
        info["alt_level"] = al.u() if al else None
        sa = get1(pf, 2)
        attrs = attrs_of(sa.msg()) if sa else []
        info["attrs"] = {k: v for k, v, _ in attrs}
        info["stash_size"] = info["attrs"].get(ATTR_STASH_SIZE)
        items = []
        il = get1(pf, 3)
        if il is not None:
            items = [item_info(f) for f in getall(il.msg(), 1)]
        info["items"] = items
        cur = {}
        cd = get1(pf, 9)
        if cd is not None:
            for c in getall(cd.msg(), 1):
                cf = c.msg()
                cid, cnt = get1(cf, 3), get1(cf, 2)
                cur[cid.u() if cid else 0] = cnt.i() if cnt else 0
        info["currencies"] = cur
        acc["partitions"].append(info)
    aw = get1(top, 26)
    acc["account_wide_currencies"] = {}
    if aw is not None:
        for c in getall(aw.msg(), 1):
            cf = c.msg()
            cid, cnt = get1(cf, 3), get1(cf, 2)
            acc["account_wide_currencies"][cid.u() if cid else 0] = cnt.i() if cnt else 0
    return acc


# ---------------------------------------------------------------------------------------------- hero
def read_hero(top):
    d = get1(top, 2).msg()
    h = {}
    hid = get1(d, 2)
    h["id"] = entity(hid.msg()) if hid else (0, 0)
    nm = get1(d, 3)
    h["name"] = nm.text() if nm else "?"
    h["class_gbid"] = get1(d, 4).f32()
    h["class"] = GBID_CLASS.get(h["class_gbid"], "?")
    h["level"] = get1(d, 5).s()
    pf = get1(d, 6)
    h["player_flags"] = pf.u() if pf else None
    sc = get1(d, 22)
    h["season_created"] = sc.u() if sc else None
    attrs = attrs_of(get1(top, 3).msg())
    h["attrs"] = {k: v for k, v, _ in attrs}
    h["hardcore"] = None
    cdat = get1(top, 10)
    if cdat is not None:
        hp = get1(cdat.msg(), 1)
        if hp is not None:
            hcf = get1(hp.msg(), 7)
            if hcf is not None:
                h["hardcore"] = bool(hcf.u())
    il = get1(top, 6)
    h["items"] = [item_info(f) for f in getall(il.msg(), 1)] if il is not None else []
    return h


# ==============================================================================================
# Modifications
# ==============================================================================================
def mod_hero_level(top, level):
    """digest.level (sint32) and attribute -4016 -> level. Returns (new top, notes)."""
    dg = get1(top, 2)
    d = dg.msg()
    old = get1(d, 5).s()
    d2 = replace_field(d, get1(d, 5), fs(5, level))
    sa = get1(top, 3)
    a = sa.msg()
    cur = dict((k, v) for k, v, _ in attrs_of(a))
    notes = []
    if ATTR_HERO_LEVEL in cur and cur[ATTR_HERO_LEVEL] != old:
        notes.append(f"attribute {ATTR_HERO_LEVEL} = {cur[ATTR_HERO_LEVEL]} differs from digest level {old}; set anyway")
    a2, prev, action = set_attr(a, ATTR_HERO_LEVEL, level, add_if_missing=True)
    notes.append(f"level {old} -> {level}; attr {ATTR_HERO_LEVEL} {action} (was {prev})")
    new = replace_field(replace_field(top, dg, fm(2, d2)), sa, fm(3, a2))
    # verify: only digest.level and that one attribute changed
    diff_fields(top, new, {2: {5: True}, 3: {2: True}})
    o_attrs = [(k, v) for k, v, _ in attrs_of(a) if k != ATTR_HERO_LEVEL]
    n_attrs = [(k, v) for k, v, _ in attrs_of(a2) if k != ATTR_HERO_LEVEL]
    if o_attrs != n_attrs:
        raise Abort("hero attribute check failed")
    if get1(top, 6) is not None and get1(new, 6).raw != get1(top, 6).raw:
        raise Abort("hero items changed (must never happen)")
    return new, notes


def free_squares(existing_sq, capacity):
    """Conservative placement on the 7-wide stash grid (index = row*7 + col, tabs of 10 rows).
    Every existing item is treated as 2 squares tall (square and the one below); new items are put at
    even rows of a tab so they never cross a tab edge. Returns candidate top squares in order."""
    occ = set()
    for s in existing_sq:
        if s is None:
            continue
        occ.add(s)
        occ.add(s + STASH_W)
    out = []
    for s in range(0, capacity):
        row_in_tab = (s // STASH_W) % TAB_ROWS
        if row_in_tab % 2:
            continue
        if s + STASH_W >= capacity:
            continue
        if s in occ or s + STASH_W in occ:
            continue
        out.append(s)
    return out


def build_item(gbid, square, *, item_id, id_high, seed, flags, slot, season, hardcore, affixes):
    """SavedItem in field order, as D3Edit generate_item() makes it (+ quality 9, primal/ancient flags)."""
    gen = [fv(1, seed), fm(2, [fs(1, 2), ff32(2, gbid)])]
    gen += [ff32(3, a) for a in affixes]
    gen += [fv(6, flags), fv(7, 444), fv(8, 1), fs(10, QUALITY_LEGENDARY), fs(11, 2), fv(18, season)]
    if hardcore:
        gen.append(fv(30, 1))
    it = [fm(1, [fv(1, id_high), fv(2, item_id)]), fs(4, 0), fs(5, slot), fs(6, square), fv(7, 0), fm(8, gen)]
    return fm(1, it)


def most_common(vals, default):
    vals = [v for v in vals if v is not None]
    return max(set(vals), key=vals.count) if vals else default


def mod_account(top, *, gold, paragon, max_mats, items_by_partition, quality, unlock_stash, used_ids, donors,
                partitions_sel, rng, force, plan_for_pid=None):
    """Returns (new top, report list). items_by_partition: [(class, name, gbid)] applied to each partition;
    plan_for_pid {pid: plan} overrides it for single partitions (e.g. all classes in the Hardcore stash)."""
    plan_default = items_by_partition
    plan_for_pid = plan_for_pid or {}
    rep = []
    new = list(top)
    acc = read_account(top)
    dg = get1(top, 2)
    digest_alt = acc["digest"]["alt_levels"] if acc["digest"] else []
    new_alt = list(digest_alt)
    part_rule = {}
    for pfield in getall(top, 20):
        pf = pfield.msg()
        pid = get1(pf, 1).i()
        pname = PARTITION_NAMES.get(pid, f"partition {pid}")
        if partitions_sel is not None and pid not in partitions_sel:
            rep.append(f"[{pname}] skipped (--partitions)")
            continue
        p2 = list(pf)
        items_by_partition = plan_for_pid.get(pid, plan_default)
        # ---- gold / materials
        cd = get1(p2, 9)
        if cd is not None and (gold is not None or max_mats is not None):
            cl = cd.msg()
            cl2 = []
            for c in cl:
                if c.num != 1:
                    cl2.append(c)
                    continue
                cf = c.msg()
                cidf, cntf = get1(cf, 3), get1(cf, 2)
                cid = cidf.u() if cidf else 0
                target = gold if cid == 0 else (max_mats if (max_mats is not None and 1 <= cid <= 20) else None)
                if target is None or cntf is None:
                    cl2.append(c)
                    continue
                old = cntf.i()
                cf2 = replace_field(cf, cntf, fv(2, target))
                cl2.append(fm(1, cf2))
                rep.append(f"[{pname}] {CURRENCY_NAMES.get(cid, 'currency ' + str(cid))}: {old:,} -> {target:,}")
            p2 = replace_field(p2, cd, fm(9, cl2))
            if gold is not None and 0 not in {(get1(c.msg(), 3).u() if get1(c.msg(), 3) else 0) for c in getall(cl, 1)}:
                rep.append(f"[{pname}] no gold entry in this partition (play once in this mode); gold left alone")
        elif gold is not None:
            rep.append(f"[{pname}] no currency data; gold left alone")
        # ---- paragon
        sa = get1(p2, 2)
        attrs = sa.msg() if sa else None
        if paragon is not None:
            alf = get1(p2, 8)
            old_pl = alf.u() if alf else 0
            p2, _ = set_or_insert(p2, 8, fv(8, paragon))
            msg = f"[{pname}] paragon {old_pl} -> {paragon}"
            if attrs is not None:
                cur = {k: v for k, v, _ in attrs_of(attrs)}
                if ATTR_PARAGON in cur and cur[ATTR_PARAGON] not in (old_pl,):
                    msg += f"; attr {ATTR_PARAGON}={cur[ATTR_PARAGON]} does not match alt_level, left alone"
                else:
                    attrs, prev, act = set_attr(attrs, ATTR_PARAGON, paragon)
                    msg += f"; attr {ATTR_PARAGON} {act}"
            if 0 <= pid < len(new_alt):
                if new_alt[pid] == old_pl:
                    new_alt[pid] = paragon
                    msg += "; Digest.alt_levels updated"
                else:
                    msg += f"; Digest.alt_levels[{pid}]={new_alt[pid]} does not match, left alone"
            rep.append(msg)
        # ---- stash items
        il = get1(p2, 3)
        existing = [item_info(f) for f in getall(il.msg(), 1)] if il is not None else []
        if items_by_partition:
            slots = {e["item_slot"] for e in existing}
            if existing and slots != {STASH_SLOT}:
                msg = f"[{pname}] stash items use item_slot {sorted(s for s in slots if s is not None)}, expected only {STASH_SLOT}"
                if not force:
                    raise Abort(msg + " (use --force to place with slot 544 anyway)")
                rep.append(msg + " (--force)")
            sq = [e["square_index"] for e in existing]
            if len(sq) != len(set(sq)):
                rep.append(f"[{pname}] note: existing stash has items sharing a square index")
            size = {k: v for k, v, _ in attrs_of(attrs)}.get(ATTR_STASH_SIZE) if attrs is not None else None
            size_ok = isinstance(size, int) and size > 0 and size % TAB_SQ == 0 and size <= MAX_TABS * TAB_SQ \
                and all(s is None or s < size for s in sq)
            capacity = size if size_ok else None
            if capacity is None:
                top_used = max([s for s in sq if s is not None] + [-1])
                capacity = max(TAB_SQ, ((top_used // TAB_SQ) + 1) * TAB_SQ)
                rep.append(f"[{pname}] stash size attribute {ATTR_STASH_SIZE} = {size!r} not usable; "
                           f"only the {capacity // TAB_SQ} tab(s) already holding items are used")
            need = len(items_by_partition)
            cand = free_squares(sq, capacity)
            if len(cand) < need and size_ok and unlock_stash:
                for tabs in range(capacity // TAB_SQ + 1, MAX_TABS + 1):
                    if len(free_squares(sq, tabs * TAB_SQ)) >= need:
                        break
                new_cap = tabs * TAB_SQ
                attrs, prev, act = set_attr(attrs, ATTR_STASH_SIZE, new_cap, add_if_missing=False)
                rep.append(f"[{pname}] stash squares {capacity} -> {new_cap} ({capacity // TAB_SQ} -> {tabs} tabs)")
                capacity = new_cap
                cand = free_squares(sq, capacity)
            todo = items_by_partition
            if len(cand) < need:
                rep.append(f"[{pname}] only {len(cand)} free stash spots for {need} items; the rest are NOT added")
                todo = items_by_partition[:len(cand)]
                left = {}
                for it in items_by_partition[len(cand):]:
                    left.setdefault((it[0], it[4]), []).append(it[1])
                for (c, grp), names in left.items():
                    rep.append(f"[{pname}]   did not fit: {c} {grp}: {', '.join(names)}")
            season = most_common([e["season"] for e in existing], None)
            if season is None:
                season = ((acc["digest"] or {}).get("season_id") or 0) if pid in (2, 3) else 0
            hardcore = most_common([e["hardcore"] for e in existing], pid in (1, 3))
            id_high = most_common([e.get("id_high") for e in existing],
                                  most_common([i.get("id_high") for q in acc["partitions"] for i in q["items"]], 1))
            newf = []
            placed = []
            for (cls, name, gbid, aff, grp), s in zip(todo, cand):
                while True:
                    iid = rng.randint(2014000000, 2029999999)
                    if (id_high, iid) not in used_ids:
                        break
                used_ids.add((id_high, iid))
                if not aff:
                    aff = donors.get(gbid, [])
                newf.append(build_item(gbid, s, item_id=iid, id_high=id_high, seed=rng.randint(3000000, 2147483646),
                                       flags=FLAGS[quality], slot=STASH_SLOT, season=season, hardcore=bool(hardcore),
                                       affixes=aff))
                placed.append((s, cls, name, gbid, len(aff), grp))
            il_fields = il.msg() if il is not None else []
            p2, _ = set_or_insert(p2, 3, fm(3, list(il_fields) + newf))
            rep.append(f"[{pname}] +{len(newf)} {quality} items in stash (season_created={season}, hardcore={bool(hardcore)},"
                       f" id_high={id_high}); existing {len(existing)} stash items untouched")
            part_rule[pid] = placed
        if sa is not None and attrs is not None:
            p2 = replace_field(p2, get1(p2, 2), fm(2, attrs))
        newp = fm(20, p2)
        # verify partition
        diff_fields(pf, p2, {2: {2: True}, 3: {1: "append"}, 8: True, 9: {1: {2: True}}})
        new = replace_field(new, pfield, newp)
    # account-wide currency block (newer builds), gold only
    aw = get1(top, 26)
    if aw is not None and gold is not None:
        cl2, hit = [], False
        for c in aw.msg():
            if c.num == 1:
                cf = c.msg()
                cidf, cntf = get1(cf, 3), get1(cf, 2)
                if (cidf.u() if cidf else 0) == 0 and cntf is not None:
                    rep.append(f"[account-wide] Gold: {cntf.i():,} -> {gold:,}")
                    c = fm(1, replace_field(cf, cntf, fv(2, gold)))
                    hit = True
            cl2.append(c)
        if hit:
            new = replace_field(new, aw, fm(26, cl2))
    if dg is not None and new_alt != digest_alt:
        d = dg.msg()
        d2, it = [], iter(new_alt)
        for f in d:
            d2.append(fv(9, next(it)) if (f.num == 9 and f.wt == 0) else f)
        new = replace_field(new, get1(new, 2), fm(2, d2))
    diff_fields(top, new, {2: {9: True}, 20: {2: {2: True}, 3: {1: "append"}, 8: True, 9: {1: {2: True}}}, 26: {1: {2: True}}})
    return new, rep, part_rule


# ---------------------------------------------------------------------------------------------- hardcore partition
HC_PARTITION = 1
DEPRECATED_HC_FIELDS = (4, 6, 8, 15, 18)   # Account.SavedDefinition deprecated_*_hardcore (pre-partition saves)


def ensure_hc_partition(top):
    """Make sure AccountPartition 1 (non-seasonal Hardcore) exists. If it does, nothing changes.
    Otherwise add a minimal one modelled on partition 0: partition_id 1, saved_attributes with partition 0's
    gb_handle and stash-size attribute, an empty ItemList, partition 0's accepted_license_bits, alt_level 0 and a
    gold entry of 0 (mod_account then sets gold/paragon/items). Digest.alt_levels gets a 0 for index 1 when it has
    exactly one entry. Stops when that looks unsafe. -> (new top, notes)"""
    parts = getall(top, 20)
    pids = [get1(p.msg(), 1).i() for p in parts]
    if HC_PARTITION in pids:
        return top, []
    why = []
    if len(pids) != len(set(pids)):
        why.append(f"partition ids repeat {pids}")
    if 0 not in pids:
        why.append("there is no Softcore partition 0 to model it on")
    dep = [n for n in DEPRECATED_HC_FIELDS if get1(top, n) is not None]
    if dep:
        why.append(f"the account still has the old pre-partition hardcore fields {dep}")
    dg = get1(top, 2)
    alt = [f.u() for f in getall(dg.msg(), 9) if f.wt == 0] if dg is not None else None
    if dg is None:
        why.append("the account has no digest")
    elif len(alt) > HC_PARTITION and alt[HC_PARTITION] != 0:
        why.append(f"Digest.alt_levels[1] = {alt[HC_PARTITION]} although no Hardcore partition exists (inconsistent)")
    p0f = parts[pids.index(0)] if 0 in pids else None
    p0 = p0f.msg() if p0f is not None else []
    sa0 = get1(p0, 2)
    if p0f is not None and sa0 is None:
        why.append("partition 0 has no saved_attributes to model on")
    if why:
        raise Abort("creating the Hardcore partition looks unsafe: " + "; ".join(why) +
                    ". Create one hardcore hero in game once (so the game makes the Hardcore partition), then re-run.")
    notes = []
    sa0f = sa0.msg()
    gbh = get1(sa0f, 1)
    attrs = ([gbh] if gbh is not None else [])
    size0 = {k: v for k, v, _ in attrs_of(sa0f)}.get(ATTR_STASH_SIZE)
    if isinstance(size0, int) and 0 < size0 <= MAX_TABS * TAB_SQ and size0 % TAB_SQ == 0:
        attrs.append(fm(2, [fs(1, ATTR_STASH_SIZE), fs(2, size0)]))
        notes.append(f"new Hardcore partition: stash squares {size0} (copied from Softcore; raised later if needed)")
    else:
        attrs.append(fm(2, [fs(1, ATTR_STASH_SIZE), fs(2, TAB_SQ)]))
        notes.append(f"new Hardcore partition: stash squares {TAB_SQ} (Softcore's {size0!r} not usable)")
    gold0 = None
    cd0 = get1(p0, 9)
    if cd0 is not None:
        for c in getall(cd0.msg(), 1):
            cf = c.msg()
            if (get1(cf, 3).u() if get1(cf, 3) else 0) == 0 and get1(cf, 2) is not None:
                gold0 = replace_field(cf, get1(cf, 2), fv(2, 0))
                break
    if gold0 is None:
        gold0 = [fv(2, 0), fv(3, 0)]
    pf = [fv(1, HC_PARTITION), fm(2, attrs), fm(3, b"")]
    if get1(p0, 7) is not None:
        pf.append(get1(p0, 7))                          # accepted_license_bits, same account
    pf += [fv(8, 0), fm(9, [fm(1, gold0)])]
    newp = fm(20, pf)
    # insert after the last partition with a lower id (keeps id order), else before the first partition
    out = list(top)
    lower = [k for k, f in enumerate(out) if f.num == 20 and get1(f.msg(), 1).i() < HC_PARTITION]
    pos = (lower[-1] + 1) if lower else next(k for k, f in enumerate(out) if f.num == 20)
    out.insert(pos, newp)
    if alt is not None and len(alt) == HC_PARTITION:
        d = dg.msg()
        last9 = max(k for k, f in enumerate(d) if f.num == 9 and f.wt == 0)
        d2 = d[:last9 + 1] + [fv(9, 0)] + d[last9 + 1:]
        out = replace_field(out, dg, fm(2, d2))
        notes.append("Digest.alt_levels extended with an entry for Hardcore")
    elif alt is not None and len(alt) < HC_PARTITION:
        notes.append("Digest.alt_levels is empty; left alone")
    # byte check: every old top-level field is still there, identical and in order; only the one partition
    # was inserted and the digest only gained an alt_levels entry
    rest = [f for k, f in enumerate(out) if k != pos]
    diff_fields(top, rest, {2: {9: "append"}})
    if [f.raw for f in rest if f.num != 2] != [f.raw for f in top if f.num != 2]:
        raise Abort("byte check failed while adding the Hardcore partition")
    chk = read_account(pb_parse(pb_ser(out)))
    if sorted(p["id"] for p in chk["partitions"]) != sorted(pids + [HC_PARTITION]):
        raise Abort("Hardcore partition self-check failed")
    notes.insert(0, "Hardcore partition 1 did not exist; created (partition_id, attributes, empty stash, gold entry)")
    return pb_parse(pb_ser(out)), notes


# ---------------------------------------------------------------------------------------------- new heroes
PF_HARDCORE = 0x01   # Digest.player_flags bit: DiIiS ToonFlags.Hardcore (Toon.cs: Digest ORs it in when IsHardcore)
PF_FEMALE = 0x02     # DiIiS / Mooege ToonFlags.Female
PF_FALLEN = 0x08     # DiIiS ToonFlags.Fallen (dead hardcore hero in the Hall of the Fallen)


def is_hc(h) -> bool:
    return h.get("hardcore") is True or bool((h.get("player_flags") or 0) & PF_HARDCORE)


def make_hero(template_top, *, cls, new_id, name, level, gender_bit, hardcore):
    """Clone a hero: new id/name/class/level, no items, no skills/passives/cube powers/loadouts.
    hardcore=True sets Digest.player_flags bit 0x1 and ConsoleData.hero_profile.hardcore (field 7), clears the
    Fallen bit 0x8 and season_created (-> the non-seasonal Hardcore partition 1). hardcore=False clears both."""
    top = list(template_top)
    dg = get1(top, 2)
    d = dg.msg()
    tid = entity(get1(d, 2).msg())
    d, _ = set_or_insert(d, 2, fm(2, [fv(1, new_id[0]), fv(2, new_id[1])]))
    d, _ = set_or_insert(d, 3, fm(3, name.encode("utf-8")))
    d, _ = set_or_insert(d, 4, ff32(4, CLASS_GBID[cls]))
    d, _ = set_or_insert(d, 5, fs(5, level))
    pf = get1(d, 6)
    flags = pf.u() if pf else 0
    if gender_bit is not None:
        flags = (flags | PF_FEMALE) if gender_bit else (flags & ~PF_FEMALE)
    flags = (flags | PF_HARDCORE) if hardcore else (flags & ~PF_HARDCORE)
    flags &= ~PF_FALLEN
    if pf is not None or flags:
        d, _ = set_or_insert(d, 6, fv(6, flags))
    ve = get1(d, 7)
    if ve is not None:
        d = replace_field(d, ve, fm(7, b""))          # no visible gear
    for num in (15,):                                   # time_played -> 0
        if get1(d, num) is not None:
            d = replace_field(d, get1(d, num), fv(num, 0))
    d = [f for f in d if f.num not in (19, 25)]         # delete_time, highest_solo_rift_completed
    if hardcore and get1(d, 22) is not None:            # season_created -> 0 (non-seasonal hardcore)
        d = replace_field(d, get1(d, 22), fv(22, 0))
    if get1(d, 24) is not None:                         # original_hero_id
        d = replace_field(d, get1(d, 24), fm(24, [fv(1, new_id[0]), fv(2, new_id[1])]))
    top = replace_field(top, dg, fm(2, d))
    sa = get1(top, 3)
    a2, _, _ = set_attr(sa.msg(), ATTR_HERO_LEVEL, level)
    top = replace_field(top, sa, fm(3, a2))
    sd = get1(top, 4)
    if sd is not None:   # SavedData: skills 10, traits 7, cube powers 18, potion link 16
        s2 = [f for f in sd.msg() if f.num not in (7, 10, 16, 18)]
        top = replace_field(top, sd, fm(4, s2))
    if get1(top, 6) is not None:
        top = replace_field(top, get1(top, 6), fm(6, b""))   # empty ItemList: no equipment, no inventory
    cdat = get1(top, 10)
    if cdat is not None:
        c = cdat.msg()
        hp = get1(c, 1)
        if hp is not None:
            h = [f for f in hp.msg() if f.num not in (19, 20, 21, 22, 23, 24, 41)]
            h, _ = set_or_insert(h, 4, fv(4, level))
            if hardcore or get1(h, 7) is not None:
                h, _ = set_or_insert(h, 7, fv(7, 1 if hardcore else 0))
            if get1(h, 27) is not None:
                h = replace_field(h, get1(h, 27), fm(27, [fv(1, new_id[0]), fv(2, new_id[1])]))
            c = replace_field(c, hp, fm(1, h))
        elif hardcore:
            c = [fm(1, [fv(4, level), fv(7, 1)])] + list(c)
        c = [f for f in c if f.num != 3]                 # killer_name
        top = replace_field(top, cdat, fm(10, c))
    elif hardcore:
        top, _ = set_or_insert(top, 10, fm(10, [fm(1, [fv(4, level), fv(7, 1)])]))
    if get1(top, 11) is not None:
        top = replace_field(top, get1(top, 11), fm(11, b""))  # no loadouts
    out = pb_ser(top)
    h = read_hero(pb_parse(out))
    if h["class"] != cls or h["level"] != level or h["items"] or h["id"] != tuple(new_id) or h["name"] != name:
        raise Abort(f"new {cls} self-check failed")
    if hardcore and not (h["hardcore"] is True and (h["player_flags"] or 0) & PF_HARDCORE and not h["season_created"]):
        raise Abort(f"new hardcore {cls} self-check failed (hardcore flags not set)")
    if not hardcore and is_hc(h):
        raise Abort(f"new {cls} self-check failed (still hardcore)")
    if entity_bytes(*tid) in out and tid != tuple(new_id):
        raise Abort("template hero id still present inside the new hero (unknown reference); hero creation looks unsafe")
    return pb_parse(out)


def make_necro(template_top, *, new_id, name, level, gender_bit):
    return make_hero(template_top, cls="Necromancer", new_id=new_id, name=name, level=level, gender_bit=gender_bit,
                     hardcore=False)


# ==============================================================================================
# Title folder (VSS download layout)
# ==============================================================================================
def container_of(file_name: str) -> str:
    return file_name[: -len(",savedgame")] if file_name.lower().endswith(",savedgame") else file_name


def recon_path(root: Path, file_name: str, atom_name: str) -> Path:
    from xsave_bridge.util import sanitize_segment
    parts = [sanitize_segment(p, fallback="blob") for p in container_of(file_name).replace("\\", "/").split("/")
             if p and p not in {".", ".."}] or ["blob"]
    return root.joinpath("reconstructed", *parts, atom_name)


def atom_read_path(root: Path, blob: dict, atom: dict) -> Path:
    rp = recon_path(root, blob["file_name"], atom["atom_name"])
    return rp if rp.is_file() else root / atom["raw_relative_path"]


def inventory(root: Path):
    manifest = json.loads((root / "export_manifest.json").read_text(encoding="utf-8"))
    rows = []
    for blob in manifest.get("blobs") or []:
        for atom in blob.get("atoms") or []:
            p = atom_read_path(root, blob, atom)
            data = p.read_bytes() if p.is_file() else b""
            kind, plain, obf, top = try_decode(data) if data else (None, None, None, None)
            row = dict(blob=blob, atom=atom, container=blob.get("file_name"), atom_name=atom.get("atom_name"),
                       path=p, data=data, kind=kind, plain=plain, obf=obf, top=top, err=None)
            if kind:
                back = d3_encode(plain) if obf else plain
                if back != data or pb_ser(top) != plain:
                    row["err"] = "round-trip mismatch"
            rows.append(row)
    return manifest, rows


def hx(i):
    return f"{i[0]:x}:{i[1]:x}"


def print_inventory(manifest, rows):
    log(f"title: {manifest.get('title_name')} id={manifest.get('title_id')} scid={manifest.get('scid')}")
    for blob in manifest.get("blobs") or []:
        atoms = ", ".join(f"{a.get('atom_name')}={a.get('size_bytes')}B" for a in blob.get("atoms") or [])
        log(f"  container {blob.get('file_name')!r} display={blob.get('display_name')!r} atoms: {atoms}")
    for r in rows:
        tag = f"{r['container']} / {r['atom_name']}"
        if r["kind"] is None:
            log(f"  [{tag}] not a recognised D3 protobuf ({len(r['data'])}B, head {r['data'][:8].hex()})")
        elif r["err"]:
            log(f"  [{tag}] {r['kind']} PROBLEM: {r['err']}")
        else:
            log(f"  [{tag}] {r['kind'].upper()} ({'xor' if r['obf'] else 'plain'} protobuf, round-trip OK)")
    accs = [r for r in rows if r["kind"] == "account" and not r["err"]]
    heroes = [r for r in rows if r["kind"] == "hero" and not r["err"]]
    for r in accs:
        a = read_account(r["top"])
        log(f"ACCOUNT ({r['atom_name']}): digest={a['digest']}")
        for p in a["partitions"]:
            sq = [i["square_index"] for i in p["items"]]
            log(f"  partition {p['id']} {p['name']}: gold={p['currencies'].get(0)} paragon(alt_level)={p['alt_level']} "
                f"attr-4093={p['attrs'].get(ATTR_PARAGON)} stash items={len(p['items'])} stash size attr={p['stash_size']} "
                f"max square={max(sq) if sq else None} slots={sorted({i['item_slot'] for i in p['items'] if i['item_slot'] is not None})}")
            q9 = [i for i in p["items"] if i["quality"] == QUALITY_LEGENDARY]
            if q9:
                log(f"     legendary stash items: {len(q9)}; flags seen {sorted({i['flags'] for i in q9})}; "
                    f"seasons {sorted({i['season'] for i in q9 if i['season'] is not None})}")
        if a["account_wide_currencies"]:
            log(f"  account-wide currencies: {a['account_wide_currencies']}")
    for r in heroes:
        h = read_hero(r["top"])
        eq = [i for i in h["items"] if i["item_slot"] not in (INVENTORY_SLOT, None)]
        log(f"HERO ({r['container']}/{r['atom_name']}): {h['name']!r} {h['class']} level {h['level']} id {hx(h['id'])} "
            f"flags={h['player_flags']} (hc bit {int(bool((h['player_flags'] or 0) & PF_HARDCORE))}) "
            f"season_created={h['season_created']} hardcore={h['hardcore']} "
            f"attr-4016={h['attrs'].get(ATTR_HERO_LEVEL)} items: {len(eq)} equipped/other, "
            f"{len(h['items']) - len(eq)} inventory")


# ==============================================================================================
# Planning and staging
# ==============================================================================================
def pick_partitions(arg):
    if not arg:
        return None
    return {int(x) for x in arg.split(",") if x.strip()}


def item_plan(classes, stats="op", extra_sets=3):
    """-> [(class, item name, gbid, [affix gbids], group)] in placement priority: first the main kit of every
    class, then the first extra set of every class, then the second, ... (so when the stash runs out, the
    best full set per class is already in)."""
    out = []
    for c in CLASS_NAMES:
        if c in classes:
            out += [(c, n, g, [a for a, _ in item_affixes(c, g, stats)], "main kit") for n, g in KITS[c]]
    for r in range(extra_sets):
        for c in CLASS_NAMES:
            if c in classes and r < len(EXTRA_SETS[c]):
                sname, pieces = EXTRA_SETS[c][r]
                out += [(c, n, g, [a for a, _ in item_affixes(c, g, stats)], sname) for n, g in pieces]
    return out


def write_atom(root: Path, blob: dict, atom: dict, data: bytes):
    from xsave_bridge.util import atomic_write_bytes
    rp = recon_path(root, blob["file_name"], atom["atom_name"])
    raw = root / atom["raw_relative_path"]
    if rp.is_file():
        atomic_write_bytes(rp, data)
    if raw.resolve() != rp.resolve():
        atomic_write_bytes(raw, data)


def find_id_naming(names_and_ids):
    """Given [(name, (hi, lo))], find a consistent prefix+repr(id)+suffix pattern. -> function or None"""
    reprs = [
        ("hex_lo", lambda i: f"{i[1]:x}"), ("HEX_lo", lambda i: f"{i[1]:X}"),
        ("hex16_lo", lambda i: f"{i[1]:016x}"), ("HEX16_lo", lambda i: f"{i[1]:016X}"),
        ("dec_lo", lambda i: str(i[1])),
        ("hex_hi_lo", lambda i: f"{i[0]:x}{i[1]:016x}"), ("HEX_hi_lo", lambda i: f"{i[0]:X}{i[1]:016X}"),
        ("hex16_hi_lo", lambda i: f"{i[0]:016x}{i[1]:016x}"), ("HEX16_hi_lo", lambda i: f"{i[0]:016X}{i[1]:016X}"),
        ("hex16be_lo", lambda i: struct.pack(">Q", i[1]).hex()),
    ]
    for label, fn in reprs:
        pats = set()
        for name, i in names_and_ids:
            r = fn(i)
            k = name.find(r)
            if k < 0 or name.count(r) != 1:
                break
            pats.add((name[:k], name[k + len(r):]))
        else:
            if len(pats) == 1:
                pre, suf = pats.pop()
                return label, (lambda i, pre=pre, suf=suf, fn=fn: pre + fn(i) + suf)
    return None


def plan_necro(root, manifest, rows, accs, heroes, args, log_notes, reserved=None):
    """Stage a new (softcore) Necromancer unless any Necromancer exists."""
    if any(read_hero(r["top"])["class"] == "Necromancer" for r in heroes):
        return None
    gender = True if args.get("necro_female") else (False if args.get("necro_male") else None)
    return plan_new_hero(root, manifest, rows, heroes, log_notes, cls="Necromancer", hardcore=False,
                         name=args.get("necro_name") or "Glizzy", level=args["level"],
                         template_arg=args.get("necro_template"), gender=gender, reserved=reserved or set(),
                         tag="NECRO")


def plan_new_hero(root, manifest, rows, heroes, log_notes, *, cls, hardcore, name, level, template_arg, gender,
                  reserved, tag):
    """Stage a brand-new hero atom/container next to the existing ones (never reuses an existing id, atom or
    container). reserved = ids of heroes already created in this run.
    -> dict(key, path, new_atom, new_container, new_id)"""
    if level is None:
        level = 70
    if not heroes:
        raise Abort(f"creating a {cls} needs at least one existing hero to clone")
    hinfo = [(r, read_hero(r["top"])) for r in heroes]
    if template_arg:
        cand = [x for x in hinfo if hx(x[1]["id"]).endswith(template_arg.lower()) or f"{x[1]['id'][1]:x}" == template_arg.lower()]
        if len(cand) != 1:
            raise Abort(f"template {template_arg!r} matched {len(cand)} heroes")
        tr, th = cand[0]
    else:
        alive = [x for x in hinfo if not (x[1]["player_flags"] or 0) & PF_FALLEN]
        if hardcore:   # prefer a living non-seasonal hardcore hero (same game mode), then non-seasonal softcore
            pool = [x for x in alive if is_hc(x[1]) and not x[1]["season_created"]] or \
                   [x for x in alive if not x[1]["season_created"]] or alive or hinfo
        else:
            pool = [x for x in alive if not is_hc(x[1]) and not x[1]["season_created"]] or \
                   [x for x in alive if not is_hc(x[1])] or alive or hinfo
        tr, th = max(pool, key=lambda x: x[1]["level"])
    log(f"{tag}: template hero {th['name']!r} {th['class']} id {hx(th['id'])} (flags {th['player_flags']}, "
        f"hardcore={th['hardcore']}, season_created={th['season_created']})")
    if hardcore and th["season_created"]:
        log_notes.append(f"{tag}: template is seasonal (season {th['season_created']}); the new hero's season_created "
                         "is set to 0 so it lands in non-seasonal Hardcore")
    if hardcore and not is_hc(th):
        log_notes.append(f"{tag}: template is a softcore hero; quests/progress are copied from it, hardcore flags set")
    if len(hinfo) + len(reserved) >= 12:
        raise Abort(f"{len(hinfo) + len(reserved)} heroes already exist; console hero slots may be full")
    # registry check: hero ids must not be listed anywhere except the account's last-played hero
    for r in rows:
        if r["kind"] == "hero" or not r["data"]:
            continue
        blobs = [r["plain"]] if r["plain"] else [r["data"], d3_decode(r["data"])]
        found = []
        for _, h in hinfo:
            cnt = max(bl.count(entity_bytes(*h["id"])) for bl in blobs)
            if r["kind"] == "account":
                lp = (read_account(r["top"])["digest"] or {}).get("last_played")
                if lp == h["id"]:
                    cnt -= 1
            if cnt > 0:
                found.append(h["name"])
        if found:
            raise Abort(f"hero ids {found} are referenced inside {r['container']}/{r['atom_name']} ({r['kind']}); "
                        "there may be a hero list this script does not understand, so creating a hero is unsafe")
    hi = th["id"][0]
    used = {h["id"] for _, h in hinfo} | set(reserved)
    new_id = (hi, max(i[1] for i in used) + 1)
    while new_id in used:
        new_id = (hi, new_id[1] + 1)
    if gender is not None:
        log_notes.append("gender bit 0x2 of player_flags is set/cleared (Mooege ToonFlags; not verified on console)")
    new_top = make_hero(tr["top"], cls=cls, new_id=new_id, name=name, level=level, gender_bit=gender,
                        hardcore=hardcore)
    plain = pb_ser(new_top)
    data = d3_encode(plain) if tr["obf"] else plain
    # where does it go?
    hero_containers = {r["container"] for r in heroes}
    shared = len(hero_containers) == 1 and (len(heroes) > 1 or len(heroes[0]["blob"]["atoms"]) > 1)
    if len(heroes) == 1:
        log_notes.append("only one hero exists, so the file-naming pattern was inferred from a single example")
    if shared:
        # heroes are atoms inside one shared container
        nm = find_id_naming([(r["atom_name"], read_hero(r["top"])["id"]) for r in heroes])
        blob = heroes[0]["blob"]
        if nm:
            label, fn = nm
            atom_name = fn(new_id)
        else:
            # Xbox layout seen 2027-01-02: atoms named '<prefix>hero-<N>' with N = 0..k sequential (not the hero id)
            seq = [re.match(r"^(.*?)(\d+)$", r["atom_name"]) for r in heroes]
            if not all(seq) or len({m.group(1) for m in seq}) != 1:
                raise Abort("hero atom names do not follow a recognisable id pattern; cannot name a new hero safely")
            pre = seq[0].group(1)
            taken = set()
            for a in blob["atoms"]:
                m = re.match(r"^" + re.escape(pre) + r"(\d+)$", a["atom_name"])
                if m:
                    taken.add(int(m.group(1)))
            nxt = max(taken) + 1
            atom_name = f"{pre}{nxt}"
            label = f"sequential index ({pre}N, next {nxt})"
            log_notes.append(f"hero atoms are sequentially numbered; new hero stored as {atom_name!r}")
        if any(a["atom_name"] == atom_name for a in blob["atoms"]):
            raise Abort(f"atom {atom_name!r} already exists")
        from xsave_bridge.util import atomic_write_bytes, atomic_write_json, sanitize_segment
        raw_rel = Path("raw_atoms") / Path(heroes[0]["atom"]["raw_relative_path"]).parent.name / sanitize_segment(
            atom_name.replace("/", "_").replace("\\", "_"), fallback="atom")
        if (root / raw_rel).exists():
            raise Abort(f"{raw_rel} already exists")
        atomic_write_bytes(root / raw_rel, data)
        rp = recon_path(root, blob["file_name"], atom_name)
        if rp.parent.is_dir():
            atomic_write_bytes(rp, data)
        blob["atoms"].append({"atom_name": atom_name, "atom_id": "", "raw_relative_path": raw_rel.as_posix(),
                              "size_bytes": len(data), "sha256": "pending-local-save", "local_new_atom": True})
        atomic_write_json(root / "export_manifest.json", manifest)
        log(f"{tag} staged as new atom {atom_name!r} in container {blob['file_name']!r} (naming {label}), "
            f"id {hx(new_id)}, {len(data)} bytes")
        return {"key": (blob["file_name"], atom_name), "path": root / raw_rel, "new_atom": True, "new_container": False, "new_id": new_id}
    # each hero in its own container (same atom name) -> new container
    if len(hero_containers) == len(heroes) and len({r["atom_name"] for r in heroes}) == 1 and \
            all(len(r["blob"]["atoms"]) == 1 for r in heroes):
        nm = find_id_naming([(r["container"], read_hero(r["top"])["id"]) for r in heroes])
        if not nm:
            raise Abort("hero container names do not follow a recognisable id pattern; cannot name a new hero safely")
        label, fn = nm
        file_name = fn(new_id)
        if any(b.get("file_name", "").casefold() == file_name.casefold() for b in manifest["blobs"]):
            raise Abort(f"container {file_name!r} already exists")
        from xsave_bridge.util import atomic_write_bytes, atomic_write_json, sanitize_segment
        ref = heroes[0]
        atom_name = ref["atom_name"]
        raw_rel = Path("raw_atoms") / sanitize_segment(container_of(file_name).replace("/", "_").replace("\\", "_"),
                                                       fallback="blob") / sanitize_segment(atom_name, fallback="atom")
        if (root / raw_rel).exists():
            raise Abort(f"{raw_rel} already exists")
        atomic_write_bytes(root / raw_rel, data)
        rdisp = ref["blob"].get("display_name")
        disp = None if rdisp in (None, "") else (file_name if rdisp == ref["container"] else rdisp)
        if rdisp not in (None, "", ref["container"], container_of(ref["container"])):
            log_notes.append(f"reference hero container display name {rdisp!r} copied as-is")
        manifest["blobs"].append({"file_name": file_name, "display_name": disp, "reported_size": len(data),
                                  "client_file_time": None, "etag": None, "local_new": True,
                                  "atoms": [{"atom_name": atom_name, "atom_id": "", "raw_relative_path": raw_rel.as_posix(),
                                             "size_bytes": len(data), "sha256": "pending-local-save"}]})
        atomic_write_json(root / "export_manifest.json", manifest)
        log(f"{tag} staged as new container {file_name!r} (naming {label}), id {hx(new_id)}, {len(data)} bytes")
        return {"key": (file_name, atom_name), "path": root / raw_rel, "new_atom": True, "new_container": True, "new_id": new_id}
    raise Abort("hero save layout not recognised (neither one shared container nor one container per hero); "
                "hero creation looks unsafe")


def plan_and_stage(root: Path, args: dict):
    manifest, rows = inventory(root)
    bad = [r for r in rows if r["err"]]
    if bad:
        raise Abort("round-trip failed for: " + ", ".join(f"{r['container']}/{r['atom_name']}" for r in bad))
    accs = [r for r in rows if r["kind"] == "account"]
    heroes = [r for r in rows if r["kind"] == "hero"]
    if len(accs) != 1:
        raise Abort(f"expected exactly one account file, found {len(accs)}: "
                    f"{[(r['container'], r['atom_name']) for r in accs]}")
    if not heroes and not args["force"]:
        raise Abort("no hero files recognised (use --force to edit the account only)")
    acc_row = accs[0]
    changes = []          # ordered list of dicts(key=(file_name, atom_name), path, new_atom, new_container)
    notes = []
    used_ids = set()
    donors = {}
    for r in rows:
        if r["kind"] == "account":
            for p in read_account(r["top"])["partitions"]:
                for i in p["items"]:
                    used_ids.add(i["id"])
                    if i["gbid"] is not None and i["affixes"] and i["quality"] == QUALITY_LEGENDARY:
                        donors.setdefault(i["gbid"], i["affixes"])
        elif r["kind"] == "hero":
            for i in read_hero(r["top"])["items"]:
                used_ids.add(i["id"])
                if i["gbid"] is not None and i["affixes"] and i["quality"] == QUALITY_LEGENDARY:
                    donors.setdefault(i["gbid"], i["affixes"])

    # ---- heroes: level
    hero_classes = set()
    for r in heroes:
        h = read_hero(r["top"])
        hero_classes.add(h["class"])
        if args["level"] is None or h["level"] == args["level"] and h["attrs"].get(ATTR_HERO_LEVEL) == args["level"]:
            log(f"hero {h['name']!r} {h['class']}: already level {h['level']}, unchanged")
            continue
        new_top, hn = mod_hero_level(r["top"], args["level"])
        plain = pb_ser(new_top)
        data = d3_encode(plain) if r["obf"] else plain
        assert d3_decode(data) == plain if r["obf"] else True
        chk = read_hero(pb_parse(plain))
        if chk["level"] != args["level"] or [i["raw"] for i in chk["items"]] != [i["raw"] for i in h["items"]]:
            raise Abort("hero self-check failed")
        write_atom(root, r["blob"], r["atom"], data)
        log(f"hero {h['name']!r} {h['class']}: " + "; ".join(hn) + f"; {len(h['items'])} items byte-identical")
        changes.append({"key": (r["container"], r["atom_name"]), "path": atom_read_path(root, r["blob"], r["atom"]),
                        "new_atom": False, "new_container": False})

    # ---- new heroes (each one is a NEW atom/container next to the existing heroes; nothing is replaced)
    new_heroes = []
    if args["add_necro"]:
        res = plan_necro(root, manifest, rows, accs, heroes, args, notes, reserved={x["new_id"] for x in new_heroes})
        if res is None:
            log("NECRO: a Necromancer already exists; it is levelled like the others, none created")
        else:
            new_heroes.append(res)
            hero_classes.add("Necromancer")
    if args.get("add_hero"):
        cls, hc = args["add_hero"], args["hardcore"]
        cls = cls if cls in CLASS_NAMES else HERO_CLASS_ARGS.get(str(cls).lower().replace("_", "").replace("-", ""))
        if cls is None:
            raise Abort(f"--add-hero: unknown class {args['add_hero']!r}")
        mode = "hardcore" if hc else "softcore"
        have = [h for h in (read_hero(r["top"]) for r in heroes)
                if h["class"] == cls and is_hc(h) == hc and not h["season_created"]
                and not (h["player_flags"] or 0) & PF_FALLEN]
        if have:
            log(f"ADD-HERO: a living non-seasonal {mode} {cls} already exists ({have[0]['name']!r}); it is levelled "
                "like the others, none created")
        else:
            res = plan_new_hero(root, manifest, rows, heroes, notes, cls=cls, hardcore=hc, name=args["hero_name"],
                                level=args["level"], template_arg=args.get("hero_template"), gender=None,
                                reserved={x["new_id"] for x in new_heroes}, tag=f"ADD-HERO {mode} {cls}")
            new_heroes.append(res)
        hero_classes.add(cls)
    for res in reversed(new_heroes):
        changes.insert(0, res)
    if not args["add_necro"] and "Necromancer" not in hero_classes:
        log("no Necromancer hero found; re-run with --add-necro to create one (needs Rise of the Necromancer, "
            "included in Eternal Collection)")

    # ---- account
    classes = set(CLASS_NAMES) if args["classes"] == "all" else (hero_classes | {"Necromancer"})
    plan = [] if args["no_items"] else item_plan(classes, args["stats"], args["extra_sets"])
    rng = random.Random(args.get("seed"))
    acc_top = acc_row["top"]
    plan_for_pid = {}
    if args.get("add_hero") and args["hardcore"]:
        # hardcore: the Hardcore partition (1) gets gold / paragon / the OP sets of ALL classes in its stash
        if args["partitions"] is not None and HC_PARTITION not in args["partitions"]:
            log("note: --partitions leaves out 1 (Hardcore); the Hardcore stash/gold/paragon are not edited")
        else:
            acc_top, hn = ensure_hc_partition(acc_top)
            for n in hn:
                log("HARDCORE:", n)
            if not args["no_items"]:
                plan_for_pid[HC_PARTITION] = item_plan(set(CLASS_NAMES), args["stats"], args["extra_sets"])
    new_top, rep, placed = mod_account(acc_top, gold=args["gold"], paragon=args["paragon"],
                                       max_mats=args["max_mats"], items_by_partition=plan, quality=args["quality"],
                                       unlock_stash=args["unlock_stash"], used_ids=used_ids, donors=donors,
                                       partitions_sel=args["partitions"], rng=rng, force=args["force"],
                                       plan_for_pid=plan_for_pid)
    for line in rep:
        log(line)
    for pid, lst in placed.items():
        don = sum(1 for x in lst if x[4])
        groups = {}
        for x in lst:
            groups.setdefault((x[1], x[5]), 0)
            groups[(x[1], x[5])] += 1
        log(f"  partition {pid}: {len(lst)} items placed ({args['stats']} stats); {don} with affixes, "
            f"{len(lst) - don} without")
        for (c, grp), n in groups.items():
            log(f"    {c}: {grp} ({n} pieces)")
    plain = pb_ser(new_top)
    if plain != acc_row["plain"]:
        data = d3_encode(plain) if acc_row["obf"] else plain
        back = read_account(pb_parse(d3_decode(data) if acc_row["obf"] else data))
        old = read_account(acc_row["top"])
        bid = {p["id"]: p for p in back["partitions"]}
        if not {p["id"] for p in old["partitions"]} <= set(bid) or \
                len(back["partitions"]) - len(old["partitions"]) not in (0, 1) or \
                (len(back["partitions"]) != len(old["partitions"]) and HC_PARTITION in {p["id"] for p in old["partitions"]}):
            raise Abort("account partitions changed unexpectedly (only a missing Hardcore partition may be added)")
        for po in old["partitions"] + [p for p in back["partitions"] if p["id"] not in {q["id"] for q in old["partitions"]}]:
            pn = bid[po["id"]]
            if po is pn:
                po = {"items": []}
            if [i["raw"] for i in pn["items"][:len(po["items"])]] != [i["raw"] for i in po["items"]]:
                raise Abort("existing stash items changed (must never happen)")
            added = pn["items"][len(po["items"]):]
            if any(i["item_slot"] != STASH_SLOT or i["hireling_class"] != 0 for i in added):
                raise Abort("a new item is not a plain shared-stash item (must never happen)")
            sq = [i["square_index"] for i in added]
            occ = set()
            for s in [i["square_index"] for i in po["items"]]:
                occ |= {s, s + STASH_W}
            for s in sq:
                if {s, s + STASH_W} & occ:
                    raise Abort(f"placement overlap at square {s}")
                occ |= {s, s + STASH_W}
        write_atom(root, acc_row["blob"], acc_row["atom"], data)
        changes.append({"key": (acc_row["container"], acc_row["atom_name"]),
                        "path": atom_read_path(root, acc_row["blob"], acc_row["atom"]),
                        "new_atom": False, "new_container": False})
        tsv = root / "d3_added_items.tsv"
        with open(tsv, "w", encoding="utf-8") as fh:
            fh.write("partition\tsquare\ttab\trow\tcol\tclass\tset\titem\tgbid\taffix_count\taffixes\n")
            for pid, lst in placed.items():
                for s, cls, name, gbid, na, grp in lst:
                    labels = "; ".join(l for _, l in item_affixes(cls, gbid, args["stats"]))
                    fh.write(f"{pid}\t{s}\t{s // TAB_SQ + 1}\t{(s % TAB_SQ) // STASH_W + 1}\t{s % STASH_W + 1}\t{cls}\t{grp}\t{name}\t{gbid}\t{na}\t{labels}\n")
        log("item list written to", tsv)
    # account last
    changes.sort(key=lambda c: c["key"] == (acc_row["container"], acc_row["atom_name"]))
    # hard rule: every existing hero is still there, in its own file, with its own id; new heroes only add
    before = {read_hero(r["top"])["id"]: (r["container"], r["atom_name"]) for r in heroes}
    _m2, rows2 = inventory(root)
    if [r for r in rows2 if r["err"]]:
        raise Abort("a staged file does not round-trip")
    after_rows = [r for r in rows2 if r["kind"] == "hero"]
    check_hero_set(before, [(read_hero(r["top"])["id"], (r["container"], r["atom_name"])) for r in after_rows],
                   [x["new_id"] for x in new_heroes])
    log(f"hero check OK: {len(before)} existing heroes kept (same ids, same files), {len(new_heroes)} new added")
    for n in notes:
        log("note:", n)
    return manifest, changes


def check_hero_set(before: dict, after: list, new_ids: list):
    """before {id: (container, atom)}; after [(id, (container, atom))]. The hero ids after must be exactly the ids
    before plus the new ones, every existing hero still in its own file, and no new hero in an existing hero's file."""
    ids_after = [i for i, _ in after]
    if len(ids_after) != len(set(ids_after)):
        raise Abort("two hero files share one hero id (an existing hero would be duplicated/replaced)")
    if set(new_ids) & set(before) or len(set(new_ids)) != len(new_ids):
        raise Abort("a new hero reuses an existing hero id")
    if set(ids_after) != set(before) | set(new_ids):
        missing = set(before) - set(ids_after)
        raise Abort(f"hero set check failed: missing {sorted(hx(i) for i in missing)}, "
                    f"unexpected {sorted(hx(i) for i in set(ids_after) - set(before) - set(new_ids))}")
    loc = dict(after)
    for i, where in before.items():
        if loc[i] != where:
            raise Abort(f"existing hero {hx(i)} moved from {where} to {loc[i]}")
    used = set(before.values())
    for i in new_ids:
        if loc[i] in used:
            raise Abort(f"new hero {hx(i)} would reuse the existing hero file {loc[i]}")


def verify_changes(root: Path, changes):
    """Every change we staged, and nothing else, must be visible as a change on disk."""
    from xsave_bridge.cloud.upload import preview_upload_changes
    prev = preview_upload_changes(root)
    got = {c["id"] for c in prev["changes"]}
    want = {f"{c['key'][0]}/{c['key'][1]}" for c in changes}
    for c in prev["changes"]:
        log(f"  will upload {c['id']} ({c['size']} bytes) {c['expected_sha_short'] or 'new'} -> {c['sha_short']}")
    if got != want:
        raise Abort(f"unexpected change set {sorted(got)} (expected {sorted(want)})")


# ==============================================================================================
# Upload (VSS ConnectedStorage primitives; allows a declared new atom/container; account last)
# ==============================================================================================
def upload(session, root: Path, changes, note=log):
    import uuid
    import httpx
    from xsave_bridge.broker.manager import ensure_broker
    from xsave_bridge.cloud.storage import ConnectedStorage, atoms_from_manifest
    from xsave_bridge.cloud.transport import HttpTransport, TransportError
    from xsave_bridge.cloud.upload import _refresh_manifest_after_upload
    from xsave_bridge.paths import backups_root
    from xsave_bridge.util import atomic_write_json, sha256_bytes

    manifest = json.loads((root / "export_manifest.json").read_text(encoding="utf-8"))
    if manifest.get("xuid") and str(manifest["xuid"]) != str(session.xuid):
        raise Abort("download belongs to another Xbox account")
    scid, pfn, title_id = str(manifest["scid"]), str(manifest["pfn"]), str(manifest.get("title_id") or "")
    with httpx.Client(timeout=120.0, follow_redirects=True) as http:
        b = ensure_broker(scid, xuid=session.xuid, pfn=pfn, title_id=title_id)
        storage = ConnectedStorage(HttpTransport(http, broker=b), session, scid=scid, pfn=pfn, title_id=title_id)
        live = {x.file_name: x for x in storage.list_containers()}
        for blob in manifest.get("blobs") or []:
            n = blob.get("file_name")
            rem = live.get(n)
            if rem is None:
                if blob.get("local_new"):
                    continue
                raise Abort(f"cloud no longer has container {n!r}; download again")
            if blob.get("local_new"):
                raise Abort(f"container {n!r} already exists on Xbox; download again")
            if blob.get("etag") and rem.etag and blob["etag"] != rem.etag:
                raise Abort(f"cloud container {n!r} changed since download; download again (game still running?)")
        bdir = backups_root() / f"{title_id}_d3_{time.strftime('%Y%m%dT%H%M%S')}"
        shutil.copytree(root, bdir)
        note("VSS backup:", bdir)
        groups = []   # keep order: container groups in order of first appearance
        for c in changes:
            fn = c["key"][0]
            g = next((x for x in groups if x[0] == fn), None)
            if g is None:
                g = (fn, [])
                groups.append(g)
            g[1].append(c)
        uploaded, ok = [], False
        storage.acquire_lock()
        try:
            occupied = {x.file_name.casefold() for x in storage.list_containers()}
            for fn, cs in groups:
                if any(c["new_container"] for c in cs) and fn.casefold() in occupied:
                    raise Abort(f"new container {fn!r} is already occupied on Xbox")
            for fn, cs in groups:
                meta = live.get(fn)
                if meta is None:
                    if not all(c["new_container"] for c in cs):
                        raise Abort(f"missing live container {fn}")
                    lb = next(x for x in manifest["blobs"] if x.get("file_name") == fn)
                    live_atoms, etag, disp = {}, None, lb.get("display_name")
                else:
                    live_atoms = atoms_from_manifest(storage.get_manifest(fn))
                    etag, disp = meta.etag, meta.display_name
                repl = {}
                for c in cs:
                    an = c["key"][1]
                    if live_atoms and an not in live_atoms and not c["new_atom"]:
                        raise Abort(f"atom {an!r} not in cloud manifest for {fn}")
                    if c["new_atom"] and an in live_atoms:
                        raise Abort(f"new atom {an!r} already exists in cloud container {fn}")
                    data = Path(c["path"]).read_bytes()
                    aid = str(uuid.uuid4()).upper()
                    note(f"upload {fn}/{an} ({len(data)} bytes)")
                    storage.upload_atom_bytes(aid, data)
                    got = storage.download_atom(f"{aid},binary")
                    if sha256_bytes(got) != sha256_bytes(data):
                        raise Abort(f"read-back mismatch for {an}")
                    repl[an] = aid
                merged = dict(live_atoms)
                merged.update(repl)
                storage.update_saved_game(fn, merged, etag=etag, display_name=disp)
                uploaded.append({"container": fn, "atoms": repl})
                note(f"committed {fn}: {list(repl)}")
            ok = True
        finally:
            try:
                storage.release_lock(uploaded=ok)
            except TransportError as e:
                note("lock release warning:", e)
        try:
            after = storage.list_containers()
        except TransportError:
            after = list(live.values())
        chmap = {f"{c['key'][0]}/{c['key'][1]}": Path(c["path"]) for c in changes}
        _refresh_manifest_after_upload(root, manifest, chmap, uploaded, after)
        for blob in manifest.get("blobs") or []:
            for a in blob.get("atoms") or []:
                a.pop("local_new_atom", None)
        atomic_write_json(root / "export_manifest.json", manifest)
        return {"uploaded": ok, "containers": uploaded, "backup": str(bdir)}



# ==============================================================================================
# Self test (synthetic saves; no Xbox). Needs only the VSS source folder on sys.path.
# ==============================================================================================
def _d3edit_decrypt(data):     # verbatim logic of GoobyCorp/D3Edit decrypt_save (for cross-checking)
    data, num = bytearray(data), XOR_KEY
    for i in range(len(data)):
        data[i] ^= (num & 255)
        num = (((num ^ data[i]) << 56) | num >> 8) & M64
    return bytes(data)


def _fake_item(slot, square, gbid, iid, affixes=(), quality=QUALITY_LEGENDARY, season=0, extra=b""):
    gen = [fv(1, 123456 + iid % 1000), fm(2, [fs(1, 2), ff32(2, gbid)])] + [ff32(3, a) for a in affixes] + \
          [fv(6, 43273), fv(7, 444), fv(8, 1), fs(10, quality), fs(11, 2), fv(12, 444), fv(16, 70), fv(18, season)]
    it = [fm(1, [fv(1, 1), fv(2, iid)]), fs(4, 0), fs(5, slot), fs(6, square), fv(7, 0), fm(8, gen)]
    if extra:
        it.append(F(9, 2, extra))
    return fm(1, it)


def _fake_account(hero_ids, last, hc_partition=True, deprecated_hc=False):
    digest = [fv(1, 2), fm(2, [fv(1, last[0]), fv(2, last[1])]), fm(3, [fv(k, 0) for k in range(1, 9)] + [fv(9, 0)]),
              fv(4, 7), fv(7, 30), fv(9, 100), fv(9, 0), fv(9, 12), F(12, 2, b"2.7.6")]
    def attrs(d):
        return fm(2, [fm(1, [fs(1, 2), ff32(2, -1)])] + [fm(2, [fs(1, k), fs(2, v)]) for k, v in d])
    def cur(d):
        return fm(9, [fm(1, [fv(2, v), fv(3, k)]) for k, v in d])
    p0 = fm(20, [fv(1, 0), attrs([(ATTR_STASH_SIZE, 140), (ATTR_PARAGON, 100), (-4077, 90)]),
                 fm(3, [_fake_item(544, 0, 417069418, 11, [-2139340843, 5]), _fake_item(544, 9, 1528310934, 12),
                        _fake_item(544, 64, -1495706243, 13, [1, 2, 3, 4]), _fake_item(544, 100, 962282719, 14)]),
                 F(6, 2, b"\x01\x02\x03"), fv(8, 100), cur([(0, 12345), (1, 50), (4, 7)])])
    p1 = fm(20, [fv(1, 1), attrs([(-4077, 3)]), fv(8, 0), cur([(0, 99)])])      # hardcore, no stash yet
    p2 = fm(20, [fv(1, 2), attrs([(ATTR_STASH_SIZE, 70), (ATTR_PARAGON, 12)]),
                 fm(3, [_fake_item(544, s, 962426467, 20 + s, season=30) for s in range(0, 63, 7)]),
                 fv(8, 12), cur([(0, 5)])])
    weird = b"\x08\x96\x81\x80\x00"      # non-minimal varint inside an untouched field
    top = [fv(1, 56), fm(2, digest), fm(3, [fm(2, [fs(1, -4000), fs(2, 1)])])] + \
          ([fm(6, b"")] if deprecated_hc else []) + [F(9, 2, b"\xff" * 20),
           F(12, 1, b"\x01" * 8), p0] + ([p1] if hc_partition else []) + [p2, fm(21, [fv(1, 3), F(2, 2, weird)]),
           fm(24, [F(2, 2, b"\x0f" * 40)]), fm(26, [fm(1, [fv(2, 777), fv(3, 0)])])]
    return pb_ser(top)


def _fake_hero(hid, name, cls, level, n_eq=3, n_inv=2, season=0):
    eq = [_fake_item(288 + 16 * k, 0, 826153399 + k, 1000 + hid[1] * 10 + k, [k, k + 1]) for k in range(n_eq)]
    inv = [_fake_item(INVENTORY_SLOT, k * 2, 1771035933, 2000 + hid[1] * 10 + k, [9]) for k in range(n_inv)]
    digest = [fv(1, 1), fm(2, [fv(1, hid[0]), fv(2, hid[1])]), F(3, 2, name.encode()), ff32(4, CLASS_GBID[cls]),
              fs(5, level), fv(6, 0), fm(7, [fm(1, [ff32(1, 5)])]), fm(8, [ff32(1, 87700), fs(2, 0)]),
              fs(9, 1000), fs(10, 1000), ff32(13, 312429), fs(14, -1), fv(15, 9999), fv(22, season), fv(25, 90)]
    saved = [fv(1, 9999), fv(2, 3), fm(3, [fm(1, [fs(1, 1), ff32(2, 3), F(6, 0, b"\x00")]), fv(2, 1), fv(3, 7)]),
             fv(4, 1), fm(5, [ff32(1, 4)]), fm(6, [F(1, 2, b"\x00\x01")]), ff32(7, 9999), ff32(7, 8888),
             fm(8, [ff32(1, 1), fs(2, 0), fv(3, 0)]), ff32(9, -1), fm(10, [ff32(1, 30000), fs(2, 1)]),
             F(11, 2, b"\x01"), fv(12, 1), fm(16, [fs(1, 1), fs(2, 2)]), ff32(18, 4444)]
    prof = fm(1, [fv(1, 5000), fv(4, level), fv(7, 0), fm(19, eq), fm(20, [fm(1, [ff32(1, 30000)])]),
                  fm(27, [fv(1, hid[0]), fv(2, hid[1])])])
    top = [fv(1, 3), fm(2, digest), fm(3, [fm(1, [fs(1, 1), ff32(2, -1)]), fm(2, [fs(1, ATTR_HERO_LEVEL), fs(2, level)]),
                                          fm(2, [fs(1, -3900), fs(2, 55)])]),
           fm(4, saved), fm(5, [ff32(1, 87700), fs(3, 1)]), fm(6, eq + inv), fv(8, 3),
           fm(10, [prof, fs(2, 2), F(3, 2, b"Diablo")]), fm(11, [fm(1, [F(5, 2, b"loadout")])])]
    return pb_ser(top)


def _write_fake_title(root: Path, layout: str, with_profile_registry=False, hero_count=3, hc_partition=True,
                      deprecated_hc=False):
    from xsave_bridge.util import sha256_bytes
    if root.exists():
        shutil.rmtree(root)
    heroes = [((0x300000000, 0x1A0 + k), nm, cls, lv) for k, (nm, cls, lv) in
              enumerate([("Krieg", "Barbarian", 61), ("Zed", "Wizard", 70), ("Bolt", "DemonHunter", 12)][:hero_count])]
    acc = d3_encode(_fake_account([h[0] for h in heroes], heroes[0][0], hc_partition, deprecated_hc))
    prof_plain = b"".join(fm(5, [fv(1, h[0][0]), fv(2, h[0][1])]).raw for h in heroes) if with_profile_registry else b"\x08\x01"
    files = {"account.dat": acc, "profile.dat": d3_encode(prof_plain), "prefs.dat": b"PREFS 1\n"}
    hero_files = {f"{h[0][1]:016X}.dat": d3_encode(_fake_hero(*h)) for h in heroes}
    blobs = []
    def add(container, atoms):
        atoms_rec = []
        for an, data in atoms.items():
            rel = Path("raw_atoms") / container.replace("/", "_") / an
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(data)
            rp = recon_path(root, container, an)
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_bytes(data)
            atoms_rec.append({"atom_name": an, "atom_id": "X,binary", "raw_relative_path": rel.as_posix(),
                              "size_bytes": len(data), "sha256": sha256_bytes(data)})
        blobs.append({"file_name": container, "display_name": None, "reported_size": 1, "client_file_time": None,
                      "etag": "e" + container, "atoms": atoms_rec})
    if layout == "shared":
        add("autosave", {**files, **hero_files})
    else:
        add("autosave", files)
        for an, data in hero_files.items():
            add("hero_" + an[:-4], {"data": data})
    root.mkdir(parents=True, exist_ok=True)
    (root / "export_manifest.json").write_text(json.dumps({"title_name": "Diablo III: Eternal Collection",
        "title_id": "1", "scid": "00000000-0000-0000-0000-000000000001", "pfn": "x", "xuid": "1", "blobs": blobs}))
    return heroes


def _argsd(**kw):
    a = parse_args([])
    a.update(kw)
    a["seed"] = 7
    return a


def run_selftest():
    import tempfile
    rnd = random.Random(1)
    for n in (0, 1, 7, 300, 5000):
        b = bytes(rnd.getrandbits(8) for _ in range(n))
        assert d3_decode(d3_encode(b)) == b and d3_decode(b) == _d3edit_decrypt(b)
    assert gbid_hash("Unique_Spear_001") == -1980403711 and CLASS_GBID["Barbarian"] == 1337532130
    assert CLASS_GBID["Necromancer"] == -1924295443
    assert zz_dec(zz_enc(-4016)) == -4016 and fs(5, 70).val == b"\x8c\x01"
    # free squares: never on top of / below an existing item, never across a tab edge
    fsq = free_squares([0, 9, 64], 140)
    assert 0 not in fsq and 2 not in fsq and 57 not in fsq and all(((s // 7) % 10) % 2 == 0 for s in fsq)
    tmp = Path(tempfile.mkdtemp(prefix="d3self_"))
    results = {}
    for layout in ("shared", "percontainer"):
        root = tmp / layout
        _write_fake_title(root, layout)
        manifest, rows = inventory(root)
        kinds = sorted((r["atom_name"], r["kind"]) for r in rows)
        assert sum(1 for r in rows if r["kind"] == "account") == 1 and sum(1 for r in rows if r["kind"] == "hero") == 3, kinds
        orig = {(r["container"], r["atom_name"]): r["data"] for r in rows}
        old_heroes = {read_hero(r["top"])["name"]: read_hero(r["top"]) for r in rows if r["kind"] == "hero"}
        old_acc = read_account(next(r for r in rows if r["kind"] == "account")["top"])
        manifest, changes = plan_and_stage(root, _argsd(add_necro=True))
        verify_changes(root, changes)
        keys = [c["key"] for c in changes]
        assert keys[-1][1] == "account.dat" and changes[0]["new_atom"], keys
        manifest, rows = inventory(root)
        assert not [r for r in rows if r["err"]]
        hs = {read_hero(r["top"])["name"]: (r, read_hero(r["top"])) for r in rows if r["kind"] == "hero"}
        assert set(hs) == {"Krieg", "Zed", "Bolt", "Glizzy"}, set(hs)
        for nm, oh in old_heroes.items():
            r, h = hs[nm]
            assert h["level"] == 70 and h["attrs"][ATTR_HERO_LEVEL] == 70
            assert [i["raw"] for i in h["items"]] == [i["raw"] for i in oh["items"]], nm      # gear byte-identical
            before = pb_parse(d3_decode(orig[(r["container"], r["atom_name"])]))
            after = r["top"]
            for f_old, f_new in zip(before, after):
                if f_old.num not in (2, 3):
                    assert f_old.raw == f_new.raw
        _, nh = hs["Glizzy"]
        assert nh["class"] == "Necromancer" and nh["level"] == 70 and nh["items"] == [] and nh["id"] == (0x300000000, 0x1A3)
        nrow = hs["Glizzy"][0]
        sd = get1(nrow["top"], 4).msg()
        assert not getall(sd, 10) and not getall(sd, 7) and not getall(sd, 18)
        if layout == "shared":
            assert (nrow["container"], nrow["atom_name"]) == ("autosave", "00000000000001A3.dat"), nrow["atom_name"]
        else:
            assert (nrow["container"], nrow["atom_name"]) == ("hero_00000000000001A3", "data"), nrow["container"]
        acc_row = next(r for r in rows if r["kind"] == "account")
        acc = read_account(acc_row["top"])
        p = {x["id"]: x for x in acc["partitions"]}
        po = {x["id"]: x for x in old_acc["partitions"]}
        for pid in (0, 1, 2):
            assert p[pid]["currencies"][0] == 2_000_000_000 and p[pid]["alt_level"] == 10000
            assert [i["raw"] for i in p[pid]["items"][:len(po[pid]["items"])]] == [i["raw"] for i in po[pid]["items"]]
        assert p[0]["currencies"][1] == 50 and p[0]["attrs"][-4077] == 90
        assert p[0]["attrs"][ATTR_PARAGON] == 10000 and p[2]["attrs"][ATTR_PARAGON] == 10000
        assert acc["digest"]["alt_levels"] == [10000, 10000, 10000], acc["digest"]["alt_levels"]
        assert acc["account_wide_currencies"][0] == 2_000_000_000
        plan = item_plan({"Barbarian", "Wizard", "DemonHunter", "Necromancer"})
        want = len(plan)
        assert len(p[0]["items"]) - 4 == want and p[0]["stash_size"] % 70 == 0 and p[0]["stash_size"] > 140, \
            (len(p[0]["items"]), want, p[0]["stash_size"])
        # partition 1 has no stash-size attribute: only its one tab (35 spots) -> main kits first, rest reported
        assert len(p[1]["items"]) == 35 and all(i["hardcore"] for i in p[1]["items"])
        assert [i["gbid"] for i in p[1]["items"]] == [x[2] for x in plan[:35]]
        assert all(x[4] == "main kit" for x in plan[:35])
        assert all(i["season"] == 30 for i in p[2]["items"]) and p[2]["stash_size"] > 70
        new_items = p[0]["items"][4:]
        assert all(i["flags"] == FLAGS["primal"] and i["quality"] == 9 and i["item_slot"] == 544
                   and i["hireling_class"] == 0 for i in new_items)
        for it, x in zip(new_items, plan):     # every item carries exactly its planned OP affix list
            assert it["gbid"] == x[2] and it["affixes"] == x[3] and 5 <= len(x[3]) <= MAX_AFFIXES_OP, x[1]
            assert sum(1 for a in x[3] if a in SOCKET_IDS) <= 1
        groups = {x[4] for x in plan}
        assert "main kit" in groups and "Bones of Rathma" in groups and "Vyr's Amazing Arcana" in groups
        for pid in (0, 1, 2):
            occ = set()
            for i in p[pid]["items"][:len(po[pid]["items"])]:
                occ |= {i["square_index"], i["square_index"] + 7}
            for i in p[pid]["items"][len(po[pid]["items"]):]:
                fp = {i["square_index"], i["square_index"] + 7}
                assert not fp & occ and ((i["square_index"] // 7) % 10) % 2 == 0, (pid, i["square_index"])
                occ |= fp
        top_old = pb_parse(d3_decode(orig[(acc_row["container"], acc_row["atom_name"])]))
        for f_old in top_old:
            if f_old.num not in (2, 20, 26):
                assert any(f_old.raw == f.raw for f in acc_row["top"]), f_old.num
        results[layout] = {"changes": [f"{a}/{b}" for a, b in keys], "stash_items_added": want,
                           "stash_squares_p0": p[0]["stash_size"]}
        try:   # optional independent check with the protobuf library + D3Edit's decompiled .proto (sandbox only)
            from d3_pbcheck import check
            check(acc_row["plain"], [r["plain"] for r, _ in hs.values()])
            results[layout]["protobuf_schema_check"] = "ok"
        except ImportError:
            pass
        # idempotent second run: nothing new except items
        m2, ch2 = plan_and_stage(root, _argsd(add_necro=True, no_items=True))
        assert ch2 == [], ch2
    # --add-hero barbarian --hardcore (with --add-necro): both ADDED as new heroes, Hardcore partition created
    full = item_plan(set(CLASS_NAMES))
    for layout in ("shared", "percontainer"):
        root = tmp / ("hc_" + layout)
        _write_fake_title(root, layout, hc_partition=False)
        m0, rows0 = inventory(root)
        before = {read_hero(r["top"])["id"]: (r["container"], r["atom_name"]) for r in rows0 if r["kind"] == "hero"}
        old_raw = {read_hero(r["top"])["id"]: r["top"] for r in rows0 if r["kind"] == "hero"}
        old_acc_top = next(r for r in rows0 if r["kind"] == "account")["top"]
        manifest, changes = plan_and_stage(root, _argsd(add_necro=True, add_hero="Barbarian", hardcore=True,
                                                        classes="all"))
        verify_changes(root, changes)
        assert sum(1 for c in changes if c["new_atom"]) == 2 and changes[-1]["key"][1] == "account.dat"
        m1, rows1 = inventory(root)
        hs = {read_hero(r["top"])["name"]: (r, read_hero(r["top"])) for r in rows1 if r["kind"] == "hero"}
        assert set(hs) == {"Krieg", "Zed", "Bolt", "Glizzy", "GlizzyHC"}, set(hs)
        after = {h["id"]: (r["container"], r["atom_name"]) for r, h in hs.values()}
        assert set(after) == set(before) | {(0x300000000, 0x1A3), (0x300000000, 0x1A4)}
        assert all(after[i] == w for i, w in before.items())          # existing heroes: same ids, same files
        for i, t in old_raw.items():                                   # ... and only the level changed
            nt = next(r["top"] for r, h in hs.values() if h["id"] == i)
            diff_fields(t, nt, {2: {5: True}, 3: {2: True}})
        r, hc = hs["GlizzyHC"]
        assert hc["class"] == "Barbarian" and hc["level"] == 70 and hc["items"] == [] and hc["id"] == (0x300000000, 0x1A4)
        assert hc["hardcore"] is True and hc["player_flags"] & PF_HARDCORE and not hc["player_flags"] & PF_FALLEN
        assert not hc["season_created"] and hc["attrs"][ATTR_HERO_LEVEL] == 70
        sd = get1(r["top"], 4).msg()
        assert not getall(sd, 10) and not getall(sd, 7) and not getall(sd, 18)
        _, nc = hs["Glizzy"]
        assert nc["class"] == "Necromancer" and not is_hc(nc) and nc["id"] == (0x300000000, 0x1A3)
        if layout == "shared":
            assert (r["container"], r["atom_name"]) == ("autosave", "00000000000001A4.dat")
        else:
            assert (r["container"], r["atom_name"]) == ("hero_00000000000001A4", "data")
        acc_row = next(x for x in rows1 if x["kind"] == "account")
        acc = read_account(acc_row["top"])
        p = {x["id"]: x for x in acc["partitions"]}
        assert sorted(p) == [0, 1, 2] and [x["id"] for x in acc["partitions"]] == [0, 1, 2]
        p1 = p[1]
        assert p1["currencies"][0] == 2_000_000_000 and p1["alt_level"] == 10000 and p1["attrs"][ATTR_PARAGON] == 10000
        assert acc["digest"]["alt_levels"] == [10000, 10000, 10000]
        assert [i["gbid"] for i in p1["items"]] == [x[2] for x in full]                  # all 7 classes, all sets
        assert all(i["hardcore"] and i["item_slot"] == STASH_SLOT and i["hireling_class"] == 0 and i["season"] == 0
                   and i["flags"] == FLAGS["primal"] and i["affixes"] == x[3] for i, x in zip(p1["items"], full))
        assert p1["stash_size"] % 70 == 0 and p1["stash_size"] <= 910
        assert {x[0] for x in full} == set(CLASS_NAMES)
        old_parts = {get1(f.msg(), 1).i(): f.msg() for f in getall(old_acc_top, 20)}
        new_parts = {get1(f.msg(), 1).i(): f.msg() for f in getall(acc_row["top"], 20)}
        for pid, op in old_parts.items():                                              # old partitions: allowed fields only
            diff_fields(op, new_parts[pid], {2: {2: True}, 3: {1: "append"}, 8: True, 9: {1: {2: True}}})
        for f_old in old_acc_top:
            if f_old.num not in (2, 20, 26):
                assert any(f_old.raw == f.raw for f in acc_row["top"]), f_old.num
        try:
            from d3_pbcheck import check
            check(acc_row["plain"], [x["plain"] for x, _ in hs.values()])
            results["hc_" + layout] = "protobuf_schema_check ok"
        except ImportError:
            results["hc_" + layout] = "ok"
        m2, ch2 = plan_and_stage(root, _argsd(add_necro=True, add_hero="Barbarian", hardcore=True, no_items=True))
        assert ch2 == [], ch2                          # second run: no second GlizzyHC, nothing else
    # a softcore hero of the same class does not count; an existing hardcore Barbarian does (tested above: Krieg SC)
    # unsafe: no Hardcore partition AND the old pre-partition hardcore fields -> stop, nothing written
    root = tmp / "hc_unsafe"
    _write_fake_title(root, "shared", hc_partition=False, deprecated_hc=True)
    try:
        plan_and_stage(root, _argsd(add_hero="Barbarian", hardcore=True))
        raise AssertionError("unsafe Hardcore partition creation should have been refused")
    except Abort as e:
        assert "Hardcore partition looks unsafe" in str(e), e
    # existing Hardcore partition: used as is (partition count unchanged)
    root = tmp / "hc_exists"
    _write_fake_title(root, "shared")
    plan_and_stage(root, _argsd(add_hero="wizard", hardcore=True))
    m, rows = inventory(root)
    acc = read_account(next(x for x in rows if x["kind"] == "account")["top"])
    assert [x["id"] for x in acc["partitions"]] == [0, 1, 2] and acc["partitions"][1]["currencies"][0] == 2_000_000_000
    assert sum(1 for x in rows if x["kind"] == "hero" and read_hero(x["top"])["class"] == "Wizard") == 2
    # hero-set check itself: a missing, moved or reused hero is refused
    hb = {(1, 1): ("c", "a1"), (1, 2): ("c", "a2")}
    for bad, new_ids in (([((1, 1), ("c", "a1"))], []),
                         ([((1, 1), ("c", "a1")), ((1, 2), ("c", "aX"))], []),
                         ([((1, 1), ("c", "a1")), ((1, 2), ("c", "a2")), ((1, 3), ("c", "a2"))], [(1, 3)]),
                         ([((1, 1), ("c", "a1")), ((1, 2), ("c", "a2"))], [(1, 2)])):
        try:
            check_hero_set(hb, bad, new_ids)
            raise AssertionError(f"hero set check missed {bad}")
        except Abort:
            pass
    check_hero_set(hb, [((1, 1), ("c", "a1")), ((1, 2), ("c", "a2")), ((1, 3), ("c", "a3"))], [(1, 3)])
    assert parse_args(["--add-hero", "berserker", "--hardcore"])["add_hero"] == "Barbarian"
    assert parse_args(["--add-hero", "necromancer", "--hardcore"])["hero_name"] == "GlizzyHC"
    for bad in (["--add-hero", "paladin", "--hardcore"], ["--add-hero", "monk"], ["--hardcore"]):
        try:
            parse_args(bad)
            raise AssertionError(f"bad args accepted {bad}")
        except SystemExit:
            pass
    # --stats none keeps the old behaviour: affixes copied from the user's own copy of the same item
    root = tmp / "donor"
    _write_fake_title(root, "shared")
    plan_and_stage(root, _argsd(stats="none", extra_sets=0))
    m, rows = inventory(root)
    acc = read_account(next(r for r in rows if r["kind"] == "account")["top"])
    conv = [i for i in acc["partitions"][0]["items"][4:] if i["gbid"] == 417069418]
    assert conv and all(i["affixes"] == [-2139340843, 5] for i in conv)
    # every class gets a main kit + 3 extra sets, every piece has a slot and a valid OP affix list
    full_plan = item_plan(set(CLASS_NAMES))
    assert {x[0] for x in full_plan} == set(CLASS_NAMES)
    assert all(sum(1 for y in full_plan if y[0] == c and y[4] != "main kit") >= 18 for c in CLASS_NAMES)
    assert [x[4] for x in full_plan[:sum(len(v) for v in KITS.values())]] == ["main kit"] * sum(len(v) for v in KITS.values())
    # safety: a profile listing every hero id -> hero creation refused
    root = tmp / "registry"
    _write_fake_title(root, "shared", with_profile_registry=True)
    try:
        plan_and_stage(root, _argsd(add_necro=True))
        raise AssertionError("necro creation should have been refused")
    except Abort as e:
        assert "unsafe" in str(e)
    # safety: stash item with unexpected slot aborts
    root = tmp / "oddslot"
    _write_fake_title(root, "shared")
    m, rows = inventory(root)
    ar = next(r for r in rows if r["kind"] == "account")
    t = ar["top"]
    p0 = getall(t, 20)[0]
    pf = p0.msg()
    il = get1(pf, 3)
    pf = replace_field(pf, il, fm(3, il.msg() + [_fake_item(272, 30, 1, 99)]))
    t = replace_field(t, p0, fm(20, pf))
    write_atom(root, ar["blob"], ar["atom"], d3_encode(pb_ser(t)))
    try:
        plan_and_stage(root, _argsd())
        raise AssertionError("odd stash slot should abort")
    except Abort:
        pass
    # byte check catches an out-of-scope change
    try:
        a = [fv(1, 1), fv(2, 2)]
        diff_fields(a, [fv(1, 1), fv(2, 3)], {1: True})
        raise AssertionError("diff_fields missed a change")
    except Abort:
        pass
    shutil.rmtree(tmp, ignore_errors=True)
    log("selftest OK:", json.dumps(results))


# ==============================================================================================
# Main
# ==============================================================================================
def arg(argv, flag, default=None):
    return argv[argv.index(flag) + 1] if flag in argv else default


def parse_args(argv):
    a = {
        "list": "--list" in argv, "dry": "--dry" in argv, "local": arg(argv, "--local"),
        "gold": None if "--no-gold" in argv else int(arg(argv, "--gold", "2000000000")),
        "paragon": None if "--no-paragon" in argv else int(arg(argv, "--paragon", "10000")),
        "level": None if "--no-levels" in argv else int(arg(argv, "--level", "70")),
        "partitions": pick_partitions(arg(argv, "--partitions")),
        "classes": arg(argv, "--classes", "present"), "quality": arg(argv, "--quality", "primal"),
        "no_items": "--no-items" in argv,
        "max_mats": int(arg(argv, "--max-mats")) if "--max-mats" in argv else None,
        "unlock_stash": "--no-unlock-stash" not in argv,
        "add_necro": "--add-necro" in argv, "necro_name": arg(argv, "--necro-name", "Glizzy"),
        "necro_template": arg(argv, "--necro-template"), "necro_female": "--necro-female" in argv,
        "necro_male": "--necro-male" in argv,
        "add_hero": arg(argv, "--add-hero"), "hardcore": "--hardcore" in argv,
        "hero_name": arg(argv, "--hero-name", "GlizzyHC"), "hero_template": arg(argv, "--hero-template"),
        "title_id": arg(argv, "--title-id"), "force": "--force" in argv,
        "seed": int(arg(argv, "--seed")) if "--seed" in argv else None,
        "stats": arg(argv, "--stats", "op"), "extra_sets": int(arg(argv, "--extra-sets", "3")),
    }
    if a["gold"] is not None and not (0 <= a["gold"] <= 2_147_483_647):
        raise SystemExit("--gold must be 0..2147483647")
    if a["paragon"] is not None and not (0 <= a["paragon"] <= 100000):
        raise SystemExit("--paragon must be 0..100000")
    if a["level"] is not None and not (1 <= a["level"] <= 70):
        raise SystemExit("--level must be 1..70")
    if a["max_mats"] is not None and not (0 <= a["max_mats"] <= 2_000_000_000):
        raise SystemExit("--max-mats must be 0..2000000000")
    if a["quality"] not in FLAGS:
        raise SystemExit("--quality must be primal, ancient or legendary")
    if a["stats"] not in ("op", "max", "none"):
        raise SystemExit("--stats must be op, max or none")
    if not (0 <= a["extra_sets"] <= 3):
        raise SystemExit("--extra-sets must be 0..3")
    if a["classes"] not in ("all", "present"):
        raise SystemExit("--classes must be all or present")
    if not re.fullmatch(r"[A-Za-z]{2,12}", a["necro_name"] or ""):
        raise SystemExit("--necro-name: 2-12 letters")
    if a["add_hero"] is not None:
        key = a["add_hero"].strip().lower().replace("_", "").replace("-", "").replace(" ", "")
        cls = HERO_CLASS_ARGS.get(key)
        if cls is None:
            raise SystemExit("--add-hero CLASS: one of " + ", ".join(sorted(k for k in HERO_CLASS_ARGS if k != "berserker")))
        a["add_hero"] = cls
        if not a["hardcore"]:
            raise SystemExit("--add-hero needs --hardcore (for a softcore Necromancer use --add-necro)")
        if not re.fullmatch(r"[A-Za-z]{2,12}", a["hero_name"] or ""):
            raise SystemExit("--hero-name: 2-12 letters")
    elif a["hardcore"]:
        raise SystemExit("--hardcore only goes with --add-hero CLASS")
    return a


def main(argv):
    if "--selftest" in argv:
        run_selftest()
        return
    args = parse_args(argv)
    session = None
    if args["local"]:
        root = Path(args["local"]).resolve(strict=True)
        args["dry"] = True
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
            if args["title_id"]:
                cands = [t for t in titles if str(t.get("title_id")).lstrip("0") == args["title_id"].lstrip("0")]
            else:
                cands = [t for t in titles if "diablo iii" in str(t.get("name") or "").casefold()
                         or "diablo 3" in str(t.get("name") or "").casefold()]
            for t in cands:
                log("candidate title:", t.get("name"), t.get("title_id"), t.get("scid"), t.get("pfn"))
            cands = [t for t in cands if t.get("scid") and t.get("pfn")]
            if len(cands) != 1:
                raise SystemExit("Could not pick exactly one Diablo III title with cloud saves; "
                                 "re-run with --title-id <id> from the candidates above.")
            title = cands[0]
            root = download_title(session, title_id=str(title["title_id"]), title_name=title["name"],
                                  scid=title["scid"], pfn=title["pfn"], client=http, progress=lambda m, d=None: None)
        log("downloaded to", root)
        backup = Path.home() / "Desktop" / ("d3_backup_" + time.strftime("%Y%m%d_%H%M%S"))
        shutil.copytree(root, backup)
        log("BACKUP saved to", backup)

    manifest, rows = inventory(root)
    print_inventory(manifest, rows)
    if args["list"]:
        log("--list: done, nothing changed")
        return
    manifest, changes = plan_and_stage(root, args)
    if not changes:
        log("nothing to change")
        return
    verify_changes(root, changes)
    log("upload order:", [f"{c['key'][0]}/{c['key'][1]}" for c in changes])
    if args["dry"]:
        log("DRY RUN: staged locally in", root, "- nothing uploaded")
        return
    result = upload(session, root, changes)
    log("RESULT:", json.dumps(result, default=str)[:1500])
    log("DONE uploaded =", result.get("uploaded"))
    try:
        from xsave_bridge.broker.manager import close_broker
        close_broker()
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    main(sys.argv[1:])
