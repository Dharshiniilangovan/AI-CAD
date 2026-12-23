import { MutationCache, QueryCache, QueryClient } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";
import { ApiError, isUnreachable } from "./client";

/** One shared flag: "the last request could not reach the backend". Any success clears it. */
export interface BackendStatusStore {
  get(): boolean;
  set(unreachable: boolean): void;
  subscribe(listener: () => void): () => void;
}

export function createBackendStatusStore(): BackendStatusStore {
  let unreachable = false;
  const listeners = new Set<() => void>();
  return {
    get: () => unreachable,
    set(next) {
      if (next === unreachable) return;
      unreachable = next;
      listeners.forEach((l) => l());
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

export function useBackendUnreachable(store: BackendStatusStore): boolean {
  return useSyncExternalStore(store.subscribe, store.get, store.get);
}

export function createQueryClient(store: BackendStatusStore): QueryClient {
  const onError = (error: unknown) => {
    if (isUnreachable(error)) store.set(true);
  };
  return new QueryClient({
    queryCache: new QueryCache({ onError, onSuccess: () => store.set(false) }),
    mutationCache: new MutationCache({ onError, onSuccess: () => store.set(false) }),
    defaultOptions: {
      queries: {
        // An unreachable backend is retried once (then the banner shows), a 5xx twice, a 4xx
        // (e.g. an unknown run id) not at all.
        retry: (failureCount, error) => {
          if (isUnreachable(error)) return failureCount < 1;
          if (error instanceof ApiError && error.status !== null && error.status < 500) return false;
          return failureCount < 2;
        },
        retryDelay: 1000,
        refetchOnWindowFocus: true,
      },
      mutations: { retry: false },
    },
  });
}
