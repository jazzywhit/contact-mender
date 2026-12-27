"""Change a contact through Apple's Contacts app.

macOS blocks other apps from saving a contact that has a note. The Contacts app may, and it
can be scripted. Values are changed in place and nothing is ever removed. The note is read
before and after to check that it stayed the same. It is never written, logged or saved.
"""
import ctypes
import json
import subprocess
import time

from contact_mender import SCALARS, SyncError

NAME_FIELDS = ("title", "firstName", "middleName", "lastName", "suffix")
SCALAR_FIELDS = dict(zip(SCALARS, ("nickname", "organization", "jobTitle", "department")))
DENIED = "-1743"


class NotSupported(Exception):
    """A change this route does not make."""


class NoteChanged(SyncError):
    """The note is not what it was. Nothing more should be changed until someone looks."""

    def __init__(self, note):
        super().__init__("The change was made, but the contact's note is different now. Everything "
                         "was stopped. Check this contact in Contacts.")
        self.note = note


class ContactsAppError(Exception):
    """The Contacts app did not make the change."""


# change(app, job) checks everything first, so a contact that was edited meanwhile is left alone.
CHANGE = r"""
function change(app, job) {
  const clean = v => String(v === null || v === undefined ? '' : v)
    .replace(/[\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, '').replace(/\u00a0/g, ' ').trim();
  const person = app.people.byId(job.id);
  try { person.id(); } catch (e) {
    if (String(e.errorNumber) === '-1743' || /not authori[sz]ed/i.test(String(e))) throw e;
    throw new Error('The contact was not found in the Contacts app.');
  }
  const list = kind => kind === 'phones' ? person.phones : person.emails;
  const values = kind => list(kind).value().map(clean);
  const note = () => { const v = person.note(); return v === null || v === undefined ? '' : String(v); };
  const before = note();

  const steps = [];
  for (const kind of ['phones', 'emails']) {
    const wanted = job.change.filter(c => c.kind === kind);
    if (!wanted.length) continue;
    const ids = list(kind).id(), now = values(kind), used = new Set();
    for (const c of wanted) {
      let at = ids.findIndex((id, i) => id === c.id && !used.has(i) && now[i] === clean(c.old));
      if (at < 0) at = now.findIndex((v, i) => !used.has(i) && v === clean(c.old));
      if (at < 0) throw new Error('The contact changed since the scan. Scan again.');
      used.add(at);
      steps.push({set: v => { list(kind)[at].value = v; }, get: () => clean(list(kind)[at].value()),
                  old: c.old, new: c.new});
    }
  }
  for (const f of job.fields) {
    if (clean(person[f.name]()) !== clean(f.old))
      throw new Error('The contact changed since the scan. Scan again.');
    steps.push({set: v => { person[f.name] = v; }, get: () => clean(person[f.name]()),
                old: f.old, new: f.new});
  }

  const done = [];
  try {
    for (const s of steps) { done.push(s); s.set(s.new); }
    for (const a of job.add) {
      if (values(a.kind).includes(clean(a.value))) continue;
      const make = a.kind === 'phones' ? app.Phone : app.Email;
      list(a.kind).push(make({label: a.label || 'other', value: a.value}));
    }
    app.save();
    for (const s of steps)
      if (s.get() !== clean(s.new)) throw new Error('The Contacts app did not keep the change.');
    for (const a of job.add)
      if (!values(a.kind).includes(clean(a.value)))
        throw new Error('The Contacts app did not keep the change.');
  } catch (e) {
    for (const s of done.reverse()) { try { s.set(s.old); } catch (ignored) {} }
    try { app.save(); } catch (ignored) {}
    throw e;
  }
  return JSON.stringify({before: before, after: note()});
}
"""
# Which contacts have a note. The script returns ids only, never the notes. Any contact missing from
# the full list is looked up by itself, for up to a minute.
FIND = r"""
function change(app, wanted) {
  const ids = app.people.id(), notes = app.people.note();
  if (ids.length !== notes.length) throw new Error('The contacts changed while they were read.');
  const has = new Map(ids.map((id, i) => [id, Boolean(notes[i])]));
  if (!wanted.some(id => has.has(id)))
    throw new Error('The contacts were not found in the Contacts app.');
  const start = Date.now();
  let unknown = 0;
  for (const id of wanted.filter(id => !has.has(id))) {
    if (Date.now() - start > 60000) { unknown++; continue; }
    try { has.set(id, Boolean(app.people.byId(id).note())); } catch (e) { unknown++; }
  }
  return JSON.stringify({noted: wanted.filter(id => has.get(id)), unknown: unknown});
}
"""
RUN = r"""
function run() {
  ObjC.import('Foundation');
  const data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
  const job = JSON.parse(ObjC.unwrap($.NSString.alloc.initWithDataEncoding(data, 4)));
  return change(Application('Contacts'), job);
}
"""


