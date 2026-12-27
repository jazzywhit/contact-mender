# contact-mender

> **Early version.** The logic is well tested on fake contacts, but the sync has not yet been
> proven on real accounts. It changes your contacts and has no undo command, so make your own
> backup first and read the preview carefully.

Fixes phone numbers and reconciles the iCloud and Google accounts in macOS Contacts. Use the
app, or the command line version described below.

## The app

Everything is started by you; the app never runs in the background.

1. **Scan** reads both accounts. It changes nothing.
2. **Overview** shows how many contacts each account has, and what each action would change:
   - **Copy iCloud into Google**, or **Copy Google into iCloud**: adds missing people and fills in
     missing details, including addresses, birthdays and photos. The other account is only read.
   - **Two-way**: makes both the same. After the first sync, deletions carry over too.
   - **Standardize Phone Numbers (E164)**: rewrites the phone numbers in both accounts and changes
     nothing else. It is separate from syncing, which copies numbers as they are written.
3. **Review** lists every change. Clear a contact's checkbox to leave it out, or click a heading to
   sort.
4. The **apply button** in the toolbar says what it will do, such as "Update 18 Contacts". It asks
   you to confirm, backs up both accounts, then writes.
5. **Results** lists anything that failed, with the reason.

To do everything, sync first, then standardize.

