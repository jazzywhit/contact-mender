"""What the window does, without any window code, so it can be tested."""
from dataclasses import dataclass, replace

import contact_mender as engine
from contact_mender import DIRECTIONS, LABEL, SIDES, STANDARDIZE, TWO_WAY, SyncError


TASKS = (*DIRECTIONS[1:], TWO_WAY, STANDARDIZE)  # in the order they are offered


class ScanOutdated(SyncError):
    """Contacts changed after the scan the user looked at."""


@dataclass
class Facts:
    """The state of both accounts, before any direction is chosen."""
    icloud: int
    google: int
    both: int
    only_icloud: int
    only_google: int
    numbers_to_fix: int
    possible_duplicates: int
    ignored: int

    def details(self):
        """The smaller print under the three big counts."""
        def count(n, one, many):
            return f"1 {one}" if n == 1 else f"{n:,} {many}"
        out = [f"{n:,} only in {where}" for n, where in
               ((self.only_icloud, "iCloud"), (self.only_google, "Google")) if n]
        if self.possible_duplicates:
            out.append(count(self.possible_duplicates, "possible duplicate", "possible duplicates")
                       + ", left alone")
        if self.ignored:
            out.append(count(self.ignored, "contact", "contacts")
                       + " ignored, without a phone or email")
        return out


class Session:
    """One scan, and the choices made from it. Nothing is written until apply()."""

    def __init__(self, store, save_state=engine.save_state, read_state=engine.checked_state,
                 config=None):
        self.store = store
        self._save_state = save_state
        self._read_state = read_state
        self._config = config
        self.accounts = []      # (id, name, type) of every account found
        self.containers = None
        self.cards = None
        self.ignored = []       # (side, card) without a phone or email

    def find_accounts(self):
        """Return True if iCloud and Google were recognized."""
        self.store.ensure_access()
        self.accounts = self.store.containers()
        config = engine.read_json(engine.CONFIG_PATH) if self._config is None else self._config
        try:
            self.containers = engine.choose_containers(self.accounts, config)
        except SyncError:
            self.containers = None
        return self.containers is not None

    def account_choices(self):
        """Labels that help tell accounts apart: {label: id}."""
        out = {}
        for n, (cid, name, _) in enumerate(self.accounts, 1):
            people = self.store.load(cid)
            sample = ", ".join(c.display for c in people[:2])
            out[f"{n}. {name or 'Unnamed'}: {len(people):,} contacts" +
                (f" ({sample})" if sample else "")] = cid
        return out

    def set_accounts(self, icloud, google):
        self.containers = engine.choose_containers(
            self.accounts, {"icloud": icloud, "google": google})

    def _load(self):
        return [self.store.load(self.containers[s], extras=True) for s in SIDES]

    def scan(self):
        self.cards = self._load()
        plan = engine.build_plan(*self.cards, {})
        self.ignored = plan.ignored
        squashed = engine.find_squashed([c for side in self.cards for c in side])
        count = lambda test: sum(1 for p in plan.pairs if test(p.old["icloud"], p.old["google"]))
        return Facts(
            icloud=len(self.cards[0]), google=len(self.cards[1]),
            both=count(lambda a, b: a and b),
            only_icloud=count(lambda a, b: a and not b),
            only_google=count(lambda a, b: b and not a),
            numbers_to_fix=sum(
                engine.clean_phone(i.value, True, squashed) != [i.value]
                for side in self.cards for c in side for i in c.phones),
            possible_duplicates=plan.separate, ignored=len(plan.ignored))

    def plan(self, direction, prefer="google"):
        """Plan a sync, or STANDARDIZE to rewrite the phone numbers in both accounts."""
        state, cards = {}, self.cards
        if direction == TWO_WAY:
            state = self._read_state(self.containers)
            # Extras are only used for a one-way copy.
            cards = [[replace(c, extras={}) for c in side] for side in cards]
        plan = engine.build_plan(*cards, state, True, prefer, direction)
        full = {c.id: c for side in self.cards for c in side}
        plan.ignored = [(side, full[c.id]) for side, c in plan.ignored]
        return plan

    def offers(self):
        """What each task would do now: {task: totals, or the reason it can't be done}."""
        out = {}
        for task in TASKS:
            try:
                out[task] = totals(self.plan(task, "icloud" if task == "to-icloud" else "google"))
            except SyncError as exc:
                out[task] = str(exc)
        return out

    def apply(self, plan, direction, progress=lambda done, total: None):
        """Back up, then write. Returns a list with each Failure."""
        plain = lambda cards: [
            {c.id: replace(c, phones=[replace(i, uid="") for i in c.phones],
                           emails=[replace(i, uid="") for i in c.emails]) for c in side}
            for side in cards]
        if plain(self._load()) != plain(self.cards):
            raise ScanOutdated("Your contacts changed since the scan. Nothing was written. "
                               "Check the new summary and apply again.")
        self.store.backup(self.containers)
        engine.report(plan, engine.log.info)
        if direction == STANDARDIZE:
            return engine.apply_standardize(plan, self.store, self.containers,
                                            self._read_state(self.containers), self._save_state,
                                            progress)
        save = self._save_state if direction == TWO_WAY else (lambda state: None)
        return engine.apply_plan(plan, self.store, self.containers, save, progress)


