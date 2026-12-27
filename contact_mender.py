#!/usr/bin/env python3
"""Normalize US phone numbers and two-way sync iCloud and Google in macOS Contacts.

By default this only previews: it prints the changes it would make and a summary.
Contacts are changed only with --apply.

The planning logic (top half) is plain Python and is covered by test_contact_mender.py.
Only AppleStore (bottom half) touches the Contacts framework.
"""
import argparse
import base64
import fcntl
import json
import logging
import logging.handlers
import os
import platform
import re
import sys
import threading
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

import phonenumbers

HOME = Path.home()
STATE_PATH = HOME / ".contact_mender_state.json"
# Written once a person has checked a contact that the Contacts app fixed, note included. From
# then on it is used without asking first.
CONTACTS_APP_PATH = HOME / ".contact_mender_contacts_app"
CONFIG_PATH = HOME / ".contact_mender_config.json"
BACKUP_DIR = HOME / ".contact_mender_backups"
LOG_PATH = HOME / "Library/Logs/contact-mender.log"
KEEP_BACKUPS = 30
DEFAULT_MAX_DELETES = 10
SETTLE_SECONDS = 3600  # time allowed for a server to send back its version of our write

log = logging.getLogger("contact-mender")


class SyncError(Exception):
    """A condition that must stop the run before anything is written."""


# --------------------------------------------------------------- phone numbers

# Spaces, brackets, dots, slashes, dashes, plus the invisible direction marks
# that iOS adds to pasted numbers.
_FORMATTING = re.compile(
    r"[\s().\-/\u00a0\u2010-\u2015\u2212\u200b-\u200f\u202a-\u202f\u2060-\u2069\ufeff]"
)
# Area code and exchange both start 2-9 in North America. This also rules out
# 10-digit foreign numbers with a leading 0, such as French 06 12 34 56 78.
_NANP = re.compile(r"[2-9]\d{2}[2-9]\d{6}", re.ASCII)
_SPANISH = re.compile(r"[6-9]\d{8}", re.ASCII)


def normalize_phone(raw, eleven=False):
    """Return +1XXXXXXXXXX for a bare US number; otherwise return raw as it was.

    Extensions, pauses and short codes contain other characters or lengths, so
    they never match and are left alone.
    """
    digits = _FORMATTING.sub("", raw)
    if _NANP.fullmatch(digits):
        return "+1" + digits
    if eleven and digits.startswith("1") and _NANP.fullmatch(digits[1:]):
        return "+" + digits
    return raw


# A US number followed by an extension or a note: "x307", "Ext. 709", "xFAX",
# "(Home)", or a space and a few digits. Digits that run straight on do not count,
# because they may be a foreign number. Comma pauses (",,123#") are dial codes, not
# extensions, so they are left alone too.
_US_TAIL = re.compile(
    r"(?:\+?1[\s.\-]*)?\(?([2-9][0-9]{2})\)?[\s.\-/]*([2-9][0-9]{2})[\s.\-]*([0-9]{4})"
    r"(?P<tail>\s*,?\s*(?:extension|extn|ext|x|\#)[.:]?\s*\w*|\s*\(?[a-z][a-z .]*\)?|\s+[0-9]{1,5})?",
    re.I)


def foreign_number(raw):
    """Return +<digits> if raw is a foreign number that only lacks its '+', else None.

    Google's phone library decides what is valid. Some US numbers with a squashed
    extension also look valid: 61755501001 could be 617-555-0100 x1 or an Australian
    landline. So if the first 10 digits could be a US number, only a mobile counts.
    """
    digits = _FORMATTING.sub("", raw)
    if not re.fullmatch(r"[2-9][0-9]{10,14}", digits):
        return None
    try:
        number = phonenumbers.parse("+" + digits)
    except phonenumbers.NumberParseException:
        return None
    mobile = phonenumbers.number_type(number) == phonenumbers.PhoneNumberType.MOBILE
    if phonenumbers.is_valid_number(number) and (mobile or not _NANP.match(digits)):
        return "+" + digits
    return None


def _parse_international(raw):
    """Parse a number that has its country code: +, 00, or 011 as dialed from the US.

    Returns None for anything else, including dial codes with pauses and numbers
    spelled with letters, which would lose their meaning as plain digits.
    """
    text = re.sub(r"^(?:00|011)(?=[1-9])", "+", _FORMATTING.sub("", raw))
    if not text.startswith("+") or re.search(r"[,;*]", text):
        return None
    try:
        number = phonenumbers.parse(text)
    except phonenumbers.NumberParseException:
        return None
    return number if text[1:].isdecimal() or number.extension else None


def standard_number(raw):
    """Return the E.164 form of a valid international number, else None."""
    number = _parse_international(raw)
    if number is None or not phonenumbers.is_valid_number(number):
        return None
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def is_invalid(raw):
    """True for a plain international number that Google's phone library rejects."""
    text = _FORMATTING.sub("", raw)
    return bool(re.fullmatch(r"\+[0-9]+", text)) and standard_number(raw) is None


def _us_match(text):
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    text = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]", "", text)
    return _US_TAIL.fullmatch(text.strip())


def clean_phone(raw, eleven=False, squashed=None):
    """Return the number(s) a phone field should hold; [raw] if it needs no change.

    squashed maps digits such as 6175550100307 to the right number(s). See
    find_squashed.
    """
    fixed = normalize_phone(raw, eleven)
    if fixed != raw:
        return [fixed]
    parts = [_us_match(p) for p in re.split(r"[;,/&]", raw)]
    if len(parts) > 1 and all(parts):  # two whole numbers in one field
        return ["+1" + "".join(m.group(1, 2, 3)) for m in parts]
    m = _us_match(raw)
    if m and m.group("tail"):
        return ["+1" + "".join(m.group(1, 2, 3))]
    known = (squashed or {}).get(_FORMATTING.sub("", raw))
    return known or [standard_number(raw) or foreign_number(raw) or raw]


def find_squashed(contacts):
    """Learn how extensions look once a server has removed the 'x'.

    Google turns "617-555-0100 x307" into 6175550100307, which on its own could be a
    foreign number. It is only repaired if the readable version exists somewhere.
    """
    out = {}
    for c in contacts:
        for i in c.phones:
            values, digits = clean_phone(i.value), re.sub(r"\D", "", i.value)
            if values != [i.value] and len(digits) > 10 and values != ["+" + digits]:
                out[digits] = values
    return out


def phone_key(raw):
    """Key for comparing numbers only. It is never written to a contact."""
    s = normalize_phone(_FORMATTING.sub("", raw), eleven=True)
    if re.match(r"(?:00|011)[1-9]", s):
        return "+" + s[2 if s.startswith("00") else 3:]
    if _SPANISH.fullmatch(s):
        return "+34" + s
    return s.lower()


def lacks_country_code(raw):
    """True for a full-length number with no '+', '00' or leading US 1."""
    digits = _FORMATTING.sub("", raw)
    return (len(re.sub(r"\D", "", digits)) >= 7 and not digits.startswith(("+", "00", "011"))
            and normalize_phone(raw, eleven=True) == raw)


def email_key(raw):
    return raw.strip().lower()


# --------------------------------------------------------------- data model

SCALARS = ("nickname", "organization", "job_title", "department")


@dataclass(frozen=True)
class Item:
    value: str
    label: str = ""
    uid: str = ""  # CNLabeledValue identifier; empty for a new item


