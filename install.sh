#!/bin/bash
# Installs the files. It does not read contacts or start the background job.
set -euo pipefail
cd "$(dirname "$0")"

SUPPORT="$HOME/Library/Application Support/ContactMender"
APP="$HOME/Applications/ContactMender.app"
AGENT="$HOME/Library/LaunchAgents/io.github.jazzywhit.contact-mender.plist"
VPY="$SUPPORT/venv/bin/python"

# macOS's own python3 is 3.9, which the Contacts package no longer supports.
new_enough() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; }

xcrun --find clang >/dev/null || { echo "Run xcode-select --install first"; exit 1; }

mkdir -p "$SUPPORT" "$APP/Contents/MacOS" "$HOME/Library/LaunchAgents"
if ! new_enough "$VPY"; then
    PY=""
    for c in ${PYTHON:+"$PYTHON"} python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
        if new_enough "$c"; then PY="$c"; break; fi
    done
    if [ -n "$PY" ]; then
        "$PY" -m venv --clear "$SUPPORT/venv"
    elif command -v uv >/dev/null; then
        uv venv --quiet --clear --seed --python 3.12 "$SUPPORT/venv"
    else
        echo "Python 3.10 or newer is needed. Get it from python.org, or set PYTHON=/path/to/python3."
        exit 1
    fi
fi
"$VPY" -m pip install --quiet --disable-pip-version-check --only-binary :all: -r requirements.txt
cp contact_mender.py "$SUPPORT/"

# Rebuilding changes the signature, which makes macOS ask for permission again,
# so only build when the app is missing or its source changed.
STAMP="$(cat app/launcher.c app/Info.plist | shasum | cut -d' ' -f1)"
if [ "$(cat "$SUPPORT/app.stamp" 2>/dev/null || true)" != "$STAMP" ] || [ ! -x "$APP/Contents/MacOS/ContactMender" ]; then
    cp app/Info.plist "$APP/Contents/Info.plist"
    xcrun clang -Wall -O2 app/launcher.c -o "$APP/Contents/MacOS/ContactMender" \
        "-DPYTHON=\"$SUPPORT/venv/bin/python\"" "-DSCRIPT=\"$SUPPORT/contact_mender.py\""
    codesign --force --sign - "$APP"
    echo "$STAMP" > "$SUPPORT/app.stamp"
fi

sed "s|__HOME__|$HOME|g" io.github.jazzywhit.contact-mender.plist > "$AGENT"
plutil -lint "$AGENT" >/dev/null

cat <<MSG
Installed. Nothing has been synced and the background job is not running yet.
Next, preview the changes from Terminal.app:

  "$SUPPORT/venv/bin/python" "$SUPPORT/contact_mender.py"
MSG
