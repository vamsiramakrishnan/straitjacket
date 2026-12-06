import * as THREE from 'three';
import { RoundedBoxGeometry } from 'three/examples/jsm/geometries/RoundedBoxGeometry.js';

const GATES = [
  { id: '01', name: 'BIRTH', cmd: 'ctx run', drumAngle: 0.20, cursorX: -0.34 },
  { id: '02', name: 'ENTRY', cmd: 'ctx pack', drumAngle: 0.78, cursorX: -0.06 },
  { id: '03', name: 'RESIDENCE', cmd: 'ctx get', drumAngle: 1.44, cursorX: 0.24 },
  { id: '04', name: 'EMISSION', cmd: 'ACP', drumAngle: 2.02, cursorX: 0.44 },
];

function getThemeColors(theme, palette = {}) {
  const isDark = theme === 'dark';
  return {
    isDark,
    deckBg: isDark ? '#32332F' : '#D9D7D1',
    drumBg: isDark ? '#252622' : '#F3F0E8',
    border: isDark ? '#4B4D46' : '#B8B4AA',
    ink: isDark ? (palette.ink || '#EAE7E0') : (palette.ink || '#1A1A18'),
    inkMuted: isDark ? '#A8A49B' : '#4E4C47',
    orange: isDark ? (palette.orange || '#E86A33') : (palette.orange || '#C23B16'),
    blue: isDark ? (palette.blue || '#6EA4D6') : (palette.blue || '#1D4E7A'),
    red: isDark ? (palette.red || '#E06055') : (palette.red || '#B03025'),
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

/**
 * Braun SK 4 + T3 Tabletop / Shelf Evidence Containment Deck.
 */
export function createSk4ContainmentDeck(lib) {
  const mats = lib?.materials || {};
  const palette = lib?.palette || {};

  const matEnamel = mats.enamel || new THREE.MeshStandardMaterial({ color: 0xf6f4ef, metalness: 0.05, roughness: 0.42 });
  const matBrushed = mats.brushedAluminum || new THREE.MeshStandardMaterial({ color: 0xd5d3cd, metalness: 0.72, roughness: 0.28 });
  const matSatin = mats.satinAluminum || new THREE.MeshStandardMaterial({ color: 0xc9c7bf, metalness: 0.78, roughness: 0.28 });
  const matSteel = mats.machinedSteel || new THREE.MeshStandardMaterial({ color: 0x666560, metalness: 0.85, roughness: 0.24 });
  const matDark = mats.darkRecess || new THREE.MeshStandardMaterial({ color: 0x242422, metalness: 0.30, roughness: 0.65 });
  const matCharcoal = mats.matteCharcoal || new THREE.MeshStandardMaterial({ color: 0x353532, metalness: 0.20, roughness: 0.62 });
  const matRubber = mats.rubberFoot || new THREE.MeshStandardMaterial({ color: 0x1d1d1b, metalness: 0.04, roughness: 0.88 });
  const matAcrylic = mats.smokedAcrylic || new THREE.MeshPhysicalMaterial({
    color: 0xd8d6ce,
    transparent: true,
    opacity: 0.28,
    roughness: 0.12,
    metalness: 0.04,
    ior: 1.49,
  });
  const matOrange = mats.orangeCap || new THREE.MeshStandardMaterial({ color: 0xc23b16, metalness: 0.18, roughness: 0.36 });

  const ownedGeos = [];
  const ownedMats = [];
  const ownedTexs = [];
  const trackGeo = (g) => { ownedGeos.push(g); return g; };
  const trackMat = (m) => { ownedMats.push(m); return m; };
  const trackTex = (t) => { ownedTexs.push(t); return t; };

  let currentTheme = lib?.theme || 'light';
  let currentFateMode = 0;
  let currentActiveGate = 0;

  const group = new THREE.Group();
  group.name = 'Sk4ContainmentDeck';

  // =========================================================
  // 1. RUBBER FEET + ENAMELED CHASSIS + PARTING GROOVE
  // =========================================================
  const footGeo = trackGeo(new THREE.CylinderGeometry(0.085, 0.095, 0.032, 24));
  for (const [fx, fz] of [[-1.30, -0.76], [1.30, -0.76], [-1.30, 0.76], [1.30, 0.76]]) {
    const foot = new THREE.Mesh(footGeo, matRubber);
    foot.position.set(fx, 0.016, fz);
    foot.castShadow = true;
    foot.receiveShadow = true;
    group.add(foot);
  }

  // Lower enameled plinth (y: 0.03 .. 0.21)
  const lowerBody = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(3.04, 0.18, 1.90, 4, 0.022)),
    matEnamel
  );
  lowerBody.position.set(0, 0.12, 0);
  lowerBody.castShadow = true;
  lowerBody.receiveShadow = true;
  group.add(lowerBody);

  // Dark recessed parting shadow groove (0.015m gap)
  const partingGroove = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(3.01, 0.018, 1.87, 3, 0.012)),
    matDark
  );
  partingGroove.position.set(0, 0.215, 0);
  group.add(partingGroove);

  // Upper enameled collar (y: 0.22 .. 0.43)
  const upperBody = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(3.06, 0.21, 1.92, 4, 0.022)),
    matEnamel
  );
  upperBody.position.set(0, 0.325, 0);
  upperBody.castShadow = true;
  upperBody.receiveShadow = true;
  group.add(upperBody);

  // =========================================================
  // 2. LEFT BRUSHED ALUMINUM CONTROL DECK + T3 LATTICE + 4 GATE SWITCHES
  // =========================================================
  const leftDeck = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(1.42, 0.032, 1.72, 2, 0.006)),
    matBrushed
  );
  leftDeck.position.set(-0.74, 0.432, 0);
  leftDeck.castShadow = true;
  leftDeck.receiveShadow = true;
  group.add(leftDeck);

  // Silkscreened deck legend overlay
  const initTC = getThemeColors(currentTheme, palette);
  let deckTex;
  let deckMat;

  function drawDeckTex(tc) {
    return createCanvasTexture({
      width: 768,
      height: 1024,
      bg: tc.deckBg,
      draw: (ctx, w, h) => {
        ctx.fillStyle = tc.ink;
        ctx.font = '700 18px "Helvetica Neue", Inter, sans-serif';
        ctx.fillText('INTAKE · 302,628 TOK', 42, 46);

        ctx.fillStyle = tc.inkMuted;
        ctx.font = '600 14px "JetBrains Mono", ui-monospace, monospace';
        ctx.textAlign = 'right';
        ctx.fillText('T3-20K', w - 42, 46);

        ctx.strokeStyle = tc.border;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(42, 540);
        ctx.lineTo(w - 42, 540);
        ctx.stroke();

        const switchXs = [132, 300, 468, 636];
        GATES.forEach((g, idx) => {
          const cx = switchXs[idx];
          ctx.fillStyle = tc.ink;
          ctx.textAlign = 'center';
          ctx.font = '700 20px "JetBrains Mono", ui-monospace, monospace';
          ctx.fillText(g.id, cx, 594);

          ctx.strokeStyle = tc.inkMuted;
          ctx.lineWidth = 1.8;
          for (let t = 0; t <= 4; t++) {
            const ty = 638 + t * 44;
            ctx.beginPath();
            ctx.moveTo(cx - 32, ty);
            ctx.lineTo(cx - 20, ty);
            ctx.moveTo(cx + 20, ty);
            ctx.lineTo(cx + 32, ty);
            ctx.stroke();
          }

          ctx.fillStyle = tc.ink;
          ctx.font = '700 16px "Helvetica Neue", Inter, sans-serif';
          ctx.fillText(g.name, cx, 878);

          ctx.fillStyle = tc.inkMuted;
          ctx.font = '600 13px "JetBrains Mono", ui-monospace, monospace';
          ctx.fillText(g.cmd, cx, 908);
        });

        ctx.fillStyle = tc.inkMuted;
        ctx.textAlign = 'left';
        ctx.font = '600 13px "Helvetica Neue", Inter, sans-serif';
        ctx.fillText('BRAUN · SK 4 / T3 CONTAINMENT DECK', 42, 976);
      },
    }, lib);
  }

  deckTex = trackTex(drawDeckTex(initTC));
  deckMat = trackMat(new THREE.MeshStandardMaterial({ map: deckTex, roughness: 0.42, metalness: 0.25 }));
  const deckPlate = new THREE.Mesh(trackGeo(new THREE.PlaneGeometry(1.36, 1.66)), deckMat);
  deckPlate.rotation.x = -Math.PI / 2;
  deckPlate.position.set(-0.74, 0.449, 0);
  deckPlate.receiveShadow = true;
  group.add(deckPlate);

  // Iconic Braun T3 circular perforation lattice (9 rows x 11 cols = 99 recessed holes)
  const COLS = 11;
  const ROWS = 9;
  const holeGeo = trackGeo(new THREE.CylinderGeometry(0.022, 0.022, 0.008, 16));
  const holeInst = new THREE.InstancedMesh(holeGeo, matDark, COLS * ROWS);
  const dummy = new THREE.Object3D();
  let hIdx = 0;
  for (let r = 0; r < ROWS; r++) {
    for (let c = 0; c < COLS; c++) {
      const hx = -1.24 + c * 0.10;
      const hz = -0.68 + r * 0.088;
      dummy.position.set(hx, 0.448, hz);
      dummy.rotation.set(0, 0, 0);
      dummy.scale.set(1, 1, 1);
      dummy.updateMatrix();
      holeInst.setMatrixAt(hIdx++, dummy.matrix);
    }
  }
  holeInst.instanceMatrix.needsUpdate = true;
  group.add(holeInst);

  // 4 Machined aluminum linear slide-gate switches
  const switchXs = [-1.21, -0.90, -0.59, -0.28];
  const slotGeo = trackGeo(new RoundedBoxGeometry(0.036, 0.012, 0.36, 2, 0.002));
  const sliderBodyGeo = trackGeo(new RoundedBoxGeometry(0.082, 0.044, 0.115, 2, 0.006));
  const sliderCapGeo = trackGeo(new RoundedBoxGeometry(0.056, 0.016, 0.036, 2, 0.003));

  const gateSliders = [];
  const gateCaps = [];
  const gateSlideTargetZ = [0.46, 0.46, 0.46, 0.46];

  for (let i = 0; i < 4; i++) {
    const sx = switchXs[i];
    const trackSlot = new THREE.Mesh(slotGeo, matDark);
    trackSlot.position.set(sx, 0.448, 0.36);
    group.add(trackSlot);

    const slider = new THREE.Group();
    slider.position.set(sx, 0.468, 0.46);
    const body = new THREE.Mesh(sliderBodyGeo, matSatin);
    body.castShadow = true;
    body.receiveShadow = true;
    slider.add(body);

    const cap = new THREE.Mesh(sliderCapGeo, i === 0 ? matOrange : matCharcoal);
    cap.position.set(0, 0.024, 0);
    cap.castShadow = true;
    slider.add(cap);

    group.add(slider);
    gateSliders.push(slider);
    gateCaps.push(cap);
  }

  // =========================================================
  // 3. RIGHT DEEP DARK RECESSED METERING BAY + 48 LAMELLA BARS + VERNIER DRUM + BRIDGE RAIL
  // =========================================================
  const rightBayRecess = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(1.34, 0.042, 1.70, 2, 0.006)),
    matDark
  );
  rightBayRecess.position.set(0.74, 0.422, 0);
  rightBayRecess.receiveShadow = true;
  group.add(rightBayRecess);

  // Brushed aluminum framing trim around metering bay
  const bayRimTop = new THREE.Mesh(trackGeo(new RoundedBoxGeometry(1.36, 0.022, 0.06, 2, 0.004)), matBrushed);
  bayRimTop.position.set(0.74, 0.445, -0.82);
  bayRimTop.castShadow = true;
  group.add(bayRimTop);

  // Cylindrical Vernier Drum at rear of metering bay
  let drumTex;
  let drumMat;
  function drawDrumTex(tc) {
    return createCanvasTexture({
      width: 1024,
      height: 256,
      bg: tc.drumBg,
      draw: (ctx, w, h) => {
        ctx.strokeStyle = tc.border;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(0, 56);
        ctx.lineTo(w, 56);
        ctx.moveTo(0, 200);
        ctx.lineTo(w, 200);
        ctx.stroke();

        for (let i = 0; i < 120; i++) {
          const x = (i / 120) * w;
          const isMaj = i % 10 === 0;
          const isMid = i % 5 === 0;
          const len = isMaj ? 28 : isMid ? 18 : 10;
          ctx.strokeStyle = isMaj ? tc.ink : tc.inkMuted;
          ctx.lineWidth = isMaj ? 2 : 1;
          ctx.beginPath();
          ctx.moveTo(x, 56);
          ctx.lineTo(x, 56 + len);
          ctx.moveTo(x, 200);
          ctx.lineTo(x, 200 - len);
          ctx.stroke();
        }

        const labels = [
          { x: 0.08, t: '0' },
          { x: 0.22, t: '531 TOK' },
          { x: 0.39, t: '60K' },
          { x: 0.56, t: '120K' },
          { x: 0.73, t: '180K' },
          { x: 0.90, t: '302,628' },
        ];
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        for (const l of labels) {
          const px = l.x * w;
          const isTarget = l.t === '531 TOK';
          ctx.fillStyle = isTarget ? tc.orange : tc.ink;
          ctx.font = isTarget ? '700 18px "JetBrains Mono", ui-monospace, monospace' : '600 16px "JetBrains Mono", ui-monospace, monospace';
          ctx.fillText(l.t, px, 118);
          if (isTarget) {
            ctx.font = '700 13px "JetBrains Mono", ui-monospace, monospace';
            ctx.fillText('L14,238', px, 148);
          }
        }
      },
    }, lib);
  }

  drumTex = trackTex(drawDrumTex(initTC));
  drumMat = trackMat(new THREE.MeshStandardMaterial({ map: drumTex, roughness: 0.38, metalness: 0.14 }));
  const vernierDrum = new THREE.Mesh(
    trackGeo(new THREE.CylinderGeometry(0.11, 0.11, 1.12, 36)).rotateZ(Math.PI / 2),
    drumMat
  );
  vernierDrum.position.set(0.74, 0.452, -0.52);
  vernierDrum.castShadow = true;
  vernierDrum.receiveShadow = true;
  group.add(vernierDrum);

  // 48 Anodized lamella bars inside metering bay
  const BAR_COUNT = 48;
  const barTargetH = new Float32Array(BAR_COUNT);
  const barCurrentH = new Float32Array(BAR_COUNT);
  const barGeo = trackGeo(new THREE.BoxGeometry(0.017, 0.16, 0.48));
  const barMat = trackMat(new THREE.MeshStandardMaterial({
    color: 0xffffff,
    metalness: 0.46,
    roughness: 0.34,
  }));
  const barInst = new THREE.InstancedMesh(barGeo, barMat, BAR_COUNT);
  barInst.castShadow = true;
  barInst.receiveShadow = true;
  group.add(barInst);

  // Machined brushed-steel bridge rail spanning the metering bay on twin end-pillars (zero floating parts)
  const pillarGeo = trackGeo(new RoundedBoxGeometry(0.044, 0.145, 0.055, 2, 0.004));
  for (const px of [0.16, 1.32]) {
    const pillar = new THREE.Mesh(pillarGeo, matSteel);
    pillar.position.set(px, 0.495, 0.08);
    pillar.castShadow = true;
    group.add(pillar);
  }
  const bridgeRail = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(1.22, 0.024, 0.040, 2, 0.003)),
    matBrushed
  );
  bridgeRail.position.set(0.74, 0.565, 0.08);
  bridgeRail.castShadow = true;
  group.add(bridgeRail);

  // Crisp seated Braun orange cursor pin (L14,238) sliding cleanly along the bridge rail
  const cursorCarriage = new THREE.Group();
  cursorCarriage.position.set(0.98, 0.565, 0.08);
  group.add(cursorCarriage);

  const cursorClamp = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(0.068, 0.040, 0.056, 2, 0.004)),
    matSteel
  );
  cursorClamp.castShadow = true;
  cursorCarriage.add(cursorClamp);

  const cursorPin = new THREE.Mesh(
    trackGeo(new THREE.CylinderGeometry(0.010, 0.004, 0.125, 16)),
    matOrange
  );
  cursorPin.position.set(0, -0.052, 0);
  cursorPin.castShadow = true;
  cursorCarriage.add(cursorPin);

  const cursorCap = new THREE.Mesh(
    trackGeo(new THREE.CylinderGeometry(0.020, 0.020, 0.016, 20)),
    matOrange
  );
  cursorCap.position.set(0, 0.026, 0);
  cursorCap.castShadow = true;
  cursorCarriage.add(cursorCap);

  // =========================================================
  // 4. KNURLED ROTARY SELECTOR WHEEL (RIGHT FRONT APRON)
  // =========================================================
  const wheelGroup = new THREE.Group();
  wheelGroup.position.set(1.12, 0.442, 0.56);
  group.add(wheelGroup);

  const wheelProfile = [
    new THREE.Vector2(0.0, 0.0),
    new THREE.Vector2(0.145, 0.0),
    new THREE.Vector2(0.145, 0.052),
    new THREE.Vector2(0.132, 0.064),
    new THREE.Vector2(0.0, 0.064),
  ];
  const wheelBody = new THREE.Mesh(trackGeo(new THREE.LatheGeometry(wheelProfile, 48)), matSatin);
  wheelBody.castShadow = true;
  wheelBody.receiveShadow = true;
  wheelGroup.add(wheelBody);

  // 24 Fluted radial ribs around the wheel skirt
  const ribGeo = trackGeo(new THREE.BoxGeometry(0.008, 0.044, 0.010));
  const ribInst = new THREE.InstancedMesh(ribGeo, matSteel, 24);
  for (let i = 0; i < 24; i++) {
    const a = (i / 24) * Math.PI * 2;
    dummy.position.set(Math.cos(a) * 0.144, 0.026, Math.sin(a) * 0.144);
    dummy.rotation.set(0, -a, 0);
    dummy.scale.set(1, 1, 1);
    dummy.updateMatrix();
    ribInst.setMatrixAt(i, dummy.matrix);
  }
  ribInst.instanceMatrix.needsUpdate = true;
  wheelGroup.add(ribInst);

  // Orange index marker on top of wheel
  const wheelMarker = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(0.016, 0.008, 0.075, 2, 0.002)),
    matOrange
  );
  wheelMarker.position.set(0, 0.066, 0.075);
  wheelGroup.add(wheelMarker);

  // =========================================================
  // 5. HINGED SMOKED ACRYLIC SK 4 DUST COVER (~20deg OPEN)
  // =========================================================
  const hingePivot = new THREE.Group();
  hingePivot.position.set(0, 0.435, -0.88);
  hingePivot.rotation.x = -THREE.MathUtils.degToRad(20);
  group.add(hingePivot);

  const hingeGeo = trackGeo(new THREE.CylinderGeometry(0.020, 0.020, 0.14, 18).rotateZ(Math.PI / 2));
  for (const hx of [-1.18, 1.18]) {
    const barrel = new THREE.Mesh(hingeGeo, matSteel);
    barrel.position.set(hx, 0, 0);
    barrel.castShadow = true;
    hingePivot.add(barrel);
  }

  // Acrylic dust lid panel + brushed aluminum front lip trim
  const lidTop = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(2.96, 0.018, 1.76, 2, 0.004)),
    matAcrylic
  );
  lidTop.position.set(0, 0.042, 0.88);
  hingePivot.add(lidTop);

  const lidSideGeo = trackGeo(new RoundedBoxGeometry(0.018, 0.056, 1.76, 2, 0.003));
  for (const lx of [-1.47, 1.47]) {
    const sideWall = new THREE.Mesh(lidSideGeo, matAcrylic);
    sideWall.position.set(lx, 0.018, 0.88);
    hingePivot.add(sideWall);
  }

  const lidFrontTrim = new THREE.Mesh(
    trackGeo(new RoundedBoxGeometry(2.96, 0.022, 0.022, 2, 0.003)),
    matSatin
  );
  lidFrontTrim.position.set(0, 0.012, 1.76);
  lidFrontTrim.castShadow = true;
  hingePivot.add(lidFrontTrim);

  // =========================================================
  // STATE & ANIMATION
  // =========================================================
  let drumTargetAngle = GATES[0].drumAngle;
  let drumCurrentAngle = GATES[0].drumAngle;
  let cursorTargetX = 0.98;
  let cursorCurrentX = 0.98;
  let cursorTargetY = 0.565;
  let cursorCurrentY = 0.565;
  let wheelTargetRot = 0;
  let wheelCurrentRot = 0;

  function applyLamellaBars(instant = false) {
    const tc = getThemeColors(currentTheme, palette);
    const blueC = new THREE.Color(tc.blue);
    const redC = new THREE.Color(tc.red);
    const dimC = new THREE.Color(tc.isDark ? 0x454741 : 0x56554f);
    const muteC = new THREE.Color(tc.isDark ? 0x2c2d29 : 0x3b3a36);
    const tmpC = new THREE.Color();

    for (let i = 0; i < BAR_COUNT; i++) {
      let hScale = 0.1;
      if (currentFateMode === 0) {
        // Straitjacket 531 tok: compresses cleanly into 1 slender cobalt-blue bar at L14,238 (index 34)
        const isNeedle = i === 34;
        hScale = isNeedle ? 0.96 : 0.05;
        tmpC.copy(isNeedle ? blueC : muteC);
      } else if (currentFateMode === 1) {
        // Naive raw flood 302,628 tok: all 48 bars rise to full saturation overflowing comb
        hScale = 0.92 + 0.34 * Math.abs(Math.sin(i * 0.43));
        tmpC.copy(i % 2 === 0 ? redC : dimC);
      } else {
        // Head + Tail truncation 1,219 tok: outer 6 head & 6 tail bars raised, center 36 collapsed to 0
        const isOuter = i < 6 || i >= BAR_COUNT - 6;
        hScale = isOuter ? 0.84 : 0.015;
        tmpC.copy(isOuter ? redC : muteC);
      }

      barTargetH[i] = hScale;
      if (instant) barCurrentH[i] = hScale;

      const s = barCurrentH[i];
      const bx = 0.21 + (i / (BAR_COUNT - 1)) * 1.06;
      const bh = 0.16 * s;
      dummy.position.set(bx, 0.438 + bh / 2, 0.08);
      dummy.rotation.set(0, 0, 0);
      dummy.scale.set(1, s, 1);
      dummy.updateMatrix();
      barInst.setMatrixAt(i, dummy.matrix);
      barInst.setColorAt(i, tmpC);
    }
    barInst.instanceMatrix.needsUpdate = true;
    if (barInst.instanceColor) barInst.instanceColor.needsUpdate = true;
  }

  function setFateMode(modeIndex) {
    currentFateMode = THREE.MathUtils.clamp(Number(modeIndex) || 0, 0, 2);
    // Needle index 34 maps to x = 0.21 + (34/47)*1.06 ≈ 0.977
    if (currentFateMode === 2) {
      cursorTargetX = 0.98;
      cursorTargetY = 0.615; // Retracted upward showing silent loss of L14,238
    } else {
      cursorTargetX = 0.98;
      cursorTargetY = 0.565; // Seated cleanly onto the rail over L14,238
    }
    applyLamellaBars(false);
  }

  function setActiveGate(gateIndex) {
    currentActiveGate = THREE.MathUtils.clamp(Number(gateIndex) || 0, 0, 3);
    const gate = GATES[currentActiveGate];
    drumTargetAngle = gate.drumAngle;
    wheelTargetRot = currentActiveGate * 0.72;

    for (let i = 0; i < 4; i++) {
      const isAct = i === currentActiveGate;
      gateSlideTargetZ[i] = isAct ? 0.26 : 0.46;
      gateCaps[i].material = isAct ? matOrange : matCharcoal;
    }
  }

  function update(dt, _elapsed, motionEnabled = true) {
    const alpha = motionEnabled ? 1 - Math.exp(-8.5 * Math.min(dt, 0.05)) : 1;

    for (let i = 0; i < 4; i++) {
      gateSliders[i].position.z = THREE.MathUtils.lerp(gateSliders[i].position.z, gateSlideTargetZ[i], alpha);
    }

    drumCurrentAngle = THREE.MathUtils.lerp(drumCurrentAngle, drumTargetAngle, alpha);
    vernierDrum.rotation.x = drumCurrentAngle;

    cursorCurrentX = THREE.MathUtils.lerp(cursorCurrentX, cursorTargetX, alpha);
    cursorCurrentY = THREE.MathUtils.lerp(cursorCurrentY, cursorTargetY, alpha);
    cursorCarriage.position.x = cursorCurrentX;
    cursorCarriage.position.y = cursorCurrentY;

    wheelCurrentRot = THREE.MathUtils.lerp(wheelCurrentRot, wheelTargetRot, alpha);
    wheelGroup.rotation.y = wheelCurrentRot;

    let dirty = false;
    for (let i = 0; i < BAR_COUNT; i++) {
      const diff = barTargetH[i] - barCurrentH[i];
      if (Math.abs(diff) > 0.001) {
        barCurrentH[i] += diff * alpha;
        const s = barCurrentH[i];
        const bx = 0.21 + (i / (BAR_COUNT - 1)) * 1.06;
        const bh = 0.16 * s;
        dummy.position.set(bx, 0.438 + bh / 2, 0.08);
        dummy.rotation.set(0, 0, 0);
        dummy.scale.set(1, s, 1);
        dummy.updateMatrix();
        barInst.setMatrixAt(i, dummy.matrix);
        dirty = true;
      }
    }
    if (dirty) barInst.instanceMatrix.needsUpdate = true;
  }

  function setTheme(theme) {
    currentTheme = theme === 'dark' ? 'dark' : 'light';
    const tc = getThemeColors(currentTheme, palette);

    const nextDeckTex = trackTex(drawDeckTex(tc));
    deckMat.map = nextDeckTex;
    deckMat.needsUpdate = true;
    deckTex.dispose();
    deckTex = nextDeckTex;

    const nextDrumTex = trackTex(drawDrumTex(tc));
    drumMat.map = nextDrumTex;
    drumMat.needsUpdate = true;
    drumTex.dispose();
    drumTex = nextDrumTex;

    applyLamellaBars(true);
  }

  function dispose() {
    for (const g of ownedGeos) g.dispose();
    for (const m of ownedMats) m.dispose();
    for (const t of ownedTexs) t.dispose();
  }

  // Initialize deterministic state
  setActiveGate(0);
  setFateMode(0);
  applyLamellaBars(true);
  update(1, 0, false);

  return {
    group,
    setFateMode,
    setActiveGate,
    update,
    setTheme,
    dispose,
  };
}
