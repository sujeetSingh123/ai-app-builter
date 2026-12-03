import React, { useEffect, useState } from "react";
import { api } from "../api.js";
import ListScreen from "./ListScreen.jsx";
import DetailScreen from "./DetailScreen.jsx";
import FormScreen from "./FormScreen.jsx";

// Renders a generated app from its approved spec. Every screen is one of
// three generic components (list, detail, form) configured by the spec.
export default function Runtime({ appId, path }) {
  const [app, setApp] = useState(null);
  const [spec, setSpec] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    (async () => {
      try {
        const { app } = await api("GET", `/apps/${appId}`);
        if (!app.approved_version) throw new Error("This app's tables have not been approved yet.");
        const version = await api("GET", `/apps/${appId}/versions/${app.approved_version}`);
        setApp(app);
        setSpec(version.spec);
      } catch (err) {
        setError(err.message);
      }
    })();
  }, [appId]);

  if (error) return <div className="page"><p className="error">{error}</p></div>;
  if (!spec) return <div className="page"><p className="muted">Loading…</p></div>;

  const lists = spec.screens.filter((s) => s.type === "list");
  const [tableName = lists[0]?.table, action, extra] = path;
  const table = spec.tables.find((t) => t.name === tableName);
  const screenFor = (type) => spec.screens.find((s) => s.table === tableName && s.type === type);
  const base = `#/apps/${appId}/run/${tableName}`;

  let body;
  if (!table) {
    body = <p className="error">Unknown table.</p>;
  } else if (!action) {
    body = <ListScreen key={tableName} appId={appId} spec={spec} table={table} screen={screenFor("list")} base={base} />;
  } else if (action === "new") {
    body = <FormScreen key={`${tableName}-new`} appId={appId} spec={spec} table={table} screen={screenFor("form")} base={base} />;
  } else if (extra === "edit") {
    body = (
      <FormScreen key={`${tableName}-${action}-edit`} appId={appId} spec={spec} table={table}
        screen={screenFor("form")} base={base} recordId={action} />
    );
  } else {
    body = (
      <DetailScreen key={`${tableName}-${action}`} appId={appId} spec={spec} table={table}
        screen={screenFor("detail")} base={base} recordId={action} />
    );
  }

  return (
    <div className="runtime">
      <nav className="sidebar">
        <div className="app-title">{spec.name}</div>
        {lists.map((s) => (
          <a key={s.id} href={`#/apps/${appId}/run/${s.table}`} className={s.table === tableName ? "on" : ""}>
            {s.title}
          </a>
        ))}
        <a className="back" href={`#/apps/${appId}`}>← Builder (v{app.approved_version})</a>
      </nav>
      <section className="runtime-body">{body}</section>
    </div>
  );
}
