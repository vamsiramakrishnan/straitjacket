import * as THREE from 'three';
import { RoomEnvironment } from 'three/examples/jsm/environments/RoomEnvironment.js';
import { createMaterialLibrary, PALETTES } from './materials.js';
import { createVitsoeAcpBus } from './instruments/vitsoeAcpBus.js';
import { createSk4ContainmentDeck } from './instruments/sk4ContainmentDeck.js';
import { createAtelierVernierCaliper } from './instruments/atelierVernierCaliper.js';

const DEG2RAD = Math.PI / 180;

/**
 * Six deterministic architectural camera keyframes matching the 6 editorial chapters:
 * 0: Hero        (t = 0.00) -> Full Vitsœ 606 4-Bay Wall Elevation (right 56%)
 * 1: Fates       (t = 0.20) -> Vitsœ Bays 01-03 Lamella Stack & L14,238 Pin (left 52%)
 * 2: Gates       (t = 0.40) -> Braun SK 4 / T3 Containment Deck & 4 Gate Switches (right 54%)
 * 3: Anchors     (t = 0.60) -> Vitsœ-Mounted Atelier Vernier Anchor Caliper (right 54%)
 * 4: ACP Routing (t = 0.80) -> Vitsœ Bay 04 Modular 7-Harness ACP Bus (left 52%)
 * 5: Receipts    (t = 1.00) -> Calm pulled-back drafting elevation tucked in upper margin
 */
const KEYFRAMES = [
  {
    instrument: 'vitsoe',
    azimuthDeg: 32,
    elevationDeg: 26,
    focus: new THREE.Vector3(0.06, 1.04, 0.0),
    frustumHeight: 3.75,
    shiftX: -0.215,
    shiftY: 0.04,
  },
  {
    instrument: 'vitsoe',
    azimuthDeg: 24,
    elevationDeg: 27,
    focus: new THREE.Vector3(-0.10, 1.14, 0.02),
    frustumHeight: 3.85,
    shiftX: 0.205,
    shiftY: 0.04,
  },
  {
    instrument: 'sk4',
    azimuthDeg: 22,
    elevationDeg: 38,
    focus: new THREE.Vector3(0.0, 0.36, 0.0),
    frustumHeight: 4.45,
    shiftX: -0.170,
    shiftY: 0.04,
  },
  {
    instrument: 'caliper',
    azimuthDeg: 22,
    elevationDeg: 26,
    focus: new THREE.Vector3(0.0, 0.90, -0.04),
    frustumHeight: 3.90,
    shiftX: -0.175,
    shiftY: 0.04,
  },
  {
    instrument: 'vitsoe',
    azimuthDeg: 24,
    elevationDeg: 31,
    focus: new THREE.Vector3(-0.02, 0.36, 0.02),
    frustumHeight: 3.55,
    shiftX: 0.215,
    shiftY: 0.03,
  },
  {
    instrument: 'none',
    azimuthDeg: 32,
    elevationDeg: 24,
    focus: new THREE.Vector3(0.06, 1.04, 0.0),
    frustumHeight: 5.55,
    shiftX: 0.0,
    shiftY: 0.0,
  },
];

function smoothstep01(x) {
  const t = THREE.MathUtils.clamp(x, 0, 1);
  return t * t * (3 - 2 * t);
}

/**
 * Pure procedural Three.js architectural museum stage (Dieter Rams / Vitsœ 606 / Ulm).
 * Uses a true OrthographicCamera, RoomEnvironment softbox lighting, PCFSoftShadowMap,
 * zero bloom, zero neon, and deterministic single-clock renderAt(t) parity.
 */
export class Stage3D {
  constructor(canvas, options = {}) {
    this.canvas = canvas;
    this.options = options;
    this.theme = options.theme === 'dark' ? 'dark' : 'light';
    this.motionPaused = Boolean(options.motionPaused);

    this.scrollProgress = 0;
    this.targetScroll = 0;
    this.keyframeStops = [0.0, 0.2, 0.4, 0.6, 0.8, 1.0];

    this.pointer = new THREE.Vector2(0, 0);
    this.smoothPointer = new THREE.Vector2(0, 0);
    this.clock = new THREE.Clock();
    this.elapsed = 0;
    this._raf = 0;
    this._disposed = false;
    this.webglReady = false;

    this._initRenderer();
    this._initScene();
    this._initLighting();
    this._initMaterialsAndInstruments();
    this._bindEvents();

    // Sync initial deterministic pose & flag readiness immediately after first frame
    this.renderAt(0);
    window.__stage = this;
    window.__renderReady = true;
    this.options.onReady?.();

    this._startLoop();
  }

