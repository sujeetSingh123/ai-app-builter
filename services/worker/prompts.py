"""Prompts the agent worker sends to Claude, one builder per task kind.

Each builder returns (system, user). They must be deterministic: the
replay test mode looks up saved answers by a hash of exactly this text.
"""

import json
from typing import Any, Dict, Tuple

SPEC_RULES = """\
You design simple data-entry business apps. An app is described by a JSON spec.

Tables:
  {"name": "<lower_snake_case, plural>", "label": "<Human Label>", "fields": [<field>, ...]}
Field:
  {"name": "<lower_snake_case>", "label": "<Human Label>", "type": "<type>", "required": true|false}
  type is one of: text, longtext, integer, decimal, boolean, date, choice, reference
  - "choice" fields also need "options": ["Option A", "Option B", ...]
  - "reference" fields point at another table's row and need "ref": "<table name>";
    name them "<singular>_id", e.g. "supplier_id".
  Every table automatically gets "id", "created_at" and "updated_at"; never define those.

Screens (exactly three per table):
  {"id": "<table>_list",   "type": "list",   "table": "<table>", "title": "...", "columns": [<field names>]}
  {"id": "<table>_detail", "type": "detail", "table": "<table>", "title": "...", "fields":  [<field names>]}
  {"id": "<table>_form",   "type": "form",   "table": "<table>", "title": "...", "fields":  [<field names>]}
  - list columns: the 3-6 fields a user most needs to scan a list.
  - detail and form fields: usually every field, in a sensible order.

Keep apps small: 1-6 tables, only what the request needs.
Reply with a single JSON object and nothing else - no prose, no code fences."""


def tables_prompt(user_prompt: str) -> Tuple[str, str]:
    user = (
        "A user asked for this app:\n\n"
        "    %s\n\n"
        "Design its tables. Reply with:\n"
        '{"name": "<short app name>", "description": "<one sentence>", "tables": [<table>, ...]}'
    ) % user_prompt
    return SPEC_RULES, user


def screens_prompt(spec: Dict[str, Any], table_name: str) -> Tuple[str, str]:
    context = {"name": spec["name"], "description": spec.get("description", ""), "tables": spec["tables"]}
    user = (
        "Here is the app so far:\n\n%s\n\n"
        "Design the three screens (list, detail, form) for the %r table. Reply with:\n"
        '{"screens": [<list screen>, <detail screen>, <form screen>]}'
    ) % (json.dumps(context, indent=2), table_name)
    return SPEC_RULES, user


def modify_prompt(spec: Dict[str, Any], change: str) -> Tuple[str, str]:
    user = (
        "Here is the current app spec:\n\n%s\n\n"
        "The user asked for this change:\n\n    %s\n\n"
        "Reply with the complete updated spec (name, description, tables, screens). "
        "Keep every existing table and field name unless the change requires otherwise, "
        "so existing records stay valid. Update the screens to match."
    ) % (json.dumps(spec, indent=2), change)
    return SPEC_RULES, user
