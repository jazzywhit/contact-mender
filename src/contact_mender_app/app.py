"""The window: scan, read the summary, choose a direction, apply. All by hand."""
import asyncio
import os
import sys

import toga
from toga.sources import AccessorColumn
from toga.style.pack import COLUMN, ROW

import contact_mender as engine
from contact_mender import STANDARDIZE, SyncError, TWO_WAY
from contact_mender_app.demo import DemoStore
from contact_mender_app.session import ScanOutdated, Session, failure_rows, rows, totals

CHOOSE = "Choose what to do..."
DIRECTIONS = {
    "Copy iCloud into Google": "to-google",
    "Copy Google into iCloud": "to-icloud",
    "Two-way: make both the same": TWO_WAY,
    "Standardize Phone Numbers (E164)": STANDARDIZE,
}
EXPLAIN = {
    "to-google": "Google becomes your full list. iCloud is only read, never changed.",
    "to-icloud": "iCloud becomes your full list. Google is only read, never changed.",
    TWO_WAY: "Both accounts are changed. After the first sync, a contact you delete in one "
             "account is deleted from the other the next time you do this.",
    STANDARDIZE: "Rewrites phone numbers in both accounts, like +16175550100. Nothing else is "
                 "changed, and no contacts are copied.",
}
TABS = {"add": "Add", "update": "Update", "delete": "Delete", "review": "Review",
        "skipped": "Check numbers", "ignored": "Ignored"}
CHANGE_TABS = ("add", "update", "delete")


def in_thread(work, *args):
    """Run slow Contacts work off the main thread, freeing its Apple objects after."""
    def call():
        import objc
        with objc.autorelease_pool():
            return work(*args)
    return asyncio.to_thread(call)