def make_job(old, new):
    """The change from old to new, in the Contacts app's terms."""
    if old.extras != new.extras:
        raise NotSupported("Has a note, and this change adds an address, photo or similar. "
                           "Edit it in Contacts.")
    job = {"id": old.id, "change": [], "add": [], "fields": []}
    for kind in ("phones", "emails"):
        after = {i.uid: i for i in getattr(new, kind) if i.uid}
        for i in getattr(old, kind):
            if i.uid not in after:
                raise NotSupported("Has a note, and this change removes a repeated number. "
                                   "Edit it in Contacts.")
            if after[i.uid].value != i.value:
                job["change"].append({"kind": kind, "id": i.uid, "old": i.value,
                                      "new": after[i.uid].value})
        job["add"] += [{"kind": kind, "label": i.label, "value": i.value}
                       for i in getattr(new, kind) if not i.uid]
    pairs = [*zip(NAME_FIELDS, old.name, new.name),
             *((SCALAR_FIELDS[f], getattr(old, f), getattr(new, f)) for f in SCALARS)]
    job["fields"] = [{"name": n, "old": a, "new": b} for n, a, b in pairs if a != b]
    return job


REFUSED, NOT_RUNNING = -1743, -600


class _Target(ctypes.Structure):  # an AEDesc
    _pack_ = 2
    _fields_ = [("type", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def permission(ask):
    """Apple's own check for controlling Contacts: 0 if allowed. With ask, macOS may ask."""
    code = lambda text: int.from_bytes(text.encode(), "big")
    lib = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
    lib.AECreateDesc.argtypes = [ctypes.c_uint32, ctypes.c_char_p, ctypes.c_long,
                                 ctypes.POINTER(_Target)]
    lib.AECreateDesc.restype = ctypes.c_int16
    check = lib.AEDeterminePermissionToAutomateTarget
    check.argtypes = [ctypes.POINTER(_Target), ctypes.c_uint32, ctypes.c_uint32, ctypes.c_ubyte]
    check.restype = ctypes.c_int32
    target, name = _Target(), b"com.apple.AddressBook"
    lib.AECreateDesc(code("bund"), name, len(name), ctypes.byref(target))
    try:
        return check(ctypes.byref(target), code("****"), code("****"), ask)
    finally:
        lib.AEDisposeDesc(ctypes.byref(target))


class ContactsApp:
    settle = 3  # seconds for a change to show up in a scan
    poll = 0.5  # seconds between checks while it opens
    warm_up = 6  # seconds the app may need to load contacts after it opens

    def __init__(self):
        self.opened = False

    def update(self, old, new):
        """Make the change. Returns the contact's note: {"before": text, "after": text}."""
        job = make_job(old, new)
        return self.when_loaded(lambda: self.run(job))

    def access(self, ask=False):
        """Whether we may control Contacts: "on", "off", or "ask" if macOS has not asked yet."""
        code = permission(ask)
        if code == NOT_RUNNING:  # macOS can only tell while the app is open
            self.open()
            for _ in range(20):
                time.sleep(self.poll)
                code = permission(ask)
                if code != NOT_RUNNING:
                    break
            else:
                raise SyncError("The Contacts app did not open. Open it yourself, then try again.")
        return {0: "on", REFUSED: "off"}.get(code, "ask")

    def open(self):
        """Open the Contacts app in the background, without bringing it to the front."""
        subprocess.run(["/usr/bin/open", "-g", "-j", "-a", "Contacts"], check=False)

    def with_notes(self, ids):
        """(ids of the contacts that have a note, how many could not be looked up).

        A contact with an empty note may look like one without a note.
        """
        if not ids:
            return set(), 0
        found = self.when_loaded(lambda: self.call(FIND, list(ids)))
        return set(found["noted"]), found["unknown"]

    def when_loaded(self, work):
        """Do the work, opening the Contacts app first if this is the first time."""
        if self.opened:
            return work()
        self.open()
        self.opened = True
        try:
            return work()
        except ContactsAppError as exc:
            if "not found" not in str(exc):
                raise
            time.sleep(self.warm_up)  # it may still be loading
            return work()

    def call(self, script, data):
        try:
            # The contact goes in on stdin, so it never shows in the list of processes.
            done = subprocess.run(
                ["/usr/bin/osascript", "-l", "JavaScript", "-e", script + RUN],
                input=json.dumps(data), capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            raise SyncError("The Contacts app did not answer. If macOS asked for permission to "
                            "control Contacts, allow it and try again.") from None
        error = done.stderr.strip()
        if DENIED in error or "not authori" in error.lower():
            raise SyncError("macOS did not allow control of the Contacts app. Turn it on in System "
                            "Settings > Privacy & Security > Automation, then try again.")
        if done.returncode:
            text = error.split("Error: ")[-1].rsplit(" (-", 1)[0]
            raise ContactsAppError(text or "The Contacts app did not make the change.")
        return json.loads(done.stdout)

    def run(self, job):
        note = self.call(CHANGE, job)
        if note["before"] != note["after"]:
            raise NoteChanged(note)
        return note

    def show(self, card):
        """Open a contact in the Contacts app, in front."""
        subprocess.run(["/usr/bin/open", f"addressbook://{card.id}"], check=False)
