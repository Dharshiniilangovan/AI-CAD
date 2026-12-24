// The WebGL part of the 3D viewer: renderer, camera, lights, orbit controls. Kept apart from the
// React component so unit tests can replace it (jsdom has no WebGL). Loaded only with the viewer.
import {
  AmbientLight,
  Box3,
  BufferGeometry,
  Color,
  DirectionalLight,
  Mesh,
  MeshStandardMaterial,
  PerspectiveCamera,
  Scene,
  Sphere,
  Vector3,
  WebGLRenderer,
} from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";

export interface ViewerScene {
  /** Back to the initial camera: the whole model in view, seen from the front-right. */
  resetView(): void;
  setWireframe(on: boolean): void;
  /** Stop rendering, free the GPU resources and remove the canvas. */
  dispose(): void;
}

export class WebGLUnavailableError extends Error {
  constructor() {
    super("WebGL is not available");
    this.name = "WebGLUnavailableError";
  }
}

const BACKGROUND = 0xf1f5f9; // slate-100
const MODEL_COLOR = 0x8a9bb3;
const FOV_DEG = 35;
// The CAD model is Z-up; look from the front-right and a little above.
const VIEW_DIRECTION = new Vector3(1, -1.4, 0.7).normalize();

/** Show `geometry` (millimetres, Z up) in a canvas appended to `container`. The caller keeps
 * ownership of the geometry and disposes it. Throws WebGLUnavailableError without WebGL. */
export function createViewerScene(container: HTMLElement, geometry: BufferGeometry): ViewerScene {
  let renderer: WebGLRenderer;
  try {
    // Throws when no WebGL context can be created (WebGL off, unsupported, or blocked).
    renderer = new WebGLRenderer({ antialias: true });
  } catch {
    throw new WebGLUnavailableError();
  }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  renderer.domElement.setAttribute("data-testid", "model-canvas");
  renderer.domElement.className = "block size-full touch-none";
  container.appendChild(renderer.domElement);

  const scene = new Scene();
  scene.background = new Color(BACKGROUND);
  const material = new MeshStandardMaterial({ color: MODEL_COLOR, roughness: 0.55, metalness: 0.1 });
  scene.add(new Mesh(geometry, material));
  scene.add(new AmbientLight(0xffffff, 0.9));

  const camera = new PerspectiveCamera(FOV_DEG, 1, 0.1, 10000);
  camera.up.set(0, 0, 1);
  // A light that moves with the camera keeps the side facing the viewer lit.
  const headlight = new DirectionalLight(0xffffff, 1.6);
  headlight.position.set(1, 1, 2);
  camera.add(headlight);
  scene.add(camera);

  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.screenSpacePanning = true;

  geometry.computeBoundingBox();
  const box = geometry.boundingBox ?? new Box3();
  const sphere = box.getBoundingSphere(new Sphere());
  const radius = Math.max(sphere.radius, 1);

  function resetView(): void {
    const distance = (radius / Math.sin(((FOV_DEG / 2) * Math.PI) / 180)) * 1.05;
    camera.position.copy(sphere.center).addScaledVector(VIEW_DIRECTION, distance);
    camera.near = distance / 100;
    camera.far = distance * 100;
    camera.updateProjectionMatrix();
    controls.target.copy(sphere.center);
    controls.update();
  }

  function resize(): void {
    const width = Math.max(container.clientWidth, 1);
    const height = Math.max(container.clientHeight, 1);
    renderer.setSize(width, height, false);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
  }

  const observer = new ResizeObserver(resize);
  observer.observe(container);
  resize();
  resetView();
  renderer.setAnimationLoop(() => {
    controls.update();
    renderer.render(scene, camera);
  });

  return {
    resetView,
    setWireframe(on) {
      material.wireframe = on;
    },
    dispose() {
      renderer.setAnimationLoop(null);
      observer.disconnect();
      controls.dispose();
      material.dispose();
      renderer.dispose();
      renderer.forceContextLoss();
      renderer.domElement.remove();
    },
  };
}
