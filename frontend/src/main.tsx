import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { createBackendStatusStore, createQueryClient } from "./api/queryClient";
import "./styles.css";

const store = createBackendStatusStore();
const client = createQueryClient(store);

ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(
  <React.StrictMode>
    <App client={client} store={store} />
  </React.StrictMode>,
);
