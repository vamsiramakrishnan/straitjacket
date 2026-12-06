import * as THREE from 'three';
import { RoundedBoxGeometry } from 'three/examples/jsm/geometries/RoundedBoxGeometry.js';

const SCENARIO_LABELS = [
  { top: 'SCENARIO 01 · INSERT ABOVE', mid: 'L49:51@07407f1c → L51:53', sub: '478 RELOCATED · 0 WRONG', role: 'green' },
  { top: 'SCENARIO 02 · DELETE ABOVE', mid: 'L49:51@07407f1c → L46:48', sub: '480 RELOCATED · 0 WRONG', role: 'green' },
  { top: 'SCENARIO 03 · MOVE SPAN', mid: 'L49:51@07407f1c → L118:120', sub: '480 RELOCATED · 0 WRONG', role: 'blue' },
  { top: 'SCENARIO 04 · REWRITE SPAN', mid: 'ACTION = REFRESH_AND_REPLAN', sub: '466 REFUSED · 0 WRONG', role: 'orange' },
];

function getThemeColors(theme, palette = {}) {
  const isDark = theme === 'dark';
  return {
    isDark,
    paper: isDark ? (palette.chassis || '#262724') : '#F3F1EB',
    paperAlt: isDark ? (palette.chassisAlt || '#2F302C') : '#EBE9E2',
    border: isDark ? '#43453F' : '#C9C6BC',
    ink: isDark ? (palette.ink || '#EAE7E0') : (palette.ink || '#141413'),
    inkMuted: isDark ? '#A8A49B' : '#52514D',
    orange: isDark ? (palette.orange || '#E86A33') : (palette.orange || '#C23B16'),
    blue: isDark ? (palette.blue || '#6EA4D6') : (palette.blue || '#1D4E7A'),
    green: isDark ? (palette.green || '#4EA876') : (palette.green || '#1F5C3A'),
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

/**
 * Vitsœ E-Track Wall-Mounted Braun Atelier Vernier Anchor Caliper.
 */
export function createAtelierVernierCaliper(lib) {
  const mats = lib?.materials || {};
  const palette = lib?.palette || {};

  const matTrackAl = mats.satinAluminum || new THREE.MeshStandardMaterial({ color: 0xc9c7bf, metalness: 0.78, roughness: 0.28 });
  const matBrushed = mats.brushedAluminum || new THREE.MeshStandardMaterial({ color: 0xd5d3cd, metalness: 0.74, roughness: 0.28 });
  const matEnamel = mats.enamel || new THREE.MeshStandardMaterial({ color: 0xf6f4ef, metalness: 0.06, roughness: 0.42 });
  const matEnamelAlt = mats.enamelSecondary || new THREE.MeshStandardMaterial({ color: 0xe6e4dd, metalness: 0.25, roughness: 0.38 });
  const matSteel = mats.machinedSteel || new THREE.MeshStandardMaterial({ color: 0x666560, metalness: 0.85, roughness: 0.24 });
  const matDark = mats.darkRecess || new THREE.MeshStandardMaterial({ color: 0x242422, metalness: 0.32, roughness: 0.65 });
  const matCharcoal = mats.matteCharcoal || new THREE.MeshStandardMaterial({ color: 0x343430, metalness: 0.22, roughness: 0.62 });
  const matRubber = mats.rubberFoot || new THREE.MeshStandardMaterial({ color: 0x1e1e1c, metalness: 0.04, roughness: 0.88 });
  const matLens = mats.smokedAcrylic || new THREE.MeshPhysicalMaterial({
    color: 0xd8dfd8,
    transparent: true,
    opacity: 0.34,
    roughness: 0.12,
    metalness: 0.05,
    ior: 1.49,
  });
  const matOrange = mats.orangeCap || new THREE.MeshStandardMaterial({ color: 0xc23b16, metalness: 0.2, roughness: 0.36 });
  const matBlue = mats.blueCap || new THREE.MeshStandardMaterial({ color: 0x1d4e7a, metalness: 0.28, roughness: 0.36 });
  const matGreen = mats.greenCap || new THREE.MeshStandardMaterial({ color: 0x1f5c3a, metalness: 0.26, roughness: 0.38 });
  const matDraftingMajor = mats.draftingLine || new THREE.LineBasicMaterial({ color: 0x9a9890 });

  const ownedGeos = [];
  const ownedMats = [];
  const ownedTexs = [];
  const trackGeo = (g) => { ownedGeos.push(g); return g; };
  const trackMat = (m) => { ownedMats.push(m); return m; };
  const trackTex = (t) => { ownedTexs.push(t); return t; };

  let currentTheme = lib?.theme || 'light';
  let currentScenarioIdx = 0;
  let currentShiftOffset = 0.34;
  let currentIsRefused = false;

  const group = new THREE.Group();
  group.name = 'AtelierVernierCaliper';

  const WALL_Z = -0.26;

  // Compact ShadowMaterial wall backing inside 3.32 x 1.94
  const wallShadowMat = trackMat(new THREE.ShadowMaterial({ color: 0x1c1b18, opacity: 0.12 }));
  const wallPlane = new THREE.Mesh(trackGeo(new THREE.PlaneGeometry(3.24, 1.92)), wallShadowMat);
  wallPlane.position.set(0, 0.96, WALL_Z - 0.005);
  wallPlane.receiveShadow = true;
  group.add(wallPlane);

  // =========================================================
  // 1. VITSŒ E-TRACK WALL STUBS + ARCHITECTURAL DRAFTING FEET
  // =========================================================
  const TRACK_XS = [-1.04, 1.04];
  const eTrackGeo = trackGeo(createETrackGeometry(1.78));
  const shoeGeo = trackGeo(new RoundedBoxGeometry(0.086, 0.016, 0.056, 2, 0.003));

  for (const tx of TRACK_XS) {
    const track = new THREE.Mesh(eTrackGeo, matTrackAl);
    track.position.set(tx, 0.008, WALL_Z);
    track.castShadow = true;
    track.receiveShadow = true;
    group.add(track);

    const shoe = new THREE.Mesh(shoeGeo, matSteel);
    shoe.position.set(tx, 0.008, WALL_Z + 0.02);
    shoe.castShadow = true;
    group.add(shoe);

    // Wall bracket arms connecting track to metrology rail at y = 0.68
    const arm = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(0.026, 0.055, 0.28, 2, 0.003)),
      matBrushed
    );
    arm.position.set(tx, 0.68, WALL_Z + 0.14);
    arm.castShadow = true;
    group.add(arm);

    const lockPin = new THREE.Mesh(
      trackGeo(new THREE.CylinderGeometry(0.008, 0.008, 0.042, 12)).rotateZ(Math.PI / 2),
      matSteel
    );
    lockPin.position.set(tx, 0.72, WALL_Z + 0.026);
    group.add(lockPin);

    // Angled architectural drafting support legs touching y = 0
    const leg = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(0.044, 0.70, 0.046, 2, 0.004)),
      matSteel
    );
    leg.position.set(tx, 0.35, 0.06);
    leg.rotation.x = 0.08;
    leg.castShadow = true;
    leg.receiveShadow = true;
    group.add(leg);

    const footPad = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(0.095, 0.024, 0.22, 2, 0.004)),
      matRubber
    );
    footPad.position.set(tx, 0.012, 0.08);
    footPad.castShadow = true;
    footPad.receiveShadow = true;
    group.add(footPad);
  }

  // Instanced E-track slots
  const SLOTS_PER_TRACK = 28;
  const slotGeo = trackGeo(new THREE.BoxGeometry(0.011, 0.036, 0.008));
  const slotInst = new THREE.InstancedMesh(slotGeo, matDark, TRACK_XS.length * SLOTS_PER_TRACK);
  const dummy = new THREE.Object3D();
  let sIdx = 0;
  for (const tx of TRACK_XS) {
    for (let i = 0; i < SLOTS_PER_TRACK; i++) {
      const y = 0.08 + i * (1.64 / (SLOTS_PER_TRACK - 1));
      dummy.position.set(tx, y, WALL_Z + 0.026);
      dummy.rotation.set(0, 0, 0);
      dummy.scale.set(1, 1, 1);
      dummy.updateMatrix();
      slotInst.setMatrixAt(sIdx++, dummy.matrix);
    }
  }
  slotInst.instanceMatrix.needsUpdate = true;
  group.add(slotInst);

  // =========================================================
  // 2. WALL-MOUNTED ARCHITECTURAL SPECIFICATION PLATE (ABOVE RAIL)
  // =========================================================
  let specPlateMat;
  let specPlateTex;

  function drawSpecPlateTex(scIdx, tc) {
    const sc = SCENARIO_LABELS[scIdx] || SCENARIO_LABELS[0];
    const accent = tc[sc.role] || tc.green;
    return createCanvasTexture({
      width: 768,
      height: 176,
      bg: tc.paper,
      draw: (ctx, w, h) => {
        ctx.strokeStyle = tc.border;
        ctx.lineWidth = 2;
        ctx.strokeRect(1, 1, w - 2, h - 2);

        ctx.fillStyle = accent;
        ctx.fillRect(20, 22, 10, h - 44);

        ctx.fillStyle = accent;
        ctx.font = '700 22px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText(sc.top, 46, 48);

        ctx.fillStyle = tc.ink;
        ctx.font = '700 32px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText(sc.mid, 46, 102);

        ctx.fillStyle = tc.inkMuted;
        ctx.font = '600 20px "JetBrains Mono", ui-monospace, monospace';
        ctx.fillText(sc.sub, 46, 144);
      },
    }, lib);
  }

  const initTC = getThemeColors(currentTheme, palette);
  {
    const backing = new THREE.Mesh(
      trackGeo(new RoundedBoxGeometry(2.26, 0.44, 0.024, 2, 0.004)),
      matEnamelAlt
    );
    backing.position.set(0, 1.38, WALL_Z + 0.045);
    backing.castShadow = true;
    backing.receiveShadow = true;
    group.add(backing);

    specPlateTex = trackTex(drawSpecPlateTex(currentScenarioIdx, initTC));
    specPlateMat = trackMat(new THREE.MeshStandardMaterial({ map: specPlateTex, roughness: 0.48, metalness: 0.05 }));
    const specFace = new THREE.Mesh(trackGeo(new THREE.PlaneGeometry(2.18, 0.39)), specPlateMat);
    specFace.position.set(0, 1.38, WALL_Z + 0.059);
    group.add(specFace);
  }

  // =========================================================
  // 3. HORIZONTAL METROLOGY RAIL + RULER BEAM + 24 LINE-PLATES
  // =========================================================
  const RAIL_Y = 0.72;
  const railChassis = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(3.06, 0.16, 0.54, 3, 0.008)),
    matEnamel
  );
  railChassis.position.set(0, RAIL_Y, 0.04);
  railChassis.castShadow = true;
  railChassis.receiveShadow = true;
  group.add(railChassis);

  // Dark parting shadow gap along rail waist
  const waistGap = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(3.07, 0.014, 0.55, 2, 0.002)),
    matDark
  );
  waistGap.position.set(0, RAIL_Y - 0.02, 0.04);
  group.add(waistGap);

  // Brushed aluminum top deck surface
  const topDeck = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(2.96, 0.022, 0.48, 2, 0.004)),
    matBrushed
  );
  topDeck.position.set(0, RAIL_Y + 0.084, 0.04);
  topDeck.castShadow = true;
  topDeck.receiveShadow = true;
  group.add(topDeck);

  // High-DPI silkscreened Ruler Beam (L001..L140) along front apron of rail
  let rulerMat;
  let rulerTex;

  function drawRulerTex(tc) {
    return createCanvasTexture({
      width: 1024,
      height: 80,
      bg: tc.paperAlt,
      draw: (ctx, w, h) => {
        ctx.strokeStyle = tc.border;
        ctx.lineWidth = 1.5;
        ctx.strokeRect(1, 1, w - 2, h - 2);

        const x0 = 28;
        const x1 = w - 28;
        const span = x1 - x0;

        for (let i = 0; i <= 70; i++) {
          const x = x0 + (i / 70) * span;
          const isMajor = i % 10 === 0;
          const isMid = i % 5 === 0;
          const tickH = isMajor ? 22 : isMid ? 14 : 8;
          ctx.strokeStyle = isMajor ? tc.ink : tc.inkMuted;
          ctx.lineWidth = isMajor ? 2 : 1;
          ctx.beginPath();
          ctx.moveTo(x, 4);
          ctx.lineTo(x, 4 + tickH);
          ctx.stroke();

          if (isMajor) {
            const lineNum = i === 0 ? 1 : i * 2;
            const lbl = `L${String(lineNum).padStart(3, '0')}`;
            ctx.fillStyle = tc.ink;
            ctx.font = '700 13px "JetBrains Mono", ui-monospace, monospace';
            ctx.textAlign = 'center';
            ctx.fillText(lbl, x, 46);
          }
        }

        ctx.fillStyle = tc.orange;
        ctx.font = '700 12px "JetBrains Mono", ui-monospace, monospace';
        ctx.textAlign = 'right';
        ctx.fillText('ANCHOR HASH @07407f1c · 0 / 1,920 WRONG', w - 28, 68);
      },
    }, lib);
  }

  rulerTex = trackTex(drawRulerTex(initTC));
  rulerMat = trackMat(new THREE.MeshStandardMaterial({ map: rulerTex, roughness: 0.45, metalness: 0.08 }));
  const rulerBeam = new THREE.Mesh(trackGeo(new THREE.PlaneGeometry(2.86, 0.13)), rulerMat);
  rulerBeam.rotation.x = -Math.PI / 2;
  rulerBeam.position.set(0, RAIL_Y + 0.096, 0.21);
  rulerBeam.receiveShadow = true;
  group.add(rulerBeam);

  // Recessed anodized code-block channel with 24 machined aluminum line-plates
  const channelRecess = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(2.86, 0.026, 0.18, 2, 0.003)),
    matDark
  );
  channelRecess.position.set(0, RAIL_Y + 0.088, 0.01);
  channelRecess.receiveShadow = true;
  group.add(channelRecess);

  const PLATE_COUNT = 24;
  const plateGeo = trackGeo(new RoundedBoxGeometry(0.095, 0.028, 0.15, 2, 0.003));
  const plateMat = trackMat(new THREE.MeshStandardMaterial({
    color: 0xffffff,
    metalness: 0.48,
    roughness: 0.34,
  }));
  const plateInst = new THREE.InstancedMesh(plateGeo, plateMat, PLATE_COUNT);
  plateInst.castShadow = true;
  plateInst.receiveShadow = true;
  group.add(plateInst);

  // =========================================================
  // 4. TWIN GUIDE RODS + SLIDING VERNIER CALIPER CARRIAGE
  // =========================================================
  const endBlockGeo = trackGeo(new RoundedBoxGeometry(0.075, 0.078, 0.46, 2, 0.004));
  for (const ex of [-1.46, 1.46]) {
    const endBlock = new THREE.Mesh(endBlockGeo, matSteel);
    endBlock.position.set(ex, RAIL_Y + 0.118, 0.04);
    endBlock.castShadow = true;
    endBlock.receiveShadow = true;
    group.add(endBlock);
  }

  const guideRodGeo = trackGeo(new THREE.CylinderGeometry(0.010, 0.010, 2.90, 16));
  guideRodGeo.rotateZ(Math.PI / 2);
  for (const rz of [-0.14, 0.14]) {
    const rod = new THREE.Mesh(guideRodGeo, matSteel);
    rod.position.set(0, RAIL_Y + 0.125, rz);
    rod.castShadow = true;
    group.add(rod);
  }

  // Sliding Vernier Caliper Carriage
  const carriage = new THREE.Group();
  carriage.position.set(0, RAIL_Y + 0.125, 0.02);
  group.add(carriage);

  // Machined steel bridge frame
  const bridge = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(0.42, 0.056, 0.38, 3, 0.006)),
    matSteel
  );
  bridge.position.set(0, 0.018, 0);
  bridge.castShadow = true;
  bridge.receiveShadow = true;
  carriage.add(bridge);

  // Recessed lens window opening + smoked acrylic magnifier pane + orange hairline reticle
  const lensFrame = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(0.30, 0.022, 0.24, 2, 0.003)),
    matCharcoal
  );
  lensFrame.position.set(0, 0.044, 0.02);
  carriage.add(lensFrame);

  const magnifierLens = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(0.26, 0.016, 0.20, 2, 0.002)),
    matLens
  );
  magnifierLens.position.set(0, 0.052, 0.02);
  carriage.add(magnifierLens);

  const hairlineCursor = new THREE.Mesh(
    trackGeo(new THREE.BoxGeometry(0.006, 0.006, 0.21)),
    matOrange
  );
  hairlineCursor.position.set(0, 0.061, 0.02);
  carriage.add(hairlineCursor);

  // Knurled thumbscrew (LatheGeometry + fluted ribs)
  const lathePts = [
    new THREE.Vector2(0.0, 0.0),
    new THREE.Vector2(0.014, 0.0),
    new THREE.Vector2(0.014, 0.025),
    new THREE.Vector2(0.032, 0.030),
    new THREE.Vector2(0.032, 0.058),
    new THREE.Vector2(0.0, 0.058),
  ];
  const thumbGeo = trackGeo(new THREE.LatheGeometry(lathePts, 28));
  const thumbWheel = new THREE.Mesh(thumbGeo, matBrushed);
  thumbWheel.position.set(0.145, 0.046, -0.11);
  thumbWheel.castShadow = true;
  carriage.add(thumbWheel);

  // Calibrated left & right steel jaw prongs clamping the target 3-line block
  const jawGeo = trackGeo(new RoundedBoxGeometry(0.036, 0.048, 0.20, 2, 0.003));
  const jawLeft = new THREE.Mesh(jawGeo, matBrushed);
  jawLeft.position.set(-0.17, -0.028, -0.01);
  jawLeft.castShadow = true;
  carriage.add(jawLeft);

  const jawRight = new THREE.Mesh(jawGeo, matBrushed);
  jawRight.position.set(0.17, -0.028, -0.01);
  jawRight.castShadow = true;
  carriage.add(jawRight);

  // Ceramic verification bead seated on carriage top
  const statusBead = new THREE.Mesh(
    trackGeo(new THREE.CylinderGeometry(0.022, 0.024, 0.016, 20)),
    matGreen
  );
  statusBead.position.set(-0.145, 0.054, -0.11);
  statusBead.castShadow = true;
  carriage.add(statusBead);

  // Physical Braun orange mechanical stop-latch (pops up when isRefused === true)
  const stopLatchGroup = new THREE.Group();
  stopLatchGroup.position.set(0, 0.036, -0.135);
  carriage.add(stopLatchGroup);

  const latchStem = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(0.036, 0.09, 0.024, 2, 0.003)),
    matSteel
  );
  latchStem.position.set(0, 0.045, 0);
  latchStem.castShadow = true;
  stopLatchGroup.add(latchStem);

  const latchCap = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(0.12, 0.045, 0.030, 2, 0.004)),
    matOrange
  );
  latchCap.position.set(0, 0.095, 0);
  latchCap.castShadow = true;
  stopLatchGroup.add(latchCap);

  let latchFlagMat;
  let latchFlagTex;
  function drawLatchFlagTex(tc) {
    return createCanvasTexture({
      width: 256,
      height: 64,
      bg: tc.orange,
      draw: (ctx, w, h) => {
        ctx.fillStyle = '#FAF9F6';
        ctx.font = '700 22px "JetBrains Mono", ui-monospace, monospace';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText('REFUSED · STOP', w / 2, h / 2 + 1);
      },
    }, lib);
  }
  latchFlagTex = trackTex(drawLatchFlagTex(initTC));
  latchFlagMat = trackMat(new THREE.MeshStandardMaterial({ map: latchFlagTex, roughness: 0.4 }));
  const latchFlag = new THREE.Mesh(trackGeo(new THREE.PlaneGeometry(0.11, 0.034)), latchFlagMat);
  latchFlag.position.set(0, 0.095, 0.016);
  stopLatchGroup.add(latchFlag);

  // =========================================================
  // 5. ARCHITECTURAL DRAFTING LINES
  // =========================================================
  const minorLineMat = trackMat(new THREE.LineBasicMaterial({ color: initTC.minorLine }));
  {
    const majorPts = [];
    const minorPts = [];
    const addSeg = (arr, x1, y1, z1, x2, y2, z2) => arr.push(x1, y1, z1, x2, y2, z2);

    // Top datum span above the two E-track stubs
    addSeg(majorPts, -1.04, 1.82, WALL_Z + 0.015, 1.04, 1.82, WALL_Z + 0.015);
    for (const tx of TRACK_XS) {
      addSeg(majorPts, tx, 1.78, WALL_Z + 0.015, tx, 1.87, WALL_Z + 0.015);
      addSeg(majorPts, tx - 0.04, 1.78, WALL_Z + 0.015, tx + 0.04, 1.86, WALL_Z + 0.015);
    }

    // Vertical ruler ticks along left track
    for (let y = 0.08; y <= 1.74; y += 0.08) {
      addSeg(minorPts, -1.24, y, WALL_Z + 0.015, -1.16, y, WALL_Z + 0.015);
    }
    addSeg(majorPts, -1.16, 0.06, WALL_Z + 0.015, -1.16, 1.78, WALL_Z + 0.015);

    const majG = trackGeo(new THREE.BufferGeometry());
    majG.setAttribute('position', new THREE.Float32BufferAttribute(majorPts, 3));
    group.add(new THREE.LineSegments(majG, matDraftingMajor));

    const minG = trackGeo(new THREE.BufferGeometry());
    minG.setAttribute('position', new THREE.Float32BufferAttribute(minorPts, 3));
    group.add(new THREE.LineSegments(minG, minorLineMat));
  }

  // =========================================================
  // STATE & ANIMATION
  // =========================================================
  let targetCarriageX = 0.34;
  let currentCarriageX = 0.34;
  let targetJawHalf = 0.165;
  let currentJawHalf = 0.165;
  let targetLatchY = -0.055;
  let currentLatchY = -0.055;

  function updateLinePlates() {
    const tc = getThemeColors(currentTheme, palette);
    const baseColor = new THREE.Color(tc.isDark ? 0x5c5e56 : 0xd9d7cf);
    const altColor = new THREE.Color(tc.isDark ? 0x4b4d46 : 0xc7c5bc);
    const hitColor = new THREE.Color(
      currentIsRefused ? tc.orange : currentScenarioIdx === 2 ? tc.blue : tc.green
    );
    const tmp = new THREE.Color();

    // Map carriage X (-0.95..+0.95) to center index among 24 plates
    const centerIdx = Math.round(((targetCarriageX + 1.32) / 2.64) * (PLATE_COUNT - 1));

    for (let i = 0; i < PLATE_COUNT; i++) {
      const x = -1.32 + (i / (PLATE_COUNT - 1)) * 2.64;
      const isTarget = Math.abs(i - centerIdx) <= 1;
      const hScale = isTarget ? (currentIsRefused ? 0.72 : 1.25) : 0.85;
      dummy.position.set(x, RAIL_Y + 0.098 + 0.014 * (hScale - 1), 0.01);
      dummy.rotation.set(0, 0, 0);
      dummy.scale.set(1, hScale, 1);
      dummy.updateMatrix();
      plateInst.setMatrixAt(i, dummy.matrix);

      tmp.copy(isTarget ? hitColor : i % 2 === 0 ? baseColor : altColor);
      plateInst.setColorAt(i, tmp);
    }
    plateInst.instanceMatrix.needsUpdate = true;
    if (plateInst.instanceColor) plateInst.instanceColor.needsUpdate = true;
  }

  function setScenario(scenarioIndex, shiftOffset = 0, isRefused = false) {
    currentScenarioIdx = THREE.MathUtils.clamp(Number(scenarioIndex) || 0, 0, 3);
    currentShiftOffset = Number.isFinite(shiftOffset) ? shiftOffset : 0;
    currentIsRefused = Boolean(isRefused);

    // Map shiftOffset cleanly inside rail travel [-0.95, +0.95]
    targetCarriageX = THREE.MathUtils.clamp(currentShiftOffset * 1.45, -0.98, 0.98);
    if (currentIsRefused) {
      targetCarriageX -= 0.14; // Stops short visibly before target block
      targetJawHalf = 0.245;   // Jaws retract outward, refusing false lock
      targetLatchY = 0.045;    // Orange mechanical stop-latch pops up!
      statusBead.material = matOrange;
    } else {
      targetJawHalf = 0.165;   // Jaws clamp cleanly around 3-line target block
      targetLatchY = -0.055;   // Stop-latch stowed flush
      statusBead.material = currentScenarioIdx === 2 ? matBlue : matGreen;
    }

    const tc = getThemeColors(currentTheme, palette);
    const nextTex = trackTex(drawSpecPlateTex(currentScenarioIdx, tc));
    specPlateMat.map = nextTex;
    specPlateMat.needsUpdate = true;
    specPlateTex.dispose();
    specPlateTex = nextTex;

    updateLinePlates();
  }

  function update(dt, _elapsed, motionEnabled = true) {
    const alpha = motionEnabled ? 1 - Math.exp(-8.0 * Math.min(dt, 0.05)) : 1;

    currentCarriageX = THREE.MathUtils.lerp(currentCarriageX, targetCarriageX, alpha);
    currentJawHalf = THREE.MathUtils.lerp(currentJawHalf, targetJawHalf, alpha);
    currentLatchY = THREE.MathUtils.lerp(currentLatchY, targetLatchY, alpha);

    carriage.position.x = currentCarriageX;
    jawLeft.position.x = -currentJawHalf;
    jawRight.position.x = currentJawHalf;
    stopLatchGroup.position.y = currentLatchY;
    stopLatchGroup.visible = currentLatchY > -0.03;

    // Proportional thumbwheel rotation as carriage glides
    thumbWheel.rotation.y = currentCarriageX * 4.5;
  }

  function setTheme(theme) {
    currentTheme = theme === 'dark' ? 'dark' : 'light';
    const tc = getThemeColors(currentTheme, palette);
    wallShadowMat.opacity = tc.shadowOpacity;
    minorLineMat.color.setHex(tc.minorLine);

    const nextSpecTex = trackTex(drawSpecPlateTex(currentScenarioIdx, tc));
    specPlateMat.map = nextSpecTex;
    specPlateMat.needsUpdate = true;
    specPlateTex.dispose();
    specPlateTex = nextSpecTex;

    const nextRulerTex = trackTex(drawRulerTex(tc));
    rulerMat.map = nextRulerTex;
    rulerMat.needsUpdate = true;
    rulerTex.dispose();
    rulerTex = nextRulerTex;

    const nextFlagTex = trackTex(drawLatchFlagTex(tc));
    latchFlagMat.map = nextFlagTex;
    latchFlagMat.needsUpdate = true;
    latchFlagTex.dispose();
    latchFlagTex = nextFlagTex;

    updateLinePlates();
  }

  function dispose() {
    for (const g of ownedGeos) g.dispose();
    for (const m of ownedMats) m.dispose();
    for (const t of ownedTexs) t.dispose();
  }

  // Initialize deterministic state
  setScenario(0, 0.34, false);
  update(1, 0, false);

  return {
    group,
    setScenario,
    update,
    setTheme,
    dispose,
  };
}