@dataclass
class Contact:
    id: str = ""
    # (prefix, given, middle, family, suffix). Synced as one unit, because the
    # two accounts may split the same name differently.
    name: tuple = ("", "", "", "", "")
    nickname: str = ""
    organization: str = ""
    job_title: str = ""
    department: str = ""
    phones: list = field(default_factory=list)
    emails: list = field(default_factory=list)
    # Other details, such as addresses and photo: {property: (comparison key, ...)}.
    # Only loaded for a one-way copy, which fills in what the main account lacks.
    extras: dict = field(default_factory=dict)

    @property
    def full_name(self):
        return " ".join(p.strip() for p in self.name if p.strip())

    @property
    def display(self):
        first = self.phones or self.emails
        return (self.full_name or self.organization or self.nickname
                or (first[0].value if first else "(no name)"))

    @property
    def reachable(self):
        """Without a phone or email, a contact is not worth syncing."""
        return bool(self.phones or self.emails)

    @property
    def phone_keys(self):
        return {phone_key(i.value) for i in self.phones}

    @property
    def email_keys(self):
        return {email_key(i.value) for i in self.emails}

    def snapshot(self):
        snap = {s: getattr(self, s) for s in SCALARS}
        snap["name"] = list(self.name)
        snap["phones"] = sorted(self.phone_keys)
        snap["emails"] = sorted(self.email_keys)
        return snap


EMPTY = Contact().snapshot()


def fold(text):
    text = unicodedata.normalize("NFKD", text)
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).casefold().split())


def match_name(c):
    return fold(c.full_name or c.organization)


def name_words(text):
    """Words of a name without punctuation, so 'Smith, Bob' equals 'Bob Smith'."""
    return set(re.findall(r"\w+", fold(text)))


def names_compatible(a, b):
    """True if the names could be one person: equal, one blank, or 'Bob' / 'Bob Smith'."""
    x, y = name_words(match_name(a)), name_words(match_name(b))
    return x <= y or y <= x


# --------------------------------------------------------------- matching

def match(left, right):
    """Pair contacts one to one. Returns (pairs, number of likely duplicates left separate).

    A shared phone or email only counts if the names are compatible. Otherwise a
    couple sharing a landline would be merged into one person.
    """
    pairs, separate = [], 0
    by_key, by_name = {}, {}
    for r in right:
        for k in [("p", k) for k in r.phone_keys] + [("e", k) for k in r.email_keys]:
            by_key.setdefault(k, []).append(r)
        if match_name(r):
            by_name.setdefault(match_name(r), []).append(r)

    candidates, clashes = [], []
    for l in left:
        keys = [("p", k) for k in l.phone_keys] + [("e", k) for k in l.email_keys]
        shared = Counter()
        found = {}
        for k in keys:
            for r in by_key.get(k, []):
                shared[r.id] += 1
                found[r.id] = r
        for rid, n in shared.items():
            r = found[rid]
            if names_compatible(l, r):
                candidates.append((match_name(l) == match_name(r), n, l, r))
            else:
                clashes.append((l, r))
    candidates.sort(key=lambda c: (not c[0], -c[1], c[2].id, c[3].id))

    used_l, used_r = set(), set()

    def take(l, r):
        if l.id not in used_l and r.id not in used_r:
            used_l.add(l.id)
            used_r.add(r.id)
            pairs.append((l, r))

    for _, _, l, r in candidates:
        take(l, r)

    # Exact name alone is only trusted if it is unique in both accounts and has at
    # least two words: two cards called "Kevin" may well be different people.
    left_names = Counter(match_name(l) for l in left)
    for l in left:
        n = match_name(l)
        if n and left_names[n] == 1 and len(by_name.get(n, [])) == 1:
            r = by_name[n][0]
            if len(name_words(n)) > 1:
                take(l, r)
            elif (l.id not in used_l and r.id not in used_r
                  and l.reachable and r.reachable):
                separate += 1

    separate += sum(l.id not in used_l and r.id not in used_r for l, r in clashes)
    return pairs, separate


# --------------------------------------------------------------- merging

def _merge_scalar(a, b, base_a, base_b, settle_a, settle_b, prefer):
    """Three-way merge of one value. Returns (new_a, new_b, conflict)."""
    if a == b:
        return a, b, False
    blank = lambda v: not any(v)
    a_changed, b_changed = a != base_a, b != base_b
    if a_changed and b_changed:
        if blank(a) or blank(b):
            win = b if blank(a) else a
            return win, win, False
        win = prefer(a, b)
        return win, win, True
    if a_changed and not (settle_a and blank(a)):
        return a, a, False
    if b_changed and not (settle_b and blank(b)):
        return b, b, False
    return a, b, False  # a known, accepted difference


def _merge_items(a, b, base_a, base_b, settle_a, settle_b, key, same=lambda v: set()):
    """Three-way merge of phones or emails, compared by key. Labels are not compared.

    same(value) gives the keys the value would have once standardized. An item is not
    added to a card that already has it written another way.
    """
    keys_a, keys_b = {key(i.value) for i in a}, {key(i.value) for i in b}
    drop_a = {k for k in keys_a - keys_b if k in base_a and k in base_b and not settle_b}
    drop_b = {k for k in keys_b - keys_a if k in base_b and k in base_a and not settle_a}

    def additions(src, have, base_src, target):
        out, seen = [], set()
        there = set().union(*(same(i.value) for i in target))
        for i in src:
            k = key(i.value)
            if same(i.value) and same(i.value) <= there:
                continue
            if k not in have and k not in base_src and k not in seen:
                seen.add(k)
                out.append(replace(i, uid=""))
        return out

    new_a = [i for i in a if key(i.value) not in drop_a] + additions(b, keys_a, base_b, a)
    new_b = [i for i in b if key(i.value) not in drop_b] + additions(a, keys_b, base_a, b)
    return new_a, new_b


def merge(a, b, base_a=None, base_b=None, settle_a=False, settle_b=False, winner="icloud",
          same_phone=lambda v: set()):
    """Merge a pair (a = iCloud, b = Google). Returns (new_a, new_b, conflicts).

    Each side has its own base: how it looked after the last sync. 'settle' means
    we wrote to that side last time. If a value we wrote is now missing there, the
    server dropped it, so it must not be read as the user deleting it.
    'winner' is the account whose value is kept when both sides differ.
    """
    base_a, base_b = base_a or EMPTY, base_b or EMPTY
    new_a, new_b, conflicts = replace(a), replace(b), []

    joined = lambda v: " ".join(p for p in v if p)

    def fuller(x, y):
        if winner == "google":
            x, y = y, x  # x is the preferred side, and wins ties
        if name_words(joined(x)) == name_words(joined(y)):  # "Smith, Bob" / "Bob Smith"
            return y if "," in joined(x) and "," not in joined(y) else x
        return y if len(joined(y)) > len(joined(x)) else x

    for f in ("name",) + SCALARS:
        va, vb = getattr(a, f), getattr(b, f)
        ba, bb = base_a[f], base_b[f]
        if f == "name":
            ba, bb = tuple(ba), tuple(bb)
            if joined(va).split() == joined(vb).split():
                continue  # same name, only split into first and last differently
        # The chosen account wins real conflicts; for names, the fuller one does.
        prefer = fuller if f == "name" else (
            lambda x, y: y if winner == "google" else x)
        ra, rb, clash = _merge_scalar(va, vb, ba, bb, settle_a, settle_b, prefer)
        setattr(new_a, f, ra)
        setattr(new_b, f, rb)
        if clash:
            show = lambda v: " ".join(p for p in v if p) if f == "name" else v
            conflicts.append(f'{f}: iCloud "{show(va)}" / Google "{show(vb)}" -> "{show(ra)}"')

    for f, key, same in (("phones", phone_key, same_phone),
                         ("emails", email_key, lambda v: set())):
        ra, rb = _merge_items(getattr(a, f), getattr(b, f), base_a[f], base_b[f],
                              settle_a, settle_b, key, same)
        setattr(new_a, f, ra)
        setattr(new_b, f, rb)
    return new_a, new_b, conflicts


# --------------------------------------------------------------- planning

