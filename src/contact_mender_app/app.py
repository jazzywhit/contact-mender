"""The window. It shows one step at a time: welcome, scan, overview, review, results."""
import asyncio
import os
import sys

import toga
from toga.sources import AccessorColumn
from toga.style.pack import BOLD, CENTER, COLUMN, ROW

import contact_mender as engine
from contact_mender import STANDARDIZE, SyncError, TWO_WAY
from contact_mender_app import mac
from contact_mender_app.demo import DemoContactsApp, DemoStore
from contact_mender_app.session import (
    ScanOutdated, Session, apply_label, confirm_label, failure_rows, ignored_rows, rows, totals, work_sentence)

TITLES = {
    "to-google": "Copy iCloud into Google",
    "to-icloud": "Copy Google into iCloud",
    TWO_WAY: "Two-Way: Make Both the Same",
    STANDARDIZE: "Standardize Phone Numbers (E164)",
}
EXPLAIN = {
    "to-google": "Google becomes your full list. iCloud is only read, never changed.",
    "to-icloud": "iCloud becomes your full list. Google is only read, never changed.",
    TWO_WAY: "Both accounts are changed. After the first sync, a contact you delete in one "
             "account is deleted from the other the next time you do this.",
    STANDARDIZE: "Rewrites phone numbers in both accounts, like +16175550100. Nothing else is "
                 "changed, and no contacts are copied.",
}
SYNC_TABS = {"add": "Add", "update": "Update", "delete": "Delete", "review": "Review"}
NUMBER_TABS = {"numbers": "Phone Numbers", "review": "Foreign Numbers",
               "skipped": "Check Numbers"}
WINDOW_TITLES = {  # short, and never the app's name: see DESIGN.md
    "welcome": "Welcome", "working": "Working", "accounts": "Accounts", "overview": "Overview",
    "ignored": "Ignored", "results": "Results",
    "to-google": "Copy to Google", "to-icloud": "Copy to iCloud", TWO_WAY: "Two-Way Sync",
    STANDARDIZE: "Phone Numbers"}
CHANGE_TABS = ("add", "update", "delete", "numbers")  # rows that can be left out

NAME, ACCOUNT = ("Name", "name", 200), ("Account", "account", 80)
CHANGE = [("Include", "pair", 60), NAME, ACCOUNT]
COLUMNS = {
    "add": [*CHANGE, ("Details", "change", 0)],
    "update": [*CHANGE, ("Details", "change", 0)],
    "delete": [*CHANGE, ("Details", "change", 0)],
    "numbers": [*CHANGE, ("Now", "now", 240), ("After", "after", 0)],
    "review": [NAME, ("Details", "change", 0)],
    "skipped": [NAME, ("Details", "change", 0)],
    "ignored": [NAME, ACCOUNT, ("What it contains", "change", 0)],
    "failed": [("Name", "name", 160), ACCOUNT, ("Change", "action", 80), ("What went wrong", "reason", 0)],
}


def in_thread(work, *args):
    """Run slow Contacts work off the main thread, freeing its Apple objects after."""
    def call():
        import objc
        with objc.autorelease_pool():
            return work(*args)
    return asyncio.to_thread(call)


# ---- building blocks

def heading(text, size=20, **style):
    return toga.Label(text, font_size=size, font_weight=BOLD, **style)


def quiet(text, **style):
    return mac.quiet(toga.Label(text, **style))


def column(*children, **style):
    return toga.Box(direction=COLUMN, children=list(children), **style)


def row(*children, **style):
    return toga.Box(direction=ROW, children=list(children), **style)


def centered(*children):
    """A step with little on it, in the middle of the window."""
    for child in children:
        if isinstance(child, toga.Label):
            child.style.text_align = CENTER
    return column(toga.Box(flex=1), column(*children, align_items=CENTER),
                  toga.Box(flex=1), flex=1, margin=32)


