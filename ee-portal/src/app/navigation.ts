import { lazy } from "react";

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
