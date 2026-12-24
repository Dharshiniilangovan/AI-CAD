import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { BufferGeometry } from "three";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { createBackendStatusStore, createQueryClient } from "../api/queryClient";
import { FetchMock } from "../test/fetchMock";
import ModelViewer from "./ModelViewer";
import { createViewerScene, type ViewerScene, WebGLUnavailableError } from "./viewerScene";

// The WebGL part is replaced: jsdom has no WebGL. Everything else (fetch, STL parsing, states) is real.
vi.mock("./viewerScene", () => {
  class WebGLUnavailableError extends Error {}
  return { createViewerScene: vi.fn(), WebGLUnavailableError };
});
const createScene = vi.mocked(createViewerScene);

const DESIGN = "535ab40f-4239-409f-8da6-ce78a5bf35b0";
const URL = `/api/v1/designs/${DESIGN}/versions/43/mesh`;

/** A binary STL with one triangle spanning 30.06 x 30.06 x 227.06 mm. */
function stl(): ArrayBuffer {
  const buffer = new ArrayBuffer(84 + 50);
  const view = new DataView(buffer);
  view.setUint32(80, 1, true);
  const values = [0, 0, 1, 0, 0, 0, 30.06, 0, 0, 0, 30.06, 227.06];
  values.forEach((v, i) => view.setFloat32(84 + i * 4, v, true));
  return buffer;
}

function fakeScene(): ViewerScene {
  return { resetView: vi.fn(), setWireframe: vi.fn(), dispose: vi.fn() };
}

function renderViewer(hasStep = true) {
  const store = createBackendStatusStore();
  const client = createQueryClient(store);
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retry: false } });
  return render(
    <QueryClientProvider client={client}>
      <ModelViewer designId={DESIGN} version={43} hasStep={hasStep} />
    </QueryClientProvider>,
  );
}

describe("ModelViewer", () => {
  beforeEach(() => {
    createScene.mockReset();
  });

  it("loads the mesh, shows its size and drives the scene", async () => {
    const scene = fakeScene();
    createScene.mockReturnValue(scene);
    const fetchMock = new FetchMock().get(URL, { raw: stl(), headers: { "Content-Type": "model/stl" } }).install();
    const { unmount } = renderViewer();

    expect((screen.getByRole("status")).textContent).toContain("Loading 3D model…");
    const size = await screen.findByTestId("model-size");
    expect(size.textContent).toContain("Size (x × y × z): 30.06 × 30.06 × 227.06 mm");
    expect(size.getAttribute("data-model-size")).toBe("30.060,30.060,227.060");
    expect(screen.getByText("1 triangles")).toBeTruthy();
    expect(fetchMock.callsTo("GET", URL)).toHaveLength(1);

    await waitFor(() => expect(createScene).toHaveBeenCalled());
    const [container, geometry] = createScene.mock.calls[createScene.mock.calls.length - 1] as [
      HTMLElement,
      BufferGeometry,
    ];
    expect(container).toBe(screen.getByTestId("model-viewport"));
    expect(geometry.getAttribute("position").count).toBe(3);

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Reset view" }));
    expect(scene.resetView).toHaveBeenCalledTimes(1);
    const wireframe = screen.getByRole("button", { name: "Wireframe" });
    expect(wireframe.getAttribute("aria-pressed")).toBe("false");
    await user.click(wireframe);
    expect(scene.setWireframe).toHaveBeenLastCalledWith(true);
    expect(wireframe.getAttribute("aria-pressed")).toBe("true");
    await user.click(wireframe);
    expect(scene.setWireframe).toHaveBeenLastCalledWith(false);

    const disposeGeometry = vi.spyOn(geometry, "dispose");
    unmount();
    expect(scene.dispose).toHaveBeenCalled();
    expect(disposeGeometry).toHaveBeenCalled();
  });

  it("shows the backend's message when the mesh cannot be made", async () => {
    new FetchMock()
      .get(URL, { status: 503, body: { detail: "The CAD service (cad-mcp) is unreachable: ConnectError" } })
      .install();
    renderViewer();
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Could not load the 3D model: The CAD service (cad-mcp) is unreachable: ConnectError",
    );
    expect(createScene).not.toHaveBeenCalled();
  });

  it("explains when WebGL is unavailable, but still reports the size", async () => {
    createScene.mockImplementation(() => {
      throw new WebGLUnavailableError();
    });
    new FetchMock().get(URL, { raw: stl() }).install();
    renderViewer();
    expect((await screen.findByRole("alert")).textContent).toContain(
      "The 3D view needs WebGL, which this browser does not support or has turned off. Download the STEP file instead.",
    );
    expect((screen.getByTestId("model-size")).textContent).toContain("30.06 × 30.06 × 227.06 mm");
    expect(screen.queryByRole("button", { name: "Reset view" })).toBeNull();
  });

  it("reports a mesh it cannot read", async () => {
    new FetchMock().get(URL, { raw: new ArrayBuffer(84) }).install();
    renderViewer();
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load the 3D model: the mesh could not be read");
    expect(createScene).not.toHaveBeenCalled();
  });

  it("is empty without a STEP file and asks for nothing", () => {
    const fetchMock = new FetchMock().install();
    renderViewer(false);
    expect(screen.getByText("No STEP file is stored for this version, so there is no 3D model.")).toBeTruthy();
    expect(fetchMock.calls).toHaveLength(0);
  });
});
