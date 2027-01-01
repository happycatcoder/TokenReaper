# tokenReaper's light hook forwarder: no Python start-up per hook (~3 ms instead of ~40-55 ms).
#   /bin/bash hookfwd.sh <port> <seconds> <header file> [host]
# Posts the hook JSON on stdin to the daemon on 127.0.0.1:<port> through bash's /dev/tcp (no proxy, loopback only)
# with the token read from the 0600 header file (never on a command line), and prints the daemon's answer. The file's
# second line is the header the daemon proves itself with: an answer without it came from another process and is
# dropped. Fail open: any error, a missing daemon, one that answers nothing or too slowly (<seconds> in all), a non-200
# answer prints nothing and exits 0. Written for bash 3.2 (macOS) on up; starts at most /bin/cat.
# A daemon that hangs, or another program on its port, costs a session 2 or 3 seconds, not one wait per hook. Before a
# Stop's long wait, and while $HARNESS_HOME/tetherd.stalled exists, an empty event must be answered first; when it is
# not, the hooks skip for 5 minutes (hookfwd.py keeps the same file). One event that goes unanswered only writes the
# file as "0" (suspect), so a merely slow answer on a loaded machine does not switch anything off.
# Only then are more programs started (date, sleep).
LC_ALL=C
{ b=$(</dev/stdin); } 2>/dev/null || b=$(/bin/cat)  # Node hosts pass a socket, which Linux cannot open by name
[ "${#b}" -le 1000000 ] || exit 0
{ IFS= read -r h && IFS= read -r want; } < "$3" || exit 0
mark=${3%/*}/tetherd.stalled
# The daemon has to be alive before it is sent anything: after a crash another program can take its port. (Its number can be
# another program's by now; then the answer without proof stops the next hooks.)
{ IFS= read -r pid < "${3%/*}/tetherd.pid" && kill -0 "$pid"; } 2>/dev/null || exit 0
stall() { printf '%s\n' $(($(/bin/date +%s) + 300)) > "$mark"; exit 0; }
suspect() { printf '0\n' > "$mark"; exit 0; }
probe() {  # <port> <seconds>. 0: answered and proven; 2: nothing listens. The connect can hang too, hence the watchdog.
  ( exec 3<>"/dev/tcp/127.0.0.1/$1" || exit 2
    printf 'POST /api/hook/codex HTTP/1.0\r\nHost: 127.0.0.1:%s\r\n%s\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}' "$1" "$h" >&3
    while IFS= read -r -t "$2" l <&3 && [ "$l" != $'\r' ]; do [ "$l" = "$want"$'\r' ] && exit 0; done
    exit 1 ) > /dev/null &  # /dev/null: see below
  p=$!
  ( /bin/sleep "$2"; kill $p ) < /dev/null > /dev/null 2>&1 &
  w=$!
  wait $p
  r=$?
  kill $w
  wait $w  # reaped here: bash 3.2 lets a child's end cut a later read short
  return $r
}
again=
if [ -e "$mark" ]; then
  { IFS= read -r until < "$mark"; } 2>/dev/null
  now=$(/bin/date +%s)
  [ "$now" -lt "${until:-0}" ] && [ "$until" -le $((now + 300)) ] && exit 0  # later than that: the clock was set back
  again=1
fi
if [ -n "$again" ] || [ "$2" -gt 30 ]; then
  s=1
  [ "$2" -le 30 ] || s=2
  probe "$1" $s
  case $? in 0) [ -z "$again" ] || /bin/rm -f "$mark" ;; 2) exit 0 ;; *) stall ;; esac
fi
SECONDS=0
exec 3<>"/dev/tcp/127.0.0.1/$1" || exit 0
# A daemon that hangs up while we write: printf fails instead of the signal ending us. What bash 3.2 could not send, the token
# included, it prints to its own output at the end, so that goes nowhere until all is sent.
exec 4>&1 > /dev/null
trap '' PIPE
printf 'POST /api/hook/%s HTTP/1.0\r\nHost: 127.0.0.1:%s\r\n%s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s' \
  "${4:-codex}" "$1" "$h" "${#b}" "$b" 2> /dev/null >&3 || exit 0
exec >&4 4>&-
left() { t=$(($1 - SECONDS)); [ "$t" -gt 0 ]; }
left "$2" || exit 0
[ "$2" -gt 2 ] || t=1  # the host ends a tool hook at 2 s: give up before, so that the mark is written
if [ "${BASH_VERSINFO[0]}" -ge 5 ]; then  # -N reads blocks up to the end of the answer; a line or -d is read byte by byte
  IFS= read -r -N 1000000000 -t "$t" a <&3
  [ $? -le 128 ] || suspect
  h=${a%%$'\r\n\r\n'*}
  [ "$h" != "$a" ] || exit 0
  case $h in "HTTP/1."?" 200 "*) ;; *) suspect ;; esac
  case $h$'\r\n' in *$'\r\n'"$want"$'\r\n'*) printf %s "${a:${#h}+4}" ;; *) stall ;; esac
  exit 0
fi
IFS= read -r -t "$t" s <&3 || suspect  # bash 3.2 gives a timeout and a closed connection the same status
case $s in "HTTP/1."?" 200 "*) ;; *) suspect ;; esac
ok=
while left "$2" && IFS= read -r -t "$t" l <&3; do
  [ "$l" = $'\r' ] && break
  [ "$l" = "$want"$'\r' ] && ok=1
done
left "$2" || exit 0
[ -n "$ok" ] || stall
IFS= read -r -d '' -t "$t" o <&3
[ $? -le 128 ] && printf %s "$o"
exit 0
