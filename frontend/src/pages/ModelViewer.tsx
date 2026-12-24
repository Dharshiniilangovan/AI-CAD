// The 3D view of one design version: the backend's STL mesh (tessellated from the STEP file) in an
// orbitable WebGL canvas. Loaded lazily (see DesignDetailPage), so three.js stays out of the
// main bundle.
import { useEffect, useMemo, useRef, useState } from "react";
import { Box3, type BufferGeometry, Vector3 } from "three";
import { STLLoader } from "three/examples/jsm/loaders/STLLoader.js";
import { useMesh } from "../api/queries";
import { Empty, ErrorBox, Loading } from "../components/ui";
import { createViewerScene, type ViewerScene, WebGLUnavailableError } from "./viewerScene";

const WEBGL_MESSAGE =
  "The 3D view needs WebGL, which this browser does not support or has turned off. Download the STEP file instead.";

interface Parsed {
  geometry: BufferGeometry;
  size: [number, number, number];
  triangles: number;
}

function parseStl(buffer: ArrayBuffer): Parsed {
  const geometry = new STLLoader().parse(buffer);
  geometry.computeBoundingBox();
  const box = geometry.boundingBox ?? new Box3();
  const size = box.getSize(new Vector3());
  const triangles = geometry.getAttribute("position").count / 3;
  if (triangles === 0) throw new Error("the mesh has no triangles");
  return { geometry, size: [size.x, size.y, size.z], triangles };
}

const mm = (v: number) => v.toFixed(2);

export default function ModelViewer({
  designId,
  version,
  hasStep,
}: {
  designId: string;
  version: number;
  hasStep: boolean;
}) {
  const mesh = useMesh(designId, version, hasStep);
  const parsed = useMemo((): Parsed | Error | null => {
    if (mesh.data === undefined) return null;
    try {
      return parseStl(mesh.data);
    } catch (e) {
      return e instanceof Error ? e : new Error(String(e));
    }
  }, [mesh.data]);

  const containerRef = useRef<HTMLDivElement>(null);
  const sceneRef = useRef<ViewerScene | null>(null);
  const [sceneError, setSceneError] = useState<string | null>(null);
  const [wireframe, setWireframe] = useState(false);

  useEffect(() => {
    const container = containerRef.current;
    if (container === null || parsed === null || parsed instanceof Error) return;
    try {
      sceneRef.current = createViewerScene(container, parsed.geometry);
      setSceneError(null);
    } catch (e) {
      setSceneError(e instanceof WebGLUnavailableError ? WEBGL_MESSAGE : `The 3D view could not start: ${String(e)}`);
    }
    return () => {
      sceneRef.current?.dispose();
      sceneRef.current = null;
      parsed.geometry.dispose();
    };
  }, [parsed]);

  if (!hasStep) return <Empty>No STEP file is stored for this version, so there is no 3D model.</Empty>;
  if (mesh.isPending) return <Loading label="Loading 3D model…" />;
  if (mesh.isError) return <ErrorBox error={mesh.error} what="the 3D model" />;
  if (parsed instanceof Error) {
    return <ErrorBox error={new Error(`the mesh could not be read (${parsed.message})`)} what="the 3D model" />;
  }

  const ready = parsed !== null && sceneError === null;
  const size = parsed?.size;
  const buttonClass =
    "rounded-md border border-slate-300 bg-white/90 px-2.5 py-1 text-xs font-medium text-slate-700 shadow-sm hover:bg-white disabled:opacity-50";
  return (
    <div className="space-y-2">
      {sceneError !== null && (
        <p role="alert" className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800">
          {sceneError}
        </p>
      )}
      <div className="relative h-[28rem] overflow-hidden rounded-md border border-slate-200 bg-slate-100">
        <div ref={containerRef} className="size-full" data-testid="model-viewport" />
        {ready && (
          <div className="absolute right-2 top-2 flex gap-2">
            <button type="button" className={buttonClass} onClick={() => sceneRef.current?.resetView()}>
              Reset view
            </button>
            <button
              type="button"
              aria-pressed={wireframe}
              className={buttonClass}
              onClick={() => {
                const next = !wireframe;
                setWireframe(next);
                sceneRef.current?.setWireframe(next);
              }}
            >
              Wireframe
            </button>
          </div>
        )}
      </div>
      {size !== undefined && parsed !== null && (
        <p className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-slate-600">
          <span data-testid="model-size" data-model-size={size.map((v) => v.toFixed(3)).join(",")}>
            Size (x × y × z): <strong className="font-medium text-slate-800">
              {mm(size[0])} × {mm(size[1])} × {mm(size[2])} mm
            </strong>
          </span>
          <span>{parsed.triangles.toLocaleString("en-US")} triangles</span>
          {ready && <span className="text-slate-500">Drag to rotate · scroll to zoom · right-drag to pan</span>}
        </p>
      )}
    </div>
  );
}
