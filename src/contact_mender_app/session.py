"""What the window does, without any window code, so it can be tested."""
from dataclasses import dataclass, replace

import contact_mender as engine
from contact_mender import DIRECTIONS, LABEL, SIDES, STANDARDIZE, TWO_WAY, SyncError
from contact_mender_app.contacts_app import (
    ContactsApp, ContactsAppError, NoteChanged, NotSupported)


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
                 config=None, contacts_app=None):
        self.store = store
        self._save_state = save_state
        self._read_state = read_state
        self._config = config
        self.contacts_app = contacts_app or ContactsApp()
        self.note = None   # the last fixed contact's note, before and after
        self.slow_offers = {}  # {task: how many of its updates are to contacts with notes}
        self.stop = False  # set from the window to end a long run early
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

    def access(self, ask=False):
        """The two permissions: {"contacts": state, "control": state}. See the access methods."""
        out = {}
        for name, thing in (("contacts", self.store), ("control", self.contacts_app)):
            out[name] = thing.access()
            if ask and out[name] == "ask":
                out[name] = thing.access(ask=True)
        return out

    def scan(self, notes=True):
        """Read both accounts. notes=False keeps what is known about notes, which is quicker."""
        self.cards = self._load()
        if notes:
            self.store.noted = self.find_notes([c.id for side in self.cards for c in side])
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
                plan = self.plan(task, "icloud" if task == "to-icloud" else "google")
                out[task], self.slow_offers[task] = totals(plan), self.slow(plan)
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
        engine.log_start(direction)
        self.store.backup(self.containers)
        engine.report(plan, engine.log.info)
        if direction == STANDARDIZE:
            return engine.apply_standardize(plan, self.store, self.containers,
                                            self._read_state(self.containers), self._save_state,
                                            progress)
        save = self._save_state if direction == TWO_WAY else (lambda state: None)
        return engine.apply_plan(plan, self.store, self.containers, save, progress)

    def check(self, plan):
        """After a fresh scan: a Failure for each saved change that is no longer there."""
        return engine.not_kept(plan, *self.cards)

    def find_notes(self, ids):
        """Ids of the contacts that have a note. Without this, nothing should be changed."""
        try:
            found, unknown = self.contacts_app.with_notes(ids)
        except SyncError:
            raise
        except Exception as exc:
            raise SyncError("The Contacts app could not say which contacts have notes, so the scan "
                            f"stopped. Nothing was changed. Try again.\n\n{exc}") from exc
        engine.log.info("NOTES   %d of %d contacts have one, %d could not be looked up",
                        len(found), len(ids), unknown)
        return found

    def slow(self, plan):
        """How many updates are to contacts with notes, which take longer."""
        return sum(1 for p in plan.pairs if not p.skip for s in SIDES
                   if p.old[s] and p.writes(s) and p.old[s].id in self.store.noted)

    def _write_other_side(self, fixed, failures):
        """A blocked change also holds back the same contact in the other account. Make it now."""
        p = fixed.pair
        side = next(s for s in SIDES if s != fixed.side)
        old, new = p.old[side], p.new[side]
        if new is None or side in p.saved or not p.writes(side) or any(
                f.pair is p and f.side == side for f in failures):
            return
        if p.old[fixed.side] is None:
            return  # the other side is where the new card came from
        source, left = p.old[fixed.side].id, ""
        try:
            if old is None:
                try:
                    self.store.add(new, source, self.containers[side])
                except engine.SaveError as exc:
                    if exc.code != engine.BLOCKED:
                        raise
                    left = self._add_through_app(new, source, side)["left"]
            else:
                try:
                    self.store.update(old, new, source)
                except engine.SaveError as exc:
                    if exc.code != engine.BLOCKED:
                        raise
                    left = self.contacts_app.update(
                        old, new, self.store.details(old, new, source))["left"]
        except Exception as exc:
            action = "Update" if old else "Add"
            failures.append(engine.Failure(
                p.display, side, action, engine.explain_error(exc, action), str(exc),
                old.id if old else "", getattr(exc, "code", 0), p))
            engine.log.error("FAILED  [%s] %s: %s", LABEL[side], p.display, exc)
            if isinstance(exc, SyncError):
                raise
        else:
            p.saved.append(side)
            engine.log.info("SAVED   [%s] %s", LABEL[side], p.display)
            if left:
                failures.append(engine.Failure(
                    p.display, side, "Update" if old else "Add", self._left_out(left), "",
                    old.id if old else "", 0, p, partial=True))

    @staticmethod
    def _left_out(left):
        return f"Saved, except the {left}. Add it in Contacts."

    def _add_through_app(self, new, source_id, side):
        """Add an empty card, which macOS allows, and have the Contacts app fill it in."""
        try:
            card, details = self.store.add_empty(source_id, self.containers[side])
        except engine.SaveError as exc:
            raise ContactsAppError(f"macOS refused to add even an empty contact ({exc.code}). Add "
                                   "this one in Contacts.") from exc
        try:
            done = self.contacts_app.fill(card, new, details)
        except NoteChanged:
            raise  # it was filled in
        except Exception as exc:
            engine.log.error("FAILED  [%s] fill in new contact: %s [%s]", LABEL[side], exc,
                             type(exc).__name__)
            try:
                self.store.remove_empty(card)
            except Exception as again:
                engine.log.error("FAILED  [%s] remove unfinished contact: %s", LABEL[side], again)
                raise SyncError(f"A new contact could not be finished: {exc}\n\nLook for "
                                f"\u201c{engine.UNFINISHED}\u201d in {LABEL[side]} and delete it, "
                                "then scan again.") from exc
            raise
        return done | {"id": card.id}

    def fix_blocked(self, plan, task, todo, failures, progress=lambda done, total: None):
        """Make blocked changes through the Contacts app. Fixed ones leave the failures list."""
        engine.log.info("START   Contacts app | %d with notes, %d refused by macOS",
                        sum(f.noted for f in todo), sum(not f.noted for f in todo))
        fixed = in_a_row = 0
        self.stop, self.note = False, None
        try:
            for n, f in enumerate(todo):
                if self.stop:
                    engine.log.info("STOPPED by the user, %d left", len(todo) - n)
                    break
                old, new = f.pair.old[f.side], f.pair.new[f.side]
                try:
                    source = f.pair.old[next(s for s in SIDES if s != f.side)]
                    if old is None:
                        self.note = self._add_through_app(new, source.id, f.side)
                        f.card_id = self.note["id"]
                    else:
                        self.note = self.contacts_app.update(
                            old, new, self.store.details(old, new, source.id) if source else [])
                except NoteChanged as exc:
                    self.note = exc.note
                    f.code, f.reason = 0, str(exc)  # the change itself was made: don't repeat it
                    engine.log.error("FAILED  [%s] Contacts app %s: the note is different",
                                     LABEL[f.side], f.name)
                    raise
                except SyncError:
                    raise  # nothing can work until this is sorted out
                except Exception as exc:
                    f.code, f.reason, f.detail = 0, str(exc), type(exc).__name__
                    engine.log.error("FAILED  [%s] Contacts app %s: %s [%s]", LABEL[f.side],
                                     f.name, f.reason, f.detail)
                    in_a_row = 0 if isinstance(exc, NotSupported) else in_a_row + 1
                    if in_a_row == 5:
                        raise SyncError("Stopped after 5 failures in a row in the Contacts app. "
                                        "The reasons are in the list.") from None
                else:
                    in_a_row = 0
                    fixed += 1
                    if self.note["left"]:
                        f.code, f.noted, f.partial = 0, False, True
                        f.reason = self._left_out(self.note["left"])
                        engine.log.info("PARTLY  [%s] %s: without the %s", LABEL[f.side], f.name,
                                        self.note["left"])
                    else:
                        failures.remove(f)
                    f.pair.saved.append(f.side)
                    engine.log.info("SAVED   [%s] Contacts app %s", LABEL[f.side], f.name)
                    self._write_other_side(f, failures)
                progress(n + 1, len(todo))
        finally:
            engine.log.info("RESULT  Contacts app: %d saved", fixed)
            if fixed and task == STANDARDIZE:
                state = self._read_state(self.containers)
                if state:
                    self._save_state(engine.note_new_numbers(state, plan, failures))
        return fixed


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
        base = {"pair": p}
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


def confirm_label(parts):
    """One or two words for the confirming button: "Update 18"."""
    label = apply_label(parts).removesuffix("s").removesuffix(" Contact")
    return "Apply Changes" if "," in label else label


def duration(count):
    """About how long the Contacts app needs. It took just under 2 seconds each in a real run."""
    minutes = max(1, round(count * 2 / 60))
    return f"about {minutes} minute{'' if minutes == 1 else 's'}"


def failure_rows(failures):
    """Table rows for the changes that did not work."""
    return [{"name": f.name, "account": LABEL[f.side], "action": f.action, "failure": f,
             "reason": f"{f.reason} (error {f.code})" if f.code and not f.noted else f.reason}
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