SIDES = ("icloud", "google")
LABEL = {"icloud": "iCloud", "google": "Google"}
TWO_WAY = "two-way"
DIRECTIONS = (TWO_WAY, "to-google", "to-icloud")
STANDARDIZE = "standardize"  # not a sync: only rewrites phone numbers, in both accounts
EXTRA_NAMES = {
    "postalAddresses": "address", "urlAddresses": "link", "dates": "date",
    "contactRelations": "related person", "socialProfiles": "social profile",
    "instantMessageAddresses": "chat account", "birthday": "birthday",
    "nonGregorianBirthday": "other birthday", "imageData": "photo",
    "previousFamilyName": "previous family name", "phoneticGivenName": "phonetic first name",
    "phoneticMiddleName": "phonetic middle name", "phoneticFamilyName": "phonetic last name",
    "phoneticOrganizationName": "phonetic company name"}
MULTI_EXTRAS = ("postalAddresses", "urlAddresses", "dates", "contactRelations",
                "socialProfiles", "instantMessageAddresses")


@dataclass
class PairPlan:
    """What to do for one person. old[side] is None if the card must be created."""
    old: dict
    new: dict
    entry: dict = None      # existing state entry, if any
    delete: str = None      # side to delete from
    skip: bool = False      # left out by the user; retried on the next run
    saved: list = field(default_factory=list)  # sides that were written

    @property
    def display(self):
        return (self.new["icloud"] or self.new["google"]).display

    def writes(self, side):
        return self.delete is None and not self.skip and self.old[side] != self.new[side]


@dataclass
class Plan:
    pairs: list
    warnings: list
    skipped_eleven: int = 0
    disagreements: int = 0  # fields decided by the preferred account
    separate: int = 0  # likely duplicates; reported as a count, never merged
    no_code: list = field(default_factory=list)  # (name, number) left without a country code
    invalid: list = field(default_factory=list)  # (name, number) the phone library rejects
    ignored: list = field(default_factory=list)  # (side, card) without a phone or email

    @property
    def deletes(self):
        return [p for p in self.pairs if p.delete and not p.skip]

    @property
    def has_changes(self):
        return bool(self.deletes) or any(p.writes("icloud") or p.writes("google") for p in self.pairs)


def _normalized(c, eleven, squashed=None):
    """Fix the phone numbers. A repaired number already on the card is not repeated."""
    cleaned = [(i, clean_phone(i.value, eleven, squashed)) for i in c.phones]
    # Only the way it is written changes, so it cannot repeat another number by mistake.
    simple = lambda i, values: [phone_key(v) for v in values] == [phone_key(i.value)]
    seen = {phone_key(v[0]) for i, v in cleaned if simple(i, v)}
    phones = []
    for i, values in cleaned:
        if simple(i, values):
            phones.append(replace(i, value=values[0]))
            continue
        uid = i.uid
        for v in values:
            if phone_key(v) not in seen:
                seen.add(phone_key(v))
                phones.append(replace(i, value=v, uid=uid))
                uid = ""  # any second number becomes a new entry
    return replace(c, phones=phones)


def _unsquash(card, known):
    """Repair squashed numbers on a card, given the numbers this person is known to have.

    find_squashed needs the readable version, which is gone after the first run. A one-way
    copy leaves the source alone, so its squashed numbers turn up again every time.
    Returns (card, the values that were repaired).
    """
    phones, repaired, seen = [], set(), {phone_key(i.value) for i in card.phones}
    for i in card.phones:
        digits = _FORMATTING.sub("", i.value)
        first, rest = "+1" + digits[:10], digits[10:]
        if (digits.isdecimal() and rest and first in known
                and (len(rest) < 7 or "+1" + rest in known)):
            repaired.add(i.value)
            if first not in seen:
                seen.add(first)
                phones.append(replace(i, value=first))
        else:
            phones.append(i)
    return replace(card, phones=phones), repaired


def _add_missing_extras(target, source):
    """Extras for target, plus those that only source has. Nothing is replaced."""
    out = dict(target.extras)
    for prop, keys in source.extras.items():
        have = out.get(prop, ())
        if prop in MULTI_EXTRAS:
            out[prop] = have + tuple(k for k in keys if k not in have)
        elif not have:
            out[prop] = keys
    return out


def build_plan(icloud, google, state, eleven=False, winner="icloud", direction=TWO_WAY):
    """Work out every change.

    A sync copies phone numbers as they are written. STANDARDIZE is a separate task: it
    rewrites the numbers in both accounts and changes nothing else.

    One-way ("to-google" or "to-icloud") only ever writes to the target. It adds and
    fills in, never deletes, and neither reads nor needs the sync state.
    """
    standardize = direction == STANDARDIZE
    target = direction.removeprefix("to-") if direction.startswith("to-") else None
    entries = [] if target or standardize else state.get("pairs", [])
    raw = {"icloud": {c.id: c for c in icloud}, "google": {c.id: c for c in google}}
    for side in SIDES:
        if entries and not raw[side]:
            raise SyncError(f"{LABEL[side]} returned no contacts, but earlier runs saw some. "
                            "The account may be signed out or still loading. Nothing was changed.")
    squashed = find_squashed([*icloud, *google])
    fixed = {s: {i: _normalized(c, eleven, squashed) for i, c in raw[s].items()} for s in SIDES}
    norm = fixed if standardize else raw
    same_phone = lambda v: {phone_key(n) for n in clean_phone(v, True, squashed)}
    skipped = 0 if eleven or not standardize else sum(
        normalize_phone(i.value, True) != normalize_phone(i.value)
        for s in SIDES for c in raw[s].values() for i in c.phones)

    no_code = sorted({(c.display, i.value) for s in SIDES for c in norm[s].values()
                      for i in c.phones if standardize and lacks_country_code(i.value)})

    invalid = sorted({(c.display, i.value) for s in SIDES for c in norm[s].values()
                      for i in c.phones if standardize and is_invalid(i.value)})

    plans, warnings, disagreements, repaired = [], [], 0, set()
    for name, number, full in sorted({
            (c.display, i.value, foreign_number(i.value)) for s in SIDES for c in raw[s].values()
            for i in c.phones if standardize and foreign_number(i.value)
            and clean_phone(i.value, eleven, squashed) == [foreign_number(i.value)]}):
        region = phonenumbers.region_code_for_number(phonenumbers.parse(full))
        warnings.append(f"{name}: {number} read as a foreign number ({region}) -> {full}")
    ignored = []
    free = {s: dict(norm[s]) for s in SIDES}
    orphans = {}  # surviving contact id -> (state entry, side that survived)

    def pair_up(a, b, entry=None):
        nonlocal disagreements
        if not a.reachable and not b.reachable:
            ignored.extend((("icloud", a), ("google", b)))
            return
        known = a.phone_keys | b.phone_keys
        if standardize:
            (a, fixed_a), (b, fixed_b) = _unsquash(a, known), _unsquash(b, known)
            repaired.update(fixed_a, fixed_b)
            # Planned one by one, so a card that can't be saved doesn't hold up the other.
            plans.append(PairPlan({"icloud": raw["icloud"][a.id], "google": None},
                                  {"icloud": a, "google": None}))
            plans.append(PairPlan({"icloud": None, "google": raw["google"][b.id]},
                                  {"icloud": None, "google": b}))
            return
        e = entry or {}
        settle = e.get("wrote", {})
        na, nb, conflicts = merge(a, b, e.get("base_icloud"), e.get("base_google"),
                                  "icloud" in settle, "google" in settle, winner, same_phone)
        disagreements += sum(not c.startswith("name:") for c in conflicts)
        warnings.extend(f"{na.display}: both accounts differ on {c}" for c in conflicts)
        old = {"icloud": raw["icloud"][a.id], "google": raw["google"][b.id]}
        new = {"icloud": na, "google": nb}
        if target:
            source = SIDES[1 - SIDES.index(target)]
            new[source] = old[source]
            new[target].extras = _add_missing_extras(old[target], old[source])
        plans.append(PairPlan(old, new, entry))

    for e in entries:
        a = free["icloud"].pop(e["icloud"], None)
        b = free["google"].pop(e["google"], None)
        if a and b:
            pair_up(a, b, e)
        elif a or b:
            side = "icloud" if a else "google"
            c = a or b
            orphans[c.id] = (e, side)
            free[side][c.id] = c  # may only have been given a new id by the server

    # Match on standardized numbers, so the same number written two ways still counts.
    matched, separate = match(*([fixed[s][i] for i in free[s]] for s in SIDES))
    for a, b in matched:
        a, b = free["icloud"][a.id], free["google"][b.id]
        entry = (orphans.get(a.id) or orphans.get(b.id) or (None,))[0]
        pair_up(a, b, entry)
        del free["icloud"][a.id], free["google"][b.id]

    for side in SIDES:
        other = SIDES[1 - SIDES.index(side)]
        for c in free[side].values():
            if not c.reachable:
                ignored.append((side, c))
                continue
            entry = orphans.get(c.id, (None,))[0]
            old = {side: raw[side][c.id], other: None}
            if standardize or side == target:
                plans.append(PairPlan(old, {side: c, other: None}))
                continue
            if entry and c.snapshot() == entry[f"base_{side}"]:
                plans.append(PairPlan(old, {side: c, other: None}, entry, delete=side))
                continue
            if entry:
                warnings.append(f"{c.display}: deleted from {LABEL[other]} but edited in "
                                f"{LABEL[side]}; keeping the edited card")
            copy = replace(c, id="", phones=[replace(i, uid="") for i in c.phones],
                           emails=[replace(i, uid="") for i in c.emails])
            plans.append(PairPlan(old, {side: old[side] if target else c, other: copy}))
    no_code = [(name, number) for name, number in no_code if number not in repaired]
    return Plan(plans, warnings, skipped, disagreements, separate, no_code, invalid, ignored)


