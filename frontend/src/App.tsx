import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { createContext, useContext, type ReactNode } from "react";
import { BrowserRouter, Link, Navigate, NavLink, Outlet, Route, Routes } from "react-router-dom";
import { useBackendUnreachable, type BackendStatusStore } from "./api/queryClient";
import { BackendBanner } from "./components/ui";
import { DesignDetailPage } from "./pages/DesignDetailPage";
import { DesignsPage } from "./pages/DesignsPage";
import { RunDetailPage } from "./pages/RunDetailPage";
import { RunsPage } from "./pages/RunsPage";

/** Opt in to React Router v7 behaviour now (silences its upgrade warnings). */
export const ROUTER_FUTURE = { v7_startTransition: true, v7_relativeSplatPath: true } as const;

const BackendStatusContext = createContext<BackendStatusStore | null>(null);

function useBackendStatusStore(): BackendStatusStore {
  const store = useContext(BackendStatusContext);
  if (store === null) throw new Error("BackendStatusContext is missing");
  return store;
}

function navClass({ isActive }: { isActive: boolean }): string {
  return `rounded-md px-3 py-1.5 text-sm font-medium ${
    isActive ? "bg-slate-900 text-white" : "text-slate-700 hover:bg-slate-100"
  }`;
}

function Layout() {
  const unreachable = useBackendUnreachable(useBackendStatusStore());
  return (
    <div className="min-h-screen bg-slate-50 text-slate-900">
      <header className="border-b border-slate-200 bg-white">
        <nav aria-label="Main" className="mx-auto flex max-w-7xl items-center gap-6 px-6 py-3">
          <Link to="/runs" className="rounded-md text-base font-bold tracking-tight text-slate-900">
            ai-cad <span className="font-normal text-slate-500">· toothbrush CAD</span>
          </Link>
          <div className="flex gap-1">
            <NavLink to="/runs" className={navClass}>
              Runs
            </NavLink>
            <NavLink to="/designs" className={navClass}>
              Designs
            </NavLink>
          </div>
        </nav>
      </header>
      {unreachable && <BackendBanner />}
      <main className="mx-auto max-w-7xl px-6 py-6">
        <Outlet />
      </main>
    </div>
  );
}

function NotFound() {
  return (
    <div className="space-y-2">
      <h1 className="text-xl font-semibold">Page not found</h1>
      <p className="text-sm text-slate-600">
        Go to <Link to="/runs" className="text-sky-700 underline">Runs</Link> or{" "}
        <Link to="/designs" className="text-sky-700 underline">Designs</Link>.
      </p>
    </div>
  );
}

export function AppRoutes() {
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<Navigate to="/runs" replace />} />
        <Route path="runs" element={<RunsPage />} />
        <Route path="runs/:runId" element={<RunDetailPage />} />
        <Route path="designs" element={<DesignsPage />} />
        <Route path="designs/:designId" element={<DesignDetailPage />} />
        <Route path="*" element={<NotFound />} />
      </Route>
    </Routes>
  );
}

/** Providers without a router, so tests can wrap AppRoutes in a MemoryRouter. */
export function AppProviders({
  client,
  store,
  children,
}: {
  client: QueryClient;
  store: BackendStatusStore;
  children: ReactNode;
}) {
  return (
    <QueryClientProvider client={client}>
      <BackendStatusContext.Provider value={store}>{children}</BackendStatusContext.Provider>
    </QueryClientProvider>
  );
}

export default function App({ client, store }: { client: QueryClient; store: BackendStatusStore }) {
  return (
    <AppProviders client={client} store={store}>
      <BrowserRouter future={ROUTER_FUTURE}>
        <AppRoutes />
      </BrowserRouter>
    </AppProviders>
  );
}
