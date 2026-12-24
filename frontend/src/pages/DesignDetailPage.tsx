import { Component, type ReactNode, Suspense, lazy } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { artifactDownloadUrl } from "../api/client";
import { useDesign, useValidate, useValidationRun, useValidations, useVersions } from "../api/queries";
import { validationStatusMeta } from "../api/status";
import type { Json, JsonObject, VersionOut } from "../api/types";
import { Empty, ErrorBox, Facts, Loading, Section } from "../components/ui";
import { formatBytes, formatDateTime, formatValue, shortId } from "../lib/format";
import { ValidationView } from "./ValidationView";

// three.js is only loaded with the viewer, in its own chunk, when a design page is opened.
const ModelViewer = lazy(() => import("./ModelViewer"));

/** A viewer chunk that fails to load (e.g. after a redeploy) must not take the page down. */
class ViewerBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  render() {
    if (this.state.error !== null) return <ErrorBox error={this.state.error} what="the 3D viewer" />;
    return this.props.children;
  }
}

interface ParamRow {
  section: string;
  field: string;
  value: Json;
}

/** Spec sections are objects of fields; nested objects are flattened into dotted field names. */
function flattenSpec(spec: JsonObject): ParamRow[] {
  const rows: ParamRow[] = [];
  const walk = (section: string, prefix: string, value: Json) => {
    if (typeof value === "object" && value !== null && !Array.isArray(value)) {
      for (const [k, v] of Object.entries(value)) walk(section, prefix ? `${prefix}.${k}` : k, v);
    } else {
      rows.push({ section, field: prefix, value });
    }
  };
  for (const [section, value] of Object.entries(spec)) walk(section, "", value);
  return rows;
}

function Parameters({ version }: { version: VersionOut }) {
  const rows = flattenSpec(version.spec);
  if (rows.length === 0) return <Empty>This version has no parameters.</Empty>;
  const sections = [...new Set(rows.map((r) => r.section))];
  return (
    <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
      {sections.map((section) => (
        <table key={section} className="h-fit w-full rounded-md border border-slate-200 text-left text-sm">
          <caption className="px-1 pb-1 text-left text-xs font-semibold uppercase tracking-wide text-slate-600">
            {section}
          </caption>
          <tbody className="divide-y divide-slate-100">
            {rows
              .filter((r) => r.section === section)
              .map((r) => (
                <tr key={r.field || section}>
                  <th scope="row" className="px-3 py-1 font-mono text-xs font-normal text-slate-600">
                    {r.field || section}
                  </th>
                  <td className="px-3 py-1 text-right font-medium">{formatValue(r.value)}</td>
                </tr>
              ))}
          </tbody>
        </table>
      ))}
    </div>
  );
}

function Downloads({ version }: { version: VersionOut }) {
  if (version.artifacts.length === 0) return <Empty>No STEP or IGES file is stored for this version.</Empty>;
  return (
    <ul className="flex flex-wrap gap-3">
      {version.artifacts.map((a) => (
        <li key={a.artifact_id}>
          <a
            href={artifactDownloadUrl(a.artifact_id)}
            download={a.filename}
            className="inline-flex items-center gap-2 rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-sky-800 hover:bg-slate-50"
            data-artifact-kind={a.kind}
          >
            {a.kind.toUpperCase()} · {a.filename}
            <span className="text-xs font-normal text-slate-500">{formatBytes(a.size_bytes)}</span>
          </a>
        </li>
      ))}
    </ul>
  );
}

