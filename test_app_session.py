"""Tests for the app's logic, using the made-up demo accounts."""
import pytest

import contact_mender as engine
from contact_mender import SyncError
from contact_mender_app.demo import DemoContactsApp, DemoStore
from contact_mender_app.session import (
    ScanOutdated, Session, apply_label, confirm_label, failure_rows, ignored_rows, number_changes, rows, totals,
    work_sentence)


@pytest.fixture
def s():
    store = DemoStore()
    store.delay = 0
    session = Session(store, store.save_state, store.read_state, config={},
                contacts_app=DemoContactsApp(store))
    assert session.find_accounts()
    session.facts = session.scan()
    return session


def test_scan_reports_facts_and_writes_nothing(s):
    f = s.facts
    assert (f.icloud, f.google, f.both, f.only_icloud, f.only_google) == (7, 8, 2, 4, 5)
    assert f.possible_duplicates == 1  # Matt / Matthew
    assert s.store.backups == 0


@pytest.mark.parametrize("direction,target,other", [
    ("to-google", "Google", "I"), ("to-icloud", "iCloud", "G")])
def test_one_way(s, direction, target, other):
    before = dict(s.store.data[other])
    plan = s.plan(direction, target.lower())
    assert {where for _, _, where in totals(plan)} == {target}
    assert {r["account"] for k in ("add", "update") for r in rows(plan)[k]} == {target}
    assert s.apply(plan, direction) == []
    assert s.store.data[other] == before and s.store.backups == 1 and not s.store.state
    s.scan()
    assert not totals(s.plan(direction, target.lower()))


def test_two_way(s):
    assert s.apply(s.plan("two-way", "google"), "two-way") == []
    f = s.scan()
    assert f.both == 11 and f.icloud == f.google == 12
    assert not totals(s.plan("two-way", "google"))
    assert s.store.state["pairs"]


@pytest.mark.parametrize("direction", ["to-google", "to-icloud", "two-way"])
def test_syncing_rewrites_no_number(s, direction):
    before = {i.uid: i.value for box in s.store.data.values() for c in box.values()
              for i in c.phones}
    plan = s.plan(direction, "google")
    assert not plan.no_code and not any("foreign" in w for w in plan.warnings)
    for p in plan.pairs:
        for side in engine.SIDES:
            if p.new[side]:
                assert {i.value for i in p.new[side].phones} <= set(before.values())
                assert all(before[i.uid] == i.value for i in p.new[side].phones if i.uid)
    assert s.apply(plan, direction) == []
    s.scan()
    assert not totals(s.plan(direction, "google"))


def test_left_out_contact_is_not_written(s):
    plan = s.plan("to-google", "google")
    row = next(r for r in rows(plan)["add"] if r["name"] == "Chloe Park")
    row["pair"].skip = True
    seen = []
    s.apply(plan, "to-google", lambda done, total: seen.append((done, total)))
    assert "Chloe Park" not in {c.display for c in s.store.data["G"].values()}
    assert seen[-1][0] == seen[-1][1] == len(plan.pairs)
    assert next(r for r in rows(plan)["add"] if r["name"] == "Chloe Park")["pair"].skip


def test_change_after_scan_stops_everything(s):
    plan = s.plan("two-way", "google")
    s.store.data["G"].popitem()
    with pytest.raises(ScanOutdated):
        s.apply(plan, "two-way")
    assert s.store.backups == 0


def test_unknown_accounts_can_be_chosen():
    store = DemoStore()
    store.containers = lambda: [("I", "Card", 3), ("G", "", 3)]
    s = Session(store, config={},
                contacts_app=DemoContactsApp(store))
    assert not s.find_accounts()
    a, b = s.account_choices().values()
    with pytest.raises(SyncError):
        s.set_accounts(a, a)
    s.set_accounts(a, b)
    assert s.scan().icloud == 7


@pytest.mark.parametrize("direction,accounts", [("to-google", ["Google"]),
                                                ("to-icloud", ["iCloud"])])
def test_failures_are_listed_and_the_rest_is_applied(direction, accounts):
    store = DemoStore(blocked=True)
    store.delay = 0
    s = Session(store, store.save_state, store.read_state, config={},
                contacts_app=DemoContactsApp(store))
    s.find_accounts()
    s.scan()
    listed = failure_rows(s.apply(s.plan(direction, "google"), direction))
    assert [(r["name"], r["account"], r["action"]) for r in listed] == [
        ("Jonah Weiss", a, "Update") for a in accounts]
    assert "note" in listed[0]["reason"]
    # The demo's iCloud card is known to have a note, so nothing was tried and no error came back.
    assert ("134092" in listed[0]["reason"]) == (accounts == ["Google"])
    s.scan()
    left = [r["name"] for tab in ("add", "update") for r in
            rows(s.plan(direction, "google"))[tab]]
    assert left == ["Jonah Weiss"]


