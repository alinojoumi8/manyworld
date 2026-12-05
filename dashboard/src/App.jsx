import { BootShell } from "./components/BootShell";
import { HostedShell } from "./components/HostedShell";
import { useHostedMode } from "./hooks/useHostedMode";
import { Route, Routes } from "react-router";
import { WorldOSApp } from "./app/WorldOSApp";
import { LocalCityHome } from "./app/LocalCityHome";

export function LocalRoutes() {
  return <Routes>
    <Route path="/runs/:runId/*" element={<WorldOSApp />} />
    <Route path="/commons/*" element={<LocalCityHome destination="commons" />} />
    <Route path="/observatory" element={<LocalCityHome />} />
    <Route path="*" element={<LocalCityHome />} />
  </Routes>;
}

export default function App({ localRouter = null, renderLocalRouter = null } = {}) {
  const mode = useHostedMode();
  // Hosted mode is only ever entered on a confirmed, valid hosted config, so its
  // shell and API routing can never be reached by presumption alone.
  if (mode.hosted) return <HostedShell config={mode.config} />;
  // `/runs/*` and `/commons/*` documents are only served by the local server, so
  // the local shell is correct before the probe answers. `"/"` is ambiguous and
  // waits behind real chrome rather than a blank page.
  if (mode.loading && mode.presumed !== "local") return <BootShell />;
  // A probe that failed for good (network error, 5xx, an unrecognised document)
  // proves nothing about "/": mounting the local observatory there would put the
  // wrong app on a hosted origin, so the boot chrome stays and says why.
  if (mode.error && mode.presumed !== "local") return <BootShell error={mode.error} />;
  return localRouter && renderLocalRouter ? renderLocalRouter(localRouter) : <LocalRoutes />;
}
