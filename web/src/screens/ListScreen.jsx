import React, { useEffect, useState } from "react";
import { records } from "../api.js";
import { FieldValue, fieldMap, useReferences } from "./fields.jsx";

const PAGE = 25;

export default function ListScreen({ appId, spec, table, screen, base }) {
  const fields = fieldMap(table);
  const refs = useReferences(appId, spec, table);
  const [q, setQ] = useState("");
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const timer = setTimeout(() => {
      records
        .list(appId, table.name, { limit: PAGE, offset, q })
        .then(setData)
        .catch((e) => setError(e.message));
    }, q ? 250 : 0);
    return () => clearTimeout(timer);
  }, [appId, table.name, offset, q]);

  return (
    <div>
      <div className="row spread">
        <h2>{screen.title}</h2>
        <a className="button primary" href={`${base}/new`}>+ New</a>
      </div>
      <input
        className="search"
        placeholder="Search…"
        value={q}
        onChange={(e) => {
          setQ(e.target.value);
          setOffset(0);
        }}
      />
      {error && <p className="error">{error}</p>}
      {data && (
        <>
          <table className="records">
            <thead>
              <tr>
                {screen.columns.map((c) => (
                  <th key={c}>{fields[c].label}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.records.map((r) => (
                <tr key={r.id} onClick={() => (window.location.hash = `${base}/${r.id}`)}>
                  {screen.columns.map((c) => (
                    <td key={c}>
                      <FieldValue field={fields[c]} value={r[c]} refs={refs} appId={appId} />
                    </td>
                  ))}
                </tr>
              ))}
              {data.records.length === 0 && (
                <tr>
                  <td colSpan={screen.columns.length} className="muted">
                    {q ? "Nothing matches." : "No records yet."}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
          <div className="row pager">
            <span className="muted small">
              {data.total === 0 ? "0" : `${offset + 1}–${offset + data.records.length}`} of {data.total}
            </span>
            <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Prev</button>
            <button disabled={offset + PAGE >= data.total} onClick={() => setOffset(offset + PAGE)}>Next</button>
          </div>
        </>
      )}
    </div>
  );
}