Try it with made-up contacts, or build the real app (needs [Briefcase](https://briefcase.readthedocs.io)):

```bash
./dev.sh --demo
```

```bash
briefcase build macOS && open "build/contact-mender-app/macos/app/Contact Mender.app"
```

## The command line version

Keeps the iCloud and Google accounts in macOS Contacts matched, and standardizes phone
numbers as a separate task (`--standardize`). The sync can run hourly on your Mac and needs no
Google or Apple API setup.

**Running the script by hand only previews.** It lists the changes it would make and ends
with a summary. It changes contacts only when you add `--apply`.

## Before you start

- In System Settings > Internet Accounts, **Contacts** must be on for both iCloud and Google.
- In Contacts.app, choose **File > Export > Contacts Archive** and keep the file. This is
  the only backup that includes your **notes** (see Limits).
- You need Python 3.10+ (or `uv`) and Apple's command line tools (`xcode-select --install`).
  The `python3` that comes with macOS is too old; the installer looks for a newer one.

## Setup

Use **Terminal.app** for these steps.

1. Install. This creates the virtual environment, but reads no contacts and starts nothing.
   Run it again after every update.

   ```bash
   git clone https://github.com/jazzywhit/contact-mender.git && cd contact-mender && ./install.sh
   ```

2. Preview. macOS asks to let Terminal use your contacts; allow full access.

   ```bash
   ~/Library/Application\ Support/ContactMender/venv/bin/python ~/Library/Application\ Support/ContactMender/contact_mender.py
   ```

   Read the summary and the `REVIEW` lines, and fix anything odd in Contacts before continuing. If the
   accounts are not recognized, the message explains how to choose them.

3. Run the first sync. It backs up both accounts, then writes. The first sync never deletes.

   ```bash
   ~/Library/Application\ Support/ContactMender/venv/bin/python ~/Library/Application\ Support/ContactMender/contact_mender.py --apply
   ```

4. Give the background app its own permission. Allow full access when asked.

   ```bash
   open -W ~/Applications/ContactMender.app --args --request-access
   ```

5. Start the hourly job. It also runs at login.

   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.github.jazzywhit.contact-mender.plist
   ```

6. Check the log.

   ```bash
   tail -n 20 ~/Library/Logs/contact-mender.log
   ```

If permission was refused, turn it on in System Settings > Privacy & Security > Contacts.
To be asked again, run `tccutil reset AddressBook io.github.jazzywhit.contact-mender` and repeat step 4.

## Everyday commands

Run now:

```bash
launchctl kickstart gui/$(id -u)/io.github.jazzywhit.contact-mender
```

Stop the hourly job:

```bash
launchctl bootout gui/$(id -u)/io.github.jazzywhit.contact-mender
```

| Option | What it does |
|---|---|
| none, or `--dry-run` | Previews the changes with a summary; writes nothing to Contacts |
| `--apply` | Makes the changes. The hourly job uses this |
| `--backup-only` | Backs up both accounts and stops |
| `--list-accounts` | Lists the accounts, with sample names |
| `--set-accounts ICLOUD_ID GOOGLE_ID` | Chooses the accounts by hand |
| `--prefer icloud` or `--prefer google` | Chooses whose values to keep when the accounts disagree |
| `--direction to-google` or `to-icloud` | Copies one way and never changes the other account |
| `--standardize` | Instead of syncing, rewrites the phone numbers in both accounts. Add `--apply` to do it |
| `--fix-11-digit` | With `--standardize`, also turns `1 617 555 0118` into `+16175550118` |
| `--max-deletes N` | With `--apply`, allows up to N deletions in one run (default 10) |

To use an option on every hourly run, add each word as its own `<string>` to `ProgramArguments` in the installed plist,
then stop and start the job.

## How it decides

- **Syncing leaves phone numbers as they are written.** The same number written two ways still
  counts as the same number. The next three points apply only when you standardize. The hourly
  job never does.
- **Phone numbers:** written in the international E.164 format, using Google's phone library.
  `(617) 555-0100` becomes `+16175550100` and `+34 612 345 678` becomes `+34612345678`.
  Left alone: Spanish 9-digit numbers without `+34`, short codes, comma dial codes (`,,123#`)
  and numbers spelled with letters. Numbers the library says are not valid are listed for you
  to check.
- **Foreign numbers without a `+`:** `447400123456` becomes `+447400123456` if Google's phone
  library says it is valid. Each one gets a `REVIEW` line. If it could also be a US number
  with an extension, only foreign mobiles are changed.
- **Extensions:** `(617) 555-0100 x307` becomes `+16175550100`. The extension is removed for
  good, because Google squashes it into the number (`6175550100307`). Squashed copies are
  repaired only if the readable version exists in either account. Two numbers in one field
  become two entries. The preview shows every change, and the backup keeps the originals.
- **Matching:** a shared phone or email, with compatible names; or an exact name that is
  unique in both accounts and at least two words long. People with different names who share a number stay separate.
  Fixing duplicates is not supported; the summary only counts the likely ones.
- **Contacts without a phone or email are ignored.** They are never copied, changed or deleted.
  The app lists them with what they contain. The one exception is an exact match, by full name,
  with a contact that does have a phone or email: then the empty one is filled in.
- **Edits:** names, phones, emails, nickname, company, department and job title sync both
  ways. If both sides have a different company, department, job title or nickname, the
  account you choose with `--prefer` wins for every contact in that run. Without it,
  `--apply` asks you once. The hourly job cannot ask, so it keeps iCloud unless you add
  `--prefer` to its options. For names, the fuller one wins.
- **Deletions:** deleting a synced card in one account deletes it in the other, unless the
  other card was edited since the last sync.
- **Safety stops:** nothing is written if an account is suddenly empty, more than 10
  deletions are planned, or Contacts access is only partial.

## Backups

Each run that will change something first saves both accounts to
`~/.contact_mender_backups/<date>/` as `.vcf` files, including photos but not notes. The
first backup and the latest 30 are kept. To restore, open the `.vcf` in Contacts.

Backups, the state file (`~/.contact_mender_state.json`) and the log contain contact details.
They are readable only by your Mac user.

## Limits

- **Notes are not synced, copied or backed up.** macOS also stops other apps from changing a
  contact that has a note. The app finds those contacts during the scan, saves everything else first,
  and then has Apple's Contacts app change them one at a time, which takes about 2 seconds each. If
  macOS refuses any others, probably because of an empty note, they go the same way.
  The first time, you try one contact and check that its note is the same as before. To see that
  step again, delete `~/.contact_mender_contacts_app`. Notes are read only to find and compare them,
  and never logged or saved. This route can't add photos, chat accounts or dates without a year, or remove a
  number. The app saves the rest and lists what was left out. If the
  sync deletes a contact, its note goes too.
- **macOS can refuse a new contact** if the same person has a note in the other account. The app then
  adds an empty card and has the Contacts app fill it in. If that fails, it deletes the empty card. If
  the app is interrupted right then, you may find one called "Contact Mender (unfinished)", which is
  safe to delete.
- **The app needs two permissions:** Contacts, and control of the Contacts app (Automation). It asks
  for both when it opens. When you run it from source, macOS lists them under your terminal.
- Photos, addresses, birthdays, links and labels are copied when a card is created in the
  other account. Later changes to them are not synced.
- With both accounts on your iPhone, each person has two cards. iOS usually links them. To
  avoid duplicates, turn off Contacts for one account on the phone.

## Tests

The tests use fake contacts only.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt toga pytest && .venv/bin/python -m pytest
```

## License

[MIT](LICENSE)