def contents(card):
    """What a contact holds besides its name, as far as the app can see."""
    out = [f"{f.replace('_', ' ')}: {getattr(card, f)}" for f in SCALARS if getattr(card, f)]
    out += [name if prop == "imageData" else f"{name}: {key}"
            for prop, name in EXTRA_NAMES.items() for key in card.extras.get(prop, ())]
    return "; ".join(out) or "Only a name. It may have a note, which this app can't see."


def describe(old, new):
    """Short, readable list of differences between two versions of a card."""
    out = []
    if old.name != new.name:
        out.append(f'name "{old.full_name}" -> "{new.full_name}"')
    for f in SCALARS:
        if getattr(old, f) != getattr(new, f):
            out.append(f'{f} "{getattr(old, f)}" -> "{getattr(new, f)}"')
    for f in ("phones", "emails"):
        before = {i.uid: i.value for i in getattr(old, f)}
        after = {i.uid: i.value for i in getattr(new, f) if i.uid}
        out += [f"{before[u]} -> {v}" for u, v in after.items() if before.get(u) != v]
        out += [f"remove {v}" for u, v in before.items() if u not in after]
        out += [f"add {i.value}" for i in getattr(new, f) if not i.uid]
    for prop, keys in new.extras.items():
        out += [f"add {EXTRA_NAMES[prop]}"] * (len(keys) - len(old.extras.get(prop, ())))
    return "; ".join(out)


def report(plan, emit, dry_run=False):
    """List every change, then a summary with one line per kind of change."""
    counts = Counter()
    for p in plan.pairs:
        if p.skip:
            continue
        if p.delete:
            emit(f"DELETE  [{LABEL[p.delete]}] {p.old[p.delete].display}")
            counts[f"Contacts to delete from {LABEL[p.delete]}"] += 1
            continue
        for side in SIDES:
            if not p.writes(side):
                continue
            if p.old[side] is None:
                emit(f"ADD     [{LABEL[side]}] {p.new[side].display}")
                counts[f"Contacts to add to {LABEL[side]}"] += 1
            else:
                emit(f"UPDATE  [{LABEL[side]}] {p.new[side].display}: "
                     f"{describe(p.old[side], p.new[side])}")
                counts[f"Contacts to update in {LABEL[side]}"] += 1
                after = {i.uid: i.value for i in p.new[side].phones}
                for i in p.old[side].phones:
                    if foreign_number(i.value) and after.get(i.uid) == foreign_number(i.value):
                        counts[f"Foreign numbers to give + in {LABEL[side]}"] += 1
                    elif standard_number(i.value) and after.get(i.uid) == standard_number(i.value):
                        if after[i.uid] != i.value:
                            counts[f"Phone numbers to reformat in {LABEL[side]}"] += 1
                    elif clean_phone(i.value) != [normalize_phone(i.value)] or (
                            i.uid in after and after[i.uid] != normalize_phone(i.value, True)):
                        counts[f"Extensions to fix in {LABEL[side]}"] += 1
                    elif after.get(i.uid, i.value) != i.value:
                        counts[f"Phone numbers to give +1 in {LABEL[side]}"] += 1
    for w in plan.warnings:
        emit(f"REVIEW  {w}")
    if dry_run:
        for side, card in plan.ignored:
            emit(f"IGNORE  [{LABEL[side]}] {card.display}: no phone or email. {contents(card)}")
        for name, number in plan.no_code:
            emit(f"SKIP    {name}: {number} has no country code but was not recognized")
        for name, number in plan.invalid:
            emit(f"CHECK   {name}: {number} is not a valid phone number")
    emit("Summary")
    for title in ("Phone numbers to give +1 in", "Foreign numbers to give + in",
                  "Phone numbers to reformat in",
                  "Extensions to fix in", "Contacts to add to", "Contacts to update in",
                  "Contacts to delete from"):
        for side in SIDES:
            emit(f"  {title + ' ' + LABEL[side]:<38}{counts[f'{title} {LABEL[side]}']:>6}")
    emit(f"  {'Items to review':<38}{len(plan.warnings):>6}")
    emit(f"  {'Contacts ignored, no phone or email':<38}{len(plan.ignored):>6}")
    emit(f"  {'Possible duplicates left separate':<38}{plan.separate:>6}")
    emit(f"  {'Numbers left without a country code':<38}{len(plan.no_code):>6}")
    emit(f"  {'Numbers that are not valid':<38}{len(plan.invalid):>6}")
    if plan.skipped_eleven:
        emit(f"  {plan.skipped_eleven} number(s) look like 1XXXXXXXXXX with no '+'. "
             "Use --fix-11-digit to correct those too.")


# --------------------------------------------------------------- applying

BLOCKED = 134092
UNFINISHED = "Contact Mender (unfinished)"  # the company on a card that is about to be filled in


class SaveError(Exception):
    """Contacts refused a change. Keeps Apple's error code so it can be explained."""

    def __init__(self, message, domain="", code=0):
        super().__init__(message)
        self.domain, self.code = domain, code


class HasNote(SaveError):
    """Not tried: macOS only lets the Contacts app change a contact that has a note."""

    def __init__(self):
        super().__init__("has a note", "NSCocoaErrorDomain", BLOCKED)


@dataclass
class Failure:
    """One change that did not work."""
    name: str
    side: str    # the account being changed
    action: str  # "Add", "Update" or "Delete"
    reason: str  # in plain words
    detail: str  # the original error
    card_id: str = ""
    code: int = 0  # Apple's error code, if there is one
    pair: object = field(default=None, repr=False)  # the PairPlan it belongs to
    noted: bool = False  # not tried yet, because the contact is known to have a note
    partial: bool = False  # saved, but without every detail

    @property
    def blocked(self):
        """Refused by macOS, but the Contacts app itself may be able to do it."""
        return self.code == BLOCKED and self.action in ("Update", "Add")


