"""Tests for the app's logic, using the made-up demo accounts."""
import pytest

import contact_mender as engine
from contact_mender import SyncError
from contact_mender_app.demo import DemoStore
from contact_mender_app.session import ScanOutdated, Session, failure_rows, rows, totals


@pytest.fixture
def s():
    store = DemoStore()
    store.delay = 0
    session = Session(store, store.save_state, store.read_state, config={})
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
    assert next(r for r in rows(plan)["add"] if r["name"] == "Chloe Park")["include"] == "No"


def test_change_after_scan_stops_everything(s):
    plan = s.plan("two-way", "google")
    s.store.data["G"].popitem()
    with pytest.raises(ScanOutdated):
        s.apply(plan, "two-way")
    assert s.store.backups == 0


def test_unknown_accounts_can_be_chosen():
    store = DemoStore()
    store.containers = lambda: [("I", "Card", 3), ("G", "", 3)]
    s = Session(store, config={})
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
    s = Session(store, store.save_state, store.read_state, config={})
    s.find_accounts()
    s.scan()
    listed = failure_rows(s.apply(s.plan(direction, "google"), direction))
    assert [(r["name"], r["account"], r["action"]) for r in listed] == [
        ("Jonah Weiss", a, "Update") for a in accounts]
    assert "note" in listed[0]["reason"] and "134092" in listed[0]["reason"]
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


@pytest.mark.parametrize("direction", ["to-google", "two-way"])
def test_ignored_contacts_are_listed_with_their_contents(s, direction):
    assert s.facts.ignored == 2
    listed = {r["name"]: r["change"] for r in rows(s.plan(direction))["ignored"]}
    assert listed["Lena Fox"] == "organization: Fox Design; photo"
    assert listed["Kurt Vale"].startswith("Only a name")
