"""`reaper terse`: the short-reply instruction told to a new session (off by default)."""
_EXEMPT = (" This does not apply to code, files, commit messages, warnings, questions about risky actions, or when "
           "detail is asked for: write those normally. Keep every negation, condition and number.")
TERSE = {
    "lite": "Reply style: keep chat replies short, with no preamble, filler or closing recap.",
    "full": "Reply style: brief chat replies. Lead with the answer. Drop pleasantries, hedging and spare words; "
            "fragments are fine.",
    "max": "Reply style: fewest words that stay exact. Answer first, fragments, arrows for cause and effect, no recap "
           "or offers.",
}


def terse_note(level):
    """The session-start instruction of `level`, or None."""
    return TERSE[level] + _EXEMPT if level in TERSE else None
