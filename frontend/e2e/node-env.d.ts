// The smoke test and playwright.config.ts run in Node and read a few environment variables.
// This avoids adding @types/node for one global.
declare const process: { env: Record<string, string | undefined> };
