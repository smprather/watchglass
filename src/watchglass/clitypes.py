"""The click parameter type for durations, shared by the cli and kit command modules."""

from __future__ import annotations

import rich_click as click

from watchglass.durations import DurationError, parse_duration


class DurationType(click.ParamType):
    """A duration such as 30s, 5m, 1h30m or a number of seconds."""

    name = "duration"

    def convert(self, value, param, ctx):
        if isinstance(value, (int, float)):
            return float(value)  # pi-lens-ignore: unchecked-numeric-parse-python -- guarded by the isinstance above
        try:
            return parse_duration(value)
        except DurationError as exc:
            self.fail(str(exc), param, ctx)


DURATION = DurationType()
