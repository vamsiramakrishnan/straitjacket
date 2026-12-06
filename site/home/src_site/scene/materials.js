import * as THREE from 'three';

/**
 * Dieter Rams / Braun / Vitsoe / Ulm School of Design material palettes.
 * Light (default): High-key Ulm architectural drafting paper (#F7F6F2) & Vitsoe 606 satin aluminum.
 * Dark: Braun Atelier R4 / ET66 matte graphite anodized chassis (#1C1D1B).
 */
export const PALETTES = {
  light: {
    bgHex: '#F7F6F2',
    bg: 0xf7f6f2,
    chassis: '#FAF9F6',
    chassisAlt: '#EFECE6',
    brushedAlum: '#D5D3CD',
    satinAlum: '#C9C7BF',
    steel: '#8A8983',
    darkRecess: '#242422',
    graphite: '#2F2F2C',
    rubber: '#1A1A18',
    ink: '#141413',
    inkSecondary: '#52514D',
    orange: '#C23B16',
    blue: '#1D4E7A',
    green: '#1F5C3A',
    red: '#B03025',
    draftingLine: '#9A9890',
    shadowColor: '#141413',
    shadowOpacity: 0.11,
    acrylicTint: '#D8DDE0',
    acrylicOpacity: 0.28,
  },
  dark: {
    bgHex: '#1C1D1B',
    bg: 0x1c1d1b,
    chassis: '#282926',
    chassisAlt: '#222320',
    brushedAlum: '#7A7C77',
    satinAlum: '#636560',
    steel: '#949690',
    darkRecess: '#121311',
    graphite: '#383A35',
    rubber: '#0D0E0C',
    ink: '#EAE7E0',
    inkSecondary: '#B5B1A8',
    orange: '#E86A33',
    blue: '#5C92C4',
    green: '#3F9668',
    red: '#D65347',
    draftingLine: '#6F716B',
    shadowColor: '#000000',
    shadowOpacity: 0.34,
    acrylicTint: '#363A3D',
    acrylicOpacity: 0.34,
  },
};

function createRng(seed) {
  let s = seed >>> 0;
  return () => {
    s = (1664525 * s + 1013904223) >>> 0;
    return s / 4294967296;
  };
}

/**
 * Renders a crisp 2x pixel-ratio CanvasTexture for Braun / Ulm silkscreened scales,
 * gate legends, vernier ticks, and cartridge plates.
 */
export function makeSilkscreenTexture({
  width = 512,
  height = 256,
  bg = null,
  draw = null,
  anisotropy = 16,
  repeatX = 1,
  repeatY = 1,
} = {}) {
  if (typeof document === 'undefined') return null;

  const scale = 2;
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(width * scale));
  canvas.height = Math.max(1, Math.round(height * scale));

  const ctx = canvas.getContext('2d');
  if (ctx) {
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    ctx.clearRect(0, 0, width, height);
    if (bg && bg !== 'transparent') {
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, width, height);
    }
    if (typeof draw === 'function') {
      draw(ctx, width, height);
    }
  }

  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = anisotropy;
  texture.minFilter = THREE.LinearMipmapLinearFilter;
  texture.magFilter = THREE.LinearFilter;
  texture.generateMipmaps = true;
  if (repeatX !== 1 || repeatY !== 1) {
    texture.wrapS = THREE.RepeatWrapping;
    texture.wrapT = THREE.RepeatWrapping;
    texture.repeat.set(repeatX, repeatY);
  }
  texture.needsUpdate = true;
  return texture;
}

