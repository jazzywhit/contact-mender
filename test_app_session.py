"""Tests for the app's logic, using the made-up demo accounts."""
import pytest

import contact_mender as engine
from contact_mender import SyncError
from contact_mender_app.demo import DemoStore
from contact_mender_app.session import ScanOutdated, Session, rows, totals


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
    assert (f.icloud, f.google, f.both, f.only_icloud, f.only_google) == (6, 6, 2, 4, 4)
    assert f.possible_duplicates == 1  # Matt / Matthew
    assert s.store.backups == 0


@pytest.mark.parametrize("direction,target,other", [
    ("to-google", "Google", "I"), ("to-icloud", "iCloud", "G")])
def test_one_way(s, direction, target, other):
    before = dict(s.store.data[other])
    plan = s.plan(direction, target.lower(), True)
    assert {where for _, _, where in totals(plan)} == {target}
    assert {r["account"] for k in ("add", "update") for r in rows(plan)[k]} == {target}
    assert s.apply(plan, direction) == 0
    assert s.store.data[other] == before and s.store.backups == 1 and not s.store.state
    s.scan()
    assert not totals(s.plan(direction, target.lower(), True))


def test_two_way(s):
    assert s.apply(s.plan("two-way", "google", True), "two-way") == 0
    f = s.scan()
    assert f.both == f.icloud == f.google == 10
    assert not totals(s.plan("two-way", "google", True))
    assert s.store.state["pairs"]


def test_left_out_contact_is_not_written(s):
    plan = s.plan("to-google", "google", True)
    row = next(r for r in rows(plan)["add"] if r["name"] == "Chloe Park")
    row["pair"].skip = True
    seen = []
    s.apply(plan, "to-google", lambda done, total: seen.append((done, total)))
    assert "Chloe Park" not in {c.display for c in s.store.data["G"].values()}
    assert seen[-1][0] == seen[-1][1] == len(plan.pairs)
    assert next(r for r in rows(plan)["add"] if r["name"] == "Chloe Park")["include"] == "No"


def test_change_after_scan_stops_everything(s):
    plan = s.plan("two-way", "google", True)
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
    assert s.scan().icloud == 6