@pytest.mark.parametrize("first", ["to-google", "to-icloud", "two-way", None])
def test_sync_then_standardize_then_nothing_left(s, first):
    if first:
        assert s.apply(s.plan(first), first) == []
        s.scan()
    people = {b: {c.display for c in v.values()} for b, v in s.store.data.items()}
    plan = s.plan("standardize")
    assert {(a, where) for _, a, where in totals(plan)} == {
        ("update in", "iCloud"), ("update in", "Google")}
    assert s.apply(plan, "standardize") == []
    assert {b: {c.display for c in v.values()} for b, v in s.store.data.items()} == people
    assert s.scan().numbers_to_fix == 0
    assert not totals(s.plan("standardize"))
    if first:
        assert not totals(s.plan(first))
    ben = next(c for c in s.store.data["G"].values() if c.display == "Ben Okafor")
    assert [p.value for p in ben.phones] == ["+16175550102"]


def test_ignored_contacts_are_listed_with_their_contents(s):
    assert s.facts.ignored == 2
    listed = {r["name"]: r["change"] for r in ignored_rows(s.ignored)}
    assert listed["Lena Fox"] == "organization: Fox Design; photo"
    assert listed["Kurt Vale"].startswith("Only a name")


def test_each_task_says_what_it_would_do(s):
    offers = s.offers()
    assert list(offers) == ["to-google", "to-icloud", "two-way", "standardize"]
    for task, parts in offers.items():
        assert parts == totals(s.plan(task, "icloud" if task == "to-icloud" else "google"))
    assert not s.store.backups

    def broken(containers):
        raise SyncError("The accounts changed.")
    s._read_state = broken
    offers = s.offers()  # one task that can't be done doesn't hide the others
    assert offers["two-way"] == "The accounts changed." and offers["to-google"]


def test_wording():
    parts = [(1200, "add to", "Google"), (3, "update in", "Google"), (1, "delete from", "iCloud")]
    assert work_sentence(parts) == "Adds 1,200 and updates 3 in Google. Deletes 1 in iCloud."
    assert apply_label(parts) == "Add 1,200, Update 3, Delete 1 Contacts"
    assert apply_label([(9, "update in", "iCloud"), (9, "update in", "Google")]) == (
        "Update 18 Contacts")
    assert apply_label([(1, "update in", "iCloud")]) == "Update 1 Contact"
    assert apply_label([]) == "Nothing to Change"


def test_standardizing_lists_each_number_now_and_after(s):
    listed = [(r["name"], r["account"], r["now"], r["after"])
              for r in rows(s.plan("standardize"))["numbers"]]
    assert ("Ben Okafor", "iCloud", "617-555-0102 x307", "+16175550102") in listed
    assert ("Ben Okafor", "Google", "6175550102307", "+16175550102") in listed
    assert len(listed) == s.facts.numbers_to_fix


def test_removed_and_split_numbers_are_shown():
    old = engine.Contact(phones=[engine.Item("617-555-0100", "", "a"),
                                 engine.Item("617-555-0100 x5", "", "b"),
                                 engine.Item("(212) 555-0101; (212) 555-0102", "", "c")])
    assert number_changes(old, engine._normalized(old, True)) == [
        ("617-555-0100", "+16175550100"),
        ("617-555-0100 x5", "Removed: already on this contact"),
        ("(212) 555-0101; (212) 555-0102", "+12125550101"),
        ("(second number in the same field)", "+12125550102")]


def test_overview_details_leave_out_zeros(s):
    assert s.facts.details() == [
        "4 only in iCloud", "5 only in Google", "1 possible duplicate, left alone",
        "2 contacts ignored, without a phone or email"]
    s.apply(s.plan("two-way"), "two-way")
    assert s.scan().details() == ["2 contacts ignored, without a phone or email"]


def test_the_confirming_button_says_what_it_does():
    assert confirm_label([(18, "update in", "iCloud")]) == "Update 18"
    assert confirm_label([(1, "delete from", "Google")]) == "Delete 1"
    assert confirm_label([(4, "add to", "Google"), (3, "update in", "Google")]) == "Apply Changes"
