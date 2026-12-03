import React, { useEffect, useState } from "react";
import { ApiError, records } from "../api.js";
import { fieldMap, useReferences } from "./fields.jsx";

function Input({ field, value, onChange, refs }) {
  const common = { id: `f-${field.name}`, required: field.required && field.type !== "boolean" };
  switch (field.type) {
    case "longtext":
      return <textarea {...common} rows={4} value={value ?? ""} onChange={(e) => onChange(e.target.value)} />;
    case "integer":
      return <input {...common} type="number" step="1" value={value ?? ""} onChange={(e) => onChange(e.target.value)} />;
    case "decimal":
      return <input {...common} type="number" step="any" value={value ?? ""} onChange={(e) => onChange(e.target.value)} />;
    case "date":
      return <input {...common} type="date" value={value ?? ""} onChange={(e) => onChange(e.target.value)} />;
    case "boolean":
      return <input id={common.id} type="checkbox" checked={!!value} onChange={(e) => onChange(e.target.checked)} />;
    case "choice":
      return (
        <select {...common} value={value ?? ""} onChange={(e) => onChange(e.target.value)}>
          <option value="">—</option>
          {field.options.map((o) => (
            <option key={o} value={o}>{o}</option>
          ))}
        </select>
      );
    case "reference": {
      const options = refs[field.name]?.options || [];
      return (
        <select {...common} value={value ?? ""} onChange={(e) => onChange(e.target.value)}>
          <option value="">—</option>
          {options.map((o) => (
            <option key={o.id} value={o.id}>{o.label}</option>
          ))}
        </select>
      );
    }
    default:
      return <input {...common} type="text" value={value ?? ""} onChange={(e) => onChange(e.target.value)} />;
  }
}

export default function FormScreen({ appId, spec, table, screen, base, recordId }) {
  const fields = fieldMap(table);
  const refs = useReferences(appId, spec, table);
  const [values, setValues] = useState(recordId ? null : {});
  const [fieldErrors, setFieldErrors] = useState({});
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!recordId) return;
    records.get(appId, table.name, recordId).then(setValues).catch((e) => setError(e.message));
  }, [appId, table.name, recordId]);

  async function submit(e) {
    e.preventDefault();
    setBusy(true);
    setError("");
    setFieldErrors({});
    const payload = {};
    for (const name of screen.fields) {
      const v = values[name];
      payload[name] = fields[name].type === "boolean" ? !!v : v === "" || v === undefined ? null : v;
    }
    try {
      const saved = recordId
        ? await records.update(appId, table.name, recordId, payload)
        : await records.create(appId, table.name, payload);
      window.location.hash = `${base}/${saved.id}`;
    } catch (err) {
      if (err instanceof ApiError && err.detail?.field_errors) setFieldErrors(err.detail.field_errors);
      setError(err.message);
      setBusy(false);
    }
  }

  if (error && !values) return <p className="error">{error}</p>;
  if (!values) return <p className="muted">Loading…</p>;

  return (
    <form className="record-form" onSubmit={submit}>
      <a className="small" href={recordId ? `${base}/${recordId}` : base}>← Cancel</a>
      <h2>{recordId ? `Edit ${screen.title} #${recordId}` : `New ${screen.title}`}</h2>
      {screen.fields.map((name) => {
        const field = fields[name];
        return (
          <div key={name} className={`form-row ${field.type === "boolean" ? "inline" : ""}`}>
            <label htmlFor={`f-${name}`}>
              {field.label}
              {field.required && <span className="req">*</span>}
            </label>
            <Input field={field} value={values[name]} refs={refs}
              onChange={(v) => setValues({ ...values, [name]: v })} />
            {fieldErrors[name] && <span className="error small">{fieldErrors[name]}</span>}
          </div>
        );
      })}
      {error && <p className="error">{error}</p>}
      <button className="primary" disabled={busy}>{recordId ? "Save changes" : "Create"}</button>
    </form>
  );
}