class IncludeColumn(AccessorColumn):
    """A checkbox on each row. on_toggle(row, checked) runs when a person clicks one."""

    def __init__(self, on_toggle):
        super().__init__("Include", "pair")
        self.on_toggle = on_toggle
        self.boxes = {}

    def widget(self, row):
        if row.n not in self.boxes:
            box = toga.Switch("", value=not row.pair.skip)
            box.on_change = lambda widget, **kwargs: self.on_toggle(row, widget.value)
            mac.describe_checkbox(box, f"Include {row.name}")
            self.boxes[row.n] = box, row.pair
        return self.boxes[row.n][0]

    def refresh(self):
        for box, pair in self.boxes.values():
            if box.value == pair.skip:
                box.value = not pair.skip


class ListTable(toga.Table):
    """A table that sorts when a heading is clicked and keeps its selection."""

    def __init__(self, key, data, on_toggle=None):
        self.records = [r | {"n": n} for n, r in enumerate(data)]
        self.include = IncludeColumn(on_toggle) if on_toggle else None
        super().__init__(
            columns=[self.include if name == "pair" else AccessorColumn(title, name)
                     for title, name, _ in COLUMNS[key]],
            data=self.records, multiple_select=True, flex=1)
        mac.set_widths(self, [width for *_, width in COLUMNS[key][:-1]])
        mac.make_sortable(self, [name for _, name, _ in COLUMNS[key]])

    def sort_by(self, key, ascending):
        def value(record):
            return record["pair"].skip if key == "pair" else str(record[key]).casefold()
        selected = {r.n for r in self.selection or []}
        self.records.sort(key=value, reverse=not ascending)
        self.data = self.records
        mac.select_rows(self, [i for i, r in enumerate(self.records) if r["n"] in selected])


