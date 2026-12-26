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
from contact_mender_app.demo import DemoStore
from contact_mender_app.session import (
    ScanOutdated, Session, apply_label, failure_rows, ignored_rows, rows, totals, work_sentence)

TITLES = {
    "to-google": "Copy iCloud into Google",
    "to-icloud": "Copy Google into iCloud",
    TWO_WAY: "Two-way: make both the same",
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
NUMBER_TABS = {"numbers": "Phone numbers", "review": "Foreign numbers",
               "skipped": "Check numbers"}
CHANGE_TABS = ("add", "update", "delete", "numbers")  # rows that can be left out

NAME, ACCOUNT = ("Name", "name", 200), ("Account", "account", 80)
CHANGE = [("Include", "include", 60), NAME, ACCOUNT]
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


def table(key, data):
    out = toga.Table(columns=[AccessorColumn(title, name) for title, name, _ in COLUMNS[key]],
                     data=data, multiple_select=True, flex=1)
    mac.set_widths(out, [width for *_, width in COLUMNS[key][:-1]])
    return out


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

        self.back_command = toga.Command(self.back, "Back", shortcut=toga.Key.MOD_1 + "[",
                                         tooltip="Back to the overview", order=0)
        self.scan_command = toga.Command(self.scan, "Scan Again", shortcut=toga.Key.MOD_1 + "r",
                                         tooltip="Read both accounts again", order=1)
        self.apply_command = toga.Command(self.apply, "Apply", order=2,
                                          tooltip="Asks you to confirm, and backs up first")

        title = self.formal_name + (" (demo: made-up contacts)" if self.demo else "")
        self.main_window = toga.MainWindow(title=title, size=(980, 680))
        self.on_exit = self.may_exit
        self.show_welcome()
        self.main_window.show()

    # ---- helpers

    def go(self, name, content, *commands):
        """Show a step, with only the toolbar buttons that make sense there."""
        self.step = name
        toolbar = self.main_window.toolbar

        def change():
            self.main_window.content = content
            if set(toolbar) != set(commands):
                toolbar.clear()
                if commands:
                    toolbar.add(*commands)
        mac.keep_size(self.main_window, change)
        for command in (self.back_command, self.scan_command, self.apply_command):
            command.enabled = command in commands
        mac.tidy_toolbar(self.main_window, self.back_command)
        mac.toolbar_text(self.scan_command, "Scan Again")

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
        await self.main_window.dialog(toga.ErrorDialog("Contact Mender", text))

    async def may_exit(self, app, **kwargs):
        if self.busy:
            await self.main_window.dialog(toga.InfoDialog(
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
            return Session(store, store.save_state, store.read_state, config={})
        return Session(engine.AppleStore())

    async def scan(self, widget=None, **kwargs):
        if self.busy:
            return
        if await self.read_contacts():
            self.show_overview()

    async def read_contacts(self):
        """Scan both accounts. Returns True, or shows what is in the way."""
        self.show_working("Reading your contacts...")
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
            await self.main_window.dialog(toga.ErrorDialog(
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
            async def review(widget, **kwargs):
                await self.review(task)
            out.add(toga.Button("Review...", on_press=review, width=100))
        return out

    async def show_ignored(self, widget, **kwargs):
        self.go("ignored", column(
            heading("Ignored contacts"),
            quiet("They have no phone or email, so they are never copied, changed or deleted.",
                  margin_top=6, margin_bottom=16),
            table("ignored", ignored_rows(self.session.ignored)), flex=1, margin=24),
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
        self.tables = {key: table(key, data[key]) for key in names if data[key]}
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
            parts += [self.tabs, row(
                self.total, toga.Button("Include / Leave Out Selected",
                                        on_press=self.toggle_selected),
                margin_top=12, align_items=CENTER)]
        else:
            parts.append(toga.Label("Nothing to change.", margin_top=24))
        self.go("review", column(*parts, flex=1, margin=24), self.back_command, self.apply_command)
        self.refresh_total()

    async def prefer_changed(self, widget, **kwargs):
        await self.review(self.task, self.prefer.value.lower())

    def toggle_selected(self, widget, **kwargs):
        key = list(self.tables)[self.tabs.current_tab.index]
        selected = self.tables[key].selection or []
        if key not in CHANGE_TABS or not selected:
            return
        pairs = {id(r.pair): r.pair for r in selected}
        for p in pairs.values():
            p.skip = not p.skip
        for k in self.tables.keys() & set(CHANGE_TABS):  # one person can have several rows
            for r in self.tables[k].data:
                if id(r.pair) in pairs:
                    r.include = "No" if r.pair.skip else "Yes"
        self.refresh_total()

    def refresh_total(self):
        parts = totals(self.plan)
        left_out = sum(p.skip for p in self.plan.pairs)
        self.total.text = (work_sentence(parts) or "Nothing will be changed.") + (
            f" Left out: {left_out:,}." if left_out else "")
        self.apply_command.enabled = bool(parts)
        mac.toolbar_text(self.apply_command, apply_label(parts), prominent=True)

    # ---- step 4: apply

    async def apply(self, command=None, **kwargs):
        if self.busy or self.step != "review":
            return
        task, plan, parts = self.task, self.plan, totals(self.plan)
        deletes = len(plan.deletes)
        warning = (f"\n\nThis deletes {deletes:,} contacts, more than usual. Check the Delete tab."
                   if deletes > engine.DEFAULT_MAX_DELETES else "")
        if not await self.main_window.dialog(toga.ConfirmDialog(
                "Change your contacts?",
                f"{work_sentence(parts)}{warning}\n\nBoth accounts are backed up first, without "
                "notes. There is no undo button.")):
            return
        self.show_working("Backing up, then applying...")

        def progress(done, total):
            def show():
                self.progress.max = total
                self.progress.value = done
                self.working_text.text = f"Applying: {done:,} of {total:,}"
            if done == total or done % 10 == 0:
                self.loop.call_soon_threadsafe(show)

        lock = None if self.demo else engine.acquire_lock()
        try:
            if lock is None and not self.demo:
                raise SyncError("Another Contact Mender run is in progress. Try again shortly.")
            failures = await in_thread(self.session.apply, plan, task, progress)
        except ScanOutdated as exc:
            self.busy = False
            await self.main_window.dialog(toga.InfoDialog("Contacts changed", str(exc)))
            await self.scan()
            return
        except Exception as exc:
            await self.fail(exc)
            return
        finally:
            if lock is not None:
                os.close(lock)
        await self.read_contacts()  # if this fails it says so, and the results still show
        self.show_results(task, parts, failures)

    # ---- step 5: how it went

    def show_results(self, task, parts, failures):
        count = "1 contact" if len(failures) == 1 else f"{len(failures):,} contacts"
        done = mac.primary(toga.Button("Done", on_press=self.back, width=100))
        follow_up = []
        if self.facts and task != STANDARDIZE and self.offers.get(STANDARDIZE):
            follow_up = [toga.Divider(margin_top=16, margin_bottom=12),
                         quiet("Next, you may want to", margin_bottom=6),
                         self.action_row(STANDARDIZE, self.offers[STANDARDIZE])]
        if not failures:
            self.failed_table = None
            self.go("results", centered(
                heading("All done", 28), quiet(TITLES[task], margin_top=10),
                quiet("Both accounts were backed up first.", margin_top=4, margin_bottom=24), done,
                *([column(*follow_up, width=640, margin_top=24)] if follow_up else [])))
            return
        self.failed_table = table("failed", failure_rows(failures))
        self.go("results", column(
            row(column(heading(f"Done, but {count} could not be changed"),
                       quiet("The rest were done. Both accounts were backed up first.",
                             margin_top=6), flex=1), done, align_items=CENTER),
            column(self.failed_table, flex=1, margin_top=16), *follow_up, flex=1, margin=24))


def main():
    engine.setup_logging()
    return ContactMender("Contact Mender", "io.github.jazzywhit.contact-mender-app")
