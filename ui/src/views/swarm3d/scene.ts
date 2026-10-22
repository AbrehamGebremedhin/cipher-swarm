// The 3D swarm stage. Loaded on demand (its own chunk) so three.js never weighs on the other views.
// Every frame is drawn from (event index, playhead time): static state comes from the RunModel at the index,
// motion from the director's active beats at their progress. Objects are pooled; nothing is allocated per frame
// except a few small arrays.

import * as THREE from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import { CSS2DObject, CSS2DRenderer } from "three/examples/jsm/renderers/CSS2DRenderer.js";
import { reducedMotion, token, workerColors } from "../../engine/colors";
import type { Active } from "../../engine/director";
import { fmtP, h8 } from "../../engine/format";
import type { View } from "../../engine/indexes";
import type { RunSession } from "../../engine/session";
import type { Selection } from "../../selection";
import {
  BEACON, CHAIN_CENTER, CHAIN_VISIBLE, CRADLE_Y, MERKLE_BASE, arc, chainPos, clamp01, ease, lerp3, phase, poolSlots,
  stationPositions, type Vec3,
} from "./layout";
import { researchFor, stage2For } from "./narrate";
import { TapTracker, hitOffsets } from "./pointer";

export function webglAvailable(): boolean {
  try {
    const c = document.createElement("canvas");
    return !!(c.getContext("webgl2") || c.getContext("webgl"));
  } catch {
    return false;
  }
}

export interface SceneHost {
  session: RunSession;
  select: (s: Selection | null) => void;
  onHover?: (text: string | null) => void;
  /** Small screens: labels that would collide are hidden, most important first (see declutter). */
  compact?: boolean;
}

// which floating label wins when two would overlap on a small screen (lower wins)
const LABEL_RANK: [string, number][] = [["big", 0], ["bad", 1], ["ok", 1], ["value", 2], ["station", 3], ["beacon", 4], ["warn", 5], ["chain-head", 9]];
const rankOf = (el: HTMLElement) => {
  for (const [c, r] of LABEL_RANK) if (el.classList.contains(c)) return r;
  return 6;
};

const V = (p: Vec3) => new THREE.Vector3(p.x, p.y, p.z);
const sym = (s?: string) => (s ?? "").replace(/USDT$/, "");
const num = (v: unknown) => (typeof v === "number" ? (Math.abs(v) >= 100 ? v.toFixed(1) : String(+v.toFixed(4))) : String(v ?? ""));

class LabelPool {
  private items: { obj: CSS2DObject; el: HTMLDivElement; text: string; cls: string }[] = [];
  private used = 0;
  /** While true, put() is ignored (real-time mode labels only each worker's newest beat). */
  muted = false;
  constructor(scene: THREE.Scene, size: number) {
    for (let k = 0; k < size; k++) {
      const el = document.createElement("div");
      el.className = "l3d";
      const obj = new CSS2DObject(el);
      obj.visible = false;
      scene.add(obj);
      this.items.push({ obj, el, text: "", cls: "l3d" });
    }
  }
  begin() {
    this.used = 0;
  }
  put(p: Vec3, text: string, cls = "", opacity = 1) {
    if (this.muted) return;
    const it = this.items[this.used++];
    if (!it) return;
    it.obj.position.set(p.x, p.y, p.z);
    it.obj.visible = true;
    if (it.text !== text) {
      it.el.textContent = text;
      it.text = text;
    }
    const c = `l3d ${cls}`;
    if (it.cls !== c) {
      it.el.className = c;
      it.cls = c;
    }
    it.el.style.opacity = String(opacity);
  }
  end() {
    for (let k = this.used; k < this.items.length; k++) this.items[k].obj.visible = false;
  }
  dispose() {
    for (const it of this.items) it.obj.removeFromParent();
  }
}

/** Instanced small cubes / spheres for flying tasks, sparks, shards and orbs. */
class Particles {
  mesh: THREE.InstancedMesh;
  private n = 0;
  private m = new THREE.Matrix4();
  private q = new THREE.Quaternion();
  private s = new THREE.Vector3();
  private c = new THREE.Color();
  constructor(scene: THREE.Scene, geo: THREE.BufferGeometry, mat: THREE.Material, private cap: number) {
    this.mesh = new THREE.InstancedMesh(geo, mat, cap);
    this.mesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    this.mesh.frustumCulled = false;
    this.mesh.count = 0;
    scene.add(this.mesh);
  }
  begin() {
    this.n = 0;
  }
  put(p: Vec3, scale: number, color: string | THREE.Color, spin = 0) {
    if (this.n >= this.cap) return;
    this.q.setFromEuler(new THREE.Euler(spin, spin * 1.3, 0));
    this.s.setScalar(scale);
    this.m.compose(V(p), this.q, this.s);
    this.mesh.setMatrixAt(this.n, this.m);
    this.mesh.setColorAt(this.n, typeof color === "string" ? this.c.set(color) : color);
    this.n++;
  }
  end() {
    this.mesh.count = this.n;
    this.mesh.instanceMatrix.needsUpdate = true;
    if (this.mesh.instanceColor) this.mesh.instanceColor.needsUpdate = true;
  }
}

/** Expanding rings (pulses) as a pool of meshes. */
class Rings {
  private items: THREE.Mesh<THREE.TorusGeometry, THREE.MeshBasicMaterial>[] = [];
  private n = 0;
  constructor(scene: THREE.Scene, size: number) {
    const geo = new THREE.TorusGeometry(1, 0.05, 8, 64);
    for (let k = 0; k < size; k++) {
      const r = new THREE.Mesh(geo, new THREE.MeshBasicMaterial({ transparent: true, depthWrite: false }));
      r.rotation.x = Math.PI / 2;
      r.visible = false;
      scene.add(r);
      this.items.push(r);
    }
  }
  begin() {
    this.n = 0;
  }
  put(p: Vec3, radius: number, color: string, opacity: number, vertical = false) {
    const r = this.items[this.n++];
    if (!r) return;
    r.position.set(p.x, p.y, p.z);
    r.scale.setScalar(Math.max(0.01, radius));
    r.rotation.x = vertical ? 0 : Math.PI / 2;
    r.material.color.set(color);
    r.material.opacity = clamp01(opacity);
    r.visible = true;
  }
  end() {
    for (let k = this.n; k < this.items.length; k++) this.items[k].visible = false;
  }
}

/** Arcs and beams as a pool of lines. */
class Lines {
  private items: THREE.Line<THREE.BufferGeometry, THREE.LineBasicMaterial>[] = [];
  private n = 0;
  static SEG = 28;
  constructor(scene: THREE.Scene, size: number) {
    for (let k = 0; k < size; k++) {
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(new Float32Array((Lines.SEG + 1) * 3), 3));
      const l = new THREE.Line(g, new THREE.LineBasicMaterial({ transparent: true, depthWrite: false }));
      l.frustumCulled = false;
      l.visible = false;
      scene.add(l);
      this.items.push(l);
    }
  }
  begin() {
    this.n = 0;
  }
  /** Arc from a to b, drawn from the start up to fraction `upto` of its length. */
  put(a: Vec3, b: Vec3, color: string, opacity: number, upto = 1, lift = 6) {
    const l = this.items[this.n++];
    if (!l) return;
    const u = clamp01(upto);
    const pos = l.geometry.getAttribute("position") as THREE.BufferAttribute;
    const steps = Math.max(1, Math.round(Lines.SEG * u));
    for (let k = 0; k <= steps; k++) {
      const p = arc(a, b, (k / steps) * u, lift);
      pos.setXYZ(k, p.x, p.y, p.z);
    }
    pos.needsUpdate = true;
    l.geometry.setDrawRange(0, steps + 1);
    l.material.color.set(color);
    l.material.opacity = clamp01(opacity);
    l.visible = true;
  }
  end() {
    for (let k = this.n; k < this.items.length; k++) this.items[k].visible = false;
  }
}

