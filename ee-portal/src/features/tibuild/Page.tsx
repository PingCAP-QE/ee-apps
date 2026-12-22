import { Link, Route, Routes, useParams } from "react-router-dom";
import { BuildDetail } from "./devbuild/BuildDetail";
import { BuildList } from "./devbuild/BuildList";

export default function TiBuildPage() {
  return (
    <Routes>
      <Route index element={<BuildList scenario="dev" creating={false} />} />
      <Route path="new" element={<BuildList scenario="dev" creating />} />
      <Route path="gsa" element={<BuildList scenario="gsa" creating={false} />} />
      <Route path="gsa/new" element={<BuildList scenario="gsa" creating />} />
      <Route path=":id" element={<BuildRoute />} />
      <Route path="*" element={<><h1>Page not found</h1><Link to="/">Go home</Link></>} />
    </Routes>
  );
}

function BuildRoute() {
  const { id } = useParams();
  return <BuildDetail buildID={id ?? ""} />;
}
