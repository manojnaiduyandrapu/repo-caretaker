"""Turns an investigation's result into the comment the maintainer is asked to approve."""

import re

MAX_OUTPUT_LINES = 25


def comment(result: dict) -> str:
    output = "\n".join(result["output"].strip().splitlines()[-MAX_OUTPUT_LINES:])
    return "\n\n".join(
        [
            result["summary"],
            f"This test fails on commit `{result['commit'][:10]}`:",
            _fenced(result["test"].strip(), "python"),
            _fenced(output),
        ]
    )


def _fenced(text: str, language: str = "") -> str:
    """The fence is longer than any run of backticks inside, so the text can't close it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"
