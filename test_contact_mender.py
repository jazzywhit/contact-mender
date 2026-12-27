"""Tests use fake data only. They never open the real Contacts database."""
import json
import random
from dataclasses import replace

import pytest

import contact_mender as sc
from contact_mender import Contact, Item, SyncError, build_plan, normalize_phone

CONTAINERS = {"icloud": "I", "google": "G"}


class FakeStore:
    def __init__(self):
        self.data = {"I": {}, "G": {}}
        self.n = 0
        self.fail_on = set()
        self.on_write = lambda c: c  # lets a test imitate a server changing data

    def uid(self):
        self.n += 1
        return f"id{self.n}"

    def _stored(self, c, cid):
        fill = lambda items: [replace(i, uid=i.uid or self.uid()) for i in items]
        return replace(c, id=cid, phones=fill(c.phones), emails=fill(c.emails))

    def seed(self, box, given="", family="", phones=(), emails=(), **kw):
        c = Contact(name=("", given, "", family, ""), phones=[Item(p) for p in phones],
                    emails=[Item(e) for e in emails], **kw)
        cid = self.uid()
        self.data[box][cid] = self._stored(c, cid)
        return cid

    def edit(self, box, cid, **kw):
        self.data[box][cid] = self._stored(replace(self.data[box][cid], **kw), cid)

    def _check(self, c):
        if c.display in self.fail_on:
            raise RuntimeError("simulated failure")

    def update(self, old, new, source_id=None):
        self._check(new)
        box = next(b for b in self.data if old.id in self.data[b])
        self.data[box][old.id] = self._stored(self.on_write(new), old.id)

    def add(self, new, source_id, container):
        self._check(new)
        cid = self.uid()
        self.data[container][cid] = self._stored(self.on_write(new), cid)
        return cid

    def delete(self, old):
        self._check(old)
        for box in self.data.values():
            box.pop(old.id, None)


class World:
    def __init__(self):
        self.s = FakeStore()
        self.state = {}

    def plan(self, task=sc.TWO_WAY):
        return build_plan(list(self.s.data["I"].values()), list(self.s.data["G"].values()),
                          self.state, task == sc.STANDARDIZE, direction=task)

    def standardize(self):
        return sc.apply_standardize(self.plan(sc.STANDARDIZE), self.s, CONTAINERS, self.state,
                                    self._save)

    def sync(self):
        plan = self.plan()
        failures = sc.apply_plan(plan, self.s, CONTAINERS, self._save)
        return plan, failures

    def _save(self, state):
        self.state = json.loads(json.dumps(state))  # same round trip as the real file

    def expire(self):
        for e in self.state["pairs"]:
            e["wrote"] = {k: 0 for k in e["wrote"]}

    def settled(self):
        """Sync, standardize, and check that nothing else changes after settling."""
        self.sync()
        self.standardize()
        assert not self.plan(sc.STANDARDIZE).has_changes
        self.expire()
        self.sync()
        assert not self.plan().has_changes

    def phones(self, box):
        return sorted(p.value for c in self.s.data[box].values() for p in c.phones)

    def names(self, box):
        return sorted(c.display for c in self.s.data[box].values())


@pytest.fixture
def w():
    return World()


@pytest.mark.parametrize("raw,want", [
    ("6175550118", "+16175550118"),
    ("(617) 555-0118", "+16175550118"),
    ("617.555.0118", "+16175550118"),
    ("\u202a617\u00a0555\u20110118\u202c", "+16175550118"),
    ("+1 617 555 0118", "+1 617 555 0118"),
    ("+34 612 345 678", "+34 612 345 678"),
    ("612345678", "612345678"),
    ("0612345678", "0612345678"),            # French, leading zero
    ("617-555-0118 ext. 5", "617-555-0118 ext. 5"),
    ("6175550118,,123#", "6175550118,,123#"),
    ("5550118", "5550118"), ("911", "911"), ("*86", "*86"), ("", ""),
    ("1 617 555 0118", "1 617 555 0118"),
])
def test_normalize(raw, want):
    assert normalize_phone(raw) == want


def test_normalize_eleven_digit_is_opt_in():
    assert normalize_phone("1 617 555 0118", eleven=True) == "+16175550118"


@pytest.mark.parametrize("raw,want", [
    ("(617) 555-0100 Ext.1715", ["+16175550100"]),
    ("(617) 555-0100 x218", ["+16175550100"]),
    ("(617) 555-0100 X 7188", ["+16175550100"]),
    ("(617) 555-0100 ext. 822", ["+16175550100"]),
    ("+1 (617) 555-0100 #12", ["+16175550100"]),
    ("(617)555-0100 xFAX", ["+16175550100"]),
    ("617-555-0100 (Home)", ["+16175550100"]),
    ("+16175550100(smsfp)", ["+16175550100"]),
    ("617-555-0100 1", ["+16175550100"]),
    ("(617) 555-0100; (617) 555-0199", ["+16175550100", "+16175550199"]),
    # not extensions
    ("447400123456", ["+447400123456"]),      # UK mobile without its +
    ("34 612 345 678", ["+34612345678"]),     # Spanish mobile
    ("442071838750", ["+442071838750"]),      # London; 442-071 cannot be a US number
    ("61755501001", ["61755501001"]),         # US + extension, or Australian landline
    ("999999999999", ["999999999999"]),
    ("+44 7400 123456", ["+447400123456"]),
    ("6175550100307", ["6175550100307"]),
    ("6175550100,,123#", ["6175550100,,123#"]),
    ("1-800-FLOWERS", ["1-800-FLOWERS"]),
    ("+1 617 555 0100", ["+16175550100"]),
    ("1 617 555 0100", ["1 617 555 0100"]),
])
def test_clean_phone(raw, want):
    assert sc.clean_phone(raw) == want