function Validations({
  designId,
  version,
  selectedId,
  onSelect,
}: {
  designId: string;
  version: number;
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  const list = useValidations(designId, version);
  const validate = useValidate(designId, version);
  const currentId = selectedId ?? list.data?.[0]?.id ?? null;
  const run = useValidationRun(currentId);

  const button = (
    <button
      type="button"
      disabled={validate.isPending}
      onClick={() => validate.mutate(undefined, { onSuccess: (r) => onSelect(r.id) })}
      className="rounded-md bg-slate-900 px-3 py-1.5 text-sm font-semibold text-white hover:bg-slate-700 disabled:bg-slate-400"
    >
      {validate.isPending ? "Validating…" : "Validate"}
    </button>
  );

  return (
    <Section title={`Validation of v${version}`} actions={button}>
      <div className="space-y-4">
        {validate.isError && (
          <p role="alert" className="text-sm text-red-700">
            Validation could not be started: {validate.error.message}
          </p>
        )}
        {list.isPending && <Loading label="Loading validation runs…" />}
        {list.isError && list.data === undefined && <ErrorBox error={list.error} what="validation runs" />}
        {list.data !== undefined && list.data.length === 0 && (
          <Empty>This version has not been validated yet. Press Validate to run the six gates.</Empty>
        )}
        {list.data !== undefined && list.data.length > 1 && (
          <div className="flex items-center gap-2">
            <label htmlFor="validation-run" className="text-sm text-slate-600">
              Validation run
            </label>
            <select
              id="validation-run"
              value={currentId ?? ""}
              onChange={(e) => onSelect(e.target.value)}
              className="rounded-md border border-slate-300 bg-white px-2 py-1 text-sm"
            >
              {list.data.map((v, i) => (
                <option key={v.id} value={v.id}>
                  {formatDateTime(v.created_at)} · {validationStatusMeta(v.overall_status).label}
                  {i === 0 ? " (latest)" : ""}
                </option>
              ))}
            </select>
          </div>
        )}
        {currentId !== null && run.isPending && <Loading label="Loading results…" />}
        {currentId !== null && run.isError && <ErrorBox error={run.error} what="the validation results" />}
        {run.data !== undefined && <ValidationView run={run.data} />}
      </div>
    </Section>
  );
}

export function DesignDetailPage() {
  const { designId = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const design = useDesign(designId);
  const versions = useVersions(design.data);

  if (design.isPending) return <Loading label="Loading design…" />;
  if (design.data === undefined) return <ErrorBox error={design.error} what={`design ${designId}`} />;

  const requested = Number(params.get("version"));
  const selected =
    versions.data?.find((v) => v.version === requested) ?? versions.data?.[0] ?? undefined;

  function selectVersion(v: number) {
    setParams({ version: String(v) });
  }
  function selectValidation(id: string) {
    setParams({ version: String(selected?.version ?? ""), validation: id });
  }

  return (
    <div className="space-y-6">
      <p>
        <Link to="/designs" className="text-sm text-sky-700 underline">
          ← All designs
        </Link>
      </p>
      <header className="flex flex-wrap items-baseline gap-3">
        <h1 className="text-2xl font-semibold tracking-tight">{design.data.name}</h1>
        <span className="font-mono text-xs text-slate-500">{design.data.id}</span>
        <span className="text-sm text-slate-600">
          {design.data.version_count} version{design.data.version_count === 1 ? "" : "s"}
        </span>
      </header>
      <div className="grid gap-6 lg:grid-cols-[14rem_1fr]">
        <nav aria-label="Versions" className="self-start rounded-lg border border-slate-200 bg-white shadow-sm">
          <h2 className="border-b border-slate-100 px-4 py-3 text-sm font-semibold uppercase tracking-wide text-slate-600">
            Versions
          </h2>
          {versions.isPending && (
            <div className="p-4">
              <Loading label="Loading versions…" />
            </div>
          )}
          {versions.isError && versions.data === undefined && (
            <div className="p-4">
              <ErrorBox error={versions.error} what="versions" />
            </div>
          )}
          {versions.data !== undefined && versions.data.length === 0 && (
            <div className="p-4">
              <Empty>No versions.</Empty>
            </div>
          )}
          {versions.data !== undefined && versions.data.length > 0 && (
            <ul className="max-h-[70vh] overflow-y-auto p-2">
              {versions.data.map((v) => {
                const isSelected = v.version === selected?.version;
                return (
                  <li key={v.id}>
                    <button
                      type="button"
                      onClick={() => selectVersion(v.version)}
                      aria-current={isSelected ? "true" : undefined}
                      className={`flex w-full items-baseline justify-between rounded-md px-3 py-1.5 text-left text-sm ${
                        isSelected ? "bg-slate-900 text-white" : "hover:bg-slate-100"
                      }`}
                    >
                      <span className="font-medium">v{v.version}</span>
                      <span className={`text-xs ${isSelected ? "text-slate-300" : "text-slate-500"}`}>
                        {formatDateTime(v.created_at)}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </nav>
        {selected === undefined ? (
          versions.data !== undefined && <Empty>Select a version.</Empty>
        ) : (
          <div className="min-w-0 space-y-6">
            <Section title={`Version ${selected.version}`}>
              <div className="space-y-4">
                <Facts
                  items={[
                    ["Created", formatDateTime(selected.created_at)],
                    ["Created by", selected.created_by ?? "–"],
                    ["Parent version", selected.parent_version === null ? "none" : `v${selected.parent_version}`],
                    ["Spec SHA-256", <span className="font-mono text-xs">{shortId(selected.spec_sha256)}…</span>],
                  ]}
                />
                <div>
                  <h3 className="mb-2 text-sm font-semibold text-slate-700">Downloads</h3>
                  <Downloads version={selected} />
                </div>
              </div>
            </Section>
            <Section title="3D model">
              <ViewerBoundary key={`${designId}-${selected.version}`}>
                <Suspense fallback={<Loading label="Loading the 3D viewer…" />}>
                  <ModelViewer
                    designId={designId}
                    version={selected.version}
                    hasStep={selected.artifacts.some((a) => a.kind === "step")}
                  />
                </Suspense>
              </ViewerBoundary>
            </Section>
            <Section title="Parameters">
              <Parameters version={selected} />
            </Section>
            <Validations
              key={`${designId}-${selected.version}`}
              designId={designId}
              version={selected.version}
              selectedId={params.get("validation")}
              onSelect={selectValidation}
            />
          </div>
        )}
      </div>
    </div>
  );
}
