import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { AppProviders, AppRoutes, ROUTER_FUTURE } from "../App";
import { createBackendStatusStore, createQueryClient } from "../api/queryClient";

/** Render the whole app (shell, banner, routes) at `path`, with a fresh query cache. */
export function renderApp(path: string) {
  const store = createBackendStatusStore();
  const client = createQueryClient(store);
  client.setDefaultOptions({
    ...client.getDefaultOptions(),
    queries: { ...client.getDefaultOptions().queries, retry: false },
  });
  const utils = render(
    <AppProviders client={client} store={store}>
      <MemoryRouter initialEntries={[path]} future={ROUTER_FUTURE}>
        <AppRoutes />
      </MemoryRouter>
    </AppProviders>,
  );
  return { ...utils, client, store };
}
