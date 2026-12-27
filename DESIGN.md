# Design

How Contact Mender's window is designed, and why. Read this before changing the app's interface.
Each decision names the page of Apple's Human Interface Guidelines (HIG) that it follows. Notes on
Apple's advice are paraphrased; the linked page is the authority, and it changes over time.

## Principles

1. **Show what is needed, when it is needed.** The app is a short path: permissions, scan, overview,
   review, results. Each step shows only its own information and actions.
   [Layout](https://developer.apple.com/design/human-interface-guidelines/layout) recommends
   progressive disclosure so that choices stay easy to find and understand.
2. **Nothing changes without a clear yes.** Scanning only reads. Every change is listed first, then
   confirmed, then backed up, then written.
3. **Be a Mac app.** Use the system's own controls, colors and font. People already know them, and
   they adapt to dark mode and accessibility settings.
   [Designing for macOS](https://developer.apple.com/design/human-interface-guidelines/designing-for-macos)
   asks for menu bar commands, keyboard shortcuts and resizable windows.

## Decisions

### Window and toolbar

| Decision | Why |
|---|---|
| The title names the step ("Overview", "Phone Numbers"), never the app. Keep it under about 15 characters. The demo is marked in the subtitle. | [Toolbars](https://developer.apple.com/design/human-interface-guidelines/toolbars): a title should say where you are, and the app's name doesn't. |
| Back is the standard chevron, on the leading edge, with no word beside it. | Toolbars: use the standard symbol and position for Back. |
| Each step has at most one main action, on the trailing edge, in the prominent style. | Toolbars: one primary action, on the trailing side. |
| That action says what will happen, with a count: "Update 18 Contacts". | [Buttons](https://developer.apple.com/design/human-interface-guidelines/buttons): start with a verb and describe the result. |
| It loses the prominent style if it would delete contacts. | Buttons: a destructive action should not get the primary role, because people press prominent buttons without reading. |

### Lists

| Decision | Why |
|---|---|
| Each change has a checkbox to include it or leave it out. | [Toggles](https://developer.apple.com/design/human-interface-guidelines/toggles): checkboxes belong in the window body, and can appear without a title in a checklist. The column heading and a VoiceOver label supply the words. |
| Clicking a checkbox on a selected row sets every selected row. | Our choice: leaving out many contacts one at a time is slow. |
| Clicking a heading sorts by it, and clicking again reverses the order. The selection is kept. | [Lists and tables](https://developer.apple.com/design/human-interface-guidelines/lists-and-tables): let people sort by column when it is useful. |
| Columns can be resized, and rows alternate in color. | Lists and tables: both help people read wide tables. |
| Tabs are nouns or short verbs in title case, with a count. Empty tabs are hidden. | [Tab views](https://developer.apple.com/design/human-interface-guidelines/tab-views): labels should predict what a tab holds. Hiding empty ones is our choice. |

### Menu bar

| Decision | Why |
|---|---|
| Every action is in the menu bar: Back in View, the log in Help, the rest in Contacts. | [The menu bar](https://developer.apple.com/design/human-interface-guidelines/the-menu-bar): people look there to learn what an app can do. |
| Items are dimmed when they can't be used, never removed. | The menu bar: always show the same items. |
| "…" follows an action that needs another choice before it finishes. | [Menus](https://developer.apple.com/design/human-interface-guidelines/menus) and Buttons: the ellipsis means more input is coming. |

### Alerts and results

| Decision | Why |
|---|---|
| The confirming button names the action ("Update 18"), never "OK". The other is "Cancel". | [Alerts](https://developer.apple.com/design/human-interface-guidelines/alerts): "OK" is unclear when confirming. |
| If contacts would be deleted, the button is marked destructive and Return does not press it. | Alerts: use the destructive style when the deletion isn't what people deliberately chose, and leave out a default button to encourage reading. |
| Results appear in the window. Alerts are for confirming and for problems that stop the work. | Alerts: avoid interrupting people only to inform them. |
| Failures that need a person are listed, with what went wrong in plain words. | [Writing](https://developer.apple.com/design/human-interface-guidelines/writing): put help close to the problem, and say what to do. |
| The progress bar shows real progress as soon as the total is known. | [Progress indicators](https://developer.apple.com/design/human-interface-guidelines/progress-indicators): switch to a determinate bar when possible. |

### Permissions

| Decision | Why |
|---|---|
| Both permissions are checked when the app opens, and nothing can be scanned until both are on. | [Privacy](https://developer.apple.com/design/human-interface-guidelines/privacy): ask at launch only for what the app can't work without. That is true of both here. |
| Our own screen says what each one is for, and its only button is "Continue", which makes macOS ask. | Privacy: a screen before the system alert may explain why, but shouldn't say "Allow" or offer other actions. |
| If one is turned off, the screen says where the switch is, opens that list in Settings, and looks again when the window comes back. | Our choice: macOS asks only once, so people need another way in. |

### Contacts with notes

macOS only lets the Contacts app change a contact that has a note. That is slower, not an error, so
applying has two stages:

1. **Quick.** Contacts without a note are saved directly.
2. **Slow.** Contacts with a note, and any that macOS refused (probably an empty note), are changed one
   at a time by the Contacts app. The app says how many there are and about how long it takes.

The first time, the second stage starts with one contact. Its note is shown before and after, side by
side, and the app asks if the contact looks right.

| Decision | Why |
|---|---|
| Notes are looked up during the scan. If that fails, the scan stops. | Our choice: never fall back to a way that is known to fail. |
| The number of slow changes and the time appear before applying. | Our choice: no surprise in the middle of a run. |
| The slow stage shows real progress and has a Stop button. | [Progress indicators](https://developer.apple.com/design/human-interface-guidelines/progress-indicators): let people judge how long is left, and halt when it is safe. |
| Only a person's "Looks Right" unlocks the rest the first time. | Our choice: notes can't be restored from our backups. |
| A detail that can't be added is left out and listed, and the rest is saved. | Our choice: one photo shouldn't hold back a phone number. |
| A refused new contact is added as an empty card, filled in by the Contacts app, and deleted again if that fails. | Our choice: never leave a half-made contact without saying so. |
| Each note is compared before and after, and a difference stops the run. | Our choice, for the same reason. |
| One question on each screen, with the main button last. The list is behind "Show List". | [Layout](https://developer.apple.com/design/human-interface-guidelines/layout): progressive disclosure. |

### Text and color

- Use system colors only. Secondary text uses the secondary label color, which adapts to dark mode.
  See [Color](https://developer.apple.com/design/human-interface-guidelines/color).
- Use the system font. Large numbers are for the overview's three counts, and bold is for headings
  and action names. See [Typography](https://developer.apple.com/design/human-interface-guidelines/typography).
- Buttons, menus, tabs and window titles use title-style capitalization. Sentences use sentence case.
- Say what happens to the contacts, not how the app works inside.

## Where we differ from Apple

- **No undo.** [Undo and redo](https://developer.apple.com/design/human-interface-guidelines/undo-and-redo)
  describes what people expect. Changes go to two online accounts, so we can't promise it. The app
  says so before each change, and backs up first.
- **No toolbar customization.** There are at most two buttons.

## How it is built

- The window uses [Toga](https://toga.beeware.org), which draws real Mac controls. Use Toga first.
- Touches that Toga lacks (sorting, button names, the back chevron) are in
  `src/contact_mender_app/mac.py`. Keep them there, small, and check them after a Toga update:
  sorting adds a method to Toga's own table class.
- Colors, words and layout live in `src/contact_mender_app/app.py`.

## Before finishing a change

- Go through every step with `./dev.sh --demo`, in light and dark mode.
- Try the menu bar and keyboard at each step, and check that unavailable items are dimmed.
- Make the window small and large.
- If a decision above changed, update this file.
