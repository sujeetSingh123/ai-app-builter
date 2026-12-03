import React, { useEffect, useState } from "react";
import { records } from "../api.js";
import { FieldValue, fieldMap, useReferences } from "./fields.jsx";

export default function DetailScreen({ appId, spec, table, screen, base, recordId }) {
  const fields = fieldMap(table);
  const refs = useReferences(appId, spec, table);
  const [record, setRecord] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    records.get(appId, table.name, recordId).then(setRecord).catch((e) => setError(e.message));
  }, [appId, table.name, recordId]);

  async function remove() {
    if (!window.confirm(`Delete this ${screen.title.toLowerCase()}?`)) return;
    try {
      await records.remove(appId, table.name, recordId);
      window.location.hash = base;
    } catch (err) {
      setError(err.message);
    }
  }

  if (error) return <p className="error">{error}</p>;
  if (!record) return <p className="muted">Loading…</p>;

  return (
    <div>
      <a className="small" href={base}>← Back to list</a>
      <div className="row spread">
        <h2>{screen.title} #{record.id}</h2>
        <div className="row">
          <a className="button" href={`${base}/${record.id}/edit`}>Edit</a>
          <button className="danger" onClick={remove}>Delete</button>
        </div>
      </div>
      <dl className="detail">
        {screen.fields.map((name) => (
          <React.Fragment key={name}>
            <dt>{fields[name].label}</dt>
            <dd>
              <FieldValue field={fields[name]} value={record[name]} refs={refs} appId={appId} />
            </dd>
          </React.Fragment>
        ))}
        <dt>Last updated</dt>
        <dd className="muted">{new Date(record.updated_at).toLocaleString()}</dd>
      </dl>
    </div>
  );
}
