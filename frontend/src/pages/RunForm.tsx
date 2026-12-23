import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { newIdempotencyKey } from "../api/client";
import { useDesigns, useSubmitRun, useVersions } from "../api/queries";
import { shortId } from "../lib/format";

const NO_DESIGN = "";

const FIELD =
  "block w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm shadow-sm disabled:bg-slate-100 disabled:text-slate-400";

export function RunForm() {
  const navigate = useNavigate();
  const designs = useDesigns();
  const submit = useSubmitRun();
  const [prompt, setPrompt] = useState("");
  const [designId, setDesignId] = useState(NO_DESIGN);
  const [version, setVersion] = useState<number | null>(null);

  const design = designs.data?.find((d) => d.id === designId);
  const versions = useVersions(design);

  function chooseDesign(id: string) {
    setDesignId(id);
    setVersion(designs.data?.find((d) => d.id === id)?.latest_version ?? null);
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    const text = prompt.trim();
    if (text === "" || submit.isPending) return;
    submit.mutate(
      {
        prompt: text,
        design_id: design ? design.id : null,
        design_version: design ? version : null,
        idempotency_key: newIdempotencyKey(),
      },
      { onSuccess: (run) => navigate(`/runs/${run.run_id}`) },
    );
  }

  const canSubmit = prompt.trim() !== "" && !submit.isPending && (design === undefined || version !== null);

  return (
    <form onSubmit={onSubmit} className="space-y-4" aria-label="New run">
      <div>
        <label htmlFor="prompt" className="mb-1 block text-sm font-medium text-slate-700">
          What should change?
        </label>
        <textarea
          id="prompt"
          name="prompt"
          rows={3}
          maxLength={4000}
          required
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder="e.g. Make the handle 10 mm longer"
          className={FIELD}
        />
      </div>
      <div className="flex flex-wrap items-end gap-4">
        <div className="min-w-64 flex-1">
          <label htmlFor="base-design" className="mb-1 block text-sm font-medium text-slate-700">
            Base design
          </label>
          <select
            id="base-design"
            value={designId}
            onChange={(e) => chooseDesign(e.target.value)}
            className={FIELD}
            disabled={designs.isPending}
          >
            <option value={NO_DESIGN}>No base design</option>
            {designs.data?.map((d) => (
              <option key={d.id} value={d.id}>
                {d.name} · {shortId(d.id)} · {d.version_count} version{d.version_count === 1 ? "" : "s"}
              </option>
            ))}
          </select>
        </div>
        <div className="w-40">
          <label htmlFor="base-version" className="mb-1 block text-sm font-medium text-slate-700">
            Version
          </label>
          <select
            id="base-version"
            value={version ?? ""}
            onChange={(e) => setVersion(Number(e.target.value))}
            className={FIELD}
            disabled={design === undefined || versions.isPending}
          >
            {design === undefined && <option value="">–</option>}
            {design !== undefined && versions.isPending && version !== null && <option value={version}>v{version}</option>}
            {versions.data?.map((v) => (
              <option key={v.version} value={v.version}>
                v{v.version}
                {v.version === design?.latest_version ? " (latest)" : ""}
              </option>
            ))}
          </select>
        </div>
        <button
          type="submit"
          disabled={!canSubmit}
          className="rounded-md bg-slate-900 px-4 py-2 text-sm font-semibold text-white shadow-sm hover:bg-slate-700 disabled:bg-slate-400"
        >
          {submit.isPending ? "Starting…" : "Start run"}
        </button>
      </div>
      {designs.isError && <p className="text-xs text-red-700">Designs could not be loaded, so only "No base design" is offered.</p>}
      {submit.isError && (
        <p role="alert" className="text-sm text-red-700">
          The run could not be started: {submit.error.message}
        </p>
      )}
    </form>
  );
}