function createBrushedGrainMaps() {
  if (typeof document === 'undefined') {
    return { roughnessMap: null, bumpMap: null };
  }

  const size = 512;
  const rng = createRng(195604); // SK 4 year seed

  const roughCanvas = document.createElement('canvas');
  roughCanvas.width = size;
  roughCanvas.height = size;
  const rCtx = roughCanvas.getContext('2d');

  const bumpCanvas = document.createElement('canvas');
  bumpCanvas.width = size;
  bumpCanvas.height = size;
  const bCtx = bumpCanvas.getContext('2d');

  if (rCtx && bCtx) {
    // Base neutral mid-tones
    rCtx.fillStyle = 'rgb(214,214,214)';
    rCtx.fillRect(0, 0, size, size);

    bCtx.fillStyle = 'rgb(128,128,128)';
    bCtx.fillRect(0, 0, size, size);

    // Fine directional horizontal satin brushing streaks
    for (let y = 0; y < size; y++) {
      const band = Math.round((rng() - 0.5) * 26);
      const rVal = Math.min(250, Math.max(175, 214 + band));
      const bVal = Math.min(185, Math.max(70, 128 + band * 1.4));
      rCtx.fillStyle = `rgb(${rVal},${rVal},${rVal})`;
      rCtx.fillRect(0, y, size, 1);
      bCtx.fillStyle = `rgb(${bVal},${bVal},${bVal})`;
      bCtx.fillRect(0, y, size, 1);
    }

    // Fine overlapping micro-streaks for anisotropic feel without tiling seams
    for (let i = 0; i < 1400; i++) {
      const x = Math.floor(rng() * size);
      const y = Math.floor(rng() * size);
      const len = 36 + Math.floor(rng() * 140);
      const delta = Math.round((rng() - 0.5) * 34);
      const rVal = Math.min(252, Math.max(168, 212 + delta));
      const bVal = Math.min(198, Math.max(58, 128 + delta * 1.6));

      rCtx.fillStyle = `rgba(${rVal},${rVal},${rVal},0.35)`;
      bCtx.fillStyle = `rgba(${bVal},${bVal},${bVal},0.4)`;

      rCtx.fillRect(x, y, len, 1);
      bCtx.fillRect(x, y, len, 1);
      if (x + len > size) {
        rCtx.fillRect(0, y, x + len - size, 1);
        bCtx.fillRect(0, y, x + len - size, 1);
      }
    }
  }

  const roughnessMap = new THREE.CanvasTexture(roughCanvas);
  roughnessMap.colorSpace = THREE.NoColorSpace;
  roughnessMap.wrapS = THREE.RepeatWrapping;
  roughnessMap.wrapT = THREE.RepeatWrapping;
  roughnessMap.repeat.set(2, 2);
  roughnessMap.anisotropy = 8;
  roughnessMap.needsUpdate = true;

  const bumpMap = new THREE.CanvasTexture(bumpCanvas);
  bumpMap.colorSpace = THREE.NoColorSpace;
  bumpMap.wrapS = THREE.RepeatWrapping;
  bumpMap.wrapT = THREE.RepeatWrapping;
  bumpMap.repeat.set(2, 2);
  bumpMap.anisotropy = 8;
  bumpMap.needsUpdate = true;

  return { roughnessMap, bumpMap };
}

function createMatteEnamelBumpMap() {
  if (typeof document === 'undefined') return null;

  const size = 256;
  const rng = createRng(6061960); // Vitsoe 606 year seed
  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d');

  if (ctx) {
    const img = ctx.createImageData(size, size);
    const data = img.data;
    for (let i = 0; i < data.length; i += 4) {
      // Subtle powder-coated mineral speckle
      const grain = Math.round(128 + (rng() - 0.5) * 24);
      data[i] = grain;
      data[i + 1] = grain;
      data[i + 2] = grain;
      data[i + 3] = 255;
    }
    ctx.putImageData(img, 0, 0);
  }

  const bumpMap = new THREE.CanvasTexture(canvas);
  bumpMap.colorSpace = THREE.NoColorSpace;
  bumpMap.wrapS = THREE.RepeatWrapping;
  bumpMap.wrapT = THREE.RepeatWrapping;
  bumpMap.repeat.set(4, 4);
  bumpMap.needsUpdate = true;
  return bumpMap;
}

/**
 * Builds the procedural PBR material library for the Dieter Rams / Vitsoe 606 stage.
 * Supports instant in-place light/dark theme switching via setTheme(nextTheme).
 */
