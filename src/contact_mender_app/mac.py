"""Small Mac touches that Toga has no setting for. Each one is safe to lose."""
from rubicon.objc import SEL, ObjCClass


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
        if prominent and item.respondsToSelector(SEL("setStyle:")):
            item.setStyle(1)


def keep_size(window, change):
    """Run change() without letting a toolbar that comes or goes resize the window."""
    native = window._impl.native
    frame = native.frame
    change()
    native.setFrame(frame, display=True)
