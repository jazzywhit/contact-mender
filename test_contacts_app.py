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
    with pytest.raises(ca.NotSupported, match="can't add the photo"):
        ca.make_job(old, old, [{"prop": "imageData"}])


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

    def no(old, new, details=()):
        raise SyncError("not allowed")
    s.contacts_app.update = no
    with pytest.raises(SyncError, match="not allowed"):
        s.fix_blocked(plan, "standardize", list(failures), failures)
    assert len(failures) == 2 and all(f.blocked for f in failures)  # can be tried again

    def broken(old, new, details=()):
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
        return {"before": "", "after": ""}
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
    assert app.update(old, new) == {"before": "Hi", "after": "Hi", "left": ""}
    with pytest.raises(ca.NoteChanged, match="note is different"):
        app.update(old, new)

    plan = s.plan("standardize")
    failures = s.apply(plan, "standardize")
    tried = []

    def changed(old, new, details=()):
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
    assert json.loads(out.stdout) == {
        "before": "Two\nlines", "after": "Two\nlines", "left": []}, out.stderr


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


# ---- extra details, and new contacts that macOS refuses

DETAILS_FAKE = r"""
const box = (name, make) => new Proxy([], {get: (_, k) => {
  if (k === 'push') return x => { if (state.refuse !== name) state[name].push(x); };
  return () => state[name].map(x => x[k] === undefined ? null : x[k]); }});
const person = new Proxy({}, {
  get: (_, k) => ['phones', 'emails', 'addresses', 'urls', 'relatedNames', 'socialProfiles',
                  'customDates'].includes(k) ? box(k) : () => k in state ? state[k] : null,
  set: (_, k, v) => { state[k] = v; return true; }});
const same = x => x;
const app = {people: {byId: () => person}, Phone: same, Email: same, Address: same, Url: same,
             RelatedName: same, SocialProfile: same, CustomDate: same, save: () => {}};
"""


def test_details_are_added_once_and_one_failure_does_not_undo_the_rest():
    address = {"prop": "postalAddresses", "kind": "address", "label": "home",
               "parts": {"street": "1 Main St\nApt 2", "city": "Boston"}}
    details = [
        address, address,
        {"prop": "urlAddresses", "kind": "item", "list": "urls", "type": "Url", "label": "",
         "value": "https://example.com"},
        {"prop": "contactRelations", "kind": "item", "list": "relatedNames", "type": "RelatedName",
         "label": "friend", "value": "Bo"},
        {"prop": "socialProfiles", "kind": "social", "parts": {"serviceName": "X", "userName": "a"}},
        {"prop": "dates", "kind": "dates", "label": "", "day": [2010, 6, 1]},
        {"prop": "birthday", "kind": "birthday", "day": [1984, 2, 29]},
        {"prop": "phoneticGivenName", "kind": "field", "name": "phoneticFirstName", "value": "An"}]
    old = card(["1"])
    job = ca.make_job(old, change_first(old, "2"), details)
    state = {k: [] for k in ("emails", "addresses", "urls", "relatedNames", "socialProfiles",
                             "customDates")}
    state |= {"phones": [{"id": "p0", "value": "1"}], "note": "keep me", "refuse": "urls"}
    # The number is changed through person.phones[0], which this stand-in leaves out.
    job["change"] = []
    js = ca.CHANGE + (f"const state = {json.dumps(state)};" + DETAILS_FAKE +
                      f"const out = change(app, {json.dumps(job)});"
                      "JSON.stringify([JSON.parse(out), state, state.birthDate.getDate()]);")
    out = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", js],
                         capture_output=True, text=True, timeout=30)
    assert not out.returncode, out.stderr
    result, after, day = json.loads(out.stdout)
    assert result == {"before": "keep me", "after": "keep me", "left": ["urlAddresses"]}
    assert [len(after[k]) for k in ("addresses", "relatedNames", "socialProfiles",
                                    "customDates")] == [1, 1, 1, 1]
    assert day == 29 and after["phoneticFirstName"] == "An"