class ContactMender(toga.App):
    def startup(self):
        self.demo = "--demo" in sys.argv or os.environ.get("CONTACT_MENDER_DEMO") == "1"
        self.session = None
        self.facts = None
        self.offers = {}
        self.task = None
        self.plan = None
        self.tables = {}
        self.busy = False
        self.asking = False  # a dialog is open
        self.step = "welcome"
        self.results = None
        # The Contacts app has fixed one contact, so it can be used for the rest.
        self.trusted = not self.demo and engine.CONTACTS_APP_PATH.exists()
        self.make_commands()
        self.main_window = toga.MainWindow(title="Welcome", size=(980, 680))
        if self.demo:
            mac.set_subtitle(self.main_window, "Demo with made-up contacts")
        self.on_exit = self.may_exit
        self.show_welcome()
        self.main_window.show()

    # ---- the menu bar: every action, always listed, dimmed when it can't be used

    def make_commands(self):
        contacts = toga.Group("Contacts", order=40)
        self.back_command = toga.Command(self.back, "Back", shortcut=toga.Key.MOD_1 + "[",
                                         tooltip="Back to the overview", group=toga.Group.VIEW)
        self.scan_command = toga.Command(self.scan, "Scan Contacts", shortcut=toga.Key.MOD_1 + "r",
                                         tooltip="Read both accounts again", group=contacts)
        self.task_commands = {
            task: toga.Command(self.reviewer(task), f"{title}\u2026", group=contacts,
                               section=1, order=n)
            for n, (task, title) in enumerate(TITLES.items())}
        self.include_command = toga.Command(self.include_selected, "Include Selected",
                                            group=contacts, section=2, order=0)
        self.exclude_command = toga.Command(self.exclude_selected, "Leave Out Selected",
                                            group=contacts, section=2, order=1)
        self.apply_command = toga.Command(self.apply, "Apply Changes", group=contacts, section=2,
                                          order=2, tooltip="Asks you to confirm, and backs up first")
        self.ignored_command = toga.Command(self.show_ignored, "Show Ignored Contacts",
                                            group=contacts, section=3, order=0)
        self.fix_command = toga.Command(self.fix_blocked, "Fix Blocked Contacts\u2026",
                                        group=contacts, section=3, order=1)
        self.log_command = toga.Command(self.show_log, "Show Log in Finder",
                                        group=toga.Group.HELP)
        self.commands.add(self.back_command, self.scan_command, *self.task_commands.values(),
                          self.include_command, self.exclude_command, self.apply_command,
                          self.ignored_command, self.fix_command, self.log_command)

    def reviewer(self, task):
        async def review(widget, **kwargs):
            await self.review(task)
        return review

    def refresh_commands(self):
        free = not self.busy and not self.asking
        chosen = self.step == "review"
        for command, usable in {
                self.back_command: self.step in ("review", "ignored", "results"),
                self.scan_command: self.step in ("welcome", "overview", "ignored", "results"),
                self.include_command: chosen and bool(self.tables),
                self.exclude_command: chosen and bool(self.tables),
                self.apply_command: chosen and bool(totals(self.plan)),
                self.ignored_command: bool(self.facts and self.facts.ignored),
                self.fix_command: self.step == "results" and bool(self.blocked())}.items():
            command.enabled = free and usable
        for task, command in self.task_commands.items():
            offer = self.facts and self.offers.get(task)
            command.enabled = free and isinstance(offer, list) and bool(offer)

    # ---- helpers

    async def ask(self, dialog):
        """Show a dialog. The menu bar stays off meanwhile, so nothing can start behind it."""
        self.asking = True
        self.refresh_commands()
        try:
            return await self.main_window.dialog(dialog)
        finally:
            self.asking = False
            self.refresh_commands()

    def go(self, name, content, *commands):
        """Show a step, with only the toolbar buttons that make sense there."""
        self.step = name
        self.main_window.title = WINDOW_TITLES[self.task if name == "review" else name]
        toolbar = self.main_window.toolbar

        def change():
            self.main_window.content = content
            if set(toolbar) != set(commands):
                toolbar.clear()
                if commands:
                    toolbar.add(*commands)
        mac.keep_size(self.main_window, change)
        self.refresh_commands()
        mac.tidy_toolbar(self.main_window, self.back_command)
        mac.toolbar_text(self.scan_command, "Scan Again" if self.facts else "Scan Contacts")

    def show_working(self, text):
        self.busy = True
        self.working_text = quiet(text, margin_top=12)
        self.progress = toga.ProgressBar(max=None, width=280)
        self.go("working", centered(self.progress, self.working_text))
        self.progress.start()

    def show_start(self):
        """The overview, or the welcome if nothing has been scanned."""
        self.show_overview() if self.facts else self.show_welcome()

    async def fail(self, exc):
        engine.log.error("%s", exc, exc_info=not isinstance(exc, SyncError))
        self.busy = False
        self.show_start()
        text = str(exc) if isinstance(exc, SyncError) else (
            f"Something unexpected went wrong: {exc}\n\nDetails are in {engine.LOG_PATH}")
        await self.ask(toga.ErrorDialog("Contact Mender", text))

    async def may_exit(self, app, **kwargs):
        if self.busy:
            await self.ask(toga.InfoDialog(
                "Still working", "Please wait until this step has finished."))
            return False
        return True

    async def back(self, command, **kwargs):
        self.show_start()

    # ---- step 1: welcome and scan

    def show_welcome(self):
        self.go("welcome", centered(
            heading("Contact Mender", 28),
            quiet("Keep your iCloud and Google contacts in sync, and tidy up phone numbers.",
                  margin_top=10),
            mac.primary(toga.Button("Scan Contacts", on_press=self.scan, margin_top=28,
                                    width=180)),
            quiet("Scanning only reads your contacts. You choose what happens next.",
                  margin_top=12)))

    def make_session(self):
        if self.demo:
            store = DemoStore(blocked=True)
            return Session(store, store.save_state, store.read_state, config={},
                           contacts_app=DemoContactsApp(store))
        return Session(engine.AppleStore())

    async def scan(self, widget=None, **kwargs):
        if self.busy:
            return
        if await self.read_contacts():
            self.show_overview()

    async def read_contacts(self):
        """Scan both accounts. Returns True, or shows what is in the way."""
        self.show_working("Reading your contacts\u2026")
        self.facts = None  # an old summary must not outlive a failed scan
        try:
            if self.session is None:
                self.session = self.make_session()
            if not self.session.containers and not await in_thread(self.session.find_accounts):
                choices = await in_thread(self.session.account_choices)
                if len(choices) < 2:
                    raise SyncError("Two contact accounts are needed. Turn on Contacts for iCloud "
                                    "and Google in System Settings > Internet Accounts.")
                self.busy = False
                self.show_accounts(choices)
                return False
            facts = await in_thread(self.session.scan)
            self.offers = await in_thread(self.session.offers)
        except Exception as exc:
            await self.fail(exc)
            return False
        self.facts = facts
        self.busy = False
        return True

    def show_accounts(self, choices):
        self.choices = choices
        self.account_pickers = {
            side: toga.Selection(items=list(choices), value=list(choices)[n], width=420)
            for n, side in enumerate(engine.SIDES)}
        self.go("accounts", centered(
            heading("Which accounts are these?"),
            quiet("They could not be recognized by name.", margin_top=8, margin_bottom=16),
            *[row(toga.Label(engine.LABEL[side], width=70), picker, margin_top=8,
                  align_items=CENTER) for side, picker in self.account_pickers.items()],
            mac.primary(toga.Button("Use These Accounts", on_press=self.use_accounts,
                                    margin_top=24, width=180))))

    async def use_accounts(self, widget, **kwargs):
        try:
            self.session.set_accounts(*(self.choices[p.value]
                                        for p in self.account_pickers.values()))
        except SyncError:
            await self.ask(toga.ErrorDialog(
                "Contact Mender", "Choose two different accounts."))
            return
        if not self.demo:
            engine.write_private(engine.CONFIG_PATH,
                                 engine.json.dumps(self.session.containers, indent=2))
        await self.scan()

    # ---- step 2: how things stand, and what can be done about it

    def show_overview(self):
        f = self.facts
        counts = row(*[column(heading(f"{n:,}", 40, text_align=CENTER),
                              quiet(name, text_align=CENTER), flex=1)
                       for n, name in ((f.icloud, "in iCloud"), (f.google, "in Google"),
                                       (f.both, "in both"))])
        small = row(quiet("  ·  ".join(f.details())), margin_top=16, gap=10, align_items=CENTER)
        if f.ignored:
            small.add(toga.Button("Show Ignored", on_press=self.show_ignored))
        actions = []
        for task, offer in self.offers.items():
            actions += [toga.Divider(margin_top=12, margin_bottom=12), self.action_row(task, offer)]
        self.go("overview", column(
            counts, column(small, align_items=CENTER),
            heading("What would you like to do?", 16, margin_top=28), *actions,
            flex=1, margin=32), self.scan_command)

    def action_row(self, task, offer):
        """One thing to do, what it would change right now, and a button if there is any."""
        if isinstance(offer, str):
            detail, ready = offer, False
        elif not offer:
            detail, ready = "Nothing to do.", False
        elif task == STANDARDIZE:
            n = self.facts.numbers_to_fix
            where = " and ".join(f"{n:,} in {account}" for n, _, account in offer)
            detail = (f"Rewrites {n:,} phone number{'' if n == 1 else 's'}. "
                      f"Contacts to update: {where}.")
            ready = True
        else:
            detail, ready = work_sentence(offer), True
        out = row(column(toga.Label(TITLES[task], font_weight=BOLD), quiet(detail, margin_top=3),
                         flex=1), align_items=CENTER)
        if ready:
            out.add(toga.Button("Review\u2026", on_press=self.reviewer(task), width=100))
        return out

    async def show_ignored(self, widget, **kwargs):
        self.go("ignored", column(
            heading("Ignored contacts"),
            quiet("They have no phone or email, so they are never copied, changed or deleted.",
                  margin_top=6, margin_bottom=16),
            ListTable("ignored", ignored_rows(self.session.ignored)), flex=1, margin=24),
            self.back_command)

    # ---- step 3: look through the changes

    async def review(self, task, prefer=None):
        """Show what a task would change. prefer is the account that wins disagreements."""
        prefer = prefer or ("icloud" if task == "to-icloud" else "google")
        try:
            plan = self.session.plan(task, prefer)
        except Exception as exc:
            await self.fail(exc)
            return
        self.task, self.plan = task, plan
        names = NUMBER_TABS if task == STANDARDIZE else SYNC_TABS
        data = rows(plan)
        self.tables = {
            key: ListTable(key, data[key], self.toggled if key in CHANGE_TABS else None)
            for key in names if data[key]}
        self.total = quiet("", flex=1)
        parts = [heading(TITLES[task]), quiet(EXPLAIN[task], margin_top=6)]
        if plan.disagreements:
            self.prefer = toga.Selection(items=["Google", "iCloud"], width=110,
                                         value=engine.LABEL[prefer], on_change=self.prefer_changed)
            count = ("1 job detail differs" if plan.disagreements == 1 else
                     f"{plan.disagreements:,} job details differ")
            parts.append(row(toga.Label(f"{count} between the accounts. Keep the one from"),
                             self.prefer, margin_top=14, gap=8, align_items=CENTER))
        if self.tables:
            self.tabs = toga.OptionContainer(flex=1, margin_top=14, content=[
                (f"{names[key]} ({len(data[key]):,})", t) for key, t in self.tables.items()])
            parts += [self.tabs, row(self.total, margin_top=12)]
        else:
            parts.append(toga.Label("Nothing to change.", margin_top=24))
        self.go("review", column(*parts, flex=1, margin=24), self.back_command, self.apply_command)
        self.refresh_total()

    async def prefer_changed(self, widget, **kwargs):
        await self.review(self.task, self.prefer.value.lower())

    def toggled(self, row, checked):
        """A checkbox was clicked. On a selected row, it sets every selected row."""
        if row.pair.skip != checked:
            return  # only catching up with a change made elsewhere
        selected = self.selected_changes()
        self.set_included(selected if any(r.n == row.n for r in selected) else [row], checked)

    def selected_changes(self):
        key = list(self.tables)[self.tabs.current_tab.index]
        return (self.tables[key].selection or []) if key in CHANGE_TABS else []

    def set_included(self, chosen, included):
        for r in chosen:
            r.pair.skip = not included
        for t in self.tables.values():  # one person can have several rows
            if t.include:
                t.include.refresh()
        self.refresh_total()

    def include_selected(self, widget, **kwargs):
        self.set_included(self.selected_changes(), True)

    def exclude_selected(self, widget, **kwargs):
        self.set_included(self.selected_changes(), False)

    def refresh_total(self):
        parts = totals(self.plan)
        left_out = sum(p.skip for p in self.plan.pairs)
        self.total.text = (work_sentence(parts) or "Nothing will be changed.") + (
            f" Left out: {left_out:,}." if left_out else "")
        self.refresh_commands()
        deletes = any(action.startswith("delete") for _, action, _ in parts)
        mac.toolbar_text(self.apply_command, apply_label(parts), prominent=not deletes)

    # ---- step 4: apply

    def take_lock(self):
        lock = None if self.demo else engine.acquire_lock()
        if lock is None and not self.demo:
            raise SyncError("Another Contact Mender run is in progress. Try again shortly.")
        return lock

    def report(self, verb, every=10):
        """A progress callback that is safe to call from another thread."""
        def progress(done, total):
            def show():
                self.progress.max = total
                self.progress.value = done
                self.working_text.text = f"{verb}: {done:,} of {total:,}"
            if done == total or done % every == 0:
                self.loop.call_soon_threadsafe(show)
        return progress

    async def apply(self, command=None, **kwargs):
        parts = totals(self.plan) if self.step == "review" else None
        if self.busy or self.asking or not parts:
            return
        task, plan = self.task, self.plan
        deletes = sum(n for n, action, _ in parts if action.startswith("delete"))
        warning = (f"\n\nThis deletes {deletes:,} contacts, more than usual. Check the Delete tab."
                   if deletes > engine.DEFAULT_MAX_DELETES else "")
        contacts_app = ("\n\nIf macOS blocks a change, the Contacts app makes it instead. That can "
                        "take several minutes." if self.trusted else "")
        if not await self.ask(mac.name_buttons(toga.ConfirmDialog(
                "Change your contacts?",
                f"{work_sentence(parts)}{warning}\n\nBoth accounts are backed up first, without notes. "
                f"There is no undo button.{contacts_app}"), confirm_label(parts), bool(deletes))):
            return
        self.show_working("Backing up, then applying\u2026")
        lock, problem = None, None
        try:
            lock = self.take_lock()
            failures = await in_thread(self.session.apply, plan, task, self.report("Applying"))
            blocked = [f for f in failures if f.blocked]
            if blocked and self.trusted:
                problem = await self.use_contacts_app(plan, task, blocked, failures)
        except ScanOutdated as exc:
            self.busy = False
            await self.ask(toga.InfoDialog("Your contacts changed", str(exc)))
            await self.scan()
            return
        except Exception as exc:
            await self.fail(exc)
            return
        finally:
            if lock is not None:
                os.close(lock)
        if await self.read_contacts():  # if not, it said why, and the results still show
            failures += await self.lost_changes(plan, failures)
        self.busy = False
        self.show_results(task, plan, failures)
        if problem:
            await self.ask(toga.ErrorDialog("The Contacts app could not be used", problem))

    # ---- step 5: how it went

    def blocked(self):
        return [f for f in self.results[2] if f.blocked] if self.results else []

    def show_results(self, task, plan, failures, note=""):
        self.results = task, plan, failures
        saved = sum(len(p.saved) for p in plan.pairs)
        blocked = self.blocked()
        done = toga.Button("Done", on_press=self.back, width=100)
        if not blocked:
            mac.primary(done)
        follow_up = []
        if self.facts and task != STANDARDIZE and self.offers.get(STANDARDIZE):
            follow_up = [toga.Divider(margin_top=16, margin_bottom=12),
                         quiet("Next, you may want to", margin_bottom=6),
                         self.action_row(STANDARDIZE, self.offers[STANDARDIZE])]
        if not failures:
            self.failed_table = None
            self.go("results", centered(
                heading("All Done", 28),
                quiet(f"{TITLES[task]}: {saved:,} saved.", margin_top=10),
                quiet("Both accounts were backed up first.", margin_top=4, margin_bottom=24), done,
                *([column(*follow_up, width=640, margin_top=24)] if follow_up else [])))
            return
        self.failed_table = ListTable("failed", failure_rows(failures))
        self.go("results", column(
            row(column(heading(f"{saved:,} saved, {len(failures):,} not saved"),
                       quiet(f"{TITLES[task]}. Both accounts were backed up first.",
                             margin_top=6), flex=1), done, align_items=CENTER),
            *([self.blocked_panel(len(blocked), note)] if blocked else []),
            column(self.failed_table, flex=1, margin_top=16), *follow_up, flex=1, margin=24))

    def blocked_panel(self, count, note):
        """What to do about blocked changes, placed above the list so it can't be missed."""
        if self.trusted:
            title = note or f"{count:,} can be fixed with the Contacts app"
            text = "Apple's Contacts app is allowed to change contacts that have a note."
            button = f"Fix {count:,}\u2026"
        else:
            title = note or f"macOS blocked {count:,}, usually because the contact has a note"
            text = ("Apple's Contacts app is allowed to change them. Try one first: select it "
                    "below, or the first is used.")
            button = "Try One\u2026"
        return column(
            toga.Divider(margin_top=16, margin_bottom=12),
            row(column(toga.Label(title, font_weight=BOLD), quiet(text, margin_top=3), flex=1),
                mac.primary(toga.Button(button, on_press=self.fix_blocked, width=120)),
                align_items=CENTER))

    async def fix_blocked(self, widget, **kwargs):
        """Send blocked changes to the Contacts app: one as a trial, and then the rest."""
        todo = self.blocked()
        if self.busy or self.asking or not todo:
            return
        task, plan, failures = self.results
        trial = not self.trusted
        if trial:
            picked = [r.failure for r in self.failed_table.selection or [] if r.failure.blocked]
            todo = (picked or todo)[:1]
            f = todo[0]
            dialog = toga.ConfirmDialog(
                f"Try {f.name} in the Contacts app?",
                f"In {engine.LABEL[f.side]}: {engine.describe(f.pair.old[f.side], f.pair.new[f.side])}"
                "\n\nThe Contacts app opens in the background. macOS may ask you to allow control "
                "of Contacts.")
        else:
            dialog = toga.ConfirmDialog(
                f"Fix {len(todo):,} with the Contacts app?",
                "The Contacts app makes the changes one by one, which can take several minutes. "
                "There is no undo button. Your backup from before this run is kept.")
        if not await self.ask(mac.name_buttons(dialog, "Try It" if trial else f"Fix {len(todo):,}")):
            return
        self.show_working("Asking the Contacts app\u2026")
        lock, problem, lost, name = None, None, [], todo[0].name
        before = len(failures)
        try:
            lock = self.take_lock()
            problem = await self.use_contacts_app(plan, task, todo, failures)
        except SyncError as exc:
            problem = str(exc)
        finally:
            if lock is not None:
                os.close(lock)
        fixed = before - len(failures)
        if fixed and await self.read_contacts():
            lost = await self.lost_changes(plan, failures)
            failures += lost
        self.busy = False
        note = ""
        if trial and fixed and not lost and self.facts:
            self.trusted = True
            if not self.demo:
                engine.write_private(engine.CONTACTS_APP_PATH, "ok\n")
            note = f"It worked. Check {name} in Contacts, including the note, then fix the rest"
        elif trial and not problem:
            note = f"{name} could not be changed. The reason is in the list"
        self.show_results(task, plan, failures, note)
        if problem:
            await self.ask(toga.ErrorDialog("The Contacts app could not be used", problem))

    async def use_contacts_app(self, plan, task, todo, failures):
        """Returns what stopped it, if anything did. Fixed changes leave the failures list."""
        self.working_text.text = "Asking the Contacts app\u2026"
        try:
            await in_thread(self.session.fix_blocked, plan, task, todo, failures,
                            self.report("Changing in Contacts", every=1))
        except Exception as exc:
            engine.log.error("%s", exc, exc_info=not isinstance(exc, SyncError))
            return str(exc)

    async def lost_changes(self, plan, failures):
        """Saved changes that a fresh scan does not show. They can take a moment to appear."""
        known = {(f.card_id, f.side) for f in failures}
        for wait in (0, 1, 1):
            if wait:
                self.busy = True
                await asyncio.sleep(self.session.contacts_app.settle)
                if not await self.read_contacts():
                    return []
            lost = [f for f in self.session.check(plan) if (f.card_id, f.side) not in known]
            if not lost:
                break
        return lost

    def show_log(self, widget, **kwargs):
        mac.reveal(engine.LOG_PATH)


def main():
    engine.setup_logging()
    return ContactMender("Contact Mender", "io.github.jazzywhit.contact-mender-app")
