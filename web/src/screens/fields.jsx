import React, { useEffect, useState } from "react";
import { records } from "../api.js";

export function fieldMap(table) {
  return Object.fromEntries(table.fields.map((f) => [f.name, f]));
}

// The column used to name a record when another table links to it.
export function displayField(table) {
  const f = table.fields.find((f) => f.type === "text") || table.fields[0];
  return f.name;
}

// For each reference field in `table`, load the rows it can point at so we
// can show names instead of ids and fill dropdowns.
export function useReferences(appId, spec, table) {
  const [refs, setRefs] = useState({});
  useEffect(() => {
    let cancelled = false;
    const refFields = table.fields.filter((f) => f.type === "reference");
    Promise.all(
      refFields.map(async (f) => {
        const target = spec.tables.find((t) => t.name === f.ref);
        const shown = displayField(target);
        const { records: rows } = await records.list(appId, f.ref, { limit: 200 });
        const options = rows.map((r) => ({ id: r.id, label: r[shown] ?? `#${r.id}` }));
        return [f.name, { options, byId: Object.fromEntries(options.map((o) => [o.id, o.label])), target }];
      })
    )
      .then((entries) => !cancelled && setRefs(Object.fromEntries(entries)))
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [appId, table.name]);
  return refs;
}

export function FieldValue({ field, value, refs, appId }) {
  if (value === null || value === undefined || value === "") return <span className="muted">—</span>;
  switch (field.type) {
    case "boolean":
      return value ? "Yes" : "No";
    case "reference": {
      const ref = refs[field.name];
      const label = ref?.byId[value] ?? `#${value}`;
      return (
        <a href={`#/apps/${appId}/run/${field.ref}/${value}`} onClick={(e) => e.stopPropagation()}>
          {label}
        </a>
      );
    }
    case "decimal":
      return Number(value).toLocaleString(undefined, { maximumFractionDigits: 4 });
    case "longtext":
      return <span className="prewrap">{value}</span>;
    default:
      return String(value);
  }
}
