import { Link, Navigate, Route, Routes, useParams } from "react-router-dom";
import { BuildDetail } from "./devbuild/BuildDetail";
import { BuildList } from "./devbuild/BuildList";
import { gsaBuildsEnabled, type BuildScenario } from "./devbuild/buildScenarios";

export default function TiBuildPage() {
  return (
    <Routes>
      <Route index element={<BuildList scenario="dev" creating={false} />} />
      <Route path="new" element={<BuildList scenario="dev" creating />} />
      <Route path="refresh" element={<BuildList scenario="refresh" creating={false} />} />
      <Route path="refresh/new" element={<BuildList scenario="refresh" creating />} />
      <Route path="refresh/:id" element={<BuildRoute scenario="refresh" />} />
      <Route path="gsa" element={gsaBuildsEnabled ? <BuildList scenario="gsa" creating={false} /> : <NotFound />} />
      <Route path="gsa/new" element={gsaBuildsEnabled ? <Navigate to="/gsa" replace /> : <NotFound />} />
      <Route path="gsa/:id" element={gsaBuildsEnabled ? <BuildRoute scenario="gsa" /> : <NotFound />} />
      <Route path="hotfix" element={<BuildList scenario="hotfix" creating={false} />} />
      <Route path="hotfix/new" element={<BuildList scenario="hotfix" creating />} />
      <Route path="hotfix/:id" element={<BuildRoute scenario="hotfix" />} />
      <Route path=":id" element={<BuildRoute />} />
      <Route path="*" element={<NotFound />} />
    </Routes>
  );
}

function NotFound() {
  return <><h1>Page not found</h1><Link to="/">Go home</Link></>;
}

function BuildRoute({ scenario }: { scenario?: BuildScenario }) {
  const { id } = useParams();
  return <BuildDetail buildID={id ?? ""} scenario={scenario} />;
}