@pytest.mark.parametrize("readable,squashed,want", [
    ("(617) 555-0100 x307", "6175550100307", ["+16175550100"]),
    ("617-555-0100 1", "61755501001", ["+16175550100"]),
    ("(617) 555-0100; (617) 555-0199", "61755501006175550199", ["+16175550100", "+16175550199"]),
])
def test_squashed_extension_is_repaired(w, readable, squashed, want):
    w.s.seed("I", "Ann", "Lee", [readable])
    w.s.seed("G", "Ann", "Lee", [squashed, "447400123456"])
    w.settled()
    assert w.phones("I") == w.phones("G") == sorted(want + ["+447400123456"])


def test_foreign_number_is_reported(w):
    w.s.seed("I", "Ann", "Lee", ["447400123456"])
    lines = []
    sc.report(w.plan(sc.STANDARDIZE), lines.append, dry_run=True)
    assert any(l.startswith("REVIEW") and "(GB) -> +447400123456" in l for l in lines)
    assert any("Foreign numbers to give + in iCloud" in l and l.endswith(" 1") for l in lines)
    assert not any(l.startswith("SKIP") for l in lines)
    w.settled()
    assert w.phones("I") == w.phones("G") == ["+447400123456"]


@pytest.mark.parametrize("raw,want", [
    ("+34 612 345 678", "+34612345678"), ("0034 612 345 678", "+34612345678"),
    ("011 44 7400 123456", "+447400123456"), ("+44 (0)20 7946 0958", "+442079460958"),
    ("+44 20 7946 0958 ext 5", "+442079460958"), ("+39 06 6982 0000", "+390669820000"),
    ("+16175550100", "+16175550100"),
    # Not valid, or it would lose its meaning: left exactly as written.
    ("+1 999", "+1 999"), ("+44 20 7946 0958,,123#", "+44 20 7946 0958,,123#"),
    ("+1 800 FLOWERS", "+1 800 FLOWERS"), ("911", "911"),
])
def test_everything_is_standardized_by_the_phone_library(raw, want):
    assert sc.clean_phone(raw, True) == [want]
    assert sc.clean_phone(want, True) == [want]


def test_reformatting_is_stable_and_invalid_numbers_are_listed(w):
    w.s.seed("I", "Ann", "Lee", ["+34 612 345 678", "+1 999 555 0100"], ["ann@x.com"])
    w.s.seed("G", "Ann", "Lee", ["+34612345678"], ["ann@x.com"])
    assert w.plan(sc.STANDARDIZE).invalid == [("Ann Lee", "+1 999 555 0100")]
    w.settled()
    assert w.phones("I") == ["+1 999 555 0100", "+34612345678"]


def test_squashed_number_is_recognized_from_the_matching_card(w):
    """Even when the readable version is long gone."""
    w.s.seed("I", "Ann", "Lee", ["+16175550100", "+16175550199"], ["ann@x.com"])
    w.s.seed("G", "Ann", "Lee", ["6175550100307", "61755501006175550199", "447400123456"],
             ["ann@x.com"])
    assert not w.plan(sc.STANDARDIZE).no_code
    w.settled()
    assert w.phones("I") == w.phones("G") == ["+16175550100", "+16175550199", "+447400123456"]


def test_unknown_second_number_is_not_dropped(w):
    w.s.seed("I", "Ann", "Lee", ["+16175550100"], ["ann@x.com"])
    w.s.seed("G", "Ann", "Lee", ["61755501006175550199"], ["ann@x.com"])
    assert w.plan(sc.STANDARDIZE).no_code
    w.settled()
    assert "61755501006175550199" in w.phones("I")


def test_stripped_number_already_on_card_is_not_repeated(w):
    w.s.seed("I", "Ann", "Lee", ["617-555-0100 x5", "617-555-0100", "617-555-0100 x6"])
    w.settled()
    assert w.phones("I") == w.phones("G") == ["+16175550100"]


def test_punctuation_and_order_do_not_split_a_person(w):
    w.s.seed("I", "", "Lee, Ann", ["6175550100"])
    w.s.seed("G", "Ann", "Lee", ["6175550100"])
    w.s.seed("I", "Dr. Bob", "Ray", ["6175550101"])
    w.s.seed("G", "Dr Bob", "Ray", ["6175550101"])
    w.settled()
    assert w.names("I") == w.names("G") == ["Ann Lee", "Dr. Bob Ray"]