def explain_error(exc, action=""):
    """Say in plain words why a change failed."""
    if action == "Add" and getattr(exc, "code", 0) == BLOCKED:
        return ("macOS refused to add this contact, probably because the same person has a note in "
                "the other account.")
    if isinstance(exc, HasNote):
        return "Has a note, so only the Contacts app can change it."
    known = {
        # Core Data's private "not permitted" error. Contacts gives it when saving touches
        # a card with a note, because notes need an entitlement that Apple must grant.
        ("NSCocoaErrorDomain", BLOCKED):
            "Blocked by macOS, usually because it has a note, even an empty one.",
        ("CNErrorDomain", 100): "Contacts permission was refused.",
        ("CNErrorDomain", 102): "Apple does not let this app change one of the details.",
        ("CNErrorDomain", 200): "The contact no longer exists. Scan again.",
        ("CNErrorDomain", 206): "This contact is read-only.",
        ("CNErrorDomain", 207): "This account is read-only.",
    }
    reason = known.get((getattr(exc, "domain", ""), getattr(exc, "code", 0)))
    return reason or f"Unexpected error: {exc}"


def apply_plan(plan, store, containers, save_state, progress=lambda done, total: None):
    """Write the plan one person at a time. Returns a list with each Failure.

    State is only recorded for writes that succeeded, so a failure is retried on
    the next run instead of being mistaken for an edit or a deletion.
    """
    entries, failures = [], []
    for p in plan.pairs:
        p.saved.clear()
    pending = [p.entry for p in plan.pairs if p.entry]

    def flush():
        save_state({"version": 1, "containers": containers, "pairs": entries + pending})

    try:
        for n, p in enumerate(plan.pairs):
            entry = p.entry
            try:
                if p.skip:
                    pass
                elif p.delete:
                    store.delete(p.old[p.delete])
                    p.saved.append(p.delete)
                    log.info("SAVED   [%s] delete %s", LABEL[p.delete], p.display)
                    entry = None
                else:
                    entry = _write_pair(p, store, containers)
            except Exception as exc:  # keep going; one bad card must not block the rest
                side = p.delete or getattr(exc, "side", SIDES[0])
                action = "Delete" if p.delete else "Update" if p.old[side] else "Add"
                f = Failure(p.display, side, action, explain_error(exc, action), str(exc),
                            p.old[side].id if p.old[side] else "", getattr(exc, "code", 0), p,
                            isinstance(exc, HasNote))
                failures.append(f)
                if f.noted:
                    log.info("LATER   [%s] update %s: has a note", LABEL[side], f.name)
                else:
                    log.error("FAILED  [%s] %s %s: %s [%s %s] %s", LABEL[side], action.lower(),
                              f.name, f.reason, getattr(exc, "domain", "") or type(exc).__name__,
                              f.code, f.detail)
                entry = getattr(exc, "partial_entry", p.entry)
            if p.entry:
                pending.remove(p.entry)
            if entry:
                entries.append(entry)
            progress(n + 1, len(plan.pairs))
            if n % 25 == 24:
                flush()
    finally:
        flush()
        log_result(plan, failures)
    return failures


def log_start(task):
    """Mark where a run begins, with what is needed to make sense of its errors."""
    log.info("START   %s | macOS %s | Python %s", task, platform.mac_ver()[0],
             platform.python_version())


def log_result(plan, failures):
    """The outcome in a few lines: how many were saved, and each reason for failing."""
    for side in SIDES:
        saved = sum(side in p.saved for p in plan.pairs)
        later = sum(f.side == side and f.noted for f in failures)
        failed = sum(f.side == side for f in failures) - later
        if saved or failed or later:
            log.info("RESULT  %s: %d saved, %d failed, %d with notes left for the Contacts app",
                     LABEL[side], saved, failed, later)
    for (reason, code), n in Counter(
            (f.reason, f.code) for f in failures if not f.noted).most_common():
        log.info("REASON  %d x %s [%s]", n, reason, code)


def not_kept(plan, icloud, google):
    """Compare a fresh scan with what was saved. Returns a Failure for each lost change.

    A save can be accepted and still be undone, for example by the account's server.
    """
    now = {c.id: c for c in [*icloud, *google]}
    out = []
    for p in plan.pairs:
        for side in p.saved:
            if p.delete or not p.old[side] or p.new[side] is None:
                continue  # a new card's id is not known here
            card = now.get(p.old[side].id)
            values = lambda c: Counter(i.value for i in c.phones + c.emails)
            if card is None or values(card) != values(p.new[side]):
                found = ", ".join(values(card)) if card else "no such contact"
                out.append(Failure(p.new[side].display, side, "Update",
                                   "Saved, but the account changed it back.",
                                   f"expected {', '.join(values(p.new[side]))}; found {found}",
                                   p.old[side].id))
                log.error("LOST    [%s] update %s: %s", LABEL[side], out[-1].name, out[-1].detail)
    if any(p.saved for p in plan.pairs):
        log.info("CHECK   %d saved change(s) were not kept", len(out))
    return out


def note_new_numbers(state, plan, failures):
    """The sync state, updated after STANDARDIZE.

    Otherwise the next two-way sync could take our rewriting for the user's own edit, and
    bring back a contact that was deleted in the other account.
    """
    failed = {f.card_id for f in failures}
    done = {p.old[s].id: (p.old[s].snapshot(), p.new[s].snapshot()) for p in plan.pairs
            for s in SIDES if p.old[s] and p.writes(s) and p.old[s].id not in failed}
    pairs = []
    for e in state.get("pairs", []):
        e = dict(e)
        for s in SIDES:
            before, after = done.get(e[s], (None, None))
            if before and before["phones"] == e[f"base_{s}"]["phones"]:
                e[f"base_{s}"] = e[f"base_{s}"] | {"phones": after["phones"]}
        pairs.append(e)
    return state | {"pairs": pairs}


def apply_standardize(plan, store, containers, state, save_state, progress=lambda done, total: None):
    """Apply a STANDARDIZE plan. Returns a list with each Failure."""
    failures = apply_plan(plan, store, containers, lambda s: None, progress)
    if state:
        save_state(note_new_numbers(state, plan, failures))
    return failures


def _write_pair(p, store, containers):
    ids = {s: p.old[s].id if p.old[s] else None for s in SIDES}
    prev = p.entry or {}
    bases = {s: prev.get(f"base_{s}", EMPTY) for s in SIDES}
    # Side -> time of our last write. Recent writes carry over, so a quick second run
    # does not end the settling period early.
    now = time.time()
    wrote = {s: t for s, t in prev.get("wrote", {}).items() if now - t < SETTLE_SECONDS}

    def entry():
        return {"icloud": ids["icloud"], "google": ids["google"],
                "base_icloud": bases["icloud"], "base_google": bases["google"], "wrote": wrote}

    order = sorted(SIDES, key=lambda s: p.old[s] is None)  # create cards last
    for side in order:
        if p.new[side] is None:
            continue  # one-way copy: a card that only the target has
        try:
            if p.old[side] is None:
                source = SIDES[1 - SIDES.index(side)]
                ids[side] = store.add(p.new[side], ids[source], containers[side])
                wrote[side] = now
            elif p.writes(side):
                store.update(p.old[side], p.new[side], ids[SIDES[1 - SIDES.index(side)]])
                wrote[side] = now
            bases[side] = p.new[side].snapshot()
            if p.writes(side):
                p.saved.append(side)
                log.info("SAVED   [%s] %s %s", LABEL[side], "update" if p.old[side] else "add",
                         p.new[side].display)
        except Exception as exc:
            # Keep the old bases for both sides so the whole merge is redone.
            exc.partial_entry = p.entry
            exc.side = side
            raise
    return entry()


# --------------------------------------------------------------- Apple Contacts

