import { Link, Navigate, Route, Routes, useParams } from "react-router-dom";
import { BuildDetail } from "./devbuild/BuildDetail";
import { BuildList } from "./devbuild/BuildList";
import { gsaBuildsEnabled } from "./devbuild/buildScenarios";

export default function TiBuildPage() {
  return (
    <Routes>
      <Route index element={<BuildList scenario="dev" creating={false} />} />
      <Route path="new" element={<BuildList scenario="dev" creating />} />
      <Route path="gsa" element={gsaBuildsEnabled ? <BuildList scenario="gsa" creating={false} /> : <NotFound />} />
      <Route path="gsa/new" element={gsaBuildsEnabled ? <Navigate to="/gsa" replace /> : <NotFound />} />
      <Route path=":id" element={<BuildRoute />} />
      <Route path="*" element={<NotFound />} />
    </Routes>
  );
}

function NotFound() {
  return <><h1>Page not found</h1><Link to="/">Go home</Link></>;
}

function BuildRoute() {
  const { id } = useParams();
  return <BuildDetail buildID={id ?? ""} />;
}