def test_apple_details_become_plain_data():
    import contact_mender as engine
    store = engine.AppleStore()
    C = store.C
    a = C.CNMutablePostalAddress.alloc().init()
    a.setStreet_("1 Main St")
    a.setCity_("Boston")
    day = C.CNMutableContact.alloc().init()
    from Foundation import NSDateComponents
    full, no_year = NSDateComponents.alloc().init(), NSDateComponents.alloc().init()
    for d in (full, no_year):
        d.setMonth_(5)
        d.setDay_(2)
    full.setYear_(1984)
    assert store._detail("postalAddresses", a, "home")["parts"] == {
        "street": "1 Main St", "city": "Boston"}
    assert store._detail("birthday", full)["day"] == [1984, 5, 2]
    assert store._detail("birthday", no_year) is None and store._detail("imageData", b"x") is None

    source = day
    source.setGivenName_("Ann")
    source.setBirthday_(full)
    source.setImageData_(b"photo")
    source.setPhoneNumbers_([C.CNLabeledValue.labeledValueWithLabel_value_(
        "", C.CNPhoneNumber.phoneNumberWithStringValue_("6175550100"))])
    store._full_card = lambda cid: source
    sent = []

    class Request:
        @classmethod
        def alloc(cls):
            return cls()

        def init(self):
            return self

        def addContact_toContainerWithIdentifier_(self, m, box):
            sent.append((m, box))

    class Kit:
        CNSaveRequest = Request

        def __getattr__(self, name):
            return getattr(C, name)
    store.C, store._save = Kit(), lambda req: None
    empty, details = store.add_empty("src", "G")
    m, box = sent[0]
    assert box == "G" and m.organizationName() == engine.UNFINISHED == empty.organization
    assert not m.givenName() and not len(m.phoneNumbers()) and m.birthday() is None
    assert bytes(m.imageData()) == b"photo" and [d["prop"] for d in details] == ["birthday"]


def test_a_missing_photo_is_listed_but_the_rest_is_saved(s):
    s.store.data["G"]["g8"].extras.update(
        {"postalAddresses": ("1 main st boston",), "imageData": ("photo",)})
    s.scan()
    plan = s.plan("to-icloud", "icloud")
    failures = s.apply(plan, "to-icloud")
    s.fix_blocked(plan, "to-icloud", list(failures), failures)
    (f,) = failures
    assert f.partial and not f.blocked and "except the photo" in f.reason
    assert "icloud" in f.pair.saved
    assert s.store.data["I"]["i8"].extras == {"postalAddresses": ("1 main st boston",)}


@pytest.mark.parametrize("task", ["to-google", "two-way"])
def test_a_refused_new_contact_is_filled_in_by_the_contacts_app(s, task):
    s.store.refused = {"i3"}
    plan = s.plan(task)
    failures = s.apply(plan, task)
    (f,) = [f for f in failures if f.action == "Add"]
    assert f.blocked and "refused to add" in f.reason
    s.fix_blocked(plan, task, list(failures), failures)
    assert not failures
    (new,) = [c for c in s.store.data["G"].values() if c.display == "Chloe Park"]
    assert new.organization == "" and [i.value for i in new.phones] == ["447400123456"]
    s.scan()
    assert not s.offers()[task]


def test_an_unfinished_contact_is_taken_back(s):
    s.store.refused = {"i3"}
    plan = s.plan("to-google")
    failures = s.apply(plan, "to-google")
    (f,) = [f for f in failures if f.action == "Add"]
    before = set(s.store.data["G"])

    def broken(card, new, details):
        raise ca.ContactsAppError("odd")
    s.contacts_app.fill = broken
    s.fix_blocked(plan, "to-google", [f], failures)
    assert set(s.store.data["G"]) == before and f in failures and f.reason == "odd"

    def stuck(card):
        raise RuntimeError("no")
    s.store.remove_empty, f.code = stuck, 134092
    with pytest.raises(SyncError, match="unfinished"):  # say so, rather than leave it unnoticed
        s.fix_blocked(plan, "to-google", [f], failures)


def test_filling_in_waits_for_the_new_contact(monkeypatch):
    app, tries = ca.ContactsApp(), []
    app.poll = app.warm_up = 0
    app.open = lambda: None

    def run(job):
        tries.append(job)
        if len(tries) < 4:
            raise ca.ContactsAppError("The contact was not found in the Contacts app.")
        return {"before": "", "after": "", "left": []}
    app.run = run
    empty = Contact(id="n1", name=("",) * 5, organization="Contact Mender (unfinished)")
    app.fill(empty, card(["1"]), [])
    job = tries[-1]
    assert job["id"] == "n1" and job["add"] == [{"kind": "phones", "label": "", "value": "1"}]
    assert {"name": "organization", "old": empty.organization, "new": ""} in job["fields"]