def test_first_name_alone_does_not_merge(w):
    w.s.seed("I", "Kevin", "", ["6175550100"])
    w.s.seed("G", "Kevin", "", [], ["kevin@x.com"])
    assert w.plan().separate == 1 and not w.plan().warnings
    w.settled()
    assert w.names("I") == w.names("G") == ["Kevin", "Kevin"]
    assert all(bool(c.phones) != bool(c.emails) for c in w.s.data["I"].values())


def test_same_name_split_differently_causes_no_change(w):
    w.s.seed("I", "Ann", "Lee", ["+16175550100"])
    w.s.seed("G", "Ann Lee", "", ["+16175550100"])
    plan = w.plan()
    assert not plan.has_changes and not plan.warnings


def test_first_sync_mirrors_and_normalizes(w):
    w.s.seed("I", "Ann", "Lee", ["617-555-0118"])
    w.s.seed("G", "Bob", "Ray", ["+34 612345678"], ["bob@x.com"])
    w.settled()
    assert w.names("I") == w.names("G") == ["Ann Lee", "Bob Ray"]
    assert w.phones("I") == w.phones("G") == ["+16175550118", "+34612345678"]


def test_differently_formatted_numbers_match(w):
    w.s.seed("I", "Ann", "Lee", ["(617) 555-0118"])
    w.s.seed("G", "Ann", "", ["+1 617 555 0118"], ["ann@x.com"])
    w.settled()
    assert w.names("I") == w.names("G") == ["Ann Lee"]
    assert [e.value for c in w.s.data["I"].values() for e in c.emails] == ["ann@x.com"]


def test_shared_landline_does_not_merge_two_people(w):
    w.s.seed("I", "Mom", "", ["6175550118"])
    w.s.seed("G", "Dad", "", ["6175550118"])
    plan = w.plan()
    assert plan.separate == 1 and not plan.warnings  # counted, not listed for review
    w.settled()
    assert w.names("I") == w.names("G") == ["Dad", "Mom"]


def test_name_split_differently_is_not_garbled(w):
    w.s.seed("I", "José Ruiz", "", ["612345678"])
    w.s.seed("G", "José", "Ruiz", ["+34612345678"])
    w.settled()
    assert w.names("I") == w.names("G") == ["José Ruiz"]


def test_ambiguous_same_names_not_merged_by_name_alone(w):
    w.s.seed("I", "John", "Smith", ["2125551111"])
    w.s.seed("I", "John", "Smith", ["2125552222"])
    w.s.seed("G", "John", "Smith", ["2125553333"])
    w.settled()
    assert len(w.s.data["I"]) == len(w.s.data["G"]) == 3
    assert all(len(c.phones) == 1 for c in w.s.data["I"].values())


@pytest.mark.parametrize("src,dst", [("I", "G"), ("G", "I")])
def test_deletion_propagates(w, src, dst):
    w.s.seed("I", "Ann", "Lee", ["6175550118"])
    w.s.seed("I", "Bob", "Ray", ["6175550119"])
    w.settled()
    cid = next(i for i, c in w.s.data[src].items() if c.display == "Ann Lee")
    del w.s.data[src][cid]
    w.settled()
    assert w.names(src) == w.names(dst) == ["Bob Ray"]


def test_edit_beats_deletion(w):
    a = w.s.seed("I", "Ann", "Lee", ["6175550118"])
    w.s.seed("I", "Bob", "Ray", ["6175550119"])
    w.settled()
    g = next(i for i, c in w.s.data["G"].items() if c.display == "Ann Lee")
    del w.s.data["G"][g]
    w.s.edit("I", a, job_title="CEO")
    w.settled()
    assert w.names("G") == ["Ann Lee", "Bob Ray"]


def test_new_server_id_is_not_a_deletion(w):
    w.s.seed("I", "Ann", "Lee", ["6175550118"])
    w.settled()
    (old_id, c), = w.s.data["G"].items()
    w.s.data["G"] = {"fresh": replace(c, id="fresh")}
    plan, _ = w.sync()
    assert not plan.deletes and not plan.has_changes
    assert w.names("I") == ["Ann Lee"]


@pytest.mark.parametrize("box", ["I", "G"])
def test_edits_flow_both_ways(w, box):
    w.s.seed("I", "Ann", "Lee", ["6175550118", "6175550119"], ["a@x.com"])
    w.settled()
    (cid, c), = w.s.data[box].items()
    w.s.edit(box, cid, phones=[c.phones[0], Item("2125551234")], organization="Acme")
    w.settled()
    for b in "IG":
        (_, c), = w.s.data[b].items()
        assert {p.value for p in c.phones} == {"+16175550118", "+12125551234"}
        assert c.organization == "Acme"


