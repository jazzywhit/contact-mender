"""The Contacts app route. A stand-in replaces the real app, so no contact is ever opened."""
import json
import subprocess
from dataclasses import replace

import pytest

from contact_mender import Contact, Item, SyncError
from contact_mender_app import contacts_app as ca
from contact_mender_app.demo import DemoContactsApp, DemoStore
from contact_mender_app.session import Session

# Imitates how JavaScript for Automation exposes the Contacts app.
FAKE = r"""
function fakeApp(state) {
  const items = kind => {
    const at = i => new Proxy({}, {
      get: (_, k) => k === 'value' ? () => state[kind][i].value : undefined,
      set: (_, k, v) => { if (state.refuse === v) throw new Error('refused');
                          if (!state.ignore) state[kind][i][k] = v; return true; }});
    return new Proxy({}, {get: (_, k) => {
      if (k === 'value') return () => state[kind].map(x => x.value);
      if (k === 'id') return () => state[kind].map(x => x.id);
      if (k === 'push') return x => state[kind].push(Object.assign({id: 'new'}, x));
      return at(Number(k)); }});
  };
  const person = new Proxy({}, {
    get: (_, k) => { if (k === 'id') return () => { if (state.missing) throw new Error('gone');
                                                   return 'c1'; };
                     if (k === 'phones' || k === 'emails') return items(k);
                     return () => k in state ? state[k] : null; },
    set: (_, k, v) => { state[k] = v; return true; }});
  return {people: {byId: () => person}, Phone: x => x, Email: x => x,
          save: () => { state.saves = (state.saves || 0) + 1; }};
}
"""


def card(phones=(), emails=(), **kw):
    return Contact(id="c1", name=("", "Ann", "", "Lee", ""),
                   phones=[Item(v, "", f"p{n}") for n, v in enumerate(phones)],
                   emails=[Item(v, "", f"e{n}") for n, v in enumerate(emails)], **kw)


def run(job, **state):
    """Run the real script against the stand-in. Returns (error, the state afterwards)."""
    state = {"phones": [], "emails": [], "note": "keep me"} | state
    js = ca.CHANGE + FAKE + (
        f"const state = {json.dumps(state)}; let error = '';"
        f"try {{ change(fakeApp(state), {json.dumps(job)}); }} catch (e) {{ error = e.message; }}"
        "JSON.stringify([error, state]);")
    out = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", js],
                         capture_output=True, text=True, timeout=30)
    assert not out.returncode, out.stderr
    return json.loads(out.stdout)


def change_first(old, value):
    return replace(old, phones=[replace(old.phones[0], value=value), *old.phones[1:]])


def test_number_is_changed_in_place_and_the_note_is_left_alone():
    old = card(["617-555-0100", "911"])
    error, s = run(ca.make_job(old, change_first(old, "+16175550100")), phones=[
        {"id": "p0", "label": "work", "value": "617-555-0100"}, {"id": "p1", "value": "911"}])
    assert not error and s["saves"] == 1 and s["note"] == "keep me"
    assert s["phones"] == [{"id": "p0", "label": "work", "value": "+16175550100"},
                           {"id": "p1", "value": "911"}]


def test_number_is_found_by_value_if_the_ids_differ():
    old = card(["617-555-0100", "617-555-0100"])
    new = replace(old, phones=[replace(i, value="+16175550100") for i in old.phones])
    error, s = run(ca.make_job(old, new), phones=[
        {"id": "x", "value": "\u202a617-555-0100\u202c"}, {"id": "y", "value": "617-555-0100"}])
    assert not error and [p["value"] for p in s["phones"]] == ["+16175550100"] * 2


def test_names_details_and_additions():
    old = card(["1"], organization="Old")
    new = replace(old, name=("", "Ann", "B.", "Lee", ""), organization="New",
                  emails=[Item("ann@x.com")])
    error, s = run(ca.make_job(old, new), organization="Old", phones=[{"id": "p0", "value": "1"}])
    assert not error and (s["middleName"], s["organization"]) == ("B.", "New")
    assert s["emails"][0]["value"] == "ann@x.com"


@pytest.mark.parametrize("state,message", [
    ({"phones": [{"id": "p0", "value": "212-555-0199"}]}, "changed since the scan"),
    ({"phones": [], "missing": True}, "not found")])
def test_nothing_is_written_if_the_contact_is_not_as_expected(state, message):
    old = card(["617-555-0100"])
    error, s = run(ca.make_job(old, change_first(old, "+16175550100")), **state)
    assert message in error and "saves" not in s and s["phones"] == state["phones"]


def test_a_failure_half_way_puts_the_first_number_back():
    old = card(["617-555-0100", "617-555-0101"])
    new = replace(old, phones=[replace(i, value=v) for i, v in
                               zip(old.phones, ("+16175550100", "+16175550101"))])
    error, s = run(ca.make_job(old, new), refuse="+16175550101", phones=[
        {"id": "p0", "value": "617-555-0100"}, {"id": "p1", "value": "617-555-0101"}])
    assert error == "refused"
    assert [p["value"] for p in s["phones"]] == ["617-555-0100", "617-555-0101"]


