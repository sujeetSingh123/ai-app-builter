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


def table_errors(tables: Any) -> List[str]:
    errors: List[str] = []
    if not isinstance(tables, list) or not tables:
        return ["'tables' must be a non-empty list"]
    if len(tables) > MAX_TABLES:
        errors.append("too many tables (max %d)" % MAX_TABLES)

    table_names = [t.get("name") for t in tables if isinstance(t, dict)]
    seen = set()
    for i, table in enumerate(tables):
        where = "tables[%d]" % i
        if not isinstance(table, dict):
            errors.append(where + " must be an object")
            continue
        name = table.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            errors.append(where + ".name %r must be lower_snake_case" % (name,))
            continue
        where = "table %r" % name
        if name in seen:
            errors.append(where + " is defined twice")
        seen.add(name)
        if not _label_ok(table.get("label")):
            errors.append(where + " needs a label")

        fields = table.get("fields")
        if not isinstance(fields, list) or not fields:
            errors.append(where + " needs a non-empty 'fields' list")
            continue
        if len(fields) > MAX_FIELDS:
            errors.append(where + " has too many fields (max %d)" % MAX_FIELDS)
        field_names = set()
        for j, field in enumerate(fields):
            fwhere = "%s.fields[%d]" % (where, j)
            if not isinstance(field, dict):
                errors.append(fwhere + " must be an object")
                continue
            fname = field.get("name")
            if not isinstance(fname, str) or not NAME_RE.match(fname):
                errors.append(fwhere + ".name %r must be lower_snake_case" % (fname,))
                continue
            fwhere = "%s.%s" % (name, fname)
            if fname in RESERVED_FIELDS:
                errors.append(fwhere + " uses a reserved name")
            if fname in field_names:
                errors.append(fwhere + " is defined twice")
            field_names.add(fname)
            if not _label_ok(field.get("label")):
                errors.append(fwhere + " needs a label")
            ftype = field.get("type")
            if ftype not in FIELD_TYPES:
                errors.append(fwhere + " has unknown type %r" % (ftype,))
            if "required" in field and not isinstance(field["required"], bool):
                errors.append(fwhere + ".required must be true or false")
            if ftype == "reference":
                if field.get("ref") not in table_names:
                    errors.append(fwhere + " references unknown table %r" % (field.get("ref"),))
            if ftype == "choice":
                options = field.get("options")
                if (not isinstance(options, list) or not options
                        or not all(isinstance(o, str) and o for o in options)):
                    errors.append(fwhere + " needs a non-empty 'options' list of strings")
    return errors


def screen_errors(screens: Any, tables: List[Dict[str, Any]]) -> List[str]:
    errors: List[str] = []
    if not isinstance(screens, list):
        return ["'screens' must be a list"]
    fields_by_table = {
        t["name"]: {f.get("name") for f in t.get("fields", []) if isinstance(f, dict)}
        for t in tables if isinstance(t, dict) and isinstance(t.get("name"), str)
    }
    seen = set()
    for i, screen in enumerate(screens):
        where = "screens[%d]" % i
        if not isinstance(screen, dict):
            errors.append(where + " must be an object")
            continue
        sid = screen.get("id")
        if not isinstance(sid, str) or not NAME_RE.match(sid):
            errors.append(where + ".id %r must be lower_snake_case" % (sid,))
        elif sid in seen:
            errors.append("screen id %r is used twice" % sid)
        seen.add(sid)
        stype = screen.get("type")
        if stype not in SCREEN_TYPES:
            errors.append(where + " has unknown type %r" % (stype,))
            continue
        table = screen.get("table")
        if table not in fields_by_table:
            errors.append(where + " uses unknown table %r" % (table,))
            continue
        if not _label_ok(screen.get("title")):
            errors.append(where + " needs a title")
        key = "columns" if stype == "list" else "fields"
        names = screen.get(key)
        if not isinstance(names, list) or not names:
            errors.append("%s needs a non-empty '%s' list" % (where, key))
            continue
        for n in names:
            if n not in fields_by_table[table]:
                errors.append("%s.%s: %r is not a field of %s" % (where, key, n, table))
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
        return errors
    screens = spec.get("screens", [])
    errors.extend(screen_errors(screens, spec["tables"]))
    if require_screens:
        covered = {s.get("table") for s in screens if isinstance(s, dict) and s.get("type") == "list"}
        for t in spec["tables"]:
            if t["name"] not in covered:
                errors.append("table %r has no list screen" % t["name"])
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
    spec["screens"] = sorted(
        spec.get("screens", []),
        key=lambda s: (table_order.get(s.get("table"), 99), type_order.get(s.get("type"), 9), s.get("id", "")),
    )
