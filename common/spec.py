"""The app spec format and its validator.

An app spec is a JSON document that fully describes a generated app:

    {
      "name": "Inventory Tracker",
      "description": "Track products and the suppliers they come from.",
      "tables": [
        {"name": "suppliers", "label": "Suppliers", "fields": [
          {"name": "name", "label": "Name", "type": "text", "required": true}
        ]},
        {"name": "products", "label": "Products", "fields": [
          {"name": "supplier_id", "label": "Supplier", "type": "reference", "ref": "suppliers"}
        ]}
      ],
      "screens": [
        {"id": "products_list", "type": "list", "table": "products",
         "title": "Products", "columns": ["name", "supplier_id"]},
        {"id": "products_form", "type": "form", "table": "products",
         "title": "Product", "fields": ["name", "supplier_id"]},
        {"id": "products_detail", "type": "detail", "table": "products",
         "title": "Product", "fields": ["name", "supplier_id"]}
      ]
    }

Every table automatically gets an integer primary key "id" plus
"created_at" / "updated_at" timestamps, so those names are reserved.

This module is stdlib-only so every service (and the tests) can share it.
"""

import re
from typing import Any, Dict, List, Optional

FIELD_TYPES = ("text", "longtext", "integer", "decimal", "boolean", "date", "choice", "reference")
SCREEN_TYPES = ("list", "form", "detail")
RESERVED_FIELDS = ("id", "created_at", "updated_at")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")

MAX_TABLES = 12
MAX_FIELDS = 30
MAX_LABEL = 80