class ContactMender(toga.App):
    def startup(self):
        self.demo = "--demo" in sys.argv or os.environ.get("CONTACT_MENDER_DEMO") == "1"
        self.session = None
        self.plan = None
        self.busy = False

        self.scan_button = toga.Button("Scan contacts", on_press=self.scan)
        self.status = toga.Label("Scanning only reads your contacts.", flex=1,
                                 margin_left=12, margin_top=3)
        self.progress = toga.ProgressBar(max=None, width=160, visibility="hidden")
        self.facts = [toga.Label("", margin_top=3) for _ in range(4)]

        self.account_pickers = {s: toga.Selection(items=[], flex=1) for s in engine.SIDES}
        self.account_box = toga.Box(direction=COLUMN, margin_top=10, children=[
            toga.Label("Which accounts are these? They could not be recognized by name."),
            *[toga.Box(direction=ROW, margin_top=6, children=[
                toga.Label(engine.LABEL[s], width=70), picker])
              for s, picker in self.account_pickers.items()],
            toga.Button("Use these accounts", on_press=self.use_accounts, margin_top=8,
                        width=170)])

        self.direction = toga.Selection(items=[CHOOSE, *DIRECTIONS], width=260,
                                        on_change=self.direction_changed)
        self.prefer = toga.Selection(items=["Google", "iCloud"], width=110,
                                     on_change=self.options_changed)
        self.explain = toga.Label("", margin_top=6)
        self.options = toga.Box(direction=COLUMN, margin_top=14, children=[
            toga.Box(direction=ROW, children=[
                self.direction,
                toga.Label("If job details differ, keep", margin_left=16, margin_right=6,
                           margin_top=3),
                self.prefer]),
            self.explain])

        self.tables = {}
        for key in TABS:
            columns = [("Name", "name"), ("Details", "change")]
            if key in CHANGE_TABS:
                columns = [("Include", "include"), ("Name", "name"), ("Account", "account"),
                           ("Details", "change")]
            elif key == "ignored":
                columns = [("Name", "name"), ("Account", "account"),
                           ("What it contains", "change")]
            self.tables[key] = toga.Table(
                columns=[AccessorColumn(*c) for c in columns], multiple_select=True, flex=1)
        self.tabs = toga.OptionContainer(
            flex=1, margin_top=10, content=[(TABS[k], t) for k, t in self.tables.items()])
        self.toggle_button = toga.Button("Include / leave out selected",
                                         on_press=self.toggle_selected)
        self.total = toga.Label("", flex=1, margin_left=12, margin_top=3)
        self.apply_button = toga.Button("Apply changes...", on_press=self.apply)
        self.footer = toga.Box(direction=ROW, margin_top=10, children=[
            self.toggle_button, self.total, self.apply_button])

        self.failed_title = toga.Label("")
        self.failed_table = toga.Table(flex=1, margin_top=8, columns=[
            AccessorColumn(*c) for c in (("Name", "name"), ("Account", "account"),
                                         ("Change", "action"), ("What went wrong", "reason"))])
        self.failed = toga.Box(direction=COLUMN, flex=1, margin_top=14, children=[
            self.failed_title, self.failed_table])
        self.set_widths(self.failed_table, (200, 80, 80))

        for key, table in self.tables.items():
            self.set_widths(table, (60, 200, 80) if key in CHANGE_TABS else
                            (240, 80) if key == "ignored" else (240,))

        self.root = toga.Box(direction=COLUMN, margin=16, flex=1, children=[
            toga.Box(direction=ROW, children=[self.scan_button, self.status, self.progress]),
            toga.Box(direction=COLUMN, margin_top=8, children=self.facts)])
        title = self.formal_name + (" (demo: made-up contacts)" if self.demo else "")
        self.main_window = toga.MainWindow(title=title, size=(980, 680), content=self.root)
        self.on_exit = self.may_exit
        self.main_window.show()

    # ---- helpers

    @staticmethod
    def set_widths(table, widths, details=1200):
        """Give Details most of the room. Toga has no setting for this, so ask AppKit."""
        native = getattr(table._impl, "native_table", None)
        if native is None:
            return
        native.columnAutoresizingStyle = 0  # keep these widths; scroll sideways if needed
        columns = native.tableColumns
        for n, width in enumerate((*widths, details)):
            columns.objectAtIndex(n).width = width

    def show(self, widget, visible):
        if visible and widget not in self.root.children:
            self.root.add(widget)
        elif not visible and widget in self.root.children:
            self.root.remove(widget)

    def set_busy(self, busy, text=None):
        self.busy = busy
        for w in (self.scan_button, self.direction, self.prefer, self.toggle_button,
                  *self.account_pickers.values()):
            w.enabled = not busy
        self.progress.style.visibility = "visible" if busy else "hidden"
        if busy:
            self.progress.max = None
            self.progress.start()
        else:
            self.progress.stop()
        if text is not None:
            self.status.text = text
        self.refresh_total()

    async def fail(self, exc):
        engine.log.error("%s", exc, exc_info=not isinstance(exc, SyncError))
        self.set_busy(False, "Stopped.")
        text = str(exc) if isinstance(exc, SyncError) else (
            f"Something unexpected went wrong: {exc}\n\nDetails are in {engine.LOG_PATH}")
        await self.main_window.dialog(toga.ErrorDialog("Contact Mender", text))

    async def may_exit(self, app, **kwargs):
        if self.busy:
            await self.main_window.dialog(toga.InfoDialog(
                "Still working", "Please wait until this step has finished."))
            return False
        return True

    # ---- step 1: scan

    def make_session(self):
        if self.demo:
            store = DemoStore(blocked=True)
            return Session(store, store.save_state, store.read_state, config={})
        return Session(engine.AppleStore())

    async def scan(self, widget=None, **kwargs):
        self.set_busy(True, "Reading your contacts...")
        self.failed_table.data = []
        self.clear_plan()
        for w in (self.account_box, self.options, self.tabs, self.footer):
            self.show(w, False)
        for label in self.facts:
            label.text = ""
        try:
            if self.session is None:
                self.session = self.make_session()
            if not self.session.containers and not await in_thread(self.session.find_accounts):
                choices = await in_thread(self.session.account_choices)
                if len(choices) < 2:
                    raise SyncError("Two contact accounts are needed. Turn on Contacts for iCloud "
                                    "and Google in System Settings > Internet Accounts.")
                self.choices = choices
                for n, picker in enumerate(self.account_pickers.values()):
                    picker.items = list(choices)
                    picker.value = list(choices)[n]
                self.show(self.account_box, True)
                self.set_busy(False, "Choose your accounts.")
                return
            facts = await in_thread(self.session.scan)
        except Exception as exc:
            await self.fail(exc)
            return False
        self.numbers_to_fix = facts.numbers_to_fix
        for label, line in zip(self.facts, facts.lines()):
            label.text = line
        self.show(self.options, True)
        self.set_busy(False, "Scan finished. Nothing has been changed.")
        return True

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

    # ---- step 2: choose a direction and look at the changes

    def clear_plan(self):
        self.plan = None
        self.direction.value = CHOOSE

    async def direction_changed(self, widget, **kwargs):
        chosen = DIRECTIONS.get(self.direction.value)
        if chosen in ("to-google", "to-icloud"):  # the main list wins unless told otherwise
            main = {"to-google": "Google", "to-icloud": "iCloud"}[chosen]
            if self.prefer.value != main:
                self.prefer.value = main  # this also refreshes the plan
                return
        await self.make_plan()

    async def options_changed(self, widget, **kwargs):
        await self.make_plan()

    async def make_plan(self):
        chosen = DIRECTIONS.get(self.direction.value)
        self.explain.text = EXPLAIN.get(chosen, "")
        self.prefer.enabled = chosen != STANDARDIZE and not self.busy  # it has no effect there
        if chosen is None or self.busy:
            self.plan = None
            self.show(self.tabs, False)
            self.show(self.footer, False)
            self.show(self.failed, len(self.failed_table.data) > 0)
            return
        self.show(self.failed, False)  # choose nothing again to bring it back
        try:
            self.plan = self.session.plan(chosen, self.prefer.value.lower())
        except Exception as exc:
            self.plan = None
            await self.fail(exc)
            return
        data = rows(self.plan)
        for n, (key, table) in enumerate(self.tables.items()):
            table.data = data[key]
            self.tabs.content[n].text = f"{TABS[key]} ({len(data[key]):,})"
        self.show(self.tabs, True)
        self.show(self.footer, True)
        self.refresh_total()

    def toggle_selected(self, widget, **kwargs):
        key = list(TABS)[self.tabs.current_tab.index]
        selected = self.tables[key].selection or []
        if key not in CHANGE_TABS or not selected:
            return
        pairs = {id(r.pair): r.pair for r in selected}
        for p in pairs.values():
            p.skip = not p.skip
        for k in CHANGE_TABS:  # one person can have a row for each account
            for r in self.tables[k].data:
                if id(r.pair) in pairs:
                    r.include = "No" if r.pair.skip else "Yes"
        self.refresh_total()

    def refresh_total(self):
        parts = totals(self.plan) if self.plan else []
        self.total.text = ", ".join(f"{n:,} to {a} {where}" for n, a, where in parts) \
            or "No changes to make."
        self.apply_button.enabled = bool(parts) and not self.busy

    # ---- step 3: apply

    async def apply(self, widget=None, **kwargs):
        chosen, plan = DIRECTIONS[self.direction.value], self.plan
        lines = "\n".join(f"•  {n:,} to {a} {where}" for n, a, where in totals(plan))
        deletes = len(plan.deletes)
        warning = (f"\n\nThis deletes {deletes:,} contacts, more than usual. Check the Delete tab."
                   if deletes > engine.DEFAULT_MAX_DELETES else "")
        if not await self.main_window.dialog(toga.ConfirmDialog(
                "Change your contacts?",
                f"{lines}{warning}\n\nBoth accounts are backed up first, without notes. "
                "There is no undo button.")):
            return
        self.set_busy(True, "Backing up, then applying...")

        def progress(done, total):
            def show():
                self.progress.max = total
                self.progress.value = done
                self.status.text = f"Applying: {done:,} of {total:,}"
            if done == total or done % 10 == 0:
                self.loop.call_soon_threadsafe(show)

        lock = None if self.demo else engine.acquire_lock()
        try:
            if lock is None and not self.demo:
                raise SyncError("Another Contact Mender run is in progress. Try again shortly.")
            failures = await in_thread(self.session.apply, plan, chosen, progress)
        except ScanOutdated as exc:
            await self.main_window.dialog(toga.InfoDialog("Contacts changed", str(exc)))
            await self.scan()
            return
        except Exception as exc:
            await self.fail(exc)
            return
        finally:
            if lock is not None:
                os.close(lock)
        scanned = await self.scan()
        self.show_failures(failures)
        text = "Done, but some changes failed." if failures else "Done."
        text += " This is a fresh scan." if scanned else " The scan afterwards did not work."
        if scanned and chosen != STANDARDIZE and self.numbers_to_fix:
            text += " You can standardize the phone numbers next."
        self.status.text = text

    def show_failures(self, failures):
        """List what went wrong, until the next scan."""
        count = "1 contact" if len(failures) == 1 else f"{len(failures):,} contacts"
        self.failed_title.text = f"{count} could not be changed. The rest were done."
        self.failed_table.data = failure_rows(failures)
        self.show(self.failed, bool(failures))


def main():
    engine.setup_logging()
    return ContactMender("Contact Mender", "io.github.jazzywhit.contact-mender-app")
