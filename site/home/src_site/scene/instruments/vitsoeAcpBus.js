import * as THREE from 'three';
import { RoundedBoxGeometry } from 'three/examples/jsm/geometries/RoundedBoxGeometry.js';

const HARNESS_CARTRIDGES = [
  { num: '01', code: 'CLD', name: 'Claude Code' },
  { num: '02', code: 'CDX', name: 'Codex' },
  { num: '03', code: 'AGY', name: 'Antigravity' },
  { num: '04', code: 'HRM', name: 'Hermes' },
  { num: '05', code: 'OMP', name: 'Oh My Pi' },
  { num: '06', code: 'OPC', name: 'OpenCode' },
  { num: '07', code: 'DSH', name: 'DeepSeek' },
];

const BAY_SPECS = [
  { code: 'BAY 01', title: 'BIRTH · 20,001 LINES / 302,628 TOK VERBATIM', role: 'ink' },
  { code: 'BAY 02', title: 'ENTRY · DETERMINISTIC APERTURE COMB', role: 'blue' },
  { code: 'BAY 03', title: 'RESIDENCE · 531 TOK DIGEST · L14,238 INTACT', role: 'orange' },
  { code: 'BAY 04', title: 'EMISSION · 7 ACP HARNESS CARTRIDGES', role: 'green' },
];

const WALL_ANNOTATIONS = [
  { y: 1.69, num: '01', title: 'BIRTH', sub: '20,001 LINES', role: 'ink' },
  { y: 1.22, num: '02', title: 'ENTRY', sub: 'APERTURE COMB', role: 'blue' },
  { y: 0.75, num: '03', title: 'RESIDENCE', sub: '531 TOK · L14,238', role: 'orange' },
  { y: 0.28, num: '04', title: 'EMISSION', sub: '7 ACP HARNESSES', role: 'green' },
];

function getThemeColors(theme, palette = {}) {
  const isDark = theme === 'dark';
  return {
    isDark,
    paper: isDark ? (palette.chassis || '#262724') : '#F3F1EB',
    paperAlt: isDark ? (palette.chassisAlt || '#2F302C') : '#EBE9E2',
    cardBg: isDark ? '#2B2C28' : '#E5E3DB',
    border: isDark ? '#43453F' : '#C9C6BC',
    ink: isDark ? (palette.ink || '#EAE7E0') : (palette.ink || '#141413'),
    inkMuted: isDark ? '#A8A49B' : '#52514D',
    barMuted: isDark ? '#585952' : '#B8B5AC',
    orange: isDark ? (palette.orange || '#E86A33') : (palette.orange || '#C23B16'),
    blue: isDark ? (palette.blue || '#6EA4D6') : (palette.blue || '#1D4E7A'),
    green: isDark ? (palette.green || '#4EA876') : (palette.green || '#1F5C3A'),
    red: isDark ? (palette.red || '#E06055') : (palette.red || '#B03025'),
    minorLine: isDark ? 0x454741 : 0xc2bfb7,
    shadowOpacity: isDark ? 0.34 : 0.12,
  };
}

function createCanvasTexture({ width, height, bg, draw }, lib) {
  if (bg && typeof lib?.makeSilkscreenTexture === 'function') {
    return lib.makeSilkscreenTexture({ width, height, bg, draw });
  }
  const canvas = document.createElement('canvas');
  canvas.width = width * 2;
  canvas.height = height * 2;
  const ctx = canvas.getContext('2d');
  ctx.scale(2, 2);
  if (bg) {
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, width, height);
  } else {
    ctx.clearRect(0, 0, width, height);
  }
  draw(ctx, width, height);
  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.anisotropy = 8;
  tex.needsUpdate = true;
  return tex;
}

function createETrackGeometry(height) {
  const hw = 0.032;
  const depth = 0.038;
  const grooveHalf = 0.013;
  const grooveDepth = 0.016;

  const shape = new THREE.Shape();
  shape.moveTo(-hw, 0);
  shape.lineTo(hw, 0);
  shape.lineTo(hw, depth);
  shape.lineTo(grooveHalf, depth);
  shape.lineTo(grooveHalf, depth - grooveDepth);
  shape.lineTo(-grooveHalf, depth - grooveDepth);
  shape.lineTo(-grooveHalf, depth);
  shape.lineTo(-hw, depth);
  shape.closePath();

  const geo = new THREE.ExtrudeGeometry(shape, {
    depth: height,
    bevelEnabled: true,
    bevelThickness: 0.002,
    bevelSize: 0.002,
    bevelSegments: 2,
    steps: 1,
  });
  geo.rotateX(-Math.PI / 2);
  geo.translate(0, 0, depth);
  return geo;
}

function createVitsoeBracketGeometry() {
  const s = new THREE.Shape();
  s.moveTo(0.01, -0.11);
  s.lineTo(0.035, -0.11);
  s.lineTo(0.49, 0.004);
  s.lineTo(0.50, 0.036);
  s.lineTo(0.01, 0.036);
  s.lineTo(0.01, 0.075);
  s.lineTo(-0.012, 0.075);
  s.lineTo(-0.012, -0.01);
  s.lineTo(0.01, -0.01);
  s.closePath();

  const geo = new THREE.ExtrudeGeometry(s, {
    depth: 0.014,
    bevelEnabled: true,
    bevelThickness: 0.002,
    bevelSize: 0.002,
    bevelSegments: 2,
  });
  geo.rotateY(-Math.PI / 2);
  geo.translate(0.007, 0, 0);
  return geo;
}

/**
 * Hero & Primary 4-Bay Vitsœ 606 Modular Wall System + 7-Harness ACP Bus.
 */