def number_changes(old, new):
    """[(now, after)] for each phone number that standardizing changes on a card."""
    after = {i.uid: i.value for i in new.phones if i.uid}
    out = [(i.value, after.get(i.uid, "Removed: already on this contact"))
           for i in old.phones if after.get(i.uid) != i.value]
    return out + [("(second number in the same field)", i.value) for i in new.phones if not i.uid]


def rows(plan):
    """Table rows for each tab."""
    out = {"add": [], "update": [], "delete": [], "review": [], "skipped": [], "numbers": []}
    for p in plan.pairs:
        base = {"include": "No" if p.skip else "Yes", "pair": p}
        if p.delete:
            out["delete"].append(base | {"name": p.old[p.delete].display,
                                         "account": LABEL[p.delete],
                                         "change": "Deleted from the other account"})
            continue
        for side in SIDES:
            old, new = p.old[side], p.new[side]
            if old == new or new is None:
                continue
            row = base | {"name": new.display, "account": LABEL[side]}
            if old is None:
                details = [i.value for i in new.phones + new.emails]
                out["add"].append(row | {"change": ", ".join(details) or "No phone or email"})
            else:
                out["update"].append(row | {"change": engine.describe(old, new)})
                out["numbers"] += [row | {"now": now, "after": after}
                                   for now, after in number_changes(old, new)]
    for text in plan.warnings:
        name, _, detail = text.partition(": ")
        out["review"].append({"name": name, "change": detail})
    out["foreign"] = out["review"]  # the only thing to review when standardizing
    out["ignored"] = ignored_rows(plan.ignored)
    out["skipped"] = [{"name": n, "change": f"{number}: country not recognized"}
                      for n, number in plan.no_code]
    out["skipped"] += [{"name": n, "change": f"{number}: not a valid phone number, please check"}
                       for n, number in plan.invalid]
    return out


def ignored_rows(ignored):
    return [{"name": c.display, "account": LABEL[side], "change": engine.contents(c)}
            for side, c in ignored]


def work_sentence(parts):
    """[(4, "add to", "Google"), (3, "update in", "Google")] -> "Adds 4 and updates 3 in Google." """
    verbs = {"add to": "adds", "update in": "updates", "delete from": "deletes"}
    out = []
    for where in dict.fromkeys(w for _, _, w in parts):
        work = " and ".join(f"{verbs[a]} {n:,}" for n, a, w in parts if w == where)
        out.append(f"{work[0].upper()}{work[1:]} in {where}.")
    return " ".join(out)


def apply_label(parts):
    """The words on the apply button: "Add 4, Update 3 Contacts"."""
    counts = {}
    for n, action, _ in parts:
        verb = action.split()[0].capitalize()
        counts[verb] = counts.get(verb, 0) + n
    if not counts:
        return "Nothing to Change"
    work = ", ".join(f"{verb} {n:,}" for verb, n in counts.items())
    return f"{work} Contact{'' if list(counts.values()) == [1] else 's'}"


def failure_rows(failures):
    """Table rows for the changes that did not work."""
    return [{"name": f.name, "account": LABEL[f.side], "action": f.action,
             "reason": f"{f.reason} ({f.detail})" if f.detail not in f.reason else f.reason}
            for f in failures]


def totals(plan):
    """[(count, action, account)] for the changes that are switched on."""
    out = []
    active = [p for p in plan.pairs if not p.skip]
    for side in SIDES:
        writes = [p for p in active if p.writes(side)]
        for n, action in ((sum(p.old[side] is None for p in writes), "add to"),
                          (sum(p.old[side] is not None for p in writes), "update in"),
                          (sum(p.delete == side for p in active), "delete from")):
            if n:
                out.append((n, action, LABEL[side]))
    return out