def test_simultaneous_edits_to_different_fields_both_survive(w):
    a = w.s.seed("I", "Ann", "Lee", ["6175550118"])
    w.settled()
    g, = w.s.data["G"]
    w.s.edit("I", a, nickname="Annie")
    w.s.edit("G", g, organization="Acme")
    w.settled()
    for b in "IG":
        (_, c), = w.s.data[b].items()
        assert (c.nickname, c.organization) == ("Annie", "Acme")


def test_field_dropped_by_server_is_not_a_user_deletion(w):
    w.s.on_write = lambda c: replace(c, department="", phones=c.phones[:1])
    w.s.seed("I", "Ann", "Lee", ["+16175550118", "+16175550119"], department="Ops")
    w.sync()
    w.sync()      # quick second run, as RunAtLoad does
    w.expire()
    w.sync()
    w.sync()
    (_, c), = w.s.data["I"].items()
    assert c.department == "Ops" and len(c.phones) == 2
    assert not w.plan().has_changes


def test_failed_write_is_retried_not_deleted(w):
    w.s.seed("I", "Ann", "Lee", ["6175550118"])
    w.s.seed("I", "Bob", "Ray", ["6175550119"])
    w.s.fail_on = {"Ann Lee"}
    _, failures = w.sync()
    assert len(failures) == 1 and w.names("G") == ["Bob Ray"]
    w.s.fail_on = set()
    w.settled()
    assert w.names("I") == w.names("G") == ["Ann Lee", "Bob Ray"]


def test_empty_account_stops_the_run(w):
    w.s.seed("I", "Ann", "Lee", ["6175550118"])
    w.settled()
    w.s.data["G"] = {}
    with pytest.raises(SyncError):
        w.plan()


def test_planning_does_not_write(w):
    w.s.seed("I", "Ann", "Lee", ["6175550118"])
    before = json.dumps(w.s.data, default=lambda c: c.__dict__)
    lines = []
    sc.report(w.plan(), lines.append)
    sc.report(w.plan(sc.STANDARDIZE), lines.append)
    assert json.dumps(w.s.data, default=lambda c: c.__dict__) == before
    assert any(l.startswith("ADD") for l in lines) and any("+16175550118" in l for l in lines)


@pytest.mark.parametrize("seed", range(150))
def test_random_histories_converge(seed):
    """Any mix of edits, additions and deletions ends mirrored, stable and complete."""
    rnd, w = random.Random(seed), World()
    num = lambda: f"{rnd.choice(['617', '212'])}555{rnd.randint(0, 9999):04d}"
    for _ in range(8):
        w.s.seed(rnd.choice("IG"), rnd.choice("ABCDEF") * 3, rnd.choice(["Lee", "Ray", ""]),
                 [num() for _ in range(rnd.randint(1, 2))])
    w.settled()
    for _ in range(4):
        for _ in range(3):
            box = rnd.choice("IG")
            cid = rnd.choice(list(w.s.data[box]))
            act = rnd.random()
            if act < .3 and len(w.s.data[box]) > 3:
                del w.s.data[box][cid]
            elif act < .6:
                w.s.seed(box, rnd.choice("UVWXYZ") * 3, "Kim", [num()])
            else:
                w.s.edit(box, cid, phones=[Item(num())], nickname=rnd.choice(["", "Q", "R"]))
        w.settled()
        shape = lambda b: sorted(json.dumps(c.snapshot()) for c in w.s.data[b].values())
        assert shape("I") == shape("G")


# ---- guards in run()