  _initRenderer() {
    if (!this.canvas) {
      throw new Error('Stage3D requires a valid canvas element');
    }
    let renderer;
    try {
      renderer = new THREE.WebGLRenderer({
        canvas: this.canvas,
        antialias: true,
        powerPreference: 'high-performance',
        alpha: false,
      });
    } catch (err) {
      this.options.onWebGLFallback?.(err);
      throw err;
    }

    const gl = renderer.getContext?.();
    if (!gl) {
      renderer.dispose();
      const err = new Error('WebGL context unavailable');
      this.options.onWebGLFallback?.(err);
      throw err;
    }

    this.renderer = renderer;
    this.webglReady = true;
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(window.innerWidth, Math.max(window.innerHeight, 1), false);
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.04;
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  }

  _initScene() {
    const pal = PALETTES[this.theme];
    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(pal.bg);

    // Subtle museum softbox reflections via PMREM RoomEnvironment
    const pmrem = new THREE.PMREMGenerator(this.renderer);
    const roomEnv = new RoomEnvironment();
    this.envRT = pmrem.fromScene(roomEnv, 0.04);
    this.scene.environment = this.envRT.texture;
    this.scene.environmentIntensity = this.theme === 'dark' ? 0.80 : 0.52;
    roomEnv.dispose();
    pmrem.dispose();

    // True Orthographic architectural camera (32° / 26° Ulm drafting projection)
    this.camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.1, 80);
    this._camTarget = new THREE.Vector3();
    this._camDir = new THREE.Vector3();
    this._camRight = new THREE.Vector3();
    this._camUp = new THREE.Vector3();
    this._worldUp = new THREE.Vector3(0, 1, 0);
  }

  _initLighting() {
    const isDark = this.theme === 'dark';

    // Calm ambient museum fill
    this.hemiLight = new THREE.HemisphereLight(
      isDark ? 0xdbe0da : 0xffffff,
      isDark ? 0x181917 : 0xe8e5dc,
      isDark ? 0.68 : 0.86
    );
    this.scene.add(this.hemiLight);

    // Overhead studio softbox key light with 2048x2048 PCF soft shadows
    this.keyLight = new THREE.DirectionalLight(
      isDark ? 0xf5f2ea : 0xfffdf8,
      isDark ? 2.25 : 1.88
    );
    this.keyLight.position.set(-6.5, 9.5, 8.5);
    this.keyLight.castShadow = true;
    this.keyLight.shadow.mapSize.set(2048, 2048);
    this.keyLight.shadow.radius = 3;
    this.keyLight.shadow.camera.near = 1;
    this.keyLight.shadow.camera.far = 26;
    this.keyLight.shadow.camera.left = -3.5;
    this.keyLight.shadow.camera.right = 3.5;
    this.keyLight.shadow.camera.top = 3.5;
    this.keyLight.shadow.camera.bottom = -3.5;
    this.keyLight.shadow.bias = -0.0004;
    this.keyLight.shadow.normalBias = 0.015;
    this.scene.add(this.keyLight);

    // Gentle architectural cool fill light
    this.fillLight = new THREE.DirectionalLight(
      0xedf2f8,
      isDark ? 0.68 : 0.48
    );
    this.fillLight.position.set(7.5, 2.2, 6.0);
    this.scene.add(this.fillLight);

    // Subtle warm rim light to keep dark Atelier chamfers clearly separated (ΔE >= 22)
    this.rimLight = new THREE.DirectionalLight(
      0xf6ede0,
      isDark ? 1.05 : 0.42
    );
    this.rimLight.position.set(4.5, 5.5, -5.5);
    this.scene.add(this.rimLight);
  }

  _initMaterialsAndInstruments() {
    this.lib = createMaterialLibrary(this.theme);

    // Grounded studio cyc floor catching soft shadows at y = 0
    this.floorGeo = new THREE.PlaneGeometry(36, 36);
    this.floorMesh = new THREE.Mesh(this.floorGeo, this.lib.materials.shadowFloor);
    this.floorMesh.rotation.x = -Math.PI / 2;
    this.floorMesh.position.y = 0;
    this.floorMesh.receiveShadow = true;
    this.scene.add(this.floorMesh);

    // Instantiate the 3 pure procedural Dieter Rams / Vitsœ 606 instruments
    this.vitsoe = createVitsoeAcpBus(this.lib);
    this.sk4 = createSk4ContainmentDeck(this.lib);
    this.caliper = createAtelierVernierCaliper(this.lib);

    this.vitsoeWrap = new THREE.Group();
    this.vitsoeWrap.add(this.vitsoe.group);
    this.scene.add(this.vitsoeWrap);

    this.sk4Wrap = new THREE.Group();
    this.sk4Wrap.add(this.sk4.group);
    this.sk4Wrap.visible = false;
    this.scene.add(this.sk4Wrap);

    this.caliperWrap = new THREE.Group();
    this.caliperWrap.add(this.caliper.group);
    this.caliperWrap.visible = false;
    this.scene.add(this.caliperWrap);
  }

  _bindEvents() {
    this._onResize = () => {
      if (this._disposed || !this.renderer) return;
      const w = window.innerWidth;
      const h = Math.max(window.innerHeight, 1);
      this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      this.renderer.setSize(w, h, false);
      this._applyPose(this.scrollProgress);
      this._renderScene();
    };

    this._onPointerMove = (e) => {
      if (this._disposed || this.motionPaused) return;
      const nx = (e.clientX / Math.max(window.innerWidth, 1)) * 2 - 1;
      const ny = -(e.clientY / Math.max(window.innerHeight, 1)) * 2 + 1;
      this.pointer.x = THREE.MathUtils.clamp(nx, -1, 1);
      this.pointer.y = THREE.MathUtils.clamp(ny, -1, 1);
    };

    window.addEventListener('resize', this._onResize, { passive: true });
    window.addEventListener('pointermove', this._onPointerMove, { passive: true });
  }

  _sampleKeyframes(p) {
    const stops = this.keyframeStops;
    let i = 0;
    while (i < KEYFRAMES.length - 2 && p > stops[i + 1]) i++;

    const a = KEYFRAMES[i];
    const b = KEYFRAMES[i + 1];
    const span = Math.max(stops[i + 1] - stops[i], 0.0001);
    const rawT = THREE.MathUtils.clamp((p - stops[i]) / span, 0, 1);
    const t = smoothstep01(rawT);

    const azimuthDeg = THREE.MathUtils.lerp(a.azimuthDeg, b.azimuthDeg, t);
    const elevationDeg = THREE.MathUtils.lerp(a.elevationDeg, b.elevationDeg, t);
    const focus = new THREE.Vector3().lerpVectors(a.focus, b.focus, t);
    const frustumHeight = THREE.MathUtils.lerp(a.frustumHeight, b.frustumHeight, t);
    const shiftX = THREE.MathUtils.lerp(a.shiftX, b.shiftX, t);
    const shiftY = THREE.MathUtils.lerp(a.shiftY, b.shiftY, t);

    return {
      segIdx: i,
      rawT,
      aInst: a.instrument,
      bInst: b.instrument,
      azimuthDeg,
      elevationDeg,
      focus,
      frustumHeight,
      shiftX,
      shiftY,
    };
  }

  _updateInstrumentTransitions(pose, p) {
    const { aInst, bInst, rawT } = pose;
    const wraps = {
      vitsoe: this.vitsoeWrap,
      sk4: this.sk4Wrap,
      caliper: this.caliperWrap,
    };

    Object.values(wraps).forEach((w) => {
      w.visible = false;
      w.position.y = 0;
    });

    // Retract and hide all 3D instruments cleanly for Chapter 5 (t >= 0.90)
    if (p >= 0.90) {
      if (this.floorMesh) this.floorMesh.visible = false;
      return;
    }

    if (bInst === 'none') {
      const fadeEnd = 0.48;
      if (rawT < fadeEnd && wraps[aInst]) {
        const exitEase = smoothstep01(rawT / fadeEnd);
        wraps[aInst].visible = true;
        wraps[aInst].position.y = -0.35 * exitEase;
        if (this.floorMesh) this.floorMesh.visible = true;
      } else if (this.floorMesh) {
        this.floorMesh.visible = false;
      }
      return;
    }

    if (this.floorMesh) this.floorMesh.visible = true;

    if (aInst === bInst) {
      if (wraps[aInst]) {
        wraps[aInst].visible = true;
        wraps[aInst].position.y = 0;
      }
      return;
    }

    // Crisp architectural elevation handoff centered at rawT = 0.48
    const handoff = 0.48;
    if (rawT < handoff) {
      const exitEase = smoothstep01(rawT / handoff);
      if (wraps[aInst]) {
        wraps[aInst].visible = true;
        wraps[aInst].position.y = -0.22 * exitEase;
      }
    } else {
      const enterEase = smoothstep01((rawT - handoff) / (1 - handoff));
      if (wraps[bInst]) {
        wraps[bInst].visible = true;
        wraps[bInst].position.y = -0.22 * (1 - enterEase);
      }
    }
  }

  _applyPose(p) {
    const pose = this._sampleKeyframes(p);
    this._updateInstrumentTransitions(pose, p);

    const w = window.innerWidth;
    const h = Math.max(window.innerHeight, 1);
    const aspect = w / h;
    const isNarrow = w < 960;

    // On narrow / mobile stacked layouts, center horizontally & lift instrument into upper 40%
    const frustumScale = isNarrow ? 1.32 : aspect < 1.15 ? 1.16 : 1.0;
    const frustumHeight = pose.frustumHeight * frustumScale;
    const frustumWidth = frustumHeight * aspect;

    this.camera.left = -frustumWidth / 2;
    this.camera.right = frustumWidth / 2;
    this.camera.top = frustumHeight / 2;
    this.camera.bottom = -frustumHeight / 2;
    this.camera.updateProjectionMatrix();

    // Pointer micro-parallax clamped to <= ±2.0°; zero when paused or reduced-motion
    const parallaxScale = this.motionPaused ? 0 : 1;
    const az = (pose.azimuthDeg + this.smoothPointer.x * 2.0 * parallaxScale) * DEG2RAD;
    const el = (pose.elevationDeg - this.smoothPointer.y * 1.4 * parallaxScale) * DEG2RAD;

    const cosEl = Math.cos(el);
    this._camDir.set(
      Math.sin(az) * cosEl,
      Math.sin(el),
      Math.cos(az) * cosEl
    ).normalize();

    this._camRight.crossVectors(this._worldUp, this._camDir).normalize();
    this._camUp.crossVectors(this._camDir, this._camRight).normalize();

    const shiftX = isNarrow ? 0.0 : pose.shiftX;
    const shiftY = isNarrow ? -0.22 : pose.shiftY;

    this._camTarget.copy(pose.focus);
    this._camTarget.addScaledVector(this._camRight, frustumWidth * shiftX);
    this._camTarget.addScaledVector(this._camUp, frustumHeight * shiftY);

    const camDist = 18;
    this.camera.position.copy(this._camTarget).addScaledVector(this._camDir, camDist);
    this.camera.lookAt(this._camTarget);
  }

  _renderScene() {
    if (this._disposed || !this.renderer) return;
    this.renderer.render(this.scene, this.camera);
  }

  _startLoop() {
    const tick = () => {
      if (this._disposed) return;
      this._raf = requestAnimationFrame(tick);

      if (this.motionPaused) return;

      const dt = Math.min(this.clock.getDelta(), 0.05);
      this.elapsed += dt;

      const scrollDamp = 1 - Math.exp(-9.0 * dt);
      const ptrDamp = 1 - Math.exp(-5.0 * dt);

      this.scrollProgress = THREE.MathUtils.lerp(this.scrollProgress, this.targetScroll, scrollDamp);
      this.smoothPointer.lerp(this.pointer, ptrDamp);

      this.vitsoe.update(dt, this.elapsed, true);
      this.sk4.update(dt, this.elapsed, true);
      this.caliper.update(dt, this.elapsed, true);

      this._applyPose(this.scrollProgress);
      this._renderScene();
    };
    this._raf = requestAnimationFrame(tick);
  }

  setChapterStops(stops) {
    if (Array.isArray(stops) && stops.length === KEYFRAMES.length) {
      this.keyframeStops = stops.slice();
      this._applyPose(this.scrollProgress);
      if (this.motionPaused) this._renderScene();
    }
  }

  setScrollProgress(t) {
    const clamped = THREE.MathUtils.clamp(Number(t) || 0, 0, 1);
    this.targetScroll = clamped;
    this.targetProgress = clamped;
    if (this.motionPaused) {
      this.scrollProgress = clamped;
      this.currentProgress = clamped;
      this._applyPose(clamped);
      this._renderScene();
    }
  }

  /**
   * Deterministic single-clock seek for instant scrub/capture parity.
   */
  renderAt(t) {
    const clamped = THREE.MathUtils.clamp(Number(t) || 0, 0, 1);
    this.targetScroll = clamped;
    this.scrollProgress = clamped;
    this.targetProgress = clamped;
    this.currentProgress = clamped;

    this.pointer.set(0, 0);
    this.smoothPointer.set(0, 0);
    this.elapsed = 0;
    this.clock.getDelta();

    for (let i = 0; i < 60; i++) {
      this.vitsoe.update(0.1, 0, false);
      this.sk4.update(0.1, 0, false);
      this.caliper.update(0.1, 0, false);
    }

    this._applyPose(clamped);
    this.camera.updateMatrixWorld(true);
    this.scene.updateMatrixWorld(true);
    this._renderScene();
    return this;
  }

  setFateMode(i) {
    this.vitsoe.setFateMode(i);
    this.sk4.setFateMode(i);
    if (this.motionPaused) {
      this.vitsoe.update(1, this.elapsed, false);
      this.sk4.update(1, this.elapsed, false);
      this._renderScene();
    }
  }

  setActiveGate(i) {
    this.vitsoe.setActiveGate(i);
    this.sk4.setActiveGate(i);
    if (this.motionPaused) {
      this.vitsoe.update(1, this.elapsed, false);
      this.sk4.update(1, this.elapsed, false);
      this._renderScene();
    }
  }

  setAnchorScenario(i, shiftOffset = 0, isRefused = false) {
    this.caliper.setScenario(i, shiftOffset, isRefused);
    if (this.motionPaused) {
      this.caliper.update(1, this.elapsed, false);
      this._renderScene();
    }
  }

  setActiveBays(bays) {
    this.vitsoe.setActiveBays(bays);
    if (this.motionPaused) {
      this.vitsoe.update(1, this.elapsed, false);
      this._renderScene();
    }
  }

  setTheme(theme) {
    const resolved = theme === 'dark' ? 'dark' : 'light';
    this.theme = resolved;
    const isDark = resolved === 'dark';
    const pal = PALETTES[resolved];

    this.scene.background.set(pal.bg);
    this.scene.environmentIntensity = isDark ? 0.80 : 0.52;

    this.hemiLight.color.setHex(isDark ? 0xdbe0da : 0xffffff);
    this.hemiLight.groundColor.setHex(isDark ? 0x181917 : 0xe8e5dc);
    this.hemiLight.intensity = isDark ? 0.68 : 0.86;

    this.keyLight.color.setHex(isDark ? 0xf5f2ea : 0xfffdf8);
    this.keyLight.intensity = isDark ? 2.25 : 1.88;

    this.fillLight.intensity = isDark ? 0.68 : 0.48;
    this.rimLight.intensity = isDark ? 1.05 : 0.42;

    this.lib.setTheme(resolved);
    this.vitsoe.setTheme(resolved);
    this.sk4.setTheme(resolved);
    this.caliper.setTheme(resolved);

    this._renderScene();
  }

  setMotionPaused(paused) {
    this.motionPaused = Boolean(paused);
    if (this.motionPaused) {
      this.pointer.set(0, 0);
      this.smoothPointer.set(0, 0);
      this.scrollProgress = this.targetScroll;
      this.vitsoe.update(1, this.elapsed, false);
      this.sk4.update(1, this.elapsed, false);
      this.caliper.update(1, this.elapsed, false);
      this._applyPose(this.scrollProgress);
      this._renderScene();
    } else {
      this.clock.getDelta();
    }
  }

  dispose() {
    if (this._disposed) return;
    this._disposed = true;

    if (this._raf) cancelAnimationFrame(this._raf);
    window.removeEventListener('resize', this._onResize);
    window.removeEventListener('pointermove', this._onPointerMove);

    this.vitsoe?.dispose();
    this.sk4?.dispose();
    this.caliper?.dispose();
    this.lib?.dispose();
    this.floorGeo?.dispose();
    this.envRT?.dispose();
    this.renderer?.dispose();

    if (window.__stage === this) {
      delete window.__stage;
    }
  }
}
