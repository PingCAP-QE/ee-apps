import { lazy } from "react";

export const modules = [
  {
    id: "tibuild",
    label: "TiBuild",
    path: "/tibuild",
    Page: lazy(() => import("../features/tibuild/Page")),
  },
];