class RunStore(FakeStore):
    backups = 0
    ensure_access = lambda self: None
    containers = lambda self: [("I", "iCloud", 3), ("G", "Google", 3), ("L", "On My Mac", 1)]
    load = lambda self, cid, extras=False: list(self.data[cid].values())

    def backup(self, containers):
        self.backups += 1


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(sc, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(sc, "BACKUP_DIR", tmp_path / "backups")


def go(store, *argv):
    return sc.run(sc.parse_args(argv), store)


def test_run_guards(paths, capsys):
    s = RunStore()
    for i in range(30):
        s.seed("I", f"P{i}", "Lee", [f"61755501{i:02d}"])
    go(s, "--apply", "--scheduled")
    go(s)  # the default is a dry run
    out = capsys.readouterr().out
    assert "Contacts to add to Google" in out and "nothing was changed" in out
    go(s, "--dry-run")
    assert not s.data["G"] and not s.backups and not sc.STATE_PATH.exists()
    go(s, "--apply")
    assert len(s.data["G"]) == 30 and s.backups == 1
    assert sc.STATE_PATH.stat().st_mode & 0o777 == 0o600
    go(s, "--apply", "--scheduled")
    assert s.backups == 1  # no changes, no new backup
    for cid in list(s.data["G"])[:11]:
        del s.data["G"][cid]
    with pytest.raises(SyncError, match="11 deletions"):
        go(s, "--apply", "--scheduled")
    go(s, "--max-deletes", "11")  # still only a preview
    assert len(s.data["I"]) == 30
    go(s, "--apply", "--max-deletes", "11")
    assert len(s.data["I"]) == 19 and s.backups == 2


@pytest.mark.parametrize("argv,answer,want", [
    (["--prefer", "google"], None, "New Co"),
    (["--prefer", "icloud"], None, "Old Co"),
    ([], "g", "New Co"),
    ([], "iCloud", "Old Co"),
    ([], "", None),
])
def test_one_choice_settles_all_disagreements(paths, monkeypatch, capsys, argv, answer, want):
    s = RunStore()
    for n in ("Ann", "Bob"):
        s.seed("I", n, "Lee", [], [f"{n}@x.com"], organization="Old Co", job_title="Old")
        s.seed("G", n, "Lee", [], [f"{n}@x.com"], organization="New Co")
    asked = []
    monkeypatch.setattr("builtins.input", lambda q: asked.append(q) or answer)
    monkeypatch.setattr(sc.sys.stdin, "isatty", lambda: True, raising=False)
    go(s, *argv)
    assert not asked and "2 field(s) differ" in capsys.readouterr().out
    go(s, "--apply", *argv)
    assert len(asked) == (not argv)
    if want is None:
        assert not s.backups and not sc.STATE_PATH.exists()
        assert {c.organization for c in s.data["G"].values()} == {"New Co"}
        return
    for box in "IG":
        # the job title is only filled in on one side, so nothing is lost
        assert {(c.organization, c.job_title) for c in s.data[box].values()} == {(want, "Old")}


def test_scheduled_run_never_asks(paths, monkeypatch):
    s = RunStore()
    s.seed("I", "Ann", "Lee", ["6175550100"], organization="A")
    s.seed("G", "Ann", "Lee", ["6175550100"], organization="A")
    go(s, "--apply")
    for box, org in (("I", "B"), ("G", "C")):
        s.edit(box, next(iter(s.data[box])), organization=org)
    monkeypatch.setattr(sc.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda q: pytest.fail("asked"))
    go(s, "--apply", "--scheduled", "--prefer", "google")
    assert {c.organization for b in "IG" for c in s.data[b].values()} == {"C"}


def snapshot(s, box):
    return json.dumps(s.data[box], default=lambda c: c.__dict__, sort_keys=True)


@pytest.mark.parametrize("direction,src,dst", [("to-google", "I", "G"), ("to-icloud", "G", "I")])
def test_one_way_only_writes_to_the_target(paths, direction, src, dst):
    s = RunStore()
    s.seed(src, "Ann", "Lee", ["617-555-0100"], ["ann@x.com"], organization="Src Co",
           extras={"postalAddresses": ("1 main st",), "imageData": ("photo",)})
    s.seed(dst, "Ann", "Lee", ["6175550100"], organization="Dst Co",
           extras={"postalAddresses": ("2 side st",), "birthday": ("1980/1/2",)})
    s.seed(src, "Bob", "Ray", ["617-555-0101"])
    s.seed(dst, "Cat", "Poe", ["617-555-0102 x5"])
    before = snapshot(s, src)
    argv = ["--direction", direction, "--prefer", {"I": "icloud", "G": "google"}[dst]]
    go(s, *argv)
    assert snapshot(s, src) == before and not s.backups
    go(s, "--apply", *argv)
    assert snapshot(s, src) == before  # the old account is never touched
    assert s.backups == 1 and not sc.STATE_PATH.exists()
    out = {c.display: c for c in s.data[dst].values()}
    assert set(out) == {"Ann Lee", "Bob Ray", "Cat Poe"}
    ann = out["Ann Lee"]
    assert ann.organization == "Dst Co" and ann.emails[0].value == "ann@x.com"
    assert ann.extras == {"postalAddresses": ("2 side st", "1 main st"),
                          "imageData": ("photo",), "birthday": ("1980/1/2",)}
    assert out["Cat Poe"].phones[0].value == "617-555-0102 x5"  # syncing rewrites nothing
    go(s, "--apply", *argv)
    assert s.backups == 1  # nothing left to do


def test_one_way_after_two_way_never_deletes(paths):
    s = RunStore()
    s.seed("I", "Ann", "Lee", ["6175550100"])
    s.seed("I", "Bob", "Ray", ["6175550101"])
    go(s, "--apply")
    s.data["G"].popitem()
    go(s, "--apply", "--direction", "to-google")
    assert len(s.data["I"]) == len(s.data["G"]) == 2
    go(s, "--apply")  # the two-way sync picks up again without a deletion
    assert len(s.data["I"]) == len(s.data["G"]) == 2


def test_skipped_changes_are_left_for_next_time(w):
    w.s.seed("I", "Ann", "Lee", ["6175550100"])
    w.s.seed("I", "Bob", "Ray", ["6175550101"])
    w.settled()
    g = next(i for i, c in w.s.data["G"].items() if c.display == "Ann Lee")
    del w.s.data["G"][g]
    plan = w.plan()
    assert len(plan.deletes) == 1
    for p in plan.pairs:
        p.skip = True
    assert not plan.has_changes
    sc.apply_plan(plan, w.s, CONTAINERS, w._save)
    assert w.names("I") == ["Ann Lee", "Bob Ray"]
    assert len(w.plan().deletes) == 1  # still offered, not forgotten


def test_background_mode_must_be_explicit():
    with pytest.raises(SystemExit):
        sc.parse_args(["--scheduled"])
    with pytest.raises(SystemExit):
        sc.parse_args(["--apply", "--dry-run"])
    for other in (["--direction", "to-google"], ["--apply", "--scheduled"]):
        with pytest.raises(SystemExit):
            sc.parse_args(["--standardize", *other])


def test_summary_counts(w):
    w.s.seed("I", "Ann", "Lee", ["6175550118", "2125551234"])
    w.s.seed("G", "Bob", "Ray", ["612 345 678", "+34 611111111", "00441234567890", "911"])
    w.s.seed("I", "Cat", "Poe", ["617-555-0100 x9"])
    lines = []
    sc.report(w.plan(), lines.append, dry_run=True)
    tail = {l[2:40].strip(): int(l[40:]) for l in lines[lines.index("Summary") + 1:]}
    assert (tail["Contacts to add to iCloud"], tail["Contacts to add to Google"]) == (1, 2)
    assert tail["Phone numbers to give +1 in iCloud"] == tail["Extensions to fix in iCloud"] == 0
    lines.clear()
    sc.report(w.plan(sc.STANDARDIZE), lines.append, dry_run=True)
    tail = {l[2:40].strip(): int(l[40:]) for l in lines[lines.index("Summary") + 1:]}
    assert tail["Phone numbers to give +1 in iCloud"] == 2
    assert tail["Extensions to fix in iCloud"] == 1
    assert (tail["Contacts to add to iCloud"], tail["Contacts to add to Google"]) == (0, 0)
    assert tail["Contacts to delete from iCloud"] == 0
    assert tail["Numbers left without a country code"] == 1
    assert any(l.startswith("SKIP    Bob Ray: 612 345 678") for l in lines)


def test_account_detection():
    two = [("I", "iCloud", 3), ("G", "me@gmail.com", 3)]
    assert sc.choose_containers(two, {}) == CONTAINERS
    vague = [("I", "Card", 3), ("G", "Address Book", 3)]
    with pytest.raises(SyncError, match="set-accounts"):
        sc.choose_containers(vague, {})
    assert sc.choose_containers(vague, CONTAINERS) == CONTAINERS


# ---- real Apple objects, in memory only

@pytest.fixture
def apple():
    pytest.importorskip("Contacts")
    return sc.AppleStore()


def apple_card(C):
    m = C.CNMutableContact.alloc().init()
    m.setGivenName_("Ann")
    m.setFamilyName_("Lee")
    lv = C.CNLabeledValue.labeledValueWithLabel_value_
    ph = C.CNPhoneNumber.phoneNumberWithStringValue_
    m.setPhoneNumbers_([lv(C.CNLabelPhoneNumberMobile, ph("617-555-0118")),
                        lv("boat", ph("+34 612345678"))])
    m.setEmailAddresses_([lv(C.CNLabelHome, "ann@x.com")])
    addr = C.CNMutablePostalAddress.alloc().init()
    addr.setCity_("Madrid")
    m.setPostalAddresses_([lv(C.CNLabelHome, addr)])
    m.setImageData_(b"\xff\xd8\xff\xe0fakejpeg" * 20)
    return m


def test_apple_update_keeps_labels_and_untouched_values(apple):
    m = apple_card(apple.C)
    c = apple._to_contact(m)
    new = replace(sc._normalized(c, False), organization="Acme")
    new.emails = new.emails + [Item("new@x.com", "_$!<Work>!$_")]
    saved = []
    apple._save = saved.append
    apple.update(c, new)
    out = saved[0].updatedContacts()
    out = (out.allObjects() if hasattr(out, "allObjects") else out)[0]
    assert [(v.label(), v.value().stringValue()) for v in out.phoneNumbers()] == [
        (apple.C.CNLabelPhoneNumberMobile, "+16175550118"), ("boat", "+34612345678")]
    assert out.phoneNumbers()[1].identifier() == m.phoneNumbers()[1].identifier()
    assert [v.value() for v in out.emailAddresses()] == ["ann@x.com", "new@x.com"]
    assert out.organizationName() == "Acme" and out.givenName() == "Ann"


def test_apple_update_fills_in_missing_details(apple):
    C, source = apple.C, apple_card(apple.C)
    b = C.NSDateComponents.alloc().init() if hasattr(C, "NSDateComponents") else None
    if b is not None:
        b.setMonth_(3)
        b.setDay_(4)
        source.setBirthday_(b)
    target = C.CNMutableContact.alloc().init()
    target.setGivenName_("Ann")
    addr = C.CNMutablePostalAddress.alloc().init()
    addr.setStreet_("1 Main St.")
    addr.setCity_("Boston")
    target.setPostalAddresses_([C.CNLabeledValue.labeledValueWithLabel_value_("home", addr)])
    old, src = apple._to_contact(target), apple._to_contact(source)
    old.extras, src.extras = apple._extras(target), apple._extras(source)
    assert src.extras["imageData"] == ("photo",) and src.extras["postalAddresses"] == ("madrid",)
    if b is not None:
        assert src.extras["birthday"] == ("-/3/4",)
    new = replace(old, extras=sc._add_missing_extras(old, src))
    assert "add address" in sc.describe(old, new) and "add photo" in sc.describe(old, new)
    saved = []
    apple._save = saved.append
    apple._full_card = lambda cid: apple.objects.get(cid, source)
    apple.update(old, new, src.id)
    out = saved[0].updatedContacts()
    out = (out.allObjects() if hasattr(out, "allObjects") else out)[0]
    assert [v.value().city() for v in out.postalAddresses()] == ["Boston", "Madrid"]
    assert bytes(out.imageData()) == bytes(source.imageData())
    if b is not None:
        assert (out.birthday().month(), out.birthday().day()) == (3, 4)


def test_apple_copy_carries_extra_fields(apple):
    m = apple_card(apple.C)
    out = apple.new_card(sc._normalized(apple._to_contact(m), False), m)
    assert out.identifier() != m.identifier()
    assert out.postalAddresses()[0].value().city() == "Madrid"
    assert bytes(out.imageData()) == bytes(m.imageData())
    assert out.phoneNumbers()[0].value().stringValue() == "+16175550118"


def test_backup_vcard_restores_with_photo(apple):
    m = apple_card(apple.C)
    text = apple.vcard(m)
    cards, err = apple.C.CNContactVCardSerialization.contactsWithData_error_(
        text.encode(), None)
    assert err is None and len(cards) == 1
    assert cards[0].givenName() == "Ann" and len(cards[0].phoneNumbers()) == 2
    assert bytes(cards[0].imageData()) == bytes(m.imageData())


def test_failures_say_who_where_and_why(w):
    w.s.seed("I", "Ann", "Lee", ["6175550118"])
    w.s.fail_on = {"Ann Lee"}
    _, (f,) = w.sync()
    assert (f.name, f.action, f.side) == ("Ann Lee", "Add", "google")
    assert f.detail and f.detail in f.reason  # an unknown error is shown as it is


def test_blocked_save_is_explained():
    exc = sc.SaveError("Cocoa error 134092", "NSCocoaErrorDomain", 134092)
    assert "has a note" in sc.explain_error(exc)
    assert "134092" in sc.explain_error(sc.SaveError("Cocoa error 134092", "Other", 134092))


def test_apple_error_code_is_kept(apple):
    class Err:
        localizedDescription = lambda self: "No."
        domain = lambda self: "CNErrorDomain"
        code = lambda self: 206

    class Store:
        executeSaveRequest_error_ = lambda self, req, err: (False, Err())
    apple.store = Store()
    with pytest.raises(sc.SaveError) as e:
        apple._save(None)
    assert sc.explain_error(e.value) == "This contact is read-only."


# ---- standardizing is a task of its own

def test_sync_does_not_repeat_a_number_written_another_way(w):
    w.s.seed("I", "Ann", "Lee", ["(617) 555-0100 x307", "447400123456"])
    w.s.seed("G", "Ann", "Lee", ["6175550100307", "+44 7400 123456"])
    assert not w.plan().has_changes


def test_same_number_written_two_ways_still_matches_a_person(w):
    w.s.seed("I", "Ann", "Lee", ["(617) 555-0100 x307"])
    w.s.seed("G", "Ann", "", ["+16175550100"])
    w.settled()
    assert w.names("I") == w.names("G") == ["Ann Lee"]


def test_standardize_changes_numbers_in_both_accounts_and_nothing_else(paths):
    s = RunStore()
    s.seed("I", "Ann", "Lee", ["617-555-0100"], organization="Old Co")
    s.seed("G", "Ann", "Lee", ["6175550100"], organization="New Co")
    s.seed("I", "Bob", "Ray", ["617-555-0101"])
    s.seed("G", "Cat", "Poe", ["617-555-0102"])
    go(s, "--standardize")
    assert not s.backups
    go(s, "--apply", "--standardize")
    seen = {b: {(c.display, c.organization, c.phones[0].value) for c in s.data[b].values()}
            for b in "IG"}
    assert seen == {
        "I": {("Ann Lee", "Old Co", "+16175550100"), ("Bob Ray", "", "+16175550101")},
        "G": {("Ann Lee", "New Co", "+16175550100"), ("Cat Poe", "", "+16175550102")}}
    assert s.backups == 1 and not sc.STATE_PATH.exists()


def test_a_blocked_card_does_not_hold_up_the_other_account(w):
    a = w.s.seed("I", "Ann", "Lee", ["617-555-0100"])
    w.s.seed("G", "Ann", "Lee", ["6175550100"])
    real = w.s.update

    def update(old, new, source_id=None):
        if old.id == a:
            raise RuntimeError("blocked")
        real(old, new, source_id)
    w.s.update = update
    (f,) = w.standardize()
    assert f.side == "icloud" and w.phones("G") == ["+16175550100"]
    assert not w.plan().has_changes  # the difference in writing is not a reason to sync


@pytest.mark.parametrize("keep,gone", ["IG", "GI"])
def test_deletion_still_carries_over_after_standardizing(w, keep, gone):
    """Rewriting a number must not look like the user editing the card."""
    w.s.seed("I", "Ann", "Lee", ["617-555-0100 x5"])
    w.s.seed("G", "Ann", "Lee", ["61755501005"])
    w.s.seed("I", "Bob", "Ray", ["6175550101"])
    w.settled()
    cid = next(i for i, c in w.s.data[gone].items() if c.display == "Ann Lee")
    del w.s.data[gone][cid]
    w.settled()
    assert w.names(keep) == w.names(gone) == ["Bob Ray"]


def test_a_number_edited_since_the_sync_is_still_an_edit(w):
    w.s.seed("I", "Ann", "Lee", ["6175550100"])
    w.settled()
    (cid, _), = w.s.data["I"].items()
    w.s.edit("I", cid, phones=[Item("2125550199")])
    w.standardize()
    w.settled()
    assert w.phones("I") == w.phones("G") == ["+12125550199"]


# ---- contacts without a phone or email

@pytest.mark.parametrize("direction", sc.DIRECTIONS)
def test_contacts_without_phone_or_email_are_ignored(w, direction):
    w.s.seed("I", "Ann", "Lee", [], organization="Acme")
    w.s.seed("G", "Bob", "Ray")
    w.s.seed("I", "Cat", "Poe", [], nickname="C")  # in both, and different
    w.s.seed("G", "Cat", "Poe", [], nickname="Kit")
    w.s.seed("I", "Dan", "")
    w.s.seed("G", "Dan", "")
    plan = w.plan(direction)
    assert not plan.has_changes and not plan.warnings and not plan.separate
    assert len(plan.ignored) == 6


def test_empty_card_is_filled_in_rather_than_duplicated(w):
    w.s.seed("I", "Ann", "Lee", ["6175550100"])
    w.s.seed("G", "Ann", "Lee")
    w.settled()
    assert w.names("G") == ["Ann Lee"] and w.phones("G") == ["+16175550100"]


def test_emptied_card_never_deletes_its_partner(w):
    w.s.seed("I", "Ann", "Lee", ["6175550100"])
    w.settled()
    (i, _), = w.s.data["I"].items()
    w.s.edit("I", i, phones=[])
    w.settled()  # removing the number carries over; the cards stay
    assert w.names("I") == w.names("G") == ["Ann Lee"]
    w.s.data["G"].clear()
    w.s.seed("G", "Bob", "Ray", ["6175550101"])
    assert not w.plan().deletes


def test_contents_shows_what_a_card_holds():
    c = Contact(organization="Acme", job_title="CEO",
                extras={"imageData": ("photo",), "postalAddresses": ("1 main st",)})
    assert sc.contents(c) == "organization: Acme; job title: CEO; address: 1 main st; photo"
    assert "note" in sc.contents(Contact())


def test_log_says_what_was_saved_and_why_the_rest_failed(w, caplog):
    w.s.seed("I", "Ann", "Lee", ["617-555-0100"])
    w.s.seed("I", "Bob", "Ray", ["617-555-0101"])
    w.s.seed("G", "Cat", "Poe", ["617-555-0102"])
    real = w.s.update

    def update(old, new, source_id=None):
        if new.display == "Ann Lee":
            raise sc.SaveError("Cocoa error", "NSCocoaErrorDomain", 134092)
        real(old, new, source_id)
    w.s.update = update
    with caplog.at_level("INFO", logger=sc.log.name):
        w.standardize()
    text = caplog.text
    assert "SAVED   [iCloud] update Bob Ray" in text and "SAVED   [Google] update Cat Poe" in text
    assert "FAILED  [iCloud] update Ann Lee" in text and "NSCocoaErrorDomain 134092" in text
    assert "RESULT  iCloud: 1 saved, 1 failed" in text and "RESULT  Google: 1 saved, 0 failed" in text
    assert "REASON  1 x Blocked by macOS" in text


def test_a_change_the_server_undoes_is_reported(w):
    w.s.seed("I", "Ann", "Lee", ["617-555-0100"])
    b = w.s.seed("I", "Bob", "Ray", ["617-555-0101"])
    plan = w.plan(sc.STANDARDIZE)
    sc.apply_standardize(plan, w.s, CONTAINERS, w.state, w._save)
    cards = lambda: [list(w.s.data[x].values()) for x in "IG"]
    assert sc.not_kept(plan, *cards()) == []
    w.s.edit("I", b, phones=[Item("617-555-0101")])
    (f,) = sc.not_kept(plan, *cards())
    assert f.name == "Bob Ray" and "changed it back" in f.reason
    assert f.detail == "expected +16175550101; found 617-555-0101"
