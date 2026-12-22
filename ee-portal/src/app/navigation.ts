import { lazy } from "react";

export const GitHubPage = lazy(() => import("../features/github/Page"));
export const GsaBuildAdvisories = lazy(() => import("../features/gsa/BuildAdvisories"));
export const GsaPage = lazy(() => import("../features/gsa/Page"));
export const deliveryEnabled = import.meta.env.VITE_DELIVERY === "true";
export const DeliveryPage = lazy(() => import("../features/delivery/Page"));

export const modules = [
  {
    id: "tibuild",
    label: "TiBuild",
    path: "/tibuild",
    Page: lazy(() => import("../features/tibuild/Page")),
  },
];
