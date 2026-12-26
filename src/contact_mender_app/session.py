"""What the window does, without any window code, so it can be tested."""
from dataclasses import dataclass, replace

import contact_mender as engine
from contact_mender import LABEL, SIDES, STANDARDIZE, TWO_WAY, SyncError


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

    def lines(self):
        numbers = "1 phone number needs standardizing" if self.numbers_to_fix == 1 else (
            f"{self.numbers_to_fix:,} phone numbers need standardizing")
        duplicates = "1 possible duplicate" if self.possible_duplicates == 1 else (
            f"{self.possible_duplicates:,} possible duplicates")
        return [
            f"iCloud has {self.icloud:,} contacts and Google has {self.google:,}.",
            f"{self.both:,} are in both. {self.only_icloud:,} are only in iCloud and "
            f"{self.only_google:,} are only in Google.",
            f"{numbers}. {duplicates} will be left alone.",
            "1 contact has no phone or email and is ignored." if self.ignored == 1 else
            f"{self.ignored:,} contacts have no phone or email and are ignored.",
        ]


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


def rows(plan):
    """Table rows for each tab."""
    out = {"add": [], "update": [], "delete": [], "review": [], "skipped": [], "ignored": []}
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
    for text in plan.warnings:
        name, _, detail = text.partition(": ")
        out["review"].append({"name": name, "change": detail})
    out["ignored"] = [{"name": c.display, "account": LABEL[side], "change": engine.contents(c)}
                      for side, c in plan.ignored]
    out["skipped"] = [{"name": n, "change": f"{number}: country not recognized"}
                      for n, number in plan.no_code]
    out["skipped"] += [{"name": n, "change": f"{number}: not a valid phone number, please check"}
                       for n, number in plan.invalid]
    return out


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