class AppleStore:
    def __init__(self):
        import Contacts
        self.C = C = Contacts
        self.store = C.CNContactStore.alloc().init()
        self.objects = {}
        self.noted = set()  # ids of contacts known to have a note, which only the app looks up
        self.name_props = ("namePrefix", "givenName", "middleName", "familyName", "nameSuffix")
        self.scalar_props = {"nickname": "nickname", "organization": "organizationName",
                             "job_title": "jobTitle", "department": "departmentName"}
        # Copied when a card is created in the other account, but not kept in sync
        # afterwards. Notes are missing because Apple restricts CNContactNoteKey to
        # apps with a special entitlement: asking for it makes the whole fetch fail.
        self.extra_props = ("contactType", "phoneticGivenName", "phoneticMiddleName",
                            "phoneticFamilyName", "phoneticOrganizationName",
                            "previousFamilyName", "birthday", "nonGregorianBirthday", "dates",
                            "postalAddresses", "urlAddresses", "contactRelations",
                            "socialProfiles", "instantMessageAddresses", "imageData")
        self.sync_keys = [*self.name_props, *self.scalar_props.values(),
                          C.CNContactPhoneNumbersKey, C.CNContactEmailAddressesKey]
        self.extra_keys = [
            C.CNContactTypeKey, C.CNContactPhoneticGivenNameKey, C.CNContactPhoneticMiddleNameKey,
            C.CNContactPhoneticFamilyNameKey, C.CNContactPhoneticOrganizationNameKey,
            C.CNContactPreviousFamilyNameKey, C.CNContactBirthdayKey,
            C.CNContactNonGregorianBirthdayKey, C.CNContactDatesKey,
            C.CNContactPostalAddressesKey, C.CNContactUrlAddressesKey, C.CNContactRelationsKey,
            C.CNContactSocialProfilesKey, C.CNContactInstantMessageAddressesKey,
            C.CNContactImageDataKey]

    def access(self, ask=False):
        """Whether Contacts can be read: "on", "off", or "ask" if macOS has not asked yet."""
        C = self.C
        status = C.CNContactStore.authorizationStatusForEntityType_(C.CNEntityTypeContacts)
        if status == 0 and ask:
            done = threading.Event()
            self.store.requestAccessForEntityType_completionHandler_(
                C.CNEntityTypeContacts, lambda granted, err: done.set())
            done.wait(120)
            status = C.CNContactStore.authorizationStatusForEntityType_(C.CNEntityTypeContacts)
        # 4 is "limited": hidden contacts would look like deletions, so refuse it.
        return {0: "ask", C.CNAuthorizationStatusAuthorized: "on"}.get(status, "off")

    def ensure_access(self):
        if self.access(ask=True) != "on":
            raise SyncError("No full access to Contacts. Allow it in System Settings > Privacy & "
                            "Security > Contacts, then run this again.")

    def containers(self):
        found, err = self.store.containersMatchingPredicate_error_(None, None)
        if found is None:
            raise SyncError(f"Could not list contact accounts: {err}")
        return [(str(c.identifier()), str(c.name() or ""), int(c.type())) for c in found]

    def _fetch(self, predicate, keys):
        req = self.C.CNContactFetchRequest.alloc().initWithKeysToFetch_(keys)
        req.setPredicate_(predicate)
        # Must be off: a unified card blends the iCloud and Google cards together.
        req.setUnifyResults_(False)
        out = []
        ok, err = self.store.enumerateContactsWithFetchRequest_error_usingBlock_(
            req, None, lambda c, stop: out.append(c))
        if not ok:
            raise SyncError(f"Could not read contacts: {err}")
        return out

    def _in_container(self, cid, keys):
        return self._fetch(
            self.C.CNContact.predicateForContactsInContainerWithIdentifier_(cid), keys)

    def load(self, cid, extras=False):
        if not extras:
            return [self._to_contact(o) for o in self._in_container(cid, self.sync_keys)]
        # Only ask whether there is a photo; loading them all would use a lot of memory.
        keys = [k for k in self.extra_keys if k != self.C.CNContactImageDataKey]
        out = []
        for o in self._in_container(
                cid, self.sync_keys + keys + [self.C.CNContactImageDataAvailableKey]):
            c = self._to_contact(o)
            c.extras = self._extras(o)
            out.append(c)
        return out

    def _extras(self, o):
        out = {}
        for prop in EXTRA_NAMES:
            if prop == "imageData":
                keys = ("photo",) if o.imageDataAvailable() else ()
            else:
                value = getattr(o, prop)()
                values = [v.value() for v in value or ()] if prop in MULTI_EXTRAS else [value]
                keys = tuple(dict.fromkeys(k for k in map(self._extra_key, values) if k))
            if keys:
                out[prop] = keys
        return out

    @staticmethod
    def _extra_key(v):
        """Text for comparing two details, ignoring case, spacing and punctuation."""
        if v is None:
            return ""
        if hasattr(v, "street"):
            # Accounts write states and countries differently, so compare street and city.
            parts = [v.street(), v.city()] if v.street() else [v.city(), v.state(), v.country()]
        elif hasattr(v, "month"):
            big = 9999  # NSDateComponents uses a huge number for "not set"
            parts = [str(n) if 0 < n <= big else "-" for n in (v.year(), v.month(), v.day())]
            return "/".join(parts)
        elif hasattr(v, "service"):
            url = v.urlString() if hasattr(v, "urlString") else ""
            parts = [v.service(), v.username() or url]
        elif hasattr(v, "name") and not isinstance(v, str):
            parts = [v.name()]
        else:
            return str(v).strip().rstrip("/").casefold()
        return " ".join(re.findall(r"\w+", fold(" ".join(str(p or "") for p in parts))))

    def _to_contact(self, o):
        c = Contact(id=str(o.identifier()),
                    name=tuple(str(getattr(o, p)() or "").strip() for p in self.name_props))
        for attr, prop in self.scalar_props.items():
            setattr(c, attr, str(getattr(o, prop)() or "").strip())
        c.phones = [Item(str(v.value().stringValue()), str(v.label() or ""), str(v.identifier()))
                    for v in o.phoneNumbers()]
        c.emails = [Item(str(v.value()), str(v.label() or ""), str(v.identifier()))
                    for v in o.emailAddresses()]
        self.objects[c.id] = o
        return c

    def _fill(self, m, new, old=None):
        """Set only the synced properties that changed."""
        old_name = old.name if old else ("",) * 5
        for prop, before, after in zip(self.name_props, old_name, new.name):
            if before != after:
                self._set(m, prop, after)
        for attr, prop in self.scalar_props.items():
            if getattr(new, attr) != (getattr(old, attr) if old else ""):
                self._set(m, prop, getattr(new, attr))
        phone = self.C.CNPhoneNumber.phoneNumberWithStringValue_
        for attr, prop, make in (("phones", "phoneNumbers", phone),
                                 ("emails", "emailAddresses", lambda v: v)):
            if old and getattr(new, attr) == getattr(old, attr):
                continue
            existing = {str(v.identifier()): v for v in getattr(m, prop)()}
            before = {i.uid: i.value for i in getattr(old, attr)} if old else {}
            values = []
            for i in getattr(new, attr):
                lv = existing.get(i.uid) if i.uid else None
                if lv is None:
                    lv = self.C.CNLabeledValue.labeledValueWithLabel_value_(
                        i.label or None, make(i.value))
                elif before.get(i.uid) != i.value:
                    lv = lv.labeledValueBySettingValue_(make(i.value))
                values.append(lv)
            self._set(m, prop, values)

    @staticmethod
    def _set(m, prop, value):
        getattr(m, f"set{prop[0].upper()}{prop[1:]}_")(value)

    def _save(self, req):
        ok, err = self.store.executeSaveRequest_error_(req, None)
        if not ok:
            if err is None:
                raise SaveError("save failed")
            raise SaveError(str(err.localizedDescription()), str(err.domain()), int(err.code()))

    def _full_card(self, cid):
        found = self._fetch(self.C.CNContact.predicateForContactsWithIdentifiers_([cid]),
                            self.sync_keys + self.extra_keys)
        card = next((o for o in found if str(o.identifier()) == cid), None)
        if card is None:
            raise RuntimeError("the original card disappeared during the run")
        return card

    def _fill_extras(self, m, old, new, source):
        """Copy the details that new has and old lacks from the source card."""
        for prop, keys in new.extras.items():
            missing = set(keys) - set(old.extras.get(prop, ()))
            if not missing:
                continue
            value = getattr(source, prop)()
            if prop in MULTI_EXTRAS:
                added = []
                for v in value:
                    k = self._extra_key(v.value())
                    if k in missing:
                        missing.discard(k)
                        added.append(self.C.CNLabeledValue.labeledValueWithLabel_value_(
                            v.label(), v.value()))
                value = [*getattr(m, prop)(), *added]
            self._set(m, prop, value)

    def update(self, old, new, source_id=None):
        # The scan leaves photos out, and a photo can't be set on a card read without one.
        extras = new.extras != old.extras
        if old.id in self.noted:
            raise HasNote()
        m = (self._full_card(old.id) if extras else self.objects[old.id]).mutableCopy()
        self._fill(m, new, old)
        if extras:
            self._fill_extras(m, old, new, self._full_card(source_id))
        req = self.C.CNSaveRequest.alloc().init()
        req.updateContact_(m)
        self._save(req)

    def new_card(self, new, source):
        m = self.C.CNMutableContact.alloc().init()
        for prop in self.extra_props:
            value = getattr(source, prop)()
            if value is None or (hasattr(value, "__len__") and not len(value)):
                continue
            if prop in MULTI_EXTRAS:
                value = [self.C.CNLabeledValue.labeledValueWithLabel_value_(v.label(), v.value())
                         for v in value]
            self._set(m, prop, value)
        self._fill(m, new)
        return m

    def add(self, new, source_id, container_id):
        m = self.new_card(new, self._full_card(source_id))
        req = self.C.CNSaveRequest.alloc().init()
        req.addContact_toContainerWithIdentifier_(m, container_id)
        self._save(req)
        return str(m.identifier())

    @staticmethod
    def _detail(prop, value, label=""):
        """One extra detail as plain data for the Contacts app, or None if it can't set that."""
        text = lambda v: str(v or "")
        out = {"prop": prop, "label": text(label)}
        if prop == "postalAddresses":
            return out | {"kind": "address", "parts": {
                k: text(v) for k, v in (
                    ("street", value.street()), ("city", value.city()), ("state", value.state()),
                    ("zip", value.postalCode()), ("country", value.country()),
                    ("countryCode", value.ISOCountryCode())) if v}}
        if prop == "urlAddresses":
            return out | {"kind": "item", "list": "urls", "type": "Url", "value": text(value)}
        if prop == "contactRelations":
            return out | {"kind": "item", "list": "relatedNames", "type": "RelatedName",
                          "value": text(value.name())}
        if prop == "socialProfiles":
            return out | {"kind": "social", "parts": {
                k: text(v) for k, v in (("serviceName", value.service()),
                                        ("userName", value.username()),
                                        ("url", value.urlString())) if v}}
        if prop in ("birthday", "dates"):
            day = [int(value.year()), int(value.month()), int(value.day())]
            if not all(0 < n < 9999 for n in day):
                return None  # without a year, which the Contacts app can't be given
            return out | {"kind": prop, "day": day}
        fields = {"previousFamilyName": "maidenName", "phoneticGivenName": "phoneticFirstName",
                  "phoneticMiddleName": "phoneticMiddleName",
                  "phoneticFamilyName": "phoneticLastName"}
        if prop in fields:
            return out | {"kind": "field", "name": fields[prop], "value": text(value)}
        return None

    def details(self, old, new, source_id):
        """The extra details that new has and old lacks, for the Contacts app.

        One that it can't set is only {"prop": name}.
        """
        if old.extras == new.extras:
            return []
        source, out = self._full_card(source_id), []
        for prop, keys in new.extras.items():
            missing = set(keys) - set(old.extras.get(prop, ()))
            if not missing:
                continue
            value = getattr(source, prop)()
            if prop not in MULTI_EXTRAS:
                out.append(self._detail(prop, value) or {"prop": prop})
                continue
            for v in value:
                k = self._extra_key(v.value())
                if k in missing:
                    missing.discard(k)
                    out.append(self._detail(prop, v.value(), v.label()) or {"prop": prop})
        return out

    def add_empty(self, source_id, container_id):
        """Add a card that says nothing about who it is, for the Contacts app to fill in.

        macOS can refuse to add someone whose card in the other account has a note. Details that the
        Contacts app can't set, like the photo, go in now. Returns (the card, details to add).
        """
        source, details = self._full_card(source_id), []
        m = self.C.CNMutableContact.alloc().init()
        m.setOrganizationName_(UNFINISHED)
        for prop in self.extra_props:
            value = getattr(source, prop)()
            if value is None or (hasattr(value, "__len__") and not len(value)):
                continue
            if prop not in MULTI_EXTRAS:
                d = self._detail(prop, value)
                details.append(d) if d else self._set(m, prop, value)
                continue
            kept = []
            for v in value:
                d = self._detail(prop, v.value(), v.label())
                if d:
                    details.append(d)
                else:
                    kept.append(self.C.CNLabeledValue.labeledValueWithLabel_value_(
                        v.label(), v.value()))
            if kept:
                self._set(m, prop, kept)
        req = self.C.CNSaveRequest.alloc().init()
        req.addContact_toContainerWithIdentifier_(m, container_id)
        self._save(req)
        cid = str(m.identifier())
        return Contact(id=cid, name=("",) * 5, organization=UNFINISHED), details

    def remove_empty(self, card):
        """Take back a card from add_empty that could not be filled in."""
        found = self._full_card(card.id)
        if str(found.organizationName()) != UNFINISHED:
            raise RuntimeError("the new card is no longer empty")
        req = self.C.CNSaveRequest.alloc().init()
        req.deleteContact_(found.mutableCopy())
        self._save(req)

    def delete(self, old):
        req = self.C.CNSaveRequest.alloc().init()
        req.deleteContact_(self.objects[old.id].mutableCopy())
        self._save(req)

    def vcard(self, o):
        """One vCard, with the photo added because Apple's serializer may omit it."""
        S = self.C.CNContactVCardSerialization
        data, err = S.dataWithContacts_error_([o], None)
        if data is None:
            raise SyncError(f"Backup failed, so nothing was changed: {err}")
        text = bytes(data).decode("utf-8").replace("\r\n", "\n").strip()
        image = o.imageData()
        if image and "\nPHOTO" not in text:
            line = "PHOTO;ENCODING=b;TYPE=JPEG:" + base64.b64encode(bytes(image)).decode()
            folded = "\n ".join(line[i:i + 74] for i in range(0, len(line), 74))
            text = text[:text.rindex("END:VCARD")] + folded + "\nEND:VCARD"
        return text.replace("\n", "\r\n") + "\r\n"

    def backup(self, containers):
        keys = [self.C.CNContactVCardSerialization.descriptorForRequiredKeys(),
                self.C.CNContactImageDataKey]
        folder = BACKUP_DIR / time.strftime("%Y%m%d-%H%M%S")
        BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(mode=0o700)
        for side, cid in containers.items():
            cards = [self.vcard(o) for o in self._in_container(cid, keys)]
            write_private(folder / f"{side}.vcf", "".join(cards))
            log.info("Backed up %d %s contacts to %s", len(cards), LABEL[side], folder)
        # Keep the very first backup (the untouched originals) and the newest ones.
        folders = sorted(d for d in BACKUP_DIR.iterdir() if re.fullmatch(r"\d{8}-\d{6}", d.name))
        for stale in folders[1:-KEEP_BACKUPS]:
            for f in SIDES:
                (stale / f"{f}.vcf").unlink(missing_ok=True)
            stale.rmdir()


