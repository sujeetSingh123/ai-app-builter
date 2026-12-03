import React, { useEffect, useState } from "react";
import { clearSession, session } from "./api.js";
import Login from "./pages/Login.jsx";
import Dashboard from "./pages/Dashboard.jsx";
import AppPage from "./pages/AppPage.jsx";
import Runtime from "./screens/Runtime.jsx";

// Hash routes:
//   #/login
//   #/                                   dashboard
//   #/apps/<id>                          build / review / versions
//   #/apps/<id>/run[/<table>[/new|/<rid>|/<rid>/edit]]   the generated app
function useHashRoute() {
  const read = () => window.location.hash.replace(/^#/, "") || "/";
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const onChange = () => setRoute(read());
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}

export default function App() {
  const route = useHashRoute();
  const [s, setSession] = useState(session);

  if (!s || route === "/login") {
    return (
      <Login
        onLogin={() => {
          setSession(session());
          window.location.hash = "#/";
        }}
      />
    );
  }

  const parts = route.split("/").filter(Boolean);
  let page;
  if (parts[0] === "apps" && parts[1] && parts[2] === "run") {
    page = <Runtime appId={parts[1]} path={parts.slice(3)} />;
  } else if (parts[0] === "apps" && parts[1]) {
    page = <AppPage appId={parts[1]} />;
  } else {
    page = <Dashboard />;
  }

  return (
    <div className="shell">
      <header className="topbar">
        <a className="brand" href="#/">App Builder</a>
        <span className="spacer" />
        <span className="muted">{s.user.username}</span>
        <button
          className="link"
          onClick={() => {
            clearSession();
            setSession(null);
          }}
        >
          Log out
        </button>
      </header>
      <main>{page}</main>
    </div>
  );
}