function glowTexture(): THREE.Texture {
  const c = document.createElement("canvas");
  c.width = c.height = 64;
  const g = c.getContext("2d")!;
  const grd = g.createRadialGradient(32, 32, 0, 32, 32, 32);
  grd.addColorStop(0, "rgba(255,255,255,1)");
  grd.addColorStop(0.35, "rgba(255,255,255,0.35)");
  grd.addColorStop(1, "rgba(255,255,255,0)");
  g.fillStyle = grd;
  g.fillRect(0, 0, 64, 64);
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  return t;
}

/** The floor: a soft pool of light under the swarm that fades into the background at the edges. */
function floorTexture(): THREE.Texture {
  const c = document.createElement("canvas");
  c.width = c.height = 256;
  const g = c.getContext("2d")!;
  const grd = g.createRadialGradient(128, 128, 0, 128, 128, 128);
  grd.addColorStop(0, "rgba(28,28,26,1)");
  grd.addColorStop(0.55, "rgba(20,20,19,0.9)");
  grd.addColorStop(1, "rgba(13,13,13,0)");
  g.fillStyle = grd;
  g.fillRect(0, 0, 256, 256);
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  return t;
}

const HOME_DISTANCE = Math.hypot(4, 38, 78);

interface Station {
  group: THREE.Group;
  ring: THREE.Mesh<THREE.TorusGeometry, THREE.MeshBasicMaterial>;
  core: THREE.Mesh<THREE.IcosahedronGeometry, THREE.MeshStandardMaterial>;
  cradle: THREE.Mesh<THREE.BoxGeometry, THREE.MeshStandardMaterial>;
  glow: THREE.Sprite;
  label: CSS2DObject;
  labelEl: HTMLDivElement;
  labelText: string;
  pos: Vec3;
  color: string;
}

export class SceneManager {
  private renderer: THREE.WebGLRenderer;
  private labels2d: CSS2DRenderer;
  private scene = new THREE.Scene();
  private camera: THREE.PerspectiveCamera;
  private controls: OrbitControls;
  private raf = 0;
  private ro: ResizeObserver;
  private disposed = false;
  private still = reducedMotion();

  private pool!: THREE.InstancedMesh;
  private poolTasks = 0;
  private slots: Vec3[] = [];
  private chain!: THREE.InstancedMesh;
  private chainLinks!: THREE.LineSegments;
  private stations: Station[] = [];
  private beacon!: THREE.Group;
  private beaconDiscs: THREE.Mesh[] = [];
  private beaconLabel!: HTMLDivElement;
  private beaconAnchors = -1;
  private flyers!: Particles;
  private orbs!: Particles;
  private rings!: Rings;
  private lines!: Lines;
  private labels!: LabelPool;
  private glowTex = glowTexture();
  private floorMap = floorTexture();
  private userMoved = false;
  private col: Record<string, THREE.Color> = {};
  private wcol: string[] = [];
  private mat4 = new THREE.Matrix4();
  private tmpC = new THREE.Color();
  private ray = new THREE.Raycaster();
  private taps = new TapTracker();
  /** Task each worker's cradle shows (last frame), or -1. */
  private held: number[] = [];
  private hoverAt = 0;
  autoRotate: boolean;
  /** Rolling cost of the scene's own JavaScript per frame, in ms (excludes GPU raster). */
  stats = { jsMs: 0, frames: 0, pixelRatio: 1 };
  private maxRatio = Math.min(2, window.devicePixelRatio || 1);
  private ratio = this.maxRatio;
  private fpsWindow = { t: 0, n: 0 };