def test_a_change_that_does_not_stick_is_an_error():
    old = card(["617-555-0100"])
    error, _ = run(ca.make_job(old, change_first(old, "+16175550100")), ignore=True,
                   phones=[{"id": "p0", "value": "617-555-0100"}])
    assert "did not keep" in error


def test_removals_and_photos_are_refused():
    old = card(["1", "2"])
    with pytest.raises(ca.NotSupported, match="removes"):
        ca.make_job(old, replace(old, phones=old.phones[:1]))
    with pytest.raises(ca.NotSupported, match="photo"):
        ca.make_job(old, replace(old, extras={"imageData": ("photo",)}))


@pytest.mark.parametrize("stderr,error,text", [
    ("execution error: Error: Not authorized to send Apple events to Contacts. (-1743)",
     SyncError, "Automation"),
    ("execution error: Error: Error: The contact changed since the scan. Scan again. (-2700)",
     ca.ContactsAppError, "^The contact changed since the scan. Scan again.$")])
def test_errors_are_explained(monkeypatch, stderr, error, text):
    calls = []

    def fake(args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1 if "osascript" in args[0] else 0, "", stderr)
    monkeypatch.setattr(ca.subprocess, "run", fake)
    old = card(["617-555-0100"])
    with pytest.raises(error, match=text):
        ca.ContactsApp().update(old, change_first(old, "+16175550100"))
    assert not any("617" in part for args in calls for part in args)  # only sent on stdin


# ---- from the app

@pytest.fixture
def s():
    store = DemoStore(blocked=True)
    store.delay = 0
    out = Session(store, store.save_state, store.read_state, config={},
                  contacts_app=DemoContactsApp(store))
    out.find_accounts()
    out.scan()
    return out


def test_blocked_contacts_can_be_fixed_one_first(s):
    s.apply(s.plan("two-way"), "two-way")
    s.scan()
    plan = s.plan("standardize")
    failures = s.apply(plan, "standardize")
    assert len(failures) == 2 and all(f.blocked for f in failures)
    assert s.fix_blocked(plan, "standardize", failures[:1], failures) == 1
    assert len(failures) == 1
    s.fix_blocked(plan, "standardize", list(failures), failures)
    assert not failures and s.scan().numbers_to_fix == 0 and s.check(plan) == []


def test_it_stops_when_not_allowed_or_failing_again_and_again(s):
    plan = s.plan("standardize")
    failures = s.apply(plan, "standardize")

    def no(old, new):
        raise SyncError("not allowed")
    s.contacts_app.update = no
    with pytest.raises(SyncError, match="not allowed"):
        s.fix_blocked(plan, "standardize", list(failures), failures)
    assert len(failures) == 2 and all(f.blocked for f in failures)  # can be tried again

    def broken(old, new):
        raise ca.ContactsAppError("broken")
    s.contacts_app.update = broken
    with pytest.raises(SyncError, match="5 failures"):
        s.fix_blocked(plan, "standardize", [failures[0]] * 9, failures)
    assert failures[0].reason == "broken" and not failures[0].blocked


def test_fixing_one_side_also_updates_the_other_account(s):
    plan = s.plan("two-way")
    failures = s.apply(plan, "two-way")
    (blocked,) = failures  # the first side stopped the pair, so Google was not tried
    assert blocked.pair.writes("google") and not blocked.pair.saved
    s.fix_blocked(plan, "two-way", [blocked], failures)
    assert not failures and sorted(blocked.pair.saved) == ["google", "icloud"]
    s.scan()
    assert s.check(plan) == [] and not s.offers()["two-way"]


def test_waits_once_for_contacts_to_load(monkeypatch):
    app, tries = ca.ContactsApp(), []
    app.warm_up = 0
    monkeypatch.setattr(ca.subprocess, "run", lambda *a, **k: None)

    def run(job):
        tries.append(job)
        if len(tries) == 1:
            raise ca.ContactsAppError("The contact was not found in the Contacts app.")
    app.run = run
    old = card(["617-555-0100"])
    app.update(old, change_first(old, "+16175550100"))
    app.update(old, change_first(old, "+16175550100"))
    assert len(tries) == 3


def test_the_note_is_compared_and_a_difference_stops_everything(monkeypatch, s):
    old = card(["617-555-0100"])
    new = change_first(old, "+16175550100")
    answers = iter(['{"before": "Hi", "after": "Hi"}', '{"before": "Hi", "after": ""}'])
    monkeypatch.setattr(ca.subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(
        args, 0, next(answers) if "osascript" in args[0] else "", ""))
    app = ca.ContactsApp()
    assert app.update(old, new) == {"before": "Hi", "after": "Hi"}
    with pytest.raises(ca.NoteChanged, match="note is different"):
        app.update(old, new)

    plan = s.plan("standardize")
    failures = s.apply(plan, "standardize")
    tried = []

    def changed(old, new):
        tried.append(old.id)
        raise ca.NoteChanged({"before": "Hi", "after": ""})
    s.contacts_app.update = changed
    with pytest.raises(SyncError):
        s.fix_blocked(plan, "standardize", list(failures), failures)
    assert len(tried) == 1 and s.note["after"] == ""
    assert not failures[0].blocked and failures[1].blocked  # the first one is not repeated