def choose_containers(found, config):
    """Return {'icloud': id, 'google': id}, or stop with a list the user can act on."""
    ids = {c[0] for c in found}
    chosen = {}
    for side, pattern in (("icloud", r"icloud"), ("google", r"google|gmail")):
        saved = config.get(side)
        if saved:
            hits = [saved] if saved in ids else []
        else:
            hits = [i for i, name, kind in found if kind == 3 and re.search(pattern, name, re.I)]
        if len(hits) == 1:
            chosen[side] = hits[0]
    if len(chosen) == 2 and chosen["icloud"] != chosen["google"]:
        return chosen
    listing = "\n".join(f"  {i}   name={name!r} type={kind}" for i, name, kind in found) or "  none"
    raise SyncError("Could not tell which accounts are iCloud and Google. Accounts found:\n"
                    f"{listing}\nIf one is missing, turn on Contacts for it in System Settings > "
                    "Internet Accounts. Otherwise choose them with:\n"
                    "  --set-accounts ICLOUD_ID GOOGLE_ID\n"
                    "(--list-accounts shows sample names from each to help you tell them apart.)")


# --------------------------------------------------------------- command line

def write_private(path, text):
    """Write atomically with owner-only permissions."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text("utf-8"))
    except ValueError as exc:
        raise SyncError(f"{path} is damaged ({exc}). Move it aside to start again; a fresh start "
                        "never deletes contacts.")


def setup_logging():
    log.setLevel(logging.INFO)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.touch(mode=0o600, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    if sys.stdout.isatty():
        log.addHandler(logging.StreamHandler(sys.stdout))


def parse_args(argv):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="preview the changes with a summary (this is the default)")
    mode.add_argument("--apply", action="store_true", help="make the changes in Contacts")
    mode.add_argument("--backup-only", action="store_true", help="back up both accounts and stop")
    mode.add_argument("--list-accounts", action="store_true", help="show the accounts found")
    mode.add_argument("--set-accounts", nargs=2, metavar=("ICLOUD_ID", "GOOGLE_ID"),
                      help="choose the accounts if they are not detected")
    mode.add_argument("--request-access", action="store_true", help="only ask for permission")
    p.add_argument("--scheduled", action="store_true",
                   help="background mode, used with --apply: does nothing until a first "
                        "sync was run by hand")
    p.add_argument("--max-deletes", type=int, default=DEFAULT_MAX_DELETES, metavar="N",
                   help="stop without changes if more than N deletions are planned (default 10)")
    p.add_argument("--prefer", choices=SIDES,
                   help="account to keep when both have a different company, job title, "
                        "department or nickname; applies to every contact in the run")
    p.add_argument("--direction", choices=DIRECTIONS, default=TWO_WAY,
                   help="to-google or to-icloud copies one way into that account and never "
                        "changes the other one (default two-way)")
    p.add_argument("--standardize", action="store_true",
                   help="instead of syncing, write the phone numbers in both accounts as E.164")
    p.add_argument("--fix-11-digit", action="store_true",
                   help="with --standardize, also turn 1XXXXXXXXXX into +1XXXXXXXXXX")
    args = p.parse_args(argv)
    if args.scheduled and not args.apply:
        p.error("--scheduled needs --apply")
    if args.scheduled and args.direction != TWO_WAY:
        p.error("--scheduled only works with the two-way sync")
    if args.standardize and (args.scheduled or args.direction != TWO_WAY):
        p.error("--standardize is a task of its own: use it without --scheduled or --direction")
    if args.fix_11_digit and not args.standardize:
        p.error("--fix-11-digit needs --standardize")
    return args


def checked_state(containers):
    state = read_json(STATE_PATH)
    if state and state.get("containers") != containers:
        raise SyncError(f"The accounts are not the ones synced before. If you re-added one, move "
                        f"{STATE_PATH} aside and run a dry run; a fresh start never deletes contacts.")
    return state


def save_state(state):
    write_private(STATE_PATH, json.dumps(state))


def acquire_lock():
    """Return a lock to keep open, or None if another run is in progress."""
    lock = os.open(STATE_PATH.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lock)
        return None
    return lock


def ask_preference(count):
    """Ask once which account wins. Returns None if the user does not choose."""
    print(f"iCloud and Google disagree on {count} field(s), such as company or job title.\n"
          "One choice applies to all contacts in this run.")
    try:
        answer = input("Keep which account's values? [i]Cloud / [g]oogle / anything else stops: ")
    except EOFError:
        return None
    return {"i": "icloud", "icloud": "icloud", "g": "google", "google": "google"}.get(
        answer.strip().lower())


def run(args, store):
    if args.scheduled and not STATE_PATH.exists():
        log.info("Waiting for a first sync run by hand; nothing done.")
        return 0
    store.ensure_access()
    if args.request_access:
        log.info("Contacts access is granted.")
        return 0
    found = store.containers()
    if args.list_accounts:
        for cid, name, kind in found:
            people = store.load(cid)
            sample = ", ".join(c.display for c in people[:3])
            print(f"{cid}\n    name={name!r} type={kind} contacts={len(people)} e.g. {sample}")
        return 0
    if args.set_accounts:
        config = dict(zip(SIDES, args.set_accounts))
        choose_containers(found, config)
        write_private(CONFIG_PATH, json.dumps(config, indent=2))
        print(f"Saved to {CONFIG_PATH}")
        return 0

    containers = choose_containers(found, read_json(CONFIG_PATH))
    if args.backup_only:
        store.backup(containers)
        return 0

    one_way = args.direction != TWO_WAY
    state = {} if one_way else checked_state(containers)
    cards = [store.load(containers[s], extras=one_way) for s in SIDES]
    make_plan = lambda winner: build_plan(*cards, state, args.fix_11_digit, winner,
                                          STANDARDIZE if args.standardize else args.direction)
    plan = make_plan(args.prefer or "icloud")
    too_many = len(plan.deletes) > args.max_deletes
    if not args.apply:
        report(plan, print, dry_run=True)
        if plan.disagreements:
            print(f"{plan.disagreements} field(s) differ between the accounts; this preview keeps "
                  f"{LABEL[args.prefer or 'icloud']}'s values. "
                  "Choose with --prefer icloud or --prefer google.")
        if too_many:
            print(f"A real run would stop: more than {args.max_deletes} deletions.")
        print("Dry run: nothing was changed. Use --apply to make these changes.")
        return 0
    if too_many:
        raise SyncError(f"{len(plan.deletes)} deletions planned, over the limit of "
                        f"{args.max_deletes}. Nothing was changed. Preview with a dry run; if they "
                        f"are intended, run once with --apply --max-deletes {len(plan.deletes)}.")
    if plan.disagreements and not args.prefer and not args.scheduled and sys.stdin.isatty():
        choice = ask_preference(plan.disagreements)
        if choice is None:
            print("Stopped. Nothing was changed.")
            return 0
        plan = make_plan(choice)
    log_start("standardize" if args.standardize else args.direction)
    if plan.has_changes:
        store.backup(containers)
    report(plan, log.info)
    if args.standardize:
        failures = apply_standardize(plan, store, containers, state, save_state)
    else:
        failures = apply_plan(plan, store, containers,
                              (lambda s: None) if one_way else save_state)
    if failures:
        log.error("%d contact(s) failed and will be retried next run.", len(failures))
        return 1
    return 0


def main(argv=None):
    args = parse_args(argv)
    setup_logging()
    lock = acquire_lock()
    if lock is None:
        log.info("Another run is in progress; skipping.")
        return 0
    try:
        return run(args, AppleStore())
    except SyncError as exc:
        log.error("%s", exc)
        if not sys.stdout.isatty():
            print(exc, file=sys.stderr)
        return 2
    except Exception:
        log.exception("Unexpected error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
