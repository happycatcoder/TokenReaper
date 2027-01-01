"""tokenReaper conductor: hands a task from Claude Code to another coding CLI the user
installed. Its own package and plugin. It uses the compression core (harness.condense, harness.netguard); the compression
package never imports it. `reaper team on` puts it into Claude Code. An API-only model is asked through the desktop
app (harness.desktopcall) while its hand-off is on, else by conductor/api.py on a key the user stored with `reaper keys set`. No
credential files, no bypass flags; all but that one child process is loopback only. Off by default."""
