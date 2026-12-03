import React, { useEffect, useState } from "react";
import { api } from "../api.js";
import StatusBadge from "./StatusBadge.jsx";

const TYPE_LABELS = {
  text: "Text",
  longtext: "Long text",
  integer: "Whole number",
  decimal: "Number",
  boolean: "Yes / No",
  date: "Date",
  choice: "Choice",
  reference: "Link",
};

function describeField(field, tables) {
  if (field.type === "reference") {
    const target = tables.find((t) => t.name === field.ref);
    return `Link to ${target ? target.label : field.ref}`;
  }
  if (field.type === "choice") return `Choice: ${field.options.join(", ")}`;
  return TYPE_LABELS[field.type] || field.type;
}

function TablesView({ spec }) {
  return (
    <div className="tables-grid">
      {spec.tables.map((t) => (
        <div key={t.name} className="table-card">
          <h4>{t.label}</h4>
          <table className="fields">
            <tbody>
              {t.fields.map((f) => (
                <tr key={f.name}>
                  <td>
                    {f.label}
                    {f.required && <span className="req">*</span>}
                  </td>
                  <td className="muted">{describeField(f, spec.tables)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ))}
    </div>
  );
}

function Tasks({ tasks }) {
  if (!tasks.length) return null;
  return (
    <ul className="tasks">
      {tasks.map((t) => (
        <li key={t.id} className={`task task-${t.status}`}>
          <span className="dot" />
          {t.label}
          {t.worker && <span className="muted small"> · {t.worker_name || t.worker}</span>}
          {t.status === "failed" && <span className="error small"> · {t.error}</span>}
        </li>
      ))}
    </ul>
  );
}

function Versions({ appId, approved, reloadKey }) {
  const [versions, setVersions] = useState([]);
  useEffect(() => {
    api("GET", `/apps/${appId}/versions`).then(setVersions).catch(() => {});
  }, [appId, reloadKey]);
  if (!versions.length) return null;
  return (
    <section className="card">
      <h3>Version history</h3>
      <table className="versions">
        <tbody>
          {versions.map((v) => (
            <tr key={v.version}>
              <td>v{v.version}</td>
              <td>{v.message}</td>
              <td className="muted small">{v.author}</td>
              <td className="muted small">{new Date(v.created_at * 1000).toLocaleString()}</td>
              <td>{v.version === approved && <span className="badge badge-live">in use</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

export default function AppPage({ appId }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [change, setChange] = useState("");
  const [busy, setBusy] = useState(false);
  const [showJson, setShowJson] = useState(false);

  async function load() {
    try {
      setData(await api("GET", `/apps/${appId}`));
    } catch (err) {
      setError(err.message);
    }
  }

  useEffect(() => {
    load();
  }, [appId]);

  // Poll while agents are working.
  const status = data?.app.status;
  useEffect(() => {
    if (status !== "building") return undefined;
    const timer = setInterval(load, 1500);
    return () => clearInterval(timer);
  }, [status, appId]);

  async function act(fn) {
    setBusy(true);
    setError("");
    try {
      await fn();
      await load();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  if (!data) {
    return <div className="page">{error ? <p className="error">{error}</p> : <p className="muted">Loading…</p>}</div>;
  }

  const { app, spec, tasks } = data;
  return (
    <div className="page">
      <section className="card">
        <div className="row spread">
          <div>
            <h2>
              {app.name} <StatusBadge status={app.status} />
            </h2>
            {spec?.description && <p className="muted">{spec.description}</p>}
            <p className="muted small">Request: “{app.prompt}”</p>
          </div>
          {app.approved_version && (
            <a className="button primary" href={`#/apps/${app.id}/run`}>
              Open app →
            </a>
          )}
        </div>
        {app.status === "building" && <p>Agents are working on it…</p>}
        {app.status === "failed" && <p className="error">{app.error}</p>}
        <Tasks tasks={tasks} />
        {error && <p className="error">{error}</p>}
      </section>

      {spec && (
        <section className="card">
          <div className="row spread">
            <h3>Tables {app.status === "review" && "— please review"}</h3>
            <button className="link" onClick={() => setShowJson(!showJson)}>
              {showJson ? "Hide spec JSON" : "Show spec JSON"}
            </button>
          </div>
          {showJson ? <pre className="mono json">{JSON.stringify(spec, null, 2)}</pre> : <TablesView spec={spec} />}
          {app.status === "review" && (
            <div className="review">
              <p>
                Approving creates these tables in the database. New tables and fields are added; existing data is
                kept.
              </p>
              <button
                className="primary"
                disabled={busy}
                onClick={() => act(() => api("POST", `/apps/${appId}/approve`))}
              >
                Approve tables
              </button>
            </div>
          )}
        </section>
      )}

      {spec && app.status !== "building" && (
        <section className="card">
          <h3>Change this app</h3>
          <form
            className="prompt-form"
            onSubmit={(e) => {
              e.preventDefault();
              act(async () => {
                await api("POST", `/apps/${appId}/changes`, { prompt: change });
                setChange("");
              });
            }}
          >
            <textarea
              rows={2}
              placeholder='e.g. "add a reorder level field to products"'
              value={change}
              onChange={(e) => setChange(e.target.value)}
            />
            <button className="primary" disabled={busy || change.trim().length < 5}>
              Request change
            </button>
          </form>
        </section>
      )}

      <Versions appId={appId} approved={app.approved_version} reloadKey={`${app.latest_version}-${app.status}`} />
    </div>
  );
}
