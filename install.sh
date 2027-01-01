#!/bin/sh
# Installs tokenReaper: copies the files it needs (listed in install.files, 1.6 MB) to ~/.local/share/tokenreaper, puts a
# `reaper` command into ~/.local/bin and turns it on for the agent CLIs found here. This folder is not needed afterwards.
# Run it again to update.
#   ./install.sh                 all of Claude Code, Codex, Gemini CLI, opencode that are installed
#   ./install.sh codex           only this one
#   ./install.sh --command-only  the command, nothing turned on
# Undo: reaper off, then delete ~/.local/bin/reaper and ~/.local/share/tokenreaper (what stays: docs/TOKENREAPER.md).
set -eu
unset CDPATH  # with it, the `cd` below can print a line or go to another folder
here=$(cd "$(dirname "$0")" && pwd -P)
bin=$HOME/.local/bin
app=$HOME/.local/share/tokenreaper
die() { echo "$1" >&2; exit 1; }
# The hooks name the copy in PYTHONPATH, where ':' separates folders.
case $app in *:*) die "tokenReaper cannot be installed under a path that holds ':' ($app); nothing was changed" ;; esac

# The first Python that is new enough; $PYTHON goes before all others.
new_enough='import sys; sys.exit(sys.version_info < (3, 11))'
py=
for p in "${PYTHON:-}" python3 python3.14 python3.13 python3.12 python3.11 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    [ -n "$p" ] || continue
    p=$(command -v "$p" 2>/dev/null) || continue
    if "$p" -c "$new_enough" 2>/dev/null; then
        py=$p
        break
    fi
done
if [ -z "$py" ]; then
    echo "tokenReaper needs Python 3.11 or newer; found: $(python3 --version 2>&1 || echo none)." \
        "Install one, or name it: PYTHON=/path/to/python3 ./install.sh" >&2
    exit 1
fi

# Never overwrite what is not ours.
ours() { grep -q "tokenReaper's command" "$bin/reaper" 2>/dev/null; }
if [ -L "$bin/reaper" ] && [ ! -e "$bin/reaper" ]; then
    die "$bin/reaper is a link to nothing; remove it and run this again; nothing was changed"
fi
if [ -e "$bin/reaper" ] && ! ours; then die "$bin/reaper is another program; nothing was changed"; fi
# our command without install.files: an installation that an older install.sh was stopped in the middle of deleting
if [ -e "$app" ] && [ ! -f "$app/install.files" ] && ! ours; then die "$app is not tokenReaper's; nothing was changed"; fi
if [ "$here" != "$app" ] && [ ! -s "$here/install.files" ]; then
    die "$here/install.files is missing: download tokenReaper again; nothing was changed"
fi
mkdir -p "$bin" "${app%/*}" && [ -w "$bin" ] && [ -w "${app%/*}" ] ||
    die "cannot write to $bin and ${app%/*}; nothing was changed"

# One install at a time. A lock whose process is dead is taken over.
lock=$app.lock
busy="another install.sh is running; if none is, delete $lock and run this again"
if ! mkdir "$lock" 2>/dev/null; then
    pid=$(cat "$lock/pid" 2>/dev/null || true)
    [ -n "$pid" ] || { sleep 1; pid=$(cat "$lock/pid" 2>/dev/null || true); }  # just made, not written yet
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then die "$busy"; fi
    mv "$lock" "$lock.$$" 2>/dev/null || die "$busy"
    # another run may have taken it over since we read it: then give it back
    [ "$(cat "$lock.$$/pid" 2>/dev/null || true)" = "$pid" ] || { mv "$lock.$$" "$lock"; die "$busy"; }
    rm -rf "$lock.$$"
    mkdir "$lock" 2>/dev/null || die "$busy"
fi
new=$app.new.$$
trap 'rm -rf "$new" "$bin/reaper.new.$$" "$lock"' EXIT
trap 'exit 130' HUP INT TERM  # dash runs the line above only through `exit`
echo $$ > "$lock/pid"

# What a stopped run left: the old installation goes back if it was stopped between the two moves below.
if [ ! -e "$app" ] && [ -d "$app.old" ]; then mv "$app.old" "$app"; fi
rm -rf "$app".new.* "$app".old "$app".old.* "$bin"/reaper.new.*

# An update without arguments keeps `lite`, `off` and the CLIs left out.
update=
if [ $# = 0 ] && { [ -e "$app" ] || ours; }; then update=--update; fi

# Copy into a new folder first, so a copy that fails leaves the old installation as it was.
if [ "$here" != "$app" ]; then
    while read -r f; do
        mkdir -p "$new/$(dirname "$f")"
        cp "$here/$f" "$new/$f"
    done < "$here/install.files"
    if [ -d "$app" ]; then
        # The daemon runs the old files; `reaper on` or the next session starts the new ones.
        (cd "$app" && "$py" -m harness.daemon stop) > /dev/null 2>&1 || true
        mv "$app" "$app.old"
    fi
    if ! mv "$new" "$app"; then
        [ ! -d "$app.old" ] || mv "$app.old" "$app"
        die "could not put the new files at $app; the old installation stays"
    fi
    rm -rf "$app.old" || true
fi

# The command: a small script that starts the copy. `quote` makes a path safe inside it.
quote() { printf "'%s'" "$(printf %s "$1" | sed "s/'/'\\\\''/g")"; }
cat > "$bin/reaper.new.$$" <<END
#!/bin/sh
# tokenReaper's command, written by install.sh
py=$(quote "$py")
[ -x "\$py" ] || { echo "reaper: the Python it was installed with is gone (\$py): run sh ~/.local/share/tokenreaper/install.sh" >&2; exit 1; }
TOKENREAPER_PYTHONPATH="\$PYTHONPATH" PYTHONPATH=$(quote "$app") exec "\$py" -P -m harness.reaper "\$@"
END
chmod 755 "$bin/reaper.new.$$"
mv -f "$bin/reaper.new.$$" "$bin/reaper"
echo "command: $bin/reaper ($("$py" --version))"
case ":$PATH:" in
    *":$bin:"*) ;;
    *) echo "add it to your PATH: run this line, and put it into ~/.zshrc (macOS) or ~/.bashrc (Linux) for the next terminals:"
       echo "export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac
[ "${1:-}" != --command-only ] || [ -n "$update" ] || echo "next: $bin/reaper auto"
# not `exec`: the lock is held until this is done, and then removed
[ "${1:-}" = --command-only ] || "$bin/reaper" on $update "$@" || exit $?
