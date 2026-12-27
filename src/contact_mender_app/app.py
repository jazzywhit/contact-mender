"""The window. It shows one step at a time: welcome, scan, overview, review, results."""
import asyncio
import os
import sys
import textwrap

import toga
from toga.sources import AccessorColumn
from toga.style.pack import BOLD, CENTER, COLUMN, ROW

import contact_mender as engine
from contact_mender import STANDARDIZE, SyncError, TWO_WAY
from contact_mender_app import mac
from contact_mender_app.demo import DemoContactsApp, DemoStore
from contact_mender_app.session import (
    ScanOutdated, Session, apply_label, confirm_label, duration, failure_rows, ignored_rows, rows, totals, work_sentence)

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
    "ignored": "Ignored", "results": "Results", "fix": "Contacts with Notes",
    "setup": "Permissions",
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


def paragraph(text, **style):
    """Text over several lines, since Toga's labels don't wrap."""
    return toga.Label(textwrap.fill(text, 92), **style)


def card(title, *body, buttons=(), others=()):
    """One step of a guided task: what is going on, then the choices, with the main one last."""
    return column(
        toga.Box(flex=1),
        row(toga.Box(flex=1),
            column(heading(title, 24), *body,
                   row(*others, toga.Box(flex=1), *buttons, gap=8, margin_top=28), width=660),
            toga.Box(flex=1)),
        toga.Box(flex=2), flex=1, margin=32)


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
        self.checking = False  # permissions are being looked up
        self.access = {}
        self.step = "setup"
        self.results = None
        # Someone has checked a contact that the Contacts app fixed, so use it for the rest.
        self.trusted = (not self.demo and engine.CONTACTS_APP_PATH.exists()
                        and engine.CONTACTS_APP_PATH.read_text().strip() == "checked")
        self.make_commands()
        self.main_window = toga.MainWindow(title="Welcome", size=(980, 680))
        if self.demo:
            mac.set_subtitle(self.main_window, "Demo with made-up contacts")
        self.on_exit = self.may_exit
        self.main_window.on_gain_focus = self.recheck
        self.go("setup", centered(quiet("Checking permissions\u2026")))
        self.main_window.show()

    async def on_running(self, **kwargs):
        try:
            if await self.permitted():
                self.show_welcome()
        except Exception as exc:
            await self.fail(exc)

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
        self.fix_command = toga.Command(self.show_blocked, "Change Contacts with Notes\u2026",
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
                self.back_command: self.step in ("review", "ignored", "results", "fix"),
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

    def show_working(self, text, stop=False, about=()):
        self.busy = True
        self.working_text = quiet(text, margin_top=12)
        self.progress = toga.ProgressBar(max=None, width=280)
        extra = [toga.Button("Stop", on_press=self.stop, width=100, margin_top=20)] if stop else []
        self.go("working", centered(*about, self.progress, self.working_text, *extra))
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

    # ---- permissions: both are needed before anything else

    async def permitted(self, ask=False):
        """True if both permissions are on. If not, shows how to turn them on."""
        if self.checking:
            return False
        self.checking = True
        try:
            if self.session is None:
                self.session = self.make_session()
            self.access = await in_thread(self.session.access, ask)
        finally:
            self.checking = False
        if all(state == "on" for state in self.access.values()):
            return True
        self.busy = False
        self.show_setup()
        return False

    def show_setup(self):
        """What each permission is for, and the next step for the ones that are missing."""
        states = {"on": "\u2713 On", "ask": "Not allowed yet", "off": "Turned off"}
        items = []
        for key, name, why, pane in (
                ("contacts", "Contacts",
                 "To read both accounts and make most changes quickly.", "Privacy_Contacts"),
                ("control", "Control of the Contacts app",
                 "To change contacts with notes, which only that app can do.",
                 "Privacy_Automation")):
            state = self.access[key]
            line = row(column(toga.Label(name, font_weight=BOLD), quiet(why, margin_top=3), flex=1),
                       toga.Label(states[state]), align_items=CENTER, gap=12, margin_top=18)
            if state == "off":
                line.add(toga.Button("Open Settings", on_press=self.settings_opener(pane)))
            items.append(line)
        # macOS lists the program that started this one, which is the terminal during development.
        listed = "your terminal app" if "TERM_PROGRAM" in os.environ else "Contact Mender"
        steps = []
        if self.access["contacts"] == "off":
            steps.append(f"In Settings, turn on {listed} in the Contacts list, with full access.")
        if self.access["control"] == "off":
            steps.append(f"In Settings, find {listed} in the Automation list and turn on Contacts "
                         "under it.")
        if steps:
            steps.append("Then come back here. If macOS offers to quit and reopen, accept.")
        if "ask" in self.access.values():
            steps.append("macOS will ask you to confirm. Choose Allow.")
            button = toga.Button("Continue", on_press=self.allow)
        else:
            button = toga.Button("Check Again", on_press=self.recheck)
        self.go("setup", card(
            "Let Contact Mender use your contacts",
            paragraph("Two permissions are needed. Your contacts stay on this Mac, and nothing "
                      "changes until you review it and apply.", margin_top=12),
            *items, *[paragraph(text, margin_top=18 if n == 0 else 6)
                      for n, text in enumerate(steps)],
            buttons=[mac.primary(button)]))

    def settings_opener(self, pane):
        def show(widget, **kwargs):
            mac.open_settings(pane)
        return show

    async def allow(self, widget, **kwargs):
        widget.enabled = False
        await self.setup_step(ask=True)

    async def recheck(self, widget=None, **kwargs):
        """Look again, also when the window comes back to the front from Settings."""
        if self.step == "setup" and self.access and not self.checking:
            await self.setup_step()

    async def setup_step(self, ask=False):
        try:
            if await self.permitted(ask):
                self.show_start()
        except Exception as exc:
            engine.log.error("%s", exc)
            self.show_setup()
            await self.ask(toga.ErrorDialog("Contact Mender", str(exc)))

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

    async def read_contacts(self, notes=True):
        """Scan both accounts. Returns True, or shows what is in the way.

        notes=False skips looking up notes and permissions, for a check right after a change.
        """
        self.show_working("Reading your contacts, and finding the ones with notes\u2026" if notes
                          else "Checking the result\u2026")
        self.facts = None  # an old summary must not outlive a failed scan
        try:
            if notes and not await self.permitted():
                return False
            if not self.session.containers and not await in_thread(self.session.find_accounts):
                choices = await in_thread(self.session.account_choices)
                if len(choices) < 2:
                    raise SyncError("Two contact accounts are needed. Turn on Contacts for iCloud "
                                    "and Google in System Settings > Internet Accounts.")
                self.busy = False
                self.show_accounts(choices)
                return False
            facts = await in_thread(self.session.scan, notes)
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
        slow = self.session.slow_offers.get(task) if ready else 0
        if slow:
            detail += f" {self.notes_sentence(slow)}"
        out = row(column(toga.Label(TITLES[task], font_weight=BOLD), quiet(detail, margin_top=3),
                         flex=1), align_items=CENTER)
        if ready:
            out.add(toga.Button("Review\u2026", on_press=self.reviewer(task), width=100))
        return out

    def notes_sentence(self, count):
        return (f"{count:,} {'has a note' if count == 1 else 'have notes'}, which takes "
                f"{duration(count)}.")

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
        slow = self.session.slow(self.plan)
        if slow:
            self.total.text += f" {self.notes_sentence(slow)}"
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
        slow = self.session.slow(plan)
        notes = ("\n\nThe quick changes come first. " + self.notes_sentence(slow) +
                 " You can stop at any time." if slow else "")
        if not await self.ask(mac.name_buttons(toga.ConfirmDialog(
                "Change your contacts?",
                f"{work_sentence(parts)}{warning}\n\nBoth accounts are backed up first, without notes. "
                f"There is no undo button.{notes}"), confirm_label(parts), bool(deletes))):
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
        if await self.read_contacts(notes=False):  # if not, it said why, and the results still show
            failures += await self.lost_changes(plan, failures)
        self.busy = False
        self.results = task, plan, failures
        self.show_blocked() if self.blocked() else self.show_results()
        if problem:
            await self.ask(toga.ErrorDialog("The Contacts app could not finish", problem))

    # ---- step 5: how it went

    def blocked(self):
        return [f for f in self.results[2] if f.blocked] if self.results else []

    def show_results(self, widget=None, **kwargs):
        task, plan, failures = self.results
        saved = sum(len(p.saved) for p in plan.pairs)
        blocked = self.blocked()
        done = toga.Button("Done", on_press=self.back, width=100)
        buttons = [done]
        if blocked:
            buttons.append(toga.Button("Change Contacts with Notes\u2026", on_press=self.show_blocked))
        mac.primary(buttons[-1])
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
        partial = sum(f.partial for f in failures)
        result = f"{saved:,} saved"
        if partial:
            result += f", {partial:,} without every detail"
        if len(failures) > partial:
            result += f", {len(failures) - partial:,} not saved"
        self.go("results", column(
            row(column(heading(result),
                       quiet(f"{TITLES[task]}. Both accounts were backed up first.",
                             margin_top=6), flex=1), *buttons, gap=8, align_items=CENTER),
            column(self.failed_table, flex=1, margin_top=16), *follow_up, flex=1, margin=24))

    # ---- step 6: contacts with notes, which only the Contacts app can change. The first time,
    # try one and check it, then do the rest.

    def groups(self, failures):
        """Why these changes were not made the quick way."""
        noted = sum(f.noted for f in failures)
        other = len(failures) - noted
        out = []
        if noted:
            out.append(f"{noted:,} {'has a note' if noted == 1 else 'have notes'}.")
        new = sum(f.action == "Add" for f in failures)
        other -= new
        if new:
            out.append(f"{new:,} new contact{' was' if new == 1 else 's were'} refused, probably "
                       "because of a note in the other account.")
        if other:
            out.append(f"{other:,} couldn't be saved the quick way, probably because of an empty "
                       "note.")
        return "\n".join(out)

    def show_blocked(self, widget=None, **kwargs):
        if self.trusted:
            self.show_rest()
            return
        blocked = self.blocked()
        saved = sum(len(p.saved) for p in self.results[1].pairs)
        self.go("fix", card(
            f"{self.count(blocked)} will take longer",
            paragraph("macOS only lets Apple's Contacts app change a contact that has a note. "
                      "Contact Mender can ask it to make each of these changes, one at a time. That "
                      f"takes {duration(len(blocked))}.", margin_top=12),
            quiet(self.groups(blocked), margin_top=12),
            quiet(f"{self.where(blocked)}. {saved:,} quick change{'' if saved == 1 else 's'} saved.",
                  margin_top=8),
            toga.Label("Start with one", font_weight=BOLD, margin_top=24),
            paragraph("You will see its note from before and after. Nothing else changes until you "
                      "have checked it. This is only needed the first time.", margin_top=6),
            others=[toga.Button("Show List", on_press=self.show_results)],
            buttons=[toga.Button("Not Now", on_press=self.back),
                     mac.primary(toga.Button("Try One Contact\u2026", on_press=self.show_try))]))

    def count(self, failures):
        return "1 contact" if len(failures) == 1 else f"{len(failures):,} contacts"

    def where(self, failures):
        counts = [(sum(f.side == side for f in failures), engine.LABEL[side])
                  for side in engine.SIDES]
        return ", ".join(f"{n:,} in {name}" for n, name in counts if n)

    def show_try(self, widget=None, **kwargs):
        # A new contact has no note to compare, so offer those only if there is nothing else.
        blocked = self.blocked()
        choices = sorted([f for f in blocked if f.action == "Update"] or blocked, key=lambda f: (f.name.casefold(), f.side))
        self.pick = toga.Selection(
            items=[{"label": f"{f.name} ({engine.LABEL[f.side]})", "failure": f} for f in choices],
            accessor="label", width=360, on_change=self.describe_try)
        self.try_text = paragraph("", margin_top=14)
        self.go("fix", card(
            "Try one contact",
            paragraph("Pick someone you know, ideally with a note you would recognize. Only this "
                      "contact will change.", margin_top=12),
            row(self.pick, margin_top=16), self.try_text,
            quiet("Next, you will see the contact's note from before and after, so you can compare.",
                  margin_top=14),
            buttons=[toga.Button("Go Back", on_press=self.show_blocked),
                     mac.primary(toga.Button("Change This Contact", on_press=self.try_one))]))
        self.describe_try()

    def changes(self, f):
        """What fixing one blocked change does, in each account it touches."""
        p = f.pair
        sides = [f.side] + [s for s in engine.SIDES
                            if s != f.side and p.writes(s) and s not in p.saved and p.new[s]]
        return [f"In {engine.LABEL[s]}: " + (engine.describe(p.old[s], p.new[s]) if p.old[s]
                                             else "add this contact") for s in sides]

    def describe_try(self, widget=None, **kwargs):
        self.try_text.text = "\n".join(
            textwrap.fill(line, 92) for line in self.changes(self.pick.value.failure))

    async def try_one(self, widget, **kwargs):
        f = self.pick.value.failure
        changes = self.changes(f)
        problem, lost = await self.fix([f])
        note = self.session.note
        if note and note["before"] != note["after"]:
            self.show_check(f, changes, problem)
        elif (not f.partial and any(f is other for other in self.results[2])) or lost:
            reason = problem or (lost[0].reason if lost else f.reason)
            self.show_try_failed(f, reason)
        else:
            self.show_check(f, changes, problem)

    def show_check(self, f, changes, problem):
        """The person decides whether the contact, and above all its note, is still right."""
        note = self.session.note or {"before": "", "after": ""}
        same = note["before"] == note["after"]
        found = ("A fresh scan shows the change." if self.facts else
                 "The scan to confirm the change didn't finish, so check it with care.")
        if note["before"] or note["after"]:
            notes = [toga.Label("The note is the same as before." if same else
                                "The note is different.", font_weight=BOLD, margin_top=20),
                     row(*[column(quiet(title, margin_bottom=4),
                                  toga.MultilineTextInput(value=note[key], readonly=True, height=130),
                                  flex=1)
                           for title, key in (("Note before", "before"), ("Note now", "after"))],
                         gap=16, margin_top=8)]
        else:
            notes = [toga.Label("The note is empty, as it was before.", font_weight=BOLD,
                                margin_top=20)]
        self.go("fix", card(
            f"Does {f.name} look right?" if same else f"Check {f.name}",
            *([paragraph(found, margin_top=12)] if same else []),
            *[paragraph(line, margin_top=6) for line in changes], *notes,
            *([paragraph(problem, margin_top=12)] if problem else []),
            others=[toga.Button("Open in Contacts", on_press=self.opener(f))],
            buttons=[mac.primary(toga.Button("Done", on_press=self.back, width=100))]
            if not same else [
                     toga.Button("Something's Wrong", on_press=self.stopper(f, changes)),
                     mac.primary(toga.Button("Looks Right", on_press=self.confirm_check))]))

    def opener(self, f):
        async def show(widget, **kwargs):
            await in_thread(self.session.contacts_app.show, f.card_id)
        return show

    def stopper(self, f, changes):
        def stop(widget, **kwargs):
            self.session.note = None
            self.go("fix", card(
                "Nothing else was changed",
                paragraph(f"{f.name} is the only contact that the Contacts app changed. You can "
                          "correct it there. This is what was changed:", margin_top=12),
                *[paragraph(line, margin_top=6) for line in changes],
                quiet("The backup from before this run is kept, without notes.", margin_top=14),
                others=[toga.Button("Open in Contacts", on_press=self.opener(f))],
                buttons=[mac.primary(toga.Button("Done", on_press=self.back, width=100))]))
        return stop

    def show_try_failed(self, f, reason):
        again = bool(self.blocked())
        self.go("fix", card(
            f"{f.name} couldn't be changed", paragraph(reason, margin_top=12),
            quiet("No other contact was tried.", margin_top=8),
            others=[toga.Button("Show List", on_press=self.show_results),
                    *([toga.Button("Open in Contacts", on_press=self.opener(f))]
                      if f.card_id else [])],
            buttons=[toga.Button("Not Now", on_press=self.back),
                     *([mac.primary(toga.Button("Try Again\u2026", on_press=self.show_try))]
                       if again else [])]))

    def confirm_check(self, widget, **kwargs):
        self.trusted = True
        self.session.note = None
        if not self.demo:
            engine.write_private(engine.CONTACTS_APP_PATH, "checked\n")
        self.show_rest() if self.blocked() else self.show_results()

    def show_rest(self):
        blocked = self.blocked()
        self.go("fix", card(
            f"{self.count(blocked)} left to change",
            quiet(self.groups(blocked), margin_top=12),
            quiet(f"{self.where(blocked)}.", margin_top=8),
            paragraph("The Contacts app changes them one at a time, which takes "
                      f"{duration(len(blocked))}. Every note is compared before and after, and "
                      "everything stops if one is different.", margin_top=14),
            paragraph("You can stop at any time, and finished contacts stay changed. There is no undo "
                      "button, but the backup from before this run is kept.", margin_top=10),
            others=[toga.Button("Show List", on_press=self.show_results)],
            buttons=[toga.Button("Not Now", on_press=self.back),
                     mac.primary(toga.Button(f"Change {self.count(blocked).title()}",
                                             on_press=self.fix_rest))]))

    async def fix_rest(self, widget, **kwargs):
        problem, _ = await self.fix(self.blocked())
        self.show_blocked() if self.blocked() else self.show_results()
        if problem:
            await self.ask(toga.ErrorDialog("The Contacts app could not finish", problem))

    def stop(self, widget, **kwargs):
        self.session.stop = True
        widget.enabled = False
        self.working_text.text = "Stopping after this contact\u2026"

    async def fix(self, todo):
        """Send changes to the Contacts app, then scan and check. Returns (problem, lost)."""
        task, plan, failures = self.results
        self.show_working("Asking the Contacts app\u2026")
        lock, problem, lost, before = None, None, [], sum(len(p.saved) for p in plan.pairs)
        try:
            lock = self.take_lock()
            problem = await self.use_contacts_app(plan, task, todo, failures)
        except SyncError as exc:
            problem = str(exc)
        finally:
            if lock is not None:
                os.close(lock)
        if sum(len(p.saved) for p in plan.pairs) > before and await self.read_contacts(notes=False):
            lost = await self.lost_changes(plan, failures)
            failures += lost
        self.busy = False
        return problem, lost

    async def use_contacts_app(self, plan, task, todo, failures):
        """Returns what stopped it, if anything did. Fixed changes leave the failures list."""
        about = []
        if len(todo) > 1:
            about = [heading("Now the contacts with notes"),
                     quiet(f"{self.groups(todo)}\nThe Contacts app changes them one at a time, which "
                           f"takes {duration(len(todo))}.", margin_top=8, margin_bottom=24)]
        self.show_working("Asking the Contacts app\u2026", stop=len(todo) > 1, about=about)
        try:
            await in_thread(self.session.fix_blocked, plan, task, todo, failures,
                            self.report("Changing in Contacts", every=1))
        except Exception as exc:
            engine.log.error("%s", exc, exc_info=not isinstance(exc, SyncError))
            return str(exc)

    async def lost_changes(self, plan, failures):
        """Saved changes that a fresh scan does not show. They can take a moment to appear."""
        known = {(f.card_id, f.side) for f in failures if not f.partial}
        for wait in (0, 1, 1):
            if wait:
                self.busy = True
                await asyncio.sleep(self.session.contacts_app.settle)
                if not await self.read_contacts(notes=False):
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