  constructor(private el: HTMLElement, private host: SceneHost) {
    this.renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "high-performance" });
    this.renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
    this.stats.pixelRatio = Math.min(2, window.devicePixelRatio || 1);
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.domElement.className = "swarm-gl";
    el.appendChild(this.renderer.domElement);
    this.labels2d = new CSS2DRenderer();
    this.labels2d.domElement.className = "swarm-labels";
    el.appendChild(this.labels2d.domElement);

    this.camera = new THREE.PerspectiveCamera(42, 1, 0.1, 500);
    this.camera.position.set(4, 40, 72);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.target.set(0, 2, -6);
    this.controls.enableDamping = true;
    this.controls.maxPolarAngle = 1.42;
    this.controls.minDistance = 12;
    this.controls.maxDistance = 140;
    this.autoRotate = !this.still;
    this.controls.autoRotate = this.autoRotate;
    this.controls.autoRotateSpeed = 0.35;
    this.controls.addEventListener("start", () => {
      this.controls.autoRotate = false;
      this.userMoved = true;
    });

    for (const k of ["--done", "--pending", "--warning", "--serious", "--critical", "--faint", "--w7", "--accent", "--text-1", "--text-2", "--good"]) this.col[k] = new THREE.Color(token(k));

    this.build();
    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(el);
    this.resize();
    const cv = this.renderer.domElement;
    cv.addEventListener("pointerdown", this.onDown);
    cv.addEventListener("pointerup", this.onUp);
    cv.addEventListener("pointermove", this.onMove);
    cv.addEventListener("pointercancel", this.onCancel);
    this.raf = requestAnimationFrame(this.frame);
  }

  /** Client coordinates of a station, a task's cube or an event's block as last drawn, or null when it is not
   * on screen (hidden, in flight, off the chain or outside the canvas). Used by the end-to-end checks. */
  screenOf(target: { worker?: number; task?: number; event?: number }): { x: number; y: number } | null {
    let p: THREE.Vector3 | undefined;
    if (target.worker !== undefined) p = this.stations[target.worker] ? V({ ...this.stations[target.worker].pos, y: 1.9 }) : undefined;
    const drawn = (mesh: THREE.InstancedMesh, k: number) => {
      if (k < 0 || k >= mesh.count) return undefined;
      mesh.getMatrixAt(k, this.mat4);
      return new THREE.Vector3().setFromMatrixScale(this.mat4).x < 0.01 ? undefined : new THREE.Vector3().setFromMatrixPosition(this.mat4);
    };
    if (target.task !== undefined) p = drawn(this.pool, target.task);
    if (target.event !== undefined) p = drawn(this.chain, this.host.session.clock.index - target.event);
    if (!p) return null;
    const v = p.project(this.camera);
    const r = this.renderer.domElement.getBoundingClientRect();
    const x = r.left + ((v.x + 1) / 2) * r.width;
    const y = r.top + ((1 - v.y) / 2) * r.height;
    return v.z < 1 && x >= r.left && x <= r.right && y >= r.top && y <= r.bottom ? { x, y } : null;
  }

  setAutoRotate(on: boolean) {
    this.autoRotate = on && !this.still;
    this.controls.autoRotate = this.autoRotate;
  }

  resetView() {
    this.userMoved = false;
    this.camera.position.set(4, 40, 72);
    this.controls.target.set(0, 2, -6);
    this.fitDistance();
    this.controls.update();
  }

  /** The home camera frames every station at 16:9; a taller viewport (a phone) pulls it back so none fall off the sides. */
  private fitDistance() {
    const k = Math.min(2.4, Math.max(1, 1.55 / this.camera.aspect));
    const off = this.camera.position.clone().sub(this.controls.target);
    off.setLength(HOME_DISTANCE * k);
    this.camera.position.copy(this.controls.target).add(off);
    const fog = this.scene.fog as THREE.Fog | null;
    if (fog) {
      fog.near = 70 * k;
      fog.far = 170 * k;
    }
  }

  dispose() {
    this.disposed = true;
    cancelAnimationFrame(this.raf);
    this.ro.disconnect();
    this.controls.dispose();
    this.labels.dispose();
    for (const s of this.stations) s.label.removeFromParent();
    this.scene.traverse((o) => {
      const mesh = o as THREE.Mesh;
      mesh.geometry?.dispose?.();
      const mat = mesh.material as THREE.Material | THREE.Material[] | undefined;
      if (Array.isArray(mat)) mat.forEach((x) => x.dispose());
      else mat?.dispose?.();
    });
    this.glowTex.dispose();
    this.floorMap.dispose();
    this.renderer.dispose();
    this.renderer.domElement.remove();
    this.labels2d.domElement.remove();
  }

  // ------------------------------------------------------------------ construction
  private build() {
    const s = this.scene;
    s.background = new THREE.Color(token("--bg"));
    s.fog = new THREE.Fog(token("--bg"), 70, 170);
    s.add(new THREE.HemisphereLight(0xc8d8ff, 0x0b0b0b, 1.0));
    const sun = new THREE.DirectionalLight(0xffffff, 1.8);
    sun.position.set(20, 40, 25);
    s.add(sun);

    const floor = new THREE.Mesh(new THREE.CircleGeometry(60, 96), new THREE.MeshBasicMaterial({ map: this.floorMap, transparent: true, depthWrite: false }));
    floor.rotation.x = -Math.PI / 2;
    s.add(floor);
    const grid = new THREE.PolarGridHelper(52, 12, 5, 96, 0x1d1d1b, 0x1a1a18);
    grid.position.y = 0.01;
    (grid.material as THREE.LineBasicMaterial).transparent = true;
    (grid.material as THREE.LineBasicMaterial).opacity = 0.7;
    s.add(grid);
    const disc = new THREE.Mesh(new THREE.CylinderGeometry(17.5, 17.8, 0.18, 96), new THREE.MeshStandardMaterial({ color: 0x1a1a19, roughness: 0.9 }));
    disc.position.y = 0.09;
    s.add(disc);
    const rim = new THREE.Mesh(new THREE.TorusGeometry(17.7, 0.05, 8, 160), new THREE.MeshBasicMaterial({ color: token("--accent"), transparent: true, opacity: 0.22 }));
    rim.rotation.x = Math.PI / 2;
    rim.position.y = 0.2;
    s.add(rim);

    // the chain tower: a faint spine the helix winds around
    const spine = new THREE.Mesh(new THREE.CylinderGeometry(0.12, 0.12, 22, 8), new THREE.MeshBasicMaterial({ color: token("--w7"), transparent: true, opacity: 0.25 }));
    spine.position.set(CHAIN_CENTER.x, 11, CHAIN_CENTER.z);
    s.add(spine);
    this.chain = new THREE.InstancedMesh(new THREE.BoxGeometry(1.15, 0.62, 0.62), new THREE.MeshStandardMaterial({ roughness: 0.5, metalness: 0.1 }), CHAIN_VISIBLE);
    this.chain.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    this.chain.count = 0;
    this.chain.frustumCulled = false;
    this.chain.userData.kind = "chain";
    s.add(this.chain);
    const lg = new THREE.BufferGeometry();
    lg.setAttribute("position", new THREE.BufferAttribute(new Float32Array(CHAIN_VISIBLE * 6), 3));
    this.chainLinks = new THREE.LineSegments(lg, new THREE.LineBasicMaterial({ color: token("--w7"), transparent: true, opacity: 0.45 }));
    this.chainLinks.frustumCulled = false;
    s.add(this.chainLinks);

    // Hedera beacon
    this.beacon = new THREE.Group();
    this.beacon.position.set(BEACON.x, BEACON.y, BEACON.z);
    const gem = new THREE.Mesh(new THREE.OctahedronGeometry(1.6), new THREE.MeshStandardMaterial({ color: token("--w7"), emissive: token("--w7"), emissiveIntensity: 0.6, roughness: 0.3 }));
    this.beacon.add(gem);
    const halo = new THREE.Sprite(new THREE.SpriteMaterial({ map: this.glowTex, color: token("--w7"), transparent: true, opacity: 0.55, depthWrite: false, blending: THREE.AdditiveBlending }));
    halo.scale.setScalar(9);
    this.beacon.add(halo);
    const orbit = new THREE.Mesh(new THREE.TorusGeometry(3.4, 0.04, 8, 96), new THREE.MeshBasicMaterial({ color: token("--w7"), transparent: true, opacity: 0.5 }));
    orbit.rotation.x = Math.PI / 2;
    this.beacon.add(orbit);
    s.add(this.beacon);
    const bl = document.createElement("div");
    bl.className = "l3d beacon";
    this.beaconLabel = bl;
    this.updateBeaconLabel();
    const blo = new CSS2DObject(bl);
    blo.position.set(0, 3.2, 0);
    this.beacon.add(blo);

    this.flyers = new Particles(s, new THREE.BoxGeometry(1, 1, 1), new THREE.MeshStandardMaterial({ roughness: 0.35, emissive: 0x222222 }), 160);
    this.orbs = new Particles(s, new THREE.SphereGeometry(1, 16, 12), new THREE.MeshStandardMaterial({ roughness: 0.3, emissive: 0x333333 }), 96);
    this.rings = new Rings(s, 28);
    this.lines = new Lines(s, 40);
    this.labels = new LabelPool(s, 44);
    this.syncWorkers();
    this.syncPool();
  }

  /** The beacon names the network and topic once the run has anchored (a live run may not have yet). */
  private updateBeaconLabel() {
    const anchors = this.host.session.model.anchors;
    if (anchors.length === this.beaconAnchors) return;
    this.beaconAnchors = anchors.length;
    const net = anchors.find((a) => a.mirror_url) ? "Hedera" : "Ledger";
    this.beaconLabel.textContent = `${net} · ${anchors[0] ? `topic ${anchors[0].topic_id}` : "no anchor yet"}`;
    this.beaconLabel.title = anchors.find((a) => a.mirror_url) ? "Hedera Consensus Service" : "Local ledger that mimics the Hedera Consensus Service";
  }

  /** Pool and stations follow the model as a live run adds tasks and workers. */
  private syncPool() {
    const m = this.host.session.model;
    if (m.tasks.length === this.poolTasks) return;
    this.slots = poolSlots(m.tasks);
    if (this.pool) {
      this.pool.removeFromParent();
      this.pool.dispose();
    }
    this.pool = new THREE.InstancedMesh(new THREE.BoxGeometry(0.46, 0.46, 0.46), new THREE.MeshStandardMaterial({ roughness: 0.6, metalness: 0 }), Math.max(1, m.tasks.length));
    this.pool.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    this.pool.frustumCulled = false;
    this.pool.userData.kind = "pool";
    this.scene.add(this.pool);
    this.poolTasks = m.tasks.length;
  }

  private syncWorkers() {
    const m = this.host.session.model;
    if (m.workers.length === this.stations.length) return;
    this.wcol = workerColors(m.workers);
    const pos = stationPositions(m.workers);
    for (let w = this.stations.length; w < m.workers.length; w++) {
      const g = new THREE.Group();
      const p = pos[w];
      g.position.set(p.x, 0, p.z);
      const color = this.wcol[w];
      const plat = new THREE.Mesh(new THREE.CylinderGeometry(2.5, 2.8, 0.5, 48), new THREE.MeshStandardMaterial({ color: 0x1e1e1c, roughness: 0.8 }));
      plat.position.y = 0.25;
      plat.userData = { kind: "station", w };
      g.add(plat);
      const ring = new THREE.Mesh(new THREE.TorusGeometry(2.55, 0.08, 8, 64), new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.9 }));
      ring.rotation.x = Math.PI / 2;
      ring.position.y = 0.52;
      g.add(ring);
      const core = new THREE.Mesh(new THREE.IcosahedronGeometry(0.75, 1), new THREE.MeshStandardMaterial({ color, emissive: color, emissiveIntensity: 0.35, roughness: 0.35, flatShading: true }));
      core.position.y = 1.9;
      core.userData = { kind: "station", w };
      g.add(core);
      const glow = new THREE.Sprite(new THREE.SpriteMaterial({ map: this.glowTex, color, transparent: true, opacity: 0.25, depthWrite: false, blending: THREE.AdditiveBlending }));
      glow.position.y = 1.9;
      glow.scale.setScalar(4);
      g.add(glow);
      const cradle = new THREE.Mesh(new THREE.BoxGeometry(0.9, 0.9, 0.9), new THREE.MeshStandardMaterial({ color, emissive: color, emissiveIntensity: 0.25, roughness: 0.4 }));
      cradle.position.y = CRADLE_Y;
      cradle.visible = false;
      cradle.userData = { kind: "cradle", w };
      g.add(cradle);
      const el = document.createElement("div");
      el.className = "l3d station";
      el.style.setProperty("--c", color);
      const name = document.createElement("span");
      name.className = "st-name";
      name.textContent = m.workers[w];
      const task = document.createElement("span");
      task.className = "st-task";
      el.append(name, task);
      const label = new CSS2DObject(el);
      label.position.set(0, 0, 3.6); // just in front of the platform, toward the camera
      g.add(label);
      this.scene.add(g);
      this.stations.push({ group: g, ring, core, cradle, glow, label, labelEl: el, labelText: "", pos: { x: p.x, y: 0, z: p.z }, color });
    }
    // a worker that joins later (w1 after w2 in a live run) shifts everyone's rank, and colors and arc slots follow rank
    this.stations.forEach((st, w) => {
      const p = pos[w];
      st.group.position.set(p.x, 0, p.z);
      st.pos = { x: p.x, y: 0, z: p.z };
      const color = this.wcol[w];
      if (st.color === color) return;
      st.color = color;
      st.ring.material.color.set(color);
      st.core.material.color.set(color);
      st.core.material.emissive.set(color);
      st.cradle.material.color.set(color);
      st.cradle.material.emissive.set(color);
      (st.glow.material as THREE.SpriteMaterial).color.set(color);
      st.labelEl.style.setProperty("--c", color);
    });
  }

  private resize() {
    const w = this.el.clientWidth;
    const h = this.el.clientHeight;
    if (!w || !h) return;
    this.renderer.setSize(w, h);
    this.labels2d.setSize(w, h);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
    if (!this.userMoved) this.fitDistance();
  }

  // ------------------------------------------------------------------ picking
  /** What is under a point. `coarse` (touch, pen) also tries rings around it, nearest first, so a fingertip
   * that lands next to a small cube still gets it. */
  private pick(clientX: number, clientY: number, coarse = false): Selection | null {
    // An InstancedMesh caches its bounding sphere the first time it is drawn (the renderer's depth sort computes
    // it) or raycast, and setMatrixAt never invalidates it; the raycast rejects any ray that misses that sphere.
    // The pool and the chain change every frame, and a replay draws its first frame at event 0 (no task planned,
    // one block), so without this every cube and every block but the first stayed unclickable for good.
    this.pool.computeBoundingSphere();
    this.chain.computeBoundingSphere();
    const targets: THREE.Object3D[] = [this.pool, this.chain];
    for (const st of this.stations)
      for (const c of st.group.children) if (c.userData.kind === "station" || (c.userData.kind === "cradle" && c.visible)) targets.push(c);
    const r = this.renderer.domElement.getBoundingClientRect();
    const m = this.host.session.model;
    const i = this.host.session.clock.index;
    for (const [dx, dy] of hitOffsets(coarse)) {
      const v = new THREE.Vector2(((clientX + dx - r.left) / r.width) * 2 - 1, -((clientY + dy - r.top) / r.height) * 2 + 1);
      this.ray.setFromCamera(v, this.camera);
      for (const hit of this.ray.intersectObjects(targets, false)) {
        if (hit.object === this.pool && hit.instanceId !== undefined && hit.instanceId < m.tasks.length) return { type: "task", ti: hit.instanceId };
        if (hit.object === this.chain && hit.instanceId !== undefined) {
          const e = i - hit.instanceId;
          if (e >= 0 && e < m.length) return { type: "event", i: e };
        }
        if (hit.object.userData.kind === "station") return { type: "worker", w: hit.object.userData.w };
        if (hit.object.userData.kind === "cradle" && (this.held[hit.object.userData.w] ?? -1) >= 0) return { type: "task", ti: this.held[hit.object.userData.w] };
      }
    }
    return null;
  }

  private onDown = (e: PointerEvent) => {
    this.taps.down(e.pointerId, e.clientX, e.clientY);
  };

  private onUp = (e: PointerEvent) => {
    if (!this.taps.up(e.pointerId, e.clientX, e.clientY)) return;
    const s = this.pick(e.clientX, e.clientY, e.pointerType !== "mouse");
    if (s) this.host.select(s);
  };

  private onCancel = (e: PointerEvent) => {
    this.taps.cancel(e.pointerId);
  };

  private onMove = (e: PointerEvent) => {
    const now = performance.now();
    if (now - this.hoverAt < 60 || this.taps.pressed || e.pointerType !== "mouse") return;
    this.hoverAt = now;
    const s = this.pick(e.clientX, e.clientY);
    this.renderer.domElement.style.cursor = s ? "pointer" : "grab";
    const m = this.host.session.model;
    if (!this.host.onHover) return;
    if (!s) this.host.onHover(null);
    else if (s.type === "task") this.host.onHover(`${m.tasks[s.ti].idem_key} · ${m.viewAt(s.ti, this.host.session.clock.index)?.view ?? "not planned"}`);
    else if (s.type === "event") this.host.onHover(`event #${m.seq[s.i]} · ${m.kindName(s.i)} · ${h8(m.h[s.i])}`);
    else if (s.type === "worker") this.host.onHover(`worker ${m.workers[s.w]}`);
  };

  // ------------------------------------------------------------------ frame
  private stateColor(v: View, w: number): THREE.Color {
    switch (v) {
      case "pending":
        return this.col["--pending"];
      case "claimed":
        return this.tmpC.set(this.wcol[w] ?? token("--accent"));
      case "retry":
        return this.col["--warning"];
      case "done":
        return this.col["--done"];
      case "dead":
        return this.col["--critical"];
      case "skipped":
        return this.col["--faint"];
      default:
        return this.col["--faint"];
    }
  }

  private frame = (now: number) => {
    if (this.disposed) return;
    this.raf = requestAnimationFrame(this.frame);
    if (document.hidden) return;
    const t0 = performance.now();
    const s = this.host.session;
    const m = s.model;
    const d = s.director;
    this.syncWorkers();
    this.syncPool();
    this.updateBeaconLabel();
    const i = s.clock.index;
    const T = s.clock.t;
    const actives: Active[] = i < 0 ? [] : s.timebaseMode === "story" ? d.activeStory(T) : d.activeReal(T, s.clock.rate());

    this.flyers.begin();
    this.orbs.begin();
    this.rings.begin();
    this.lines.begin();
    this.labels.begin();

    // effects first: they decide which tasks are in flight (hidden from the pool and the cradles)
    const hidePool = new Set<number>();
    const hideCradle = new Set<number>(); // worker index
    const busyCore = new Map<number, number>(); // worker -> core energy 0..1
    const motion = !this.still;
    // in real time many beats overlap on one worker: only its newest one is labelled
    const newest = new Map<number, number>();
    if (s.timebaseMode === "real") for (const a of actives) newest.set(a.worker, a.i);
    for (const a of actives) {
      this.labels.muted = s.timebaseMode === "real" && newest.get(a.worker) !== a.i;
      this.effect(a, i, hidePool, hideCradle, busyCore, motion, now);
    }
    this.labels.muted = false;

    // pool: every task at its slot, colored by state at the playhead
    const scale = new THREE.Vector3();
    const q = new THREE.Quaternion();
    const pos = new THREE.Vector3();
    const views = m.tasks.length;
    for (let ti = 0; ti < views; ti++) {
      const tr = m.viewAt(ti, i);
      const sl = this.slots[ti];
      if (!tr || hidePool.has(ti) || !sl) {
        scale.setScalar(0);
        pos.set(0, -10, 0);
      } else {
        const v = tr.view;
        const k = v === "claimed" ? 0.55 : v === "skipped" ? 0.5 : v === "pending" ? 0.8 : 1;
        scale.setScalar(k);
        pos.set(sl.x, v === "done" ? 0.36 : v === "dead" ? 0.12 : 0.3, sl.z);
        this.pool.setColorAt(ti, v === "claimed" ? this.tmpC.set(this.wcol[tr.worker] ?? token("--accent")).multiplyScalar(0.55) : this.stateColor(v, tr.worker));
      }
      this.mat4.compose(pos, q, scale);
      this.pool.setMatrixAt(ti, this.mat4);
    }
    this.pool.instanceMatrix.needsUpdate = true;
    if (this.pool.instanceColor) this.pool.instanceColor.needsUpdate = true;

    // stations: what each worker holds at the playhead, or is still being shown working on
    const holding = this.holding(i);
    for (const a of actives) if (a.worker >= 0 && a.task >= 0 && holding[a.worker] < 0) holding[a.worker] = a.task;
    this.held = holding;
    const tokens = new Map<number, number>();
    for (let w = 0; w < this.stations.length; w++) {
      const st = this.stations[w];
      const ti = holding[w];
      st.cradle.visible = ti >= 0 && !hideCradle.has(w);
      if (st.cradle.visible && motion) st.cradle.rotation.y = now / 900 + w;
      const e = busyCore.get(w) ?? (ti >= 0 ? 0.25 : 0);
      st.core.material.emissiveIntensity = 0.25 + 1.4 * e;
      st.core.scale.setScalar(1 + 0.25 * e);
      if (motion) st.core.rotation.y = now / 1400 + w;
      (st.glow.material as THREE.SpriteMaterial).opacity = 0.18 + 0.5 * e;
      tokens.set(w, 0);
      const t = ti >= 0 ? m.tasks[ti] : null;
      const text = t ? `${t.role} · ${[sym(t.symbol ?? t.cell?.split(":")[0]), t.topic ?? t.qtype ?? t.method ?? ""].filter(Boolean).join(" ")}` : "";
      if (text !== st.labelText) {
        (st.labelEl.lastChild as HTMLElement).textContent = text;
        st.labelText = text;
      }
    }

    this.drawChain(i, actives, now);
    this.flyers.end();
    this.orbs.end();
    this.rings.end();
    this.lines.end();
    this.labels.end();
    this.controls.update();
    this.stats.jsMs = this.stats.jsMs * 0.9 + (performance.now() - t0) * 0.1;
    this.stats.frames++;
    this.adaptResolution(now);
    this.renderer.render(this.scene, this.camera);
    this.labels2d.render(this.scene, this.camera);
    if (this.host.compact) this.declutter();
  };

  /** Hide every label that would overlap a more important one, so a phone never shows text on text. */
  private declutter() {
    const shown: { el: HTMLElement; rank: number }[] = [];
    for (const el of this.labels2d.domElement.children as HTMLCollectionOf<HTMLElement>) {
      el.style.visibility = "";
      if (el.style.display === "none" || Number(el.style.opacity || 1) < 0.05) continue;
      shown.push({ el, rank: rankOf(el) });
    }
    shown.sort((a, b) => a.rank - b.rank);
    const kept: DOMRect[] = [];
    const pad = 2;
    for (const { el } of shown) {
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      const hit = kept.some((k) => r.left < k.right + pad && k.left < r.right + pad && r.top < k.bottom + pad && k.top < r.bottom + pad);
      if (hit) el.style.visibility = "hidden";
      else kept.push(r);
    }
  }

  /** Fill rate is the cost that varies by machine: drop the pixel ratio while frames are slow (down to 0.6),
   * raise it back toward the screen's own when there is headroom. Checked every two seconds. */
  private adaptResolution(now: number) {
    const w = this.fpsWindow;
    if (!w.t) w.t = now;
    w.n++;
    if (now - w.t < 2000) return;
    const fps = (w.n * 1000) / (now - w.t);
    w.t = now;
    w.n = 0;
    let next = this.ratio;
    if (fps < 30 && this.ratio > 0.6) next = Math.max(0.6, this.ratio * 0.8);
    else if (fps > 55 && this.ratio < this.maxRatio) next = Math.min(this.maxRatio, this.ratio * 1.15);
    if (Math.abs(next - this.ratio) > 0.01) {
      this.ratio = next;
      this.stats.pixelRatio = next;
      this.renderer.setPixelRatio(next);
      this.renderer.setSize(this.el.clientWidth, this.el.clientHeight);
    }
  }

  /** Task each worker holds at event i (its open attempt), or -1. */
  private holding(i: number): number[] {
    const m = this.host.session.model;
    return m.workers.map((_, w) => {
      const segs = m.workerSegments[w];
      let lo = 0;
      let hi = segs.length - 1;
      let k = -1;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        if (m.segments[segs[mid]].start <= i) {
          k = mid;
          lo = mid + 1;
        } else hi = mid - 1;
      }
      if (k < 0) return -1;
      const sg = m.segments[segs[k]];
      return sg.end < 0 || sg.end > i ? sg.task : -1;
    });
  }

  private drawChain(i: number, actives: Active[], now: number) {
    const m = this.host.session.model;
    const n = Math.min(CHAIN_VISIBLE, i + 1);
    const anchors = m.anchorsAt(i);
    const covered = (e: number) => anchors.some((a) => a.from_seq < m.seq[e] && m.seq[e] <= a.to_seq);
    // the newest block slides in during its beat
    const head = actives.find((a) => a.i === i);
    const slide = head && !this.still ? ease(phase(head.p, 0, 0.35)) : 1;
    const q = new THREE.Quaternion();
    const sc = new THREE.Vector3(1, 1, 1);
    const lp = this.chainLinks.geometry.getAttribute("position") as THREE.BufferAttribute;
    for (let j = 0; j < n; j++) {
      const e = i - j;
      let p = chainPos(j);
      if (j === 0 && slide < 1) p = lerp3({ x: p.x, y: p.y - 3, z: p.z + 3 }, p, slide);
      const fresh = j === 0;
      q.setFromAxisAngle(new THREE.Vector3(0, 1, 0), -j * 0.33);
      sc.setScalar(fresh ? 1.25 : 1 - Math.min(0.35, j / 400));
      this.mat4.compose(V(p), q, sc);
      this.chain.setMatrixAt(j, this.mat4);
      const c = covered(e) ? this.tmpC.set(token("--w7")) : this.tmpC.set(fresh ? token("--text-1") : "#b2b1ab");
      if (fresh) c.lerp(this.col["--good"], 0.25 + 0.25 * Math.sin(now / 200));
      this.chain.setColorAt(j, c.multiplyScalar(j > 60 ? 0.6 : 1));
      if (j > 0) {
        const a = chainPos(j - 1);
        lp.setXYZ((j - 1) * 2, a.x, a.y, a.z);
        lp.setXYZ((j - 1) * 2 + 1, p.x, p.y, p.z);
      }
    }
    this.chain.count = n;
    this.chain.instanceMatrix.needsUpdate = true;
    if (this.chain.instanceColor) this.chain.instanceColor.needsUpdate = true;
    lp.needsUpdate = true;
    this.chainLinks.geometry.setDrawRange(0, Math.max(0, n - 1) * 2);
    if (i >= 0) {
      const hp = chainPos(0);
      this.labels.put({ x: hp.x, y: hp.y - 1.3, z: hp.z }, `#${m.seq[i]} · ${m.kindName(i).replace("_", " ")}`, "chain-head");
    }
    // one disc per committed anchor orbits the beacon
    while (this.beaconDiscs.length < anchors.length) {
      const disc = new THREE.Mesh(new THREE.TorusGeometry(0.55, 0.12, 8, 32), new THREE.MeshStandardMaterial({ color: token("--w7"), emissive: token("--w7"), emissiveIntensity: 0.8 }));
      this.beacon.add(disc);
      this.beaconDiscs.push(disc);
    }
    this.beaconDiscs.forEach((disc, k) => {
      disc.visible = k < anchors.length;
      const a = (this.still ? 0 : now / 2200) + (k * Math.PI * 2) / Math.max(1, anchors.length);
      disc.position.set(3.4 * Math.cos(a), 0, 3.4 * Math.sin(a));
      disc.rotation.y = a;
    });
    this.beacon.rotation.y = this.still ? 0 : now / 5000;
  }

  // ------------------------------------------------------------------ effects
  private stationTop(w: number, dy = CRADLE_Y): Vec3 {
    const p = this.stations[w]?.pos ?? { x: 0, y: 0, z: 0 };
    return { x: p.x, y: dy, z: p.z };
  }

  private effect(a: Active, i: number, hidePool: Set<number>, hideCradle: Set<number>, busy: Map<number, number>, motion: boolean, now: number) {
    const m = this.host.session.model;
    const w = a.worker;
    const ti = a.task;
    const p = a.p;
    const slot = ti >= 0 ? this.slots[ti] : undefined;
    const cradle = w >= 0 ? this.stationTop(w) : undefined;
    const above = w >= 0 ? this.stationTop(w, 7.4) : { x: 0, y: 6, z: 0 };
    const color = w >= 0 ? this.wcol[w] : token("--accent");
    const dg = ti >= 0 ? m.digestOf(ti) : undefined;
    const t = ti >= 0 ? m.tasks[ti] : undefined;
    const tag = a.bundled > 1 ? ` (+${a.bundled - 1})` : "";
    const cell = t ? [sym(t.symbol ?? t.cell?.split(":")[0]), t.topic ?? t.qtype ?? t.method ?? ""].filter(Boolean).join(" ") : "";
    const fade = 1 - phase(p, 0.82, 1);

    // every event becomes a block: a spark flies from where it happened to the head of the chain
    if (motion && a.kind !== "member" && p < 0.4) {
      const from = cradle ?? slot ?? { x: 0, y: 1, z: 0 };
      this.flyers.put(arc(from, chainPos(0), ease(p / 0.4), 9), 0.22, "#ffffff");
    }

    const returnFlight = (start: number, col: string | THREE.Color) => {
      // the task leaves the cradle and lands back in the pool, finished
      if (ti < 0 || !slot || !cradle) return;
      hideCradle.add(w);
      if (p < start) {
        this.flyers.put(cradle, 0.9, color, motion ? now / 600 : 0);
        hidePool.add(ti);
      } else if (motion && p < 0.98) {
        this.flyers.put(arc(cradle, slot, ease(phase(p, start, 0.98)), 7), 0.9 - 0.5 * phase(p, start, 0.98), col);
        hidePool.add(ti);
      }
    };

    switch (a.kind) {
      case "run":
        this.rings.put({ x: 0, y: 0.4, z: 0 }, 4 + 16 * ease(p), token("--accent"), 1 - p);
        this.labels.put({ x: 0, y: 5, z: 0 }, `Run ${m.runId} created`, "big", fade);
        break;
      case "submit": {
        let n = 1;
        const d = this.host.session.director;
        while (a.i + n < d.length && d.kind[a.i + n] === "member" && d.head[a.i + n] === a.i) n++;
        this.labels.put({ x: 0, y: 6, z: 0 }, `+${n} task${n > 1 ? "s" : ""} planned`, "big", fade);
        if (motion) {
          // cubes rain into their slots
          const lim = Math.min(n, 90);
          for (let k = 0; k < lim; k++) {
            const tk = m.task[a.i + Math.floor((k * n) / lim)];
            const sl = tk >= 0 ? this.slots[tk] : undefined;
            if (!sl) continue;
            const pp = clamp01(p * 1.6 - (k / lim) * 0.6);
            if (pp >= 1) continue;
            hidePool.add(tk);
            this.flyers.put({ x: sl.x, y: 0.3 + 12 * (1 - ease(pp)), z: sl.z }, 0.34, this.col["--pending"]);
          }
          if (n > lim) for (let k = 0; k < n; k++) if (p < 0.98) hidePool.add(m.task[a.i + k]);
        }
        break;
      }
      case "claim":
        if (!slot || !cradle) break;
        hideCradle.add(w);
        hidePool.add(ti);
        busy.set(w, Math.max(busy.get(w) ?? 0, 0.5));
        this.flyers.put(motion ? arc(slot, cradle, ease(p), 7) : cradle, 0.34 + 0.56 * ease(p), color, motion ? p * 6 : 0);
        if (p > 0.8) this.rings.put({ ...cradle, y: 0.6 }, 2.6 + 1.5 * phase(p, 0.8, 1), color, 1 - phase(p, 0.8, 1));
        this.labels.put(above, `claims ${t?.role ?? "task"} · ${cell}${tag}`, "act", fade);
        break;
      case "think": {
        busy.set(w, Math.max(busy.get(w) ?? 0, 0.6 + 0.4 * Math.sin(p * Math.PI)));
        const r = m.parsed(a.i).response as { tokens?: number; tool_calls?: { name: string }[] } | undefined;
        const core = this.stationTop(w, 1.9);
        for (let k = 0; k < 3; k++) {
          const q = (p + k / 3) % 1;
          this.rings.put(core, 0.9 + 2.2 * q, color, (1 - q) * 0.8, true);
        }
        const tools = r?.tool_calls?.map((x) => x.name) ?? [];
        this.labels.put(above, `model · ${Math.round((r?.tokens ?? 0) * clamp01(p * 1.3))} tok${tools.length ? ` → ${tools.join(", ")}` : ""}${tag}`, "think", fade);
        break;
      }
      case "tool": {
        if (!cradle) break;
        const x = m.parsed(a.i) as { name?: string; args?: Record<string, unknown>; source_id?: string | null };
        const ang = (motion ? p * Math.PI * 3 : 0) + w;
        const orb = { x: cradle.x + 1.6 * Math.cos(ang), y: cradle.y + 0.4 * Math.sin(ang * 2), z: cradle.z + 1.6 * Math.sin(ang) };
        this.orbs.put(orb, 0.28, this.col["--text-2"]);
        this.lines.put(orb, cradle, token("--text-2"), 0.6, 1, 0.2);
        const ok = x.source_id ? `✓ ${x.source_id.split("@")[0]}` : "✗ tool error";
        this.labels.put(above, `${x.name}(${Object.values(x.args ?? {}).join(", ")})${p > 0.6 ? `  ${ok}` : ""}${tag}`, "tool", fade);
        break;
      }
      case "compute": {
        busy.set(w, Math.max(busy.get(w) ?? 0, 0.8 * (1 - p)));
        const f = dg?.f ?? [];
        const lines = t?.role === "allocate" ? [`${dg?.method}: ${fmtP(dg?.deployed ?? 0, 0)} deployed, ${dg?.n} positions`] : f.slice(0, 2).map((x) => `${x[0]} = ${num(x[1])} → ${x[2]}`);
        lines.forEach((txt, k) => this.labels.put({ ...above, y: above.y + k * 0.9 - phase(p, 0, 0.2) * 0.5 }, txt, "value", fade * Math.min(1, 0.2 + phase(p, 0, 0.15))));
        returnFlight(0.62, this.col["--done"]);
        break;
      }
      case "verify":
      case "refute": {
        if (!cradle) break;
        const rt = ti >= 0 ? researchFor(m, ti) : -1;
        const rf = rt >= 0 ? m.digestOf(rt)?.f?.[0] : undefined;
        const metric = rf?.[0] ?? Object.keys(dg?.metrics ?? {})[0] ?? "";
        const claimed = rf ? `researcher ${num(rf[1])} → ${rf[2]}` : "researcher's claim";
        const truth = a.kind === "verify" ? `recomputed ${num(dg?.metrics?.[metric])} → ${dg?.label}` : "recomputed from the snapshot";
        const meet = ease(phase(p, 0, 0.5));
        // the two values slide together; CSS keeps them a line apart on screen at any zoom
        const L = { x: cradle.x - 3.2 * (1 - meet), y: above.y - 0.4, z: cradle.z };
        const R = { x: cradle.x + 3.2 * (1 - meet), y: above.y - 0.4, z: cradle.z };
        if (p < 0.55) {
          this.labels.put(L, claimed, "chip up", 1);
          this.labels.put(R, truth, "chip truth down", 1);
        }
        this.labels.put({ ...above, y: above.y - 0.4 }, `verifier · ${cell}${metric ? ` · ${metric}` : ""}${tag}`, "act up2", fade);
        if (a.kind === "verify") {
          if (p >= 0.5) {
            this.labels.put({ ...above, y: above.y - 0.4 }, `✓ ${metric} matches`, "ok", fade);
            this.rings.put({ ...cradle, y: CRADLE_Y }, 1 + 2.5 * phase(p, 0.5, 0.9), token("--good"), 1 - phase(p, 0.5, 0.9), true);
          }
          returnFlight(0.68, this.col["--done"]);
        } else {
          const why = dg?.refuted?.[0]?.[1]?.join(", ").replace(/_/g, " ") ?? (dg?.missing?.length ? `missing ${dg.missing.join(", ")}` : "refuted");
          if (p >= 0.45) {
            this.labels.put({ ...above, y: above.y - 0.4 }, `✗ ${why}`, "bad", fade);
            this.rings.put({ ...cradle, y: CRADLE_Y }, 1 + 3 * phase(p, 0.45, 0.85), token("--critical"), 1 - phase(p, 0.45, 0.85), true);
            if (motion)
              for (let k = 0; k < 8; k++) {
                const ang = (k / 8) * Math.PI * 2;
                const r = 3 * ease(phase(p, 0.45, 0.9));
                this.flyers.put({ x: cradle.x + r * Math.cos(ang), y: cradle.y + r * 0.5 * Math.sin(ang * 3), z: cradle.z + r * Math.sin(ang) }, 0.16 * (1 - phase(p, 0.45, 1)), this.col["--critical"]);
              }
            // escalation: a red arc to the stage-2 researcher's task in the pool
            const s2 = ti >= 0 ? stage2For(m, ti) : -1;
            if (s2 >= 0 && this.slots[s2]) {
              this.lines.put(cradle, this.slots[s2], token("--critical"), 0.85 * fade, ease(phase(p, 0.5, 0.85)), 6);
              if (p > 0.8) this.rings.put({ ...this.slots[s2], y: 0.4 }, 0.6 + phase(p, 0.8, 1), token("--critical"), 1 - phase(p, 0.8, 1));
            }
          }
          returnFlight(0.7, this.col["--critical"]);
        }
        break;
      }
      case "noop":
      case "done":
        returnFlight(0.4, this.col["--done"]);
        if (a.kind === "done" && t) this.labels.put(above, `done · ${t.role}${tag}`, "act", fade);
        break;
      case "retry":
        if (!cradle || !slot) break;
        hideCradle.add(w);
        if (p < 0.5) {
          const shake = motion ? Math.sin(p * 80) * 0.25 * (1 - p * 2) : 0;
          this.flyers.put({ ...cradle, x: cradle.x + shake }, 0.9, this.col["--warning"]);
          hidePool.add(ti);
        } else if (motion && p < 0.95) {
          this.flyers.put(arc(cradle, slot, ease(phase(p, 0.5, 0.95)), 6), 0.6, this.col["--warning"]);
          hidePool.add(ti);
        }
        this.labels.put(above, `failed · will retry${tag}`, "warn", fade);
        break;
      case "expired":
        if (!cradle || !slot) break;
        hideCradle.add(w);
        if (motion && p < 0.6) {
          this.flyers.put({ ...cradle, y: cradle.y - 3.4 * ease(phase(p, 0, 0.6)) }, 0.9 * (1 - phase(p, 0.3, 0.6)), this.col["--serious"]);
        }
        this.rings.put({ ...cradle, y: 0.6 }, 2.6, token("--serious"), Math.abs(Math.sin(p * 18)) * fade);
        this.labels.put(above, `lease lost · back to the pool`, "warn", fade);
        break;
      case "dead":
        if (slot) this.rings.put({ ...slot, y: 0.3 }, 0.4 + 1.2 * p, token("--critical"), 1 - p);
        if (cradle) {
          hideCradle.add(w);
          if (p < 0.5) this.flyers.put({ ...cradle, y: cradle.y - 2 * p }, 0.9 * (1 - p), this.col["--critical"]);
          this.labels.put(above, `✗ dies: ${(dg?.error ?? "").slice(0, 40)}`, "bad", fade);
        }
        break;
      case "skip":
        if (slot) this.rings.put({ ...slot, y: 0.3 }, 0.3 + 0.6 * p, token("--faint"), 1 - p);
        break;
      case "stale":
        if (cradle) {
          this.rings.put({ ...cradle, y: 0.6 }, 2.6 + p * 2, token("--serious"), 1 - p);
          this.labels.put(above, "stale write refused (fence)", "warn", fade);
        }
        break;
      case "anchor":
        this.anchorFold(a, i, fade, motion);
        returnFlight(0.92, this.col["--done"]);
        break;
      case "challenge": {
        const vt = t?.cell ? m.keyIndex.get(`verify:${t.cell}:a1`) ?? -1 : -1;
        const target = vt >= 0 ? this.slots[vt] : undefined;
        if (cradle && target) this.lines.put(cradle, target, token("--serious"), 0.9 * fade, ease(phase(p, 0, 0.6)), 8);
        this.labels.put(above, `challenges ${cell}: ${dg?.param} = ${num(dg?.value)}`, "warn", fade);
        returnFlight(0.7, this.col["--done"]);
        break;
      }
      case "defend":
        if (cradle) for (let k = 0; k < Math.min(3, dg?.citations ?? 1); k++) this.lines.put(cradle, chainPos(6 + k * 9), token("--accent"), 0.8 * fade, ease(phase(p, k * 0.1, 0.6 + k * 0.1)), 10);
        this.labels.put(above, `${dg?.position === "concede" ? "concedes" : "defends"} ${cell} · ${dg?.citations ?? 0} ledger citations`, "act", fade);
        returnFlight(0.7, this.col["--done"]);
        break;
      case "judge": {
        const good = dg?.verdict === "upheld";
        if (cradle && p > 0.3) this.rings.put({ ...cradle, y: 0.6 }, 2.6 + 2 * phase(p, 0.3, 0.9), good ? token("--good") : token("--warning"), 1 - phase(p, 0.3, 0.9));
        this.labels.put(above, `verdict · ${cell}: ${dg?.verdict} (${dg?.from} → ${dg?.to})`, good ? "ok" : "warn", fade);
        returnFlight(0.75, this.col["--done"]);
        break;
      }
      case "pool": {
        if (!cradle) break;
        const ms = dg?.m ?? [];
        const hues = [token("--w1"), "#8a8a86", token("--w2"), token("--w3"), token("--w5")];
        const conv = ease(phase(p, 0.15, 0.7));
        ms.forEach(([, pv], k) => {
          const ang = (k / Math.max(1, ms.length)) * Math.PI * 2 + (motion ? p : 0);
          const r = 2.4 * (1 - conv);
          this.orbs.put({ x: cradle.x + r * Math.cos(ang), y: cradle.y + 1.2 + (pv - 0.5) * 1.5 * (1 - conv), z: cradle.z + r * Math.sin(ang) }, 0.22 + 0.15 * (1 - conv), hues[k % hues.length]);
        });
        if (p > 0.6) this.orbs.put({ ...cradle, y: cradle.y + 1.2 }, 0.45 * phase(p, 0.6, 0.75), token("--accent"));
        const members = ms.map(([ag, pv]) => `${ag} ${fmtP(pv, 0)}`).join(" · ");
        this.labels.put(above, p < 0.6 ? members : `p(${t?.qtype ?? "yes"}) = ${fmtP(dg?.p ?? 0)}`, p < 0.6 ? "chip" : "value", fade);
        returnFlight(0.78, this.col["--done"]);
        break;
      }
      case "report":
        if (cradle) this.rings.put({ ...cradle, y: 0.6 }, 2.6 + 6 * ease(p), "#e8c66a", 1 - p);
        this.labels.put(above, t?.role === "synth" ? `brief written · ${dg?.verified}/${dg?.expected} cells verified` : `${t?.role.replace("_", " ")} written`, "value", fade);
        returnFlight(0.8, this.col["--done"]);
        break;
      case "kill":
        this.rings.put({ x: 0, y: 0.5, z: 0 }, 4 + 20 * ease(p), token("--critical"), 1 - p);
        this.labels.put({ x: 0, y: 6, z: 0 }, "run stopped", "bad big", fade);
        break;
      default:
        break;
    }
    void i;
  }

  /** The anchor beat: the range lights up, folds into a Merkle tree, and the root rides up to the beacon. */
  private anchorFold(a: Active, i: number, fade: number, motion: boolean) {
    const m = this.host.session.model;
    const t = a.task >= 0 ? m.tasks[a.task] : undefined;
    const anc = m.anchors.find((x) => x.kind === t?.kind) ?? m.anchors[m.anchors.length - 1];
    if (!anc) return;
    const p = a.p;
    const base = MERKLE_BASE;
    // 16 leaves stand for the range; the levels above them are drawn as they are hashed
    const leaves = 16;
    const build = phase(p, 0.12, 0.6);
    const levels = 5;
    let top: Vec3 = base;
    for (let L = 0; L < levels; L++) {
      const n = leaves >> L;
      const appear = clamp01(build * levels - L);
      if (appear <= 0) break;
      for (let k = 0; k < n; k++) {
        const x = base.x + ((k + 0.5) / n - 0.5) * 13;
        const node = { x, y: base.y + L * 1.9, z: base.z };
        const from = chainPos(Math.floor(((k + 0.5) / n) * 40));
        const at = L === 0 && motion ? lerp3(from, node, ease(appear)) : node;
        this.orbs.put(at, (L === levels - 1 ? 0.5 : 0.28) * (motion ? ease(appear) : 1), token("--w7"));
        if (L > 0) {
          const childN = leaves >> (L - 1);
          for (const c of [2 * k, 2 * k + 1]) {
            const cx = base.x + ((c + 0.5) / childN - 0.5) * 13;
            this.lines.put({ x: cx, y: base.y + (L - 1) * 1.9, z: base.z }, node, token("--w7"), 0.6 * appear * fade, 1, 0);
          }
        }
        if (L === levels - 1) top = node;
      }
    }
    this.labels.put({ ...base, y: base.y - 1.6 }, `anchoring events ${anc.from_seq + 1}–${anc.to_seq} (${anc.n})`, "act", fade);
    if (p >= 0.6) {
      const fly = ease(phase(p, 0.6, 0.82));
      const root = motion ? arc(top, BEACON, fly, 4) : BEACON;
      if (p < 0.84) {
        this.orbs.put(root, 0.6, "#ffffff");
        this.labels.put({ ...root, y: root.y + 1 }, `root ${h8(anc.root)}`, "chip truth", 1);
      }
    }
    if (p >= 0.8) {
      const f = phase(p, 0.8, 1);
      this.rings.put(BEACON, 2 + 7 * ease(f), token("--w7"), 1 - f);
      this.labels.put({ ...BEACON, y: BEACON.y - 3 }, `${anc.topic_id} · message #${anc.hcs_seq} · consensus ${anc.consensus_ts}`, "value", fade);
    }
    void i;
  }
}
