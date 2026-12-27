"""Small Mac touches that Toga has no setting for. Each one is safe to lose."""
from rubicon.objc import SEL, ObjCClass, ObjCInstance
from rubicon.objc.runtime import add_method, objc_id
from toga_cocoa.widgets.table import TogaTable


def quiet(label):
    """Secondary text: the system's gray, which adapts to dark mode."""
    label._impl.native.textColor = ObjCClass("NSColor").secondaryLabelColor
    return label


def primary(button):
    """The step most people want next: drawn in the accent color, and Return presses it."""
    button._impl.native.keyEquivalent = "\r"
    return button


def set_widths(table, widths, last=1200):
    """Column widths, with the last column taking the most room."""
    native = table._impl.native_table
    native.columnAutoresizingStyle = 0  # keep these widths; scroll sideways if needed
    for n, width in enumerate((*widths, last)):
        native.tableColumns.objectAtIndex(n).width = width


def _sort_changed(table, _cmd, _table, _old):
    native = ObjCInstance(table)
    chosen = native.sortDescriptors
    if len(chosen):
        first = chosen.objectAtIndex(0)
        native.interface.sort_by(str(first.key), bool(first.ascending))


# Toga's table has no sorting, so answer the message AppKit sends when a heading is clicked.
add_method(TogaTable, "tableView:sortDescriptorsDidChange:", _sort_changed,
           [None, objc_id, SEL, objc_id, objc_id])


def make_sortable(table, keys):
    """Let a click on each heading sort by that key. AppKit draws the arrow."""
    columns = table._impl.native_table.tableColumns
    for n, key in enumerate(keys):
        columns.objectAtIndex(n).sortDescriptorPrototype = ObjCClass(
            "NSSortDescriptor").sortDescriptorWithKey(key, ascending=True)


def select_rows(table, indexes):
    chosen = ObjCClass("NSMutableIndexSet").indexSet()
    for n in indexes:
        chosen.addIndex(n)
    table._impl.native_table.selectRowIndexes(chosen, byExtendingSelection=False)


def describe_checkbox(switch, text):
    """What VoiceOver reads for a checkbox that shows no words."""
    switch._impl.native.setAccessibilityLabel(text)


def name_buttons(dialog, action, destructive=False):
    """Name the confirming button after what it does.

    When it also deletes something, it is marked as destructive and Return does not press it.
    """
    button = dialog._impl.native.buttons.objectAtIndex(0)
    button.setTitle(action)
    if destructive:
        button.setHasDestructiveAction(True)
        button.setKeyEquivalent("")
    return dialog


def set_subtitle(window, text):
    window._impl.native.setSubtitle(text)


def _toolbar_items(command):
    return [n for n in command._impl.native if n.respondsToSelector(SEL("setBordered:"))]


def tidy_toolbar(window, back):
    """Buttons without a second label below them, and Back at the left like other Mac apps."""
    toolbar = window._impl.native.toolbar
    if toolbar is None:
        return
    toolbar.displayMode = 2  # icon only; a button with a title shows that instead
    image = ObjCClass("NSImage").imageWithSystemSymbolName(
        "chevron.left", accessibilityDescription="Back")
    for item in _toolbar_items(back):
        item.setBordered(True)
        item.setImage(image)
        if item.respondsToSelector(SEL("setNavigational:")):
            item.setNavigational(True)


def toolbar_text(command, text, prominent=False):
    """Change the words on a toolbar button, and on its menu item."""
    command.text = text
    for native in command._impl.native:
        native.setTitle(text)
    for item in _toolbar_items(command):
        item.setBordered(True)
        if item.respondsToSelector(SEL("setStyle:")):
            item.setStyle(1 if prominent else 0)


def keep_size(window, change):
    """Run change() without letting a toolbar that comes or goes resize the window."""
    native = window._impl.native
    frame = native.frame
    change()
    native.setFrame(frame, display=True)


def reveal(path):
    """Select a file in Finder."""
    ObjCClass("NSWorkspace").sharedWorkspace.selectFile(str(path), inFileViewerRootedAtPath="")


def open_settings(pane):
    """Open a list in System Settings > Privacy & Security."""
    url = ObjCClass("NSURL").URLWithString(
        f"x-apple.systempreferences:com.apple.preference.security?{pane}")
    ObjCClass("NSWorkspace").sharedWorkspace.openURL(url)