def test_the_real_script_returns_the_note():
    old = card(["1"])
    js = ca.CHANGE + FAKE + (
        "const state = {phones: [{id: 'p0', value: '1'}], emails: [], note: 'Two\\nlines'};"
        f"change(fakeApp(state), {json.dumps(ca.make_job(old, change_first(old, '2')))});")
    out = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", js],
                         capture_output=True, text=True, timeout=30)
    assert json.loads(out.stdout) == {"before": "Two\nlines", "after": "Two\nlines"}, out.stderr


def test_a_long_run_can_be_stopped(s):
    plan = s.plan("standardize")
    failures = s.apply(plan, "standardize")

    def progress(done, total):
        s.stop = True
    assert s.fix_blocked(plan, "standardize", list(failures), failures, progress) == 1
    assert len(failures) == 1 and failures[0].blocked  # still there to continue with


def find(app, wanted):
    js = ca.FIND + app + f"change(app, {json.dumps(wanted)});"
    return subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", js],
                          capture_output=True, text=True, timeout=30)


def test_finds_which_contacts_have_a_note_and_returns_only_ids():
    app = """const people = {id: () => ['a', 'b', 'c', 'd'],
                            note: () => ['Private words', null, '', 'x'],
                            byId: id => ({note: () => {
                                if (id === 'gone') throw new Error('none');
                                return id === 'linked' ? 'More words' : ''; }})};
             const app = {people: people};"""
    out = find(app, ["a", "b", "c", "linked", "plain", "gone"])
    assert json.loads(out.stdout) == {"noted": ["a", "linked"], "unknown": 1}, out.stderr
    assert "not found" in find(app, ["zz"]).stderr  # still loading: tried again later


def test_contacts_with_notes_wait_for_the_contacts_app(s):
    assert s.store.noted == {"i8"}  # known from the scan
    plan = s.plan("standardize")
    s.offers()
    assert s.slow(plan) == 1 == s.slow_offers["standardize"]
    failures = s.apply(plan, "standardize")
    known, refused = sorted(failures, key=lambda f: not f.noted)
    assert known.card_id == "i8" and known.noted and "Has a note" in known.reason
    assert refused.card_id == "g8" and not refused.noted and "even an empty one" in refused.reason
    assert known.blocked and refused.blocked  # both go to the Contacts app
    s.fix_blocked(plan, "standardize", list(failures), failures)
    s.scan(notes=False)
    assert not failures and s.check(plan) == [] and s.store.noted == {"i8"}


def test_nothing_goes_on_without_knowing_the_notes(s):
    def broken(ids):
        raise ca.ContactsAppError("odd")
    s.contacts_app.with_notes = broken
    with pytest.raises(SyncError, match="Nothing was changed"):
        s.scan()


def test_left_out_contacts_are_not_counted_as_slow(s):
    plan = s.plan("standardize")
    for p in plan.pairs:
        p.skip = True
    assert s.slow(plan) == 0


def test_a_contact_with_a_note_is_never_saved_the_quick_way():
    import contact_mender as engine
    store = engine.AppleStore()
    store._save = lambda req: pytest.fail("tried to save")
    store.noted = {"c1"}
    old = Contact(id="c1", name=("", "Ann", "", "Lee", ""))
    with pytest.raises(engine.HasNote):
        store.update(old, replace(old, organization="Acme"))


@pytest.mark.parametrize("codes, state", [
    ([0], "on"), ([-1743], "off"), ([-1744], "ask"), ([-600, -600, 0], "on")])
def test_permission_to_control_contacts(monkeypatch, codes, state):
    app, opened, left = ca.ContactsApp(), [], list(codes)
    app.poll = 0
    app.open = lambda: opened.append(1)
    monkeypatch.setattr(ca, "permission", lambda ask: left.pop(0))
    assert app.access() == state and len(opened) == (len(codes) > 1)


def test_contacts_that_never_opens_is_reported(monkeypatch):
    app = ca.ContactsApp()
    app.poll, app.open = 0, lambda: None
    monkeypatch.setattr(ca, "permission", lambda ask: ca.NOT_RUNNING)
    with pytest.raises(SyncError, match="did not open"):
        app.access()


def test_only_missing_permissions_are_asked_for(s):
    asked = []

    def access(name, state):
        def check(ask=False):
            if ask:
                asked.append(name)
                return "on"
            return state
        return check
    s.store.access, s.contacts_app.access = access("contacts", "off"), access("control", "ask")
    assert s.access() == {"contacts": "off", "control": "ask"} and not asked
    assert s.access(ask=True) == {"contacts": "off", "control": "on"} and asked == ["control"]


def test_duration():
    from contact_mender_app.session import duration
    assert duration(3) == "about 1 minute" and duration(415) == "about 14 minutes"