export function createVitsoeAcpBus(lib) {
  const mats = lib?.materials || {};
  const palette = lib?.palette || {};

  const matTrackAl = mats.satinAluminum || new THREE.MeshStandardMaterial({ color: 0xc9c7bf, metalness: 0.78, roughness: 0.28 });
  const matBracketAl = mats.brushedAluminum || new THREE.MeshStandardMaterial({ color: 0xd0cec6, metalness: 0.72, roughness: 0.30 });
  const matShelf = mats.enamel || new THREE.MeshStandardMaterial({ color: 0xfaf9f6, metalness: 0.08, roughness: 0.44 });
  const matCardAl = mats.enamelSecondary || new THREE.MeshStandardMaterial({ color: 0xe6e4dd, metalness: 0.32, roughness: 0.38 });
  const matSteel = mats.machinedSteel || new THREE.MeshStandardMaterial({ color: 0x666560, metalness: 0.85, roughness: 0.24 });
  const matDark = mats.darkRecess || new THREE.MeshStandardMaterial({ color: 0x2b2a28, metalness: 0.35, roughness: 0.65 });
  const matCharcoal = mats.matteCharcoal || new THREE.MeshStandardMaterial({ color: 0x353532, metalness: 0.2, roughness: 0.65 });
  const matVermilion = mats.orangeCap || new THREE.MeshStandardMaterial({ color: 0xc23b16, metalness: 0.2, roughness: 0.38 });
  const matCobalt = mats.blueCap || new THREE.MeshStandardMaterial({ color: 0x1d4e7a, metalness: 0.28, roughness: 0.36 });
  const matOlive = mats.greenCap || new THREE.MeshStandardMaterial({ color: 0x1f5c3a, metalness: 0.26, roughness: 0.38 });
  const matDraftingMajor = mats.draftingLine || new THREE.LineBasicMaterial({ color: 0x9a9890 });

  const ownedGeos = [];
  const ownedMats = [];
  const ownedTexs = [];
  const trackGeo = (g) => { ownedGeos.push(g); return g; };
  const trackMat = (m) => { ownedMats.push(m); return m; };
  const trackTex = (t) => { ownedTexs.push(t); return t; };

  let currentTheme = lib?.theme || 'light';
  let currentFateMode = 0; // 0: Straitjacket 531, 1: Naive flood 302628, 2: Head+Tail trunc 1219
  let currentActiveGate = 0; // 0..3
  let currentActiveBays = [2, 0, 5, 1];

  const group = new THREE.Group();
  group.name = 'VitsoeAcpBus';

  // Shift assembly slightly +X so left drafting annotations + right shelf edges balance around x=0
  const wallRoot = new THREE.Group();
  wallRoot.position.set(0.24, 0, 0);
  group.add(wallRoot);

  // Subtle architectural shadow-catching wall plane (bounded tightly inside 3.04 x 2.08)
  const wallShadowMat = trackMat(new THREE.ShadowMaterial({ color: 0x1c1b18, opacity: 0.12 }));
  const wallPlane = new THREE.Mesh(trackGeo(new THREE.PlaneGeometry(3.04, 2.08)), wallShadowMat);
  wallPlane.position.set(-0.11, 1.045, -0.265);
  wallPlane.receiveShadow = true;
  group.add(wallPlane);

  // =========================================================
  // 1. THREE VERTICAL EXTRUDED VITSŒ 606 E-TRACKS (GROUNDED AT Y=0)
  // =========================================================
  const TRACK_XS = [-1.04, 0.0, 1.04];
  const TRACK_HEIGHT = 1.98;
  const WALL_Z = -0.26;
  const eTrackGeo = trackGeo(createETrackGeometry(TRACK_HEIGHT));
  const shoeGeo = trackGeo(new RoundedBoxGeometry(0.082, 0.016, 0.056, 2, 0.003));

  for (const tx of TRACK_XS) {
    const track = new THREE.Mesh(eTrackGeo, matTrackAl);
    track.position.set(tx, 0.008, WALL_Z);
    track.castShadow = true;
    track.receiveShadow = true;
    wallRoot.add(track);

    const shoe = new THREE.Mesh(shoeGeo, matSteel);
    shoe.position.set(tx, 0.008, WALL_Z + 0.02);
    shoe.castShadow = true;
    shoe.receiveShadow = true;
    wallRoot.add(shoe);
  }

  // Instanced slotted pinholes along the 3 E-Tracks
  const SLOTS_PER_TRACK = 32;
  const slotGeo = trackGeo(new THREE.BoxGeometry(0.011, 0.036, 0.008));
  const slotInst = new THREE.InstancedMesh(slotGeo, matDark, TRACK_XS.length * SLOTS_PER_TRACK);
  const dummy = new THREE.Object3D();
  let slotIdx = 0;
  for (const tx of TRACK_XS) {
    for (let i = 0; i < SLOTS_PER_TRACK; i++) {
      const y = 0.08 + i * (1.84 / (SLOTS_PER_TRACK - 1));
      dummy.position.set(tx, y, WALL_Z + 0.026);
      dummy.rotation.set(0, 0, 0);
      dummy.scale.set(1, 1, 1);
      dummy.updateMatrix();
      slotInst.setMatrixAt(slotIdx++, dummy.matrix);
    }
  }
  slotInst.instanceMatrix.needsUpdate = true;
  wallRoot.add(slotInst);

  // Countersunk mounting screws (3 per track)
  const screwGeo = trackGeo(new THREE.CylinderGeometry(0.009, 0.009, 0.006, 14));
  screwGeo.rotateX(Math.PI / 2);
  const screwInst = new THREE.InstancedMesh(screwGeo, matSteel, TRACK_XS.length * 3);
  let screwIdx = 0;
  for (const tx of TRACK_XS) {
    for (const sy of [0.05, 0.99, 1.94]) {
      dummy.position.set(tx, sy, WALL_Z + 0.028);
      dummy.updateMatrix();
      screwInst.setMatrixAt(screwIdx++, dummy.matrix);
    }
  }
  screwInst.instanceMatrix.needsUpdate = true;
  wallRoot.add(screwInst);

  // =========================================================
  // 2. FOUR CANTILEVERED VITSŒ 606 SHELF BAYS
  // =========================================================
  const SHELF_WIDTH = 2.34;
  const SHELF_DEPTH = 0.48;
  const SHELF_THICK = 0.024;
  const BAY_YS = [1.69, 1.22, 0.75, 0.28]; // Top -> Bottom: Birth, Entry, Residence, Emission

  const bracketGeo = trackGeo(createVitsoeBracketGeometry());
  const lockPinGeo = trackGeo(new THREE.CylinderGeometry(0.007, 0.007, 0.034, 12));
  lockPinGeo.rotateZ(Math.PI / 2);
  const shelfBodyGeo = trackGeo(new RoundedBoxGeometry(SHELF_WIDTH, SHELF_THICK, SHELF_DEPTH, 3, 0.005));
  const frontLipGeo = trackGeo(new RoundedBoxGeometry(SHELF_WIDTH, 0.040, 0.014, 2, 0.003));
  const fasciaPlaneGeo = trackGeo(new THREE.PlaneGeometry(1.06, 0.032));

  const bayGroups = [];
  const bayPayloads = [];
  const baySlideZ = [0, 0, 0, 0];
  const fasciaEntries = [];

  function drawFasciaTex(spec, tc) {
    const accent = tc[spec.role] || tc.ink;
    return createCanvasTexture({
      width: 512,
      height: 48,
      bg: tc.paper,
      draw: (ctx, w, h) => {
        ctx.strokeStyle = tc.border;
        ctx.lineWidth = 1.5;
        ctx.strokeRect(1, 1, w - 2, h - 2);
        ctx.fillStyle = accent;
        ctx.fillRect(10, 12, 6, h - 24);
        ctx.fillStyle = tc.ink;
        ctx.font = '700 17px "JetBrains Mono", ui-monospace, monospace';
        ctx.textBaseline = 'middle';
        ctx.fillText(spec.code, 26, h / 2 + 1);
        ctx.fillStyle = tc.inkMuted;
        ctx.font = '600 13.5px "Helvetica Neue", Inter, sans-serif';
        ctx.fillText(spec.title, 102, h / 2 + 1);
      },
    }, lib);
  }

  const initTC = getThemeColors(currentTheme, palette);

  for (let i = 0; i < BAY_YS.length; i++) {
    const bayGroup = new THREE.Group();
    bayGroup.position.set(0, BAY_YS[i], 0);
    wallRoot.add(bayGroup);
    bayGroups.push(bayGroup);

    // 3 Vitsœ brackets + steel lock pins
    for (const tx of TRACK_XS) {
      const bracket = new THREE.Mesh(bracketGeo, matBracketAl);
      bracket.position.set(tx, -0.01, WALL_Z + 0.02);
      bracket.castShadow = true;
      bracket.receiveShadow = true;
      bayGroup.add(bracket);

      const pin = new THREE.Mesh(lockPinGeo, matSteel);
      pin.position.set(tx, 0.044, WALL_Z + 0.026);
      pin.castShadow = true;
      bayGroup.add(pin);
    }

    const shelf = new THREE.Mesh(shelfBodyGeo, matShelf);
    shelf.position.set(0, 0, WALL_Z + 0.27);
    shelf.castShadow = true;
    shelf.receiveShadow = true;
    bayGroup.add(shelf);

    const lip = new THREE.Mesh(frontLipGeo, matShelf);
    lip.position.set(0, 0.007, WALL_Z + 0.51);
    lip.castShadow = true;
    lip.receiveShadow = true;
    bayGroup.add(lip);

    const fTex = trackTex(drawFasciaTex(BAY_SPECS[i], initTC));
    const fMat = trackMat(new THREE.MeshStandardMaterial({ map: fTex, roughness: 0.48, metalness: 0.05 }));
    const fPlate = new THREE.Mesh(fasciaPlaneGeo, fMat);
    fPlate.position.set(-0.56, 0.007, WALL_Z + 0.518);
    bayGroup.add(fPlate);
    fasciaEntries.push({ spec: BAY_SPECS[i], mat: fMat, tex: fTex });

    const payload = new THREE.Group();
    bayGroup.add(payload);
    bayPayloads.push(payload);
  }

  // =========================================================
  // BAY 01 (BIRTH): ANODIZED INTAKE TRAY + 120-LAMELLA LOG STACK
  // =========================================================
  const LAMELLA_COUNT = 120;
  const lamellaTargets = new Float32Array(LAMELLA_COUNT);
  const lamellaCurrent = new Float32Array(LAMELLA_COUNT);
  let lamellaMesh;
  {
    const tray = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(2.08, 0.022, 0.36, 2, 0.004)),
      matTrackAl
    );
    tray.position.set(0, 0.022, WALL_Z + 0.27);
    tray.castShadow = true;
    tray.receiveShadow = true;
    bayPayloads[0].add(tray);

    const lamGeo = trackGeo(new THREE.BoxGeometry(0.0085, 0.145, 0.27));
    const lamMat = trackMat(new THREE.MeshStandardMaterial({
      color: 0xffffff,
      metalness: 0.42,
      roughness: 0.36,
    }));
    lamellaMesh = new THREE.InstancedMesh(lamGeo, lamMat, LAMELLA_COUNT);
    lamellaMesh.castShadow = true;
    lamellaMesh.receiveShadow = true;
    bayPayloads[0].add(lamellaMesh);

    const archiveBlock = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(0.18, 0.11, 0.27, 2, 0.004)),
      matCardAl
    );
    archiveBlock.position.set(0.92, 0.088, WALL_Z + 0.27);
    archiveBlock.castShadow = true;
    bayPayloads[0].add(archiveBlock);
  }

  // =========================================================
  // BAY 02 (ENTRY): PRECISION SLOTTED ALUMINUM COMB / APERTURE
  // =========================================================
  let apertureBar;
  {
    const combBase = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(2.04, 0.018, 0.35, 2, 0.004)),
      matTrackAl
    );
    combBase.position.set(0, 0.020, WALL_Z + 0.27);
    combBase.castShadow = true;
    combBase.receiveShadow = true;
    bayPayloads[1].add(combBase);

    const TOOTH_PAIRS = 24;
    const toothGeo = trackGeo(new RoundedBoxGeometry(0.030, 0.072, 0.12, 2, 0.003));
    const toothMesh = new THREE.InstancedMesh(toothGeo, matBracketAl, TOOTH_PAIRS * 2);
    toothMesh.castShadow = true;
    toothMesh.receiveShadow = true;

    let tIdx = 0;
    for (let i = 0; i < TOOTH_PAIRS; i++) {
      const x = -0.90 + i * (1.80 / (TOOTH_PAIRS - 1));
      dummy.position.set(x, 0.064, WALL_Z + 0.175);
      dummy.rotation.set(0, 0, 0);
      dummy.scale.set(1, 1, 1);
      dummy.updateMatrix();
      toothMesh.setMatrixAt(tIdx++, dummy.matrix);

      dummy.position.set(x, 0.064, WALL_Z + 0.365);
      dummy.updateMatrix();
      toothMesh.setMatrixAt(tIdx++, dummy.matrix);
    }
    toothMesh.instanceMatrix.needsUpdate = true;
    bayPayloads[1].add(toothMesh);

    apertureBar = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(1.88, 0.024, 0.026, 2, 0.003)),
      matCobalt
    );
    apertureBar.position.set(0, 0.042, WALL_Z + 0.27);
    apertureBar.castShadow = true;
    bayPayloads[1].add(apertureBar);
  }

  // =========================================================
  // BAY 03 (RESIDENCE): 531 TOK DIGEST CARD + L14,238 VERMILION PIN
  // =========================================================
  let digestCardGroup;
  let pinGroup;
  let pinTargetY = 0.046;
  let pinCurrentY = 0.046;
  let digestFaceMat;
  let digestFaceTex;

  function drawDigestTex(tc) {
    return createCanvasTexture({
      width: 512,
      height: 320,
      bg: tc.paperAlt,
      draw: (ctx, w, h) => {
        ctx.strokeStyle = tc.border;
        ctx.lineWidth = 2;
        ctx.strokeRect(1, 1, w - 2, h - 2);

        ctx.fillStyle = tc.ink;
        ctx.font = '700 20px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText('CTX DIGEST · 531 TOK', 26, 40);

        ctx.fillStyle = tc.inkMuted;
        ctx.font = '500 13px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText('run:8956c843e556#stdout · −99.82% · 0 SILENT DROP', 26, 66);

        ctx.strokeStyle = tc.border;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.moveTo(26, 82);
        ctx.lineTo(w - 26, 82);
        ctx.stroke();

        const rows = [
          { y: 108, len: 0.80, hit: false },
          { y: 130, len: 0.66, hit: false },
          { y: 152, len: 0.72, hit: false },
          { y: 182, len: 0.88, hit: true },
          { y: 212, len: 0.60, hit: false },
          { y: 234, len: 0.69, hit: false },
        ];

        for (const r of rows) {
          if (r.hit) {
            ctx.fillStyle = tc.isDark ? 'rgba(232, 106, 51, 0.16)' : 'rgba(194, 59, 22, 0.11)';
            ctx.fillRect(22, r.y - 14, w - 44, 24);
            ctx.fillStyle = tc.orange;
            ctx.fillRect(26, r.y - 6, 8, 8);
            ctx.font = '700 13.5px "JetBrains Mono", ui-monospace, monospace';
            ctx.fillText('L14,238 · FALLBACK GATEWAY @07407f1c', 42, r.y + 3);
          } else {
            ctx.fillStyle = tc.barMuted;
            ctx.fillRect(26, r.y - 3, (w - 52) * r.len, 5);
          }
        }

        ctx.strokeStyle = tc.border;
        ctx.beginPath();
        ctx.moveTo(26, 266);
        ctx.lineTo(w - 26, 266);
        ctx.stroke();

        ctx.fillStyle = tc.ink;
        ctx.font = '600 12px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText('ctx get run:8956c843e556#stdout --lines 14228:14248', 26, 292);
      },
    }, lib);
  }

  {
    for (const sx of [-0.34, 0.34]) {
      const standoff = new THREE.Mesh(
        trackGeo(new RoundedBoxGeometry(0.026, 0.014, 0.28, 2, 0.002)),
        matTrackAl
      );
      standoff.position.set(sx, 0.019, WALL_Z + 0.27);
      standoff.castShadow = true;
      bayPayloads[2].add(standoff);
    }

    digestCardGroup = new THREE.Group();
    bayPayloads[2].add(digestCardGroup);

    const cardW = 1.04;
    const cardH = 0.022;
    const cardD = 0.38;
    const digestCard = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(cardW, cardH, cardD, 3, 0.004)),
      matCardAl
    );
    digestCard.position.set(0, 0.035, WALL_Z + 0.27);
    digestCard.castShadow = true;
    digestCard.receiveShadow = true;
    digestCardGroup.add(digestCard);

    digestFaceTex = trackTex(drawDigestTex(initTC));
    digestFaceMat = trackMat(new THREE.MeshStandardMaterial({ map: digestFaceTex, roughness: 0.48, metalness: 0.05 }));
    const digestFace = new THREE.Mesh(
      trackGeo(new THREE.PlaneGeometry(cardW - 0.05, cardD - 0.05)),
      digestFaceMat
    );
    digestFace.rotation.x = -Math.PI / 2;
    digestFace.position.set(0, 0.047, WALL_Z + 0.27);
    digestFace.receiveShadow = true;
    digestCardGroup.add(digestFace);

    // Single Signal Vermilion precision indexing pin marking L14,238
    pinGroup = new THREE.Group();
    pinGroup.position.set(-0.39, pinCurrentY, WALL_Z + 0.275);

    const collar = new THREE.Mesh(trackGeo(new THREE.CylinderGeometry(0.024, 0.026, 0.014, 24)), matSteel);
    collar.position.y = 0.007;
    collar.castShadow = true;
    pinGroup.add(collar);

    const shaft = new THREE.Mesh(trackGeo(new THREE.CylinderGeometry(0.013, 0.015, 0.088, 20)), matVermilion);
    shaft.position.y = 0.055;
    shaft.castShadow = true;
    pinGroup.add(shaft);

    const cap = new THREE.Mesh(trackGeo(new THREE.CylinderGeometry(0.025, 0.025, 0.015, 24)), matVermilion);
    cap.position.y = 0.102;
    cap.castShadow = true;
    pinGroup.add(cap);

    digestCardGroup.add(pinGroup);
  }

  // =========================================================
  // BAY 04 (EMISSION / ACP): 7 HARNESS CARTRIDGES + LEDGER RELAY BUS BAR
  // =========================================================
  const cartridges = [];
  const cartridgeFaceEntries = [];
  let relayShuttle;
  let relayShuttleTargetX = 0;
  let relayShuttleCurrentX = 0;

  function drawCartridgeTex(spec, isActive, tc) {
    return createCanvasTexture({
      width: 160,
      height: 224,
      bg: tc.cardBg,
      draw: (ctx, w, h) => {
        ctx.strokeStyle = isActive ? tc.green : tc.border;
        ctx.lineWidth = isActive ? 3 : 1.5;
        ctx.strokeRect(1.5, 1.5, w - 3, h - 3);

        ctx.fillStyle = tc.ink;
        ctx.font = '700 28px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText(spec.num, 18, 44);

        ctx.strokeStyle = tc.border;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(18, 60);
        ctx.lineTo(w - 18, 60);
        ctx.stroke();

        ctx.fillStyle = tc.inkMuted;
        ctx.font = '700 22px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText(spec.code, 18, 96);

        ctx.fillStyle = isActive ? tc.green : tc.barMuted;
        ctx.fillRect(18, h - 36, 26, 9);

        ctx.fillStyle = tc.inkMuted;
        ctx.font = '600 13px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText('ACP', w - 48, h - 26);
      },
    }, lib);
  }

  {
    const busBase = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(2.12, 0.024, 0.34, 2, 0.004)),
      matTrackAl
    );
    busBase.position.set(0, 0.024, WALL_Z + 0.27);
    busBase.castShadow = true;
    busBase.receiveShadow = true;
    bayPayloads[3].add(busBase);

    const backplane = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(2.06, 0.068, 0.026, 2, 0.003)),
      matDark
    );
    backplane.position.set(0, 0.068, WALL_Z + 0.115);
    backplane.castShadow = true;
    bayPayloads[3].add(backplane);

    // Task Ledger & Relay Bus Bar above cartridges, anchored on twin end stanchions
    const stanchionGeo = trackGeo(new RoundedBoxGeometry(0.024, 0.16, 0.032, 2, 0.003));
    for (const sx of [-1.03, 1.03]) {
      const stanchion = new THREE.Mesh(stanchionGeo, matSteel);
      stanchion.position.set(sx, 0.112, WALL_Z + 0.22);
      stanchion.castShadow = true;
      bayPayloads[3].add(stanchion);
    }

    const relayBar = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(2.10, 0.022, 0.028, 2, 0.003)),
      matTrackAl
    );
    relayBar.position.set(0, 0.190, WALL_Z + 0.22);
    relayBar.castShadow = true;
    bayPayloads[3].add(relayBar);

    // Mechanical relay shuttle carriage riding on the bus bar
    relayShuttle = new THREE.Group();
    relayShuttle.position.set(0, 0.190, WALL_Z + 0.22);
    const shuttleBody = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(0.088, 0.034, 0.044, 2, 0.004)),
      matSteel
    );
    shuttleBody.castShadow = true;
    relayShuttle.add(shuttleBody);
    const shuttlePip = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(0.034, 0.012, 0.022, 2, 0.002)),
      matVermilion
    );
    shuttlePip.position.set(0, 0.021, 0);
    relayShuttle.add(shuttlePip);
    bayPayloads[3].add(relayShuttle);

    // 7 Modular Plug-in Harness Cartridges
    const cartGeo = trackGeo(new RoundedBoxGeometry(0.24, 0.095, 0.26, 3, 0.005));
    const faceGeo = trackGeo(new THREE.PlaneGeometry(0.20, 0.225));
    const beadGeo = trackGeo(new THREE.CylinderGeometry(0.013, 0.013, 0.010, 16));
    const pinGeo = trackGeo(new THREE.CylinderGeometry(0.007, 0.007, 0.056, 12));
    const padGeo = trackGeo(new THREE.CylinderGeometry(0.014, 0.014, 0.006, 16));

    for (let i = 0; i < HARNESS_CARTRIDGES.length; i++) {
      const x = -0.87 + i * 0.29;
      const cartHolder = new THREE.Group();
      cartHolder.position.set(x, 0, 0);
      bayPayloads[3].add(cartHolder);

      const cartMesh = new THREE.Mesh(cartGeo, matCardAl);
      cartMesh.position.set(0, 0.084, WALL_Z + 0.27);
      cartMesh.castShadow = true;
      cartMesh.receiveShadow = true;
      cartHolder.add(cartMesh);

      const activeInit = currentActiveBays.includes(i);
      const cTex = trackTex(drawCartridgeTex(HARNESS_CARTRIDGES[i], activeInit, initTC));
      const cMat = trackMat(new THREE.MeshStandardMaterial({ map: cTex, roughness: 0.45, metalness: 0.06 }));
      const cFace = new THREE.Mesh(faceGeo, cMat);
      cFace.rotation.x = -Math.PI / 2;
      cFace.position.set(0, 0.1325, WALL_Z + 0.27);
      cartHolder.add(cFace);
      cartridgeFaceEntries.push({ spec: HARNESS_CARTRIDGES[i], mat: cMat, tex: cTex, isActive: activeInit });

      // Top contact pad
      const pad = new THREE.Mesh(padGeo, matSteel);
      pad.position.set(0, 0.133, WALL_Z + 0.22);
      cartHolder.add(pad);

      // Front ceramic status bead
      const bead = new THREE.Mesh(beadGeo, activeInit ? matOlive : matCharcoal);
      bead.rotation.x = Math.PI / 2;
      bead.position.set(-0.068, 0.106, WALL_Z + 0.402);
      cartHolder.add(bead);

      // Relay contact pin hanging from bus bar above cartridge
      const contactPin = new THREE.Mesh(pinGeo, matSteel);
      contactPin.position.set(x, 0.162, WALL_Z + 0.22);
      contactPin.castShadow = true;
      bayPayloads[3].add(contactPin);

      cartridges.push({
        index: i,
        x,
        holder: cartHolder,
        bead,
        contactPin,
        targetZ: activeInit ? 0.085 : 0,
        currentZ: activeInit ? 0.085 : 0,
        targetPinY: activeInit ? 0.154 : 0.178,
        currentPinY: activeInit ? 0.154 : 0.178,
      });
    }
  }

  // =========================================================
  // 3. ORTHOGRAPHIC ARCHITECTURAL DRAFTING LINES & ANNOTATIONS
  // =========================================================
  const minorLineMat = trackMat(new THREE.LineBasicMaterial({ color: initTC.minorLine }));
  const rulerMarkerMat = trackMat(new THREE.MeshBasicMaterial({ color: initTC.orange }));
  let rulerActiveMarker;
  const wallAnnotationEntries = [];
  let dimLabelEntry;

  function drawAnnotationTex(ann, tc) {
    const accent = tc[ann.role] || tc.ink;
    return createCanvasTexture({
      width: 320,
      height: 80,
      bg: null,
      draw: (ctx) => {
        ctx.textAlign = 'right';
        ctx.fillStyle = accent;
        ctx.font = '700 18px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText(`${ann.num}  ${ann.title}`, 308, 32);
        ctx.fillStyle = tc.inkMuted;
        ctx.font = '500 14px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText(ann.sub, 308, 56);
      },
    }, lib);
  }

  function drawDimLabelTex(tc) {
    return createCanvasTexture({
      width: 480,
      height: 52,
      bg: null,
      draw: (ctx, w, h) => {
        ctx.fillStyle = tc.inkMuted;
        ctx.textAlign = 'center';
        ctx.font = '600 15px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText('VITSŒ 606 E-TRACK SYSTEM · 2-BAY ELEVATION', w / 2, h / 2 + 5);
      },
    }, lib);
  }

  {
    const majorPts = [];
    const minorPts = [];
    const addSeg = (arr, x1, y1, z1, x2, y2, z2) => arr.push(x1, y1, z1, x2, y2, z2);

    const rulerX = -1.32;
    addSeg(majorPts, rulerX, 0.02, WALL_Z + 0.015, rulerX, 2.02, WALL_Z + 0.015);

    for (const by of BAY_YS) {
      addSeg(majorPts, rulerX - 0.09, by, WALL_Z + 0.015, -1.14, by, WALL_Z + 0.015);
      addSeg(minorPts, -1.14, by, WALL_Z + 0.015, -1.14, by, WALL_Z + 0.50);
    }

    for (let y = 0.06; y <= 1.98; y += 0.075) {
      const isMajorTick = Math.abs((y - 0.28) % 0.47) < 0.04;
      const len = isMajorTick ? 0.065 : 0.035;
      addSeg(minorPts, rulerX - len, y, WALL_Z + 0.015, rulerX, y, WALL_Z + 0.015);
    }

    const dimY = 2.02;
    addSeg(majorPts, -1.04, dimY, WALL_Z + 0.015, 1.04, dimY, WALL_Z + 0.015);
    for (const tx of TRACK_XS) {
      addSeg(majorPts, tx, 1.98, WALL_Z + 0.015, tx, dimY + 0.04, WALL_Z + 0.015);
      addSeg(majorPts, tx - 0.04, dimY - 0.04, WALL_Z + 0.015, tx + 0.04, dimY + 0.04, WALL_Z + 0.015);
    }

    // Registration crosshairs
    for (const [cx, cy] of [[-1.32, 2.02], [1.20, 2.02], [1.20, 0.04], [-1.32, 0.04]]) {
      addSeg(majorPts, cx - 0.045, cy, WALL_Z + 0.012, cx + 0.045, cy, WALL_Z + 0.012);
      addSeg(majorPts, cx, cy - 0.045, WALL_Z + 0.012, cx, cy + 0.045, WALL_Z + 0.012);
    }

    const majorGeo = trackGeo(new THREE.BufferGeometry());
    majorGeo.setAttribute('position', new THREE.Float32BufferAttribute(majorPts, 3));
    wallRoot.add(new THREE.LineSegments(majorGeo, matDraftingMajor));

    const minorGeo = trackGeo(new THREE.BufferGeometry());
    minorGeo.setAttribute('position', new THREE.Float32BufferAttribute(minorPts, 3));
    wallRoot.add(new THREE.LineSegments(minorGeo, minorLineMat));

    // Active gate registration marker sliding along the ruler
    rulerActiveMarker = new THREE.Mesh(
      trackGeo(new THREE.BoxGeometry(0.036, 0.036, 0.012)),
      rulerMarkerMat
    );
    rulerActiveMarker.position.set(rulerX, BAY_YS[0], WALL_Z + 0.022);
    wallRoot.add(rulerActiveMarker);

    const annGeo = trackGeo(new THREE.PlaneGeometry(0.54, 0.14));
    for (const ann of WALL_ANNOTATIONS) {
      const tex = trackTex(drawAnnotationTex(ann, initTC));
      const mat = trackMat(new THREE.MeshBasicMaterial({ map: tex, transparent: true }));
      const plane = new THREE.Mesh(annGeo, mat);
      plane.position.set(-1.60, ann.y, WALL_Z + 0.014);
      wallRoot.add(plane);
      wallAnnotationEntries.push({ ann, mat, tex });
    }

    const dTex = trackTex(drawDimLabelTex(initTC));
    const dMat = trackMat(new THREE.MeshBasicMaterial({ map: dTex, transparent: true }));
    const dPlane = new THREE.Mesh(trackGeo(new THREE.PlaneGeometry(1.42, 0.13)), dMat);
    dPlane.position.set(0, 2.085, WALL_Z + 0.014);
    wallRoot.add(dPlane);
    dimLabelEntry = { mat: dMat, tex: dTex };
  }

  // =========================================================
  // STATE APPLICATION (FATES, GATES, ACP BAYS, THEME)
  // =========================================================
  function applyLamellaLayout(instant = false) {
    const tc = getThemeColors(currentTheme, palette);
    const toneA = new THREE.Color(tc.isDark ? 0x6c6e66 : 0xdedcd4);
    const toneB = new THREE.Color(tc.isDark ? 0x565851 : 0xc8c6bd);
    const toneC = new THREE.Color(tc.isDark ? 0x454741 : 0xb6b3aa);
    const toneRed = new THREE.Color(tc.red);
    const toneBlue = new THREE.Color(tc.blue);
    const tmpColor = new THREE.Color();

    for (let k = 0; k < LAMELLA_COUNT; k++) {
      const wave = 0.70 + 0.30 * Math.abs(Math.sin(k * 0.37) * Math.cos(k * 0.13));
      let targetH = wave;
      if (currentFateMode === 1) {
        // Naive raw flood: full saturation overflowing comb height
        targetH = 1.24 + 0.24 * Math.abs(Math.sin(k * 0.51));
        tmpColor.copy(k % 3 === 0 ? toneRed : toneC);
      } else if (currentFateMode === 2) {
        // Head + Tail truncation: only outer 14 head/tail lamellas stand, center collapses to zero!
        const isEdge = k < 14 || k >= LAMELLA_COUNT - 14;
        targetH = isEdge ? wave * 0.92 : 0.04;
        tmpColor.copy(isEdge ? (k % 2 === 0 ? toneA : toneB) : toneC);
      } else {
        // Straitjacket: calm disk archive, single cobalt index lamella near 71% (L14,238)
        targetH = wave;
        if (k === 85) tmpColor.copy(toneBlue);
        else tmpColor.copy(k % 7 === 0 ? toneC : k % 2 === 0 ? toneA : toneB);
      }

      lamellaTargets[k] = targetH;
      if (instant) lamellaCurrent[k] = targetH;

      const s = lamellaCurrent[k];
      const t = k / (LAMELLA_COUNT - 1);
      const x = -0.96 + t * 1.72;
      const h = 0.145 * s;
      dummy.position.set(x, 0.033 + h / 2, WALL_Z + 0.27);
      dummy.rotation.set(0, 0, 0);
      dummy.scale.set(1, s, 1);
      dummy.updateMatrix();
      lamellaMesh.setMatrixAt(k, dummy.matrix);
      lamellaMesh.setColorAt(k, tmpColor);
    }
    lamellaMesh.instanceMatrix.needsUpdate = true;
    if (lamellaMesh.instanceColor) lamellaMesh.instanceColor.needsUpdate = true;
  }

  function setFateMode(modeIndex) {
    currentFateMode = THREE.MathUtils.clamp(Number(modeIndex) || 0, 0, 2);
    if (currentFateMode === 2) {
      // Quiet needle lost in center truncation
      pinTargetY = -0.025;
    } else if (currentFateMode === 1) {
      // Buried in flood
      pinTargetY = 0.025;
    } else {
      pinTargetY = 0.046;
    }
    applyLamellaLayout(false);
  }

  function setActiveGate(gateIndex) {
    currentActiveGate = THREE.MathUtils.clamp(Number(gateIndex) || 0, 0, 3);
    for (let i = 0; i < 4; i++) {
      baySlideZ[i] = i === currentActiveGate ? 0.075 : 0;
    }
  }

  function setActiveBays(bayIndices) {
    const activeSet = new Set(Array.isArray(bayIndices) ? bayIndices : []);
    currentActiveBays = Array.from(activeSet);
    const tc = getThemeColors(currentTheme, palette);

    for (let i = 0; i < cartridges.length; i++) {
      const c = cartridges[i];
      const active = activeSet.has(i);
      c.targetZ = active ? 0.095 : 0;
      c.targetPinY = active ? 0.154 : 0.178;
      c.bead.material = active ? matOlive : matCharcoal;

      const entry = cartridgeFaceEntries[i];
      if (entry && entry.isActive !== active) {
        entry.isActive = active;
        const newTex = trackTex(drawCartridgeTex(entry.spec, active, tc));
        entry.mat.map = newTex;
        entry.mat.needsUpdate = true;
        entry.tex.dispose();
        entry.tex = newTex;
      }
    }

    if (currentActiveBays.length > 0) {
      const leadIdx = THREE.MathUtils.clamp(currentActiveBays[0], 0, 6);
      relayShuttleTargetX = -0.87 + leadIdx * 0.29;
    }
  }

  function update(dt, _elapsed, motionEnabled = true) {
    const alpha = motionEnabled ? 1 - Math.exp(-8.5 * Math.min(dt, 0.05)) : 1;

    // Bay shelf payload slide on active gate
    for (let i = 0; i < 4; i++) {
      bayPayloads[i].position.z = THREE.MathUtils.lerp(bayPayloads[i].position.z, baySlideZ[i], alpha);
    }

    // Active gate marker on vertical ruler
    const targetMarkerY = BAY_YS[currentActiveGate];
    rulerActiveMarker.position.y = THREE.MathUtils.lerp(rulerActiveMarker.position.y, targetMarkerY, alpha);

    // Bay 01 lamella heights
    let lamDirty = false;
    for (let k = 0; k < LAMELLA_COUNT; k++) {
      const diff = lamellaTargets[k] - lamellaCurrent[k];
      if (Math.abs(diff) > 0.001) {
        lamellaCurrent[k] += diff * alpha;
        const s = lamellaCurrent[k];
        const t = k / (LAMELLA_COUNT - 1);
        const x = -0.96 + t * 1.72;
        const h = 0.145 * s;
        dummy.position.set(x, 0.033 + h / 2, WALL_Z + 0.27);
        dummy.rotation.set(0, 0, 0);
        dummy.scale.set(1, s, 1);
        dummy.updateMatrix();
        lamellaMesh.setMatrixAt(k, dummy.matrix);
        lamDirty = true;
      }
    }
    if (lamDirty) lamellaMesh.instanceMatrix.needsUpdate = true;

    // Bay 03 vermilion needle pin height & visibility
    pinCurrentY = THREE.MathUtils.lerp(pinCurrentY, pinTargetY, alpha);
    pinGroup.position.y = pinCurrentY;
    pinGroup.visible = pinCurrentY > -0.012;

    // Bay 04 ACP cartridge slide & relay pins + shuttle carriage
    for (const c of cartridges) {
      c.currentZ = THREE.MathUtils.lerp(c.currentZ, c.targetZ, alpha);
      c.holder.position.z = c.currentZ;
      c.currentPinY = THREE.MathUtils.lerp(c.currentPinY, c.targetPinY, alpha);
      c.contactPin.position.y = c.currentPinY;
    }
    relayShuttleCurrentX = THREE.MathUtils.lerp(relayShuttleCurrentX, relayShuttleTargetX, alpha);
    relayShuttle.position.x = relayShuttleCurrentX;
  }

  function setTheme(theme) {
    currentTheme = theme === 'dark' ? 'dark' : 'light';
    const tc = getThemeColors(currentTheme, palette);
    wallShadowMat.opacity = tc.shadowOpacity;
    minorLineMat.color.setHex(tc.minorLine);
    rulerMarkerMat.color.set(tc.orange);

    for (const entry of fasciaEntries) {
      const nextTex = trackTex(drawFasciaTex(entry.spec, tc));
      entry.mat.map = nextTex;
      entry.mat.needsUpdate = true;
      entry.tex.dispose();
      entry.tex = nextTex;
    }

    const nextDigestTex = trackTex(drawDigestTex(tc));
    digestFaceMat.map = nextDigestTex;
    digestFaceMat.needsUpdate = true;
    digestFaceTex.dispose();
    digestFaceTex = nextDigestTex;

    for (const entry of cartridgeFaceEntries) {
      const nextCTex = trackTex(drawCartridgeTex(entry.spec, entry.isActive, tc));
      entry.mat.map = nextCTex;
      entry.mat.needsUpdate = true;
      entry.tex.dispose();
      entry.tex = nextCTex;
    }

    for (const entry of wallAnnotationEntries) {
      const nextATex = trackTex(drawAnnotationTex(entry.ann, tc));
      entry.mat.map = nextATex;
      entry.mat.needsUpdate = true;
      entry.tex.dispose();
      entry.tex = nextATex;
    }

    const nextDimTex = trackTex(drawDimLabelTex(tc));
    dimLabelEntry.mat.map = nextDimTex;
    dimLabelEntry.mat.needsUpdate = true;
    dimLabelEntry.tex.dispose();
    dimLabelEntry.tex = nextDimTex;

    applyLamellaLayout(true);
  }

  function dispose() {
    for (const g of ownedGeos) g.dispose();
    for (const m of ownedMats) m.dispose();
    for (const t of ownedTexs) t.dispose();
  }

  // Initialize deterministic state
  applyLamellaLayout(true);
  setActiveBays(currentActiveBays);
  update(1, 0, false);

  return {
    group,
    setActiveBays,
    setFateMode,
    setActiveGate,
    update,
    setTheme,
    dispose,
  };
}
