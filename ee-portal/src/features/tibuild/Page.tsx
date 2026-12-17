import { useParams } from "react-router-dom";
import { BuildDetail } from "./devbuild/BuildDetail";
import { BuildList } from "./devbuild/BuildList";

export default function TiBuildPage() {
  const { id } = useParams();
  if (id && id !== "new") return <BuildDetail buildID={id} />;
  return <BuildList creating={id === "new"} />;
}