class SpecError(ValueError):
    """Raised when a spec is invalid. `errors` lists every problem found."""

    def __init__(self, errors: List[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _label_ok(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= MAX_LABEL


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and bool(NAME_RE.match(value))


def table_errors(tables: Any) -> List[str]:
    if not isinstance(tables, list) or not tables:
        return ["'tables' must be a non-empty list"]

    errors: List[str] = []
    if len(tables) > MAX_TABLES:
        errors.append(f"too many tables (max {MAX_TABLES})")

    # Collected up front, including from tables that turn out invalid, so a
    # "reference" field can still be checked against every table name.
    table_names = [t.get("name") for t in tables if isinstance(t, dict)]
    seen_names = set()

    for i, table in enumerate(tables):
        if not isinstance(table, dict):
            errors.append(f"tables[{i}] must be an object")
            continue

        name = table.get("name")
        if not _is_name(name):
            errors.append(f"tables[{i}].name {name!r} must be lower_snake_case")
            continue

        where = f"table {name!r}"
        if name in seen_names:
            errors.append(f"{where} is defined twice")
        seen_names.add(name)

        if not _label_ok(table.get("label")):
            errors.append(f"{where} needs a label")

        errors.extend(_field_errors(table.get("fields"), table_name=name, table_where=where,
                                    table_names=table_names))
    return errors


def _field_errors(fields: Any, table_name: str, table_where: str, table_names: List[str]) -> List[str]:
    if not isinstance(fields, list) or not fields:
        return [f"{table_where} needs a non-empty 'fields' list"]

    errors: List[str] = []
    if len(fields) > MAX_FIELDS:
        errors.append(f"{table_where} has too many fields (max {MAX_FIELDS})")

    seen_names = set()
    for j, field in enumerate(fields):
        if not isinstance(field, dict):
            errors.append(f"{table_where}.fields[{j}] must be an object")
            continue

        fname = field.get("name")
        if not _is_name(fname):
            errors.append(f"{table_where}.fields[{j}].name {fname!r} must be lower_snake_case")
            continue

        where = f"{table_name}.{fname}"
        if fname in RESERVED_FIELDS:
            errors.append(f"{where} uses a reserved name")
        if fname in seen_names:
            errors.append(f"{where} is defined twice")
        seen_names.add(fname)

        if not _label_ok(field.get("label")):
            errors.append(f"{where} needs a label")

        ftype = field.get("type")
        if ftype not in FIELD_TYPES:
            errors.append(f"{where} has unknown type {ftype!r}")
        if "required" in field and not isinstance(field["required"], bool):
            errors.append(f"{where}.required must be true or false")
        if ftype == "reference" and field.get("ref") not in table_names:
            errors.append(f"{where} references unknown table {field.get('ref')!r}")
        if ftype == "choice":
            options = field.get("options")
            valid = isinstance(options, list) and options and all(isinstance(o, str) and o for o in options)
            if not valid:
                errors.append(f"{where} needs a non-empty 'options' list of strings")
    return errors


def screen_errors(screens: Any, tables: List[Dict[str, Any]]) -> List[str]:
    if not isinstance(screens, list):
        return ["'screens' must be a list"]

    fields_by_table = {
        t["name"]: {f.get("name") for f in t.get("fields", []) if isinstance(f, dict)}
        for t in tables if isinstance(t, dict) and isinstance(t.get("name"), str)
    }

    errors: List[str] = []
    seen_ids = set()
    for i, screen in enumerate(screens):
        where = f"screens[{i}]"
        if not isinstance(screen, dict):
            errors.append(f"{where} must be an object")
            continue

        sid = screen.get("id")
        if not _is_name(sid):
            errors.append(f"{where}.id {sid!r} must be lower_snake_case")
        elif sid in seen_ids:
            errors.append(f"screen id {sid!r} is used twice")
        seen_ids.add(sid)

        stype = screen.get("type")
        if stype not in SCREEN_TYPES:
            errors.append(f"{where} has unknown type {stype!r}")
            continue

        table = screen.get("table")
        if table not in fields_by_table:
            errors.append(f"{where} uses unknown table {table!r}")
            continue

        if not _label_ok(screen.get("title")):
            errors.append(f"{where} needs a title")

        key = "columns" if stype == "list" else "fields"
        names = screen.get(key)
        if not isinstance(names, list) or not names:
            errors.append(f"{where} needs a non-empty '{key}' list")
            continue
        for n in names:
            if n not in fields_by_table[table]:
                errors.append(f"{where}.{key}: {n!r} is not a field of {table}")
    return errors


def spec_errors(spec: Any, require_screens: bool = False) -> List[str]:
    if not isinstance(spec, dict):
        return ["spec must be a JSON object"]

    errors: List[str] = []
    if not _label_ok(spec.get("name")):
        errors.append("spec needs a 'name'")
    if "description" in spec and not isinstance(spec["description"], str):
        errors.append("'description' must be a string")

    errors.extend(table_errors(spec.get("tables")))
    if errors:
        return errors  # table names must be valid before screens can be checked against them

    screens = spec.get("screens", [])
    errors.extend(screen_errors(screens, spec["tables"]))
    if require_screens:
        tables_with_a_list_screen = {
            s.get("table") for s in screens if isinstance(s, dict) and s.get("type") == "list"
        }
        for t in spec["tables"]:
            if t["name"] not in tables_with_a_list_screen:
                errors.append(f"table {t['name']!r} has no list screen")
    return errors


def validate_spec(spec: Any, require_screens: bool = False) -> Dict[str, Any]:
    errors = spec_errors(spec, require_screens)
    if errors:
        raise SpecError(errors)
    return spec


def find_table(spec: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    for table in spec.get("tables", []):
        if table.get("name") == name:
            return table
    return None


def sort_screens(spec: Dict[str, Any]) -> None:
    """Order screens by table order, then list/detail/form, so specs diff cleanly."""
    table_order = {t["name"]: i for i, t in enumerate(spec.get("tables", []))}
    type_order = {"list": 0, "detail": 1, "form": 2}

    def sort_key(screen: Dict[str, Any]) -> tuple:
        return (
            table_order.get(screen.get("table"), 99),
            type_order.get(screen.get("type"), 9),
            screen.get("id", ""),
        )

    spec["screens"] = sorted(spec.get("screens", []), key=sort_key)
