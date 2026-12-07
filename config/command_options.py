"""Command-specific options shown on the existing Command Permissions page.

The Commands page already owns enable/disable, allowed roles, the "not affected by group
changes" lock and (from the build service work) the per-command prefix. A few commands
have one more setting of their own; those are declared here, so the page can render a
checkbox/select on that command's row and save it on the SAME command_permissions
document under `options`.

Nothing here is a service setting: channels, prices, fees and accounts stay on their own
feature pages (Build Service, Status Roles, Partner Counter, Trigger Embeds).

Shape:
    COMMAND_OPTIONS = {
        "<command name>": [{"key": "dm", "label": "DM the builder", "type": "bool", "default": False}],
    }
Supported types: "bool" (a checkbox) and "choice" (a dropdown; give "choices").
"""
from typing import Optional

COMMAND_OPTIONS = {
    "builder finish": [
        {"key": "require_confirm", "label": "Ask the customer to confirm delivery first",
         "type": "bool", "default": True},
    ],
    "builder close": [
        {"key": "keep_file", "label": "Keep the build file when the ticket is closed",
         "type": "bool", "default": False},
    ],
    "bm force finish": [
        {"key": "log", "label": "Write the force action to the payment log",
         "type": "bool", "default": True},
    ],
    "bm panel": [
        {"key": "ping_here", "label": "Ping the panel role when the panel is posted",
         "type": "bool", "default": False},
    ],
    "bm recap": [
        {"key": "period", "label": "Default recap period", "type": "choice", "default": "today",
         "choices": ["today", "week", "month", "all"]},
    ],
}


def specs_for(command_name: str) -> list:
    """The option specs a command has ([] for most commands)."""
    return COMMAND_OPTIONS.get(command_name, [])


def _clean(spec: dict, raw):
    if spec["type"] == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).lower() in ("1", "true", "on", "yes")
    if spec["type"] == "choice":
        choices = spec.get("choices") or []
        return raw if raw in choices else spec.get("default")
    return raw


def defaults_for(command_name: str) -> dict:
    return {s["key"]: s.get("default") for s in specs_for(command_name)}


def merge(command_name: str, saved: Optional[dict]) -> dict:
    """Saved options with every declared option present (defaults fill the gaps),
    ignoring keys that are no longer declared."""
    out = defaults_for(command_name)
    for spec in specs_for(command_name):
        if saved and spec["key"] in saved:
            out[spec["key"]] = _clean(spec, saved[spec["key"]])
    return out
