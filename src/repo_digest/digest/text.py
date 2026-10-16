"""Checks on the short texts agents write for the digest (summaries, lines, hints).

Length limits are checked here rather than in the output schema: a schema
rejection only says "too long", and the model then cuts its text at the limit,
mid-sentence. These checks say what to do instead (rewrite it shorter) and catch
texts that look cut off.
"""

_CUT_ENDINGS = (*"([{/,:;-+&|=", "\N{EN DASH}", "\N{EM DASH}")


def looks_cut(text: str) -> bool:
    """Whether a text seems to stop mid-sentence: an open bracket, a dangling separator."""
    stripped = text.rstrip()
    if not stripped:
        return False
    if stripped.endswith(_CUT_ENDINGS):
        return True
    if any(stripped.count(o) > stripped.count(c) for o, c in ("()", "[]", "{}")):
        return True
    return stripped.count("`") % 2 == 1


def text_problems(what: str, text: str, limit: int) -> list[str]:
    """Problems of one text, phrased as instructions for the model."""
    problems = []
    if len(text) > limit:
        problems.append(
            f"{what} has {len(text)} characters, more than {limit}: rewrite it shorter as "
            "complete sentences; never cut it off"
        )
    if looks_cut(text):
        problems.append(f"{what} looks cut off ({text[-40:]!r}): write it as complete sentences")
    return problems