export function createMaterialLibrary(initialTheme = 'light') {
  const normalizedInitial = initialTheme === 'dark' ? 'dark' : 'light';
  const palette = { ...PALETTES[normalizedInitial] };

  const { roughnessMap: brushedRoughness, bumpMap: brushedBump } = createBrushedGrainMaps();
  const matteBump = createMatteEnamelBumpMap();

  const p = palette;

  const materials = {
    enamel: new THREE.MeshStandardMaterial({
      color: p.chassis,
      roughness: 0.56,
      metalness: 0.06,
      bumpMap: matteBump,
      bumpScale: 0.0012,
      envMapIntensity: normalizedInitial === 'dark' ? 0.72 : 0.55,
    }),
    enamelSecondary: new THREE.MeshStandardMaterial({
      color: p.chassisAlt,
      roughness: 0.62,
      metalness: 0.05,
      bumpMap: matteBump,
      bumpScale: 0.0014,
      envMapIntensity: normalizedInitial === 'dark' ? 0.68 : 0.52,
    }),
    brushedAluminum: new THREE.MeshStandardMaterial({
      color: p.brushedAlum,
      metalness: 0.78,
      roughness: 0.30,
      roughnessMap: brushedRoughness,
      bumpMap: brushedBump,
      bumpScale: 0.0024,
      envMapIntensity: normalizedInitial === 'dark' ? 1.08 : 0.88,
    }),
    satinAluminum: new THREE.MeshStandardMaterial({
      color: p.satinAlum,
      metalness: 0.76,
      roughness: 0.34,
      roughnessMap: brushedRoughness,
      bumpMap: brushedBump,
      bumpScale: 0.0018,
      envMapIntensity: normalizedInitial === 'dark' ? 1.02 : 0.84,
    }),
    machinedSteel: new THREE.MeshStandardMaterial({
      color: p.steel,
      metalness: 0.88,
      roughness: 0.24,
      roughnessMap: brushedRoughness,
      envMapIntensity: normalizedInitial === 'dark' ? 1.15 : 1.0,
    }),
    darkRecess: new THREE.MeshStandardMaterial({
      color: p.darkRecess,
      metalness: 0.14,
      roughness: 0.84,
      envMapIntensity: 0.28,
    }),
    matteCharcoal: new THREE.MeshStandardMaterial({
      color: p.graphite,
      metalness: 0.12,
      roughness: 0.68,
      bumpMap: matteBump,
      bumpScale: 0.0012,
      envMapIntensity: normalizedInitial === 'dark' ? 0.55 : 0.42,
    }),
    rubberFoot: new THREE.MeshStandardMaterial({
      color: p.rubber,
      metalness: 0.0,
      roughness: 0.92,
      envMapIntensity: 0.18,
    }),
    smokedAcrylic: new THREE.MeshPhysicalMaterial({
      color: p.acrylicTint,
      metalness: 0.0,
      roughness: 0.10,
      transmission: 0.72,
      transparent: true,
      opacity: p.acrylicOpacity,
      ior: 1.49,
      thickness: 0.08,
      reflectivity: 0.65,
      depthWrite: false,
      envMapIntensity: 1.05,
    }),
    orangeCap: new THREE.MeshStandardMaterial({
      color: p.orange,
      metalness: 0.05,
      roughness: 0.36,
      envMapIntensity: 0.55,
    }),
    blueCap: new THREE.MeshStandardMaterial({
      color: p.blue,
      metalness: 0.05,
      roughness: 0.38,
      envMapIntensity: 0.55,
    }),
    greenCap: new THREE.MeshStandardMaterial({
      color: p.green,
      metalness: 0.05,
      roughness: 0.38,
      envMapIntensity: 0.55,
    }),
    redCap: new THREE.MeshStandardMaterial({
      color: p.red,
      metalness: 0.05,
      roughness: 0.40,
      envMapIntensity: 0.5,
    }),
    draftingLine: new THREE.LineBasicMaterial({
      color: p.draftingLine,
      transparent: true,
      opacity: 0.85,
    }),
    shadowFloor: new THREE.ShadowMaterial({
      color: p.shadowColor,
      opacity: p.shadowOpacity,
    }),
  };

  const library = {
    theme: normalizedInitial,
    palette,
    materials,
    makeSilkscreenTexture,

    setTheme(nextTheme) {
      const resolved = nextTheme === 'dark' ? 'dark' : 'light';
      const target = PALETTES[resolved];
      library.theme = resolved;
      Object.assign(palette, target);

      const isDark = resolved === 'dark';

      materials.enamel.color.set(target.chassis);
      materials.enamel.envMapIntensity = isDark ? 0.72 : 0.55;

      materials.enamelSecondary.color.set(target.chassisAlt);
      materials.enamelSecondary.envMapIntensity = isDark ? 0.68 : 0.52;

      materials.brushedAluminum.color.set(target.brushedAlum);
      materials.brushedAluminum.envMapIntensity = isDark ? 1.08 : 0.88;

      materials.satinAluminum.color.set(target.satinAlum);
      materials.satinAluminum.envMapIntensity = isDark ? 1.02 : 0.84;

      materials.machinedSteel.color.set(target.steel);
      materials.machinedSteel.envMapIntensity = isDark ? 1.15 : 1.0;

      materials.darkRecess.color.set(target.darkRecess);

      materials.matteCharcoal.color.set(target.graphite);
      materials.matteCharcoal.envMapIntensity = isDark ? 0.55 : 0.42;

      materials.rubberFoot.color.set(target.rubber);

      materials.smokedAcrylic.color.set(target.acrylicTint);
      materials.smokedAcrylic.opacity = target.acrylicOpacity;

      materials.orangeCap.color.set(target.orange);
      materials.blueCap.color.set(target.blue);
      materials.greenCap.color.set(target.green);
      materials.redCap.color.set(target.red);

      materials.draftingLine.color.set(target.draftingLine);

      materials.shadowFloor.color.set(target.shadowColor);
      materials.shadowFloor.opacity = target.shadowOpacity;
    },

    dispose() {
      if (brushedRoughness) brushedRoughness.dispose();
      if (brushedBump) brushedBump.dispose();
      if (matteBump) matteBump.dispose();
      Object.values(materials).forEach((mat) => {
        if (mat && typeof mat.dispose === 'function') {
          mat.dispose();
        }
      });
    },
  };

  return library;
}
