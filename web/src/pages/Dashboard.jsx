import React, { useEffect, useState } from "react";
import { api } from "../api.js";
import StatusBadge from "./StatusBadge.jsx";

export default function Dashboard() {
  const [apps, setApps] = useState(null);
  const [prompt, setPrompt] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [importText, setImportText] = useState("");
  const [showImport, setShowImport] = useState(false);

  useEffect(() => {
    api("GET", "/apps").then(setApps).catch((e) => setError(e.message));
  }, []);

  async function build(e) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const app = await api("POST", "/apps", { prompt });
      window.location.hash = `#/apps/${app.id}`;
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  }

  async function loadExample() {
    const resp = await fetch("/examples/inventory.json");
    setImportText(await resp.text());
  }

  async function importSpec() {
    setError("");
    let spec;
    try {
      spec = JSON.parse(importText);
    } catch {
      setError("That is not valid JSON.");
      return;
    }
    try {
      const app = await api("POST", "/apps/import", { spec });
      window.location.hash = `#/apps/${app.id}`;
    } catch (err) {
      setError(err.message);
    }
  }

  return (
    <div className="page">
      <section className="card">
        <h2>Build a new app</h2>
        <form onSubmit={build} className="prompt-form">
          <textarea
            rows={3}
            placeholder='e.g. "create an inventory tracking system"'
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
          />
          <div className="row">
            <button className="primary" disabled={busy || prompt.trim().length < 5}>
              {busy ? "Starting…" : "Build it"}
            </button>
            {/* <button type="button" className="link" onClick={() => setShowImport(!showImport)}>
              {showImport ? "Hide import" : "Or import a hand-written spec"}
            </button> */}
          </div>
        </form>
        {showImport && (
          <div className="import">
            <textarea
              rows={10}
              className="mono"
              placeholder="Paste an app spec (JSON)"
              value={importText}
              onChange={(e) => setImportText(e.target.value)}
            />
            <div className="row">
              <button type="button" onClick={loadExample}>Load inventory example</button>
              <button type="button" className="primary" onClick={importSpec} disabled={!importText.trim()}>
                Import
              </button>
            </div>
          </div>
        )}
        {error && <p className="error">{error}</p>}
      </section>

      <section className="card">
        <h2>Your apps</h2>
        {apps === null ? (
          <p className="muted">Loading…</p>
        ) : apps.length === 0 ? (
          <p className="muted">No apps yet.</p>
        ) : (
          <ul className="app-list">
            {apps.map((a) => (
              <li key={a.id}>
                <a href={`#/apps/${a.id}`}>{a.name}</a>
                <StatusBadge status={a.status} />
                <span className="muted small">v{a.latest_version}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
