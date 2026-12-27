"""Made-up accounts for trying the app without touching real contacts."""
import time
from dataclasses import replace

from contact_mender import Contact, HasNote, Item, SaveError


def _card(cid, given, family, phones=(), emails=(), **kw):
    return Contact(id=cid, name=("", given, "", family, ""),
                   phones=[Item(p, "", f"{cid}p{n}") for n, p in enumerate(phones)],
                   emails=[Item(e, "", f"{cid}e{n}") for n, e in enumerate(emails)], **kw)


class DemoStore:
    delay = 0.02

    def __init__(self, blocked=False):
        icloud = [
            _card("i1", "Ada", "Moreno", ["(617) 555-0101"], organization="Old Mill Bakery",
                  extras={"postalAddresses": ("1 main st boston",), "imageData": ("photo",)}),
            _card("i2", "Ben", "Okafor", ["617-555-0102 x307"], ["ben@example.com"]),
            _card("i3", "Chloe", "Park", ["447400123456"]),
            _card("i4", "Dev", "Rao", ["1 617 555 0104"]),
            _card("i5", "Matt", "Silva", ["6175550105"]),
            _card("i6", "Elena", "Ruiz", ["+34 612 345 678"], extras={"birthday": ("1984/5/2",)}),
        ]
        google = [
            _card("g1", "Ada", "Moreno", ["6175550101"], ["ada@example.com"],
                  organization="Harbor Bakery"),
            _card("g2", "Ben", "Okafor", ["6175550102307"]),
            _card("g3", "Matthew", "Silva", ["6175550105"]),
            _card("g4", "Farid", "Haddad", ["212.555.0106"]),
            _card("g5", "Grace", "Lin", [], ["grace@example.com"]),
            _card("g6", "Hugo", "Berg", ["912 34 56"]),
            _card("g7", "Iris", "Novak", ["+1 999 555 0107"]),
        ]
        icloud.append(_card("i7", "Kurt", "Vale"))  # ignored: no phone or email
        google.append(_card("g9", "Lena", "Fox", organization="Fox Design",
                            extras={"imageData": ("photo",)}))
        self.noted = set()
        self.blocked = set()
        if blocked:  # someone whose card macOS refuses to save, to show a failure
            icloud.append(_card("i8", "Jonah", "Weiss", ["(617) 555-0108"], ["jonah@example.com"]))
            google.append(_card("g8", "Jonah", "Weiss", ["617.555.0108"], ["weiss@example.com"]))
            self.blocked = {"i8", "g8"}
        self.data = {"I": {c.id: c for c in icloud}, "G": {c.id: c for c in google}}
        self.state = {}
        self.backups = 0
        self._next = 100

    def access(self, ask=False):
        return "on"

    def ensure_access(self):
        pass

    def containers(self):
        return [("I", "iCloud", 3), ("G", "Google", 3)]

    def load(self, cid, extras=False):
        return [c if extras else replace(c, extras={}) for c in self.data[cid].values()]

    def backup(self, containers):
        self.backups += 1

    def _keep(self, box, cid, card):
        def named(items, kind):
            return [replace(i, uid=f"{cid}{kind}{n}") for n, i in enumerate(items)]
        self.data[box][cid] = replace(card, id=cid, phones=named(card.phones, "p"),
                                      emails=named(card.emails, "e"))
        time.sleep(self.delay)

    def add(self, new, source_id, container_id):
        self._next += 1
        cid = f"n{self._next}"
        self._keep(container_id, cid, new)
        return cid

    def update(self, old, new, source_id=None):
        if old.id in self.noted:
            raise HasNote()
        if old.id in self.blocked:
            raise SaveError("Cocoa error 134092", "NSCocoaErrorDomain", 134092)
        box = next(b for b in self.data if old.id in self.data[b])
        self._keep(box, old.id, new)

    def fix(self, old, new):
        """What the Contacts app would do for a blocked card."""
        box = next(b for b in self.data if old.id in self.data[b])
        self._keep(box, old.id, new)

    def delete(self, old):
        for cards in self.data.values():
            cards.pop(old.id, None)

    def save_state(self, state):
        self.state = state

    def read_state(self, containers):
        return self.state


class DemoContactsApp:
    """Stands in for Apple's Contacts app."""
    settle = 0

    def __init__(self, store):
        self.store = store
        self.notes = {"i8": "Met at the design fair in May.\nPrefers email."}

    def update(self, old, new):
        self.store.fix(old, new)
        note = self.notes.get(old.id, "")
        return {"before": note, "after": note}

    def with_notes(self, ids):
        return set(ids) & set(self.notes), 0

    def access(self, ask=False):
        return "on"

    def show(self, card):
        pass
