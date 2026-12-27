#!/bin/sh
# Run the app from source. Use ./dev.sh --demo for made-up contacts.
#
# briefcase dev turns on Python's development mode, whose strict memory checks abort on a
# mismatch inside pyobjc as soon as Apple text is read. The normal allocator avoids that.
cd "$(dirname "$0")" || exit 1
PATH="$PWD/.venv/bin:$PATH"
export PYTHONMALLOC=pymalloc
exec briefcase dev -- "$@"
