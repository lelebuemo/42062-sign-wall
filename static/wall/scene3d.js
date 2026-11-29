import * as THREE from 'three';
import { OrbitControls } from 'three/addons/OrbitControls.js';
import {
  computeSpatialLayout,
  computeCameraDistance,
  toLuminousColor,
  buildLuminousImageCanvas,
  hashString
} from './layout.js';

function easeOutCubic(t) {
  return 1 - Math.pow(1 - t, 3);
}

function createTextSignatureTexture(name, color) {
  const canvas = document.createElement('canvas');
  canvas.width = 480;
  canvas.height = 200;
  const ctx = canvas.getContext('2d');

  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';

  const text = String(name || '').trim() || '祝福';
  const fontSize = text.length <= 4 ? 76 : text.length <= 8 ? 58 : 44;
  ctx.font = `600 ${fontSize}px "KaiTi","STKaiti","Kaiti SC","Noto Serif SC","PingFang SC",serif`;

  ctx.shadowColor = 'rgba(43, 37, 33, 0.14)';
  ctx.shadowBlur = 8;
  ctx.fillStyle = color;
  ctx.fillText(text, canvas.width / 2, canvas.height * 0.44);

  // Subtle calligraphic swash underline
  const swashW = Math.min(canvas.width * 0.72, Math.max(130, ctx.measureText(text).width * 0.96));
  const x0 = canvas.width / 2 - swashW / 2;
  const x1 = canvas.width / 2 + swashW / 2;
  const yBase = canvas.height * 0.74;

  ctx.shadowBlur = 5;
  ctx.strokeStyle = color;
  ctx.lineWidth = 4;
  ctx.lineCap = 'round';
  ctx.beginPath();
  ctx.moveTo(x0, yBase + 4);
  ctx.quadraticCurveTo(canvas.width / 2, yBase - 12, x1, yBase + 2);
  ctx.stroke();

  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.needsUpdate = true;
  return tex;
}

function drawCenterTitleCanvas(canvas, text) {
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.font =
    '200 176px "Source Han Sans SC","Noto Sans SC","PingFang SC","DengXian Light","Microsoft YaHei Light",sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillStyle = 'rgba(43, 37, 33, 0.86)';

  const chars = Array.from(text);
  const tracking = 54;
  const widths = chars.map((ch) => (ch === ' ' ? 72 : ctx.measureText(ch).width + tracking));
  const totalWidth = widths.reduce((sum, w) => sum + w, 0) - tracking;
  let cursorX = (canvas.width - totalWidth) / 2;
  const centerY = canvas.height / 2;

  for (let i = 0; i < chars.length; i++) {
    const ch = chars[i];
    const w = widths[i];
    if (ch !== ' ') {
      ctx.fillText(ch, cursorX + (w - tracking) / 2, centerY);
    }
    cursorX += w;
  }
}

function createCenterTitleTexture(text) {
  const canvas = document.createElement('canvas');
  canvas.width = 2600;
  canvas.height = 280;
  drawCenterTitleCanvas(canvas, text);

  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.needsUpdate = true;
  return { canvas, tex };
}

export class Scene3D {
  constructor(container, callbacks = {}) {
    this.container = container;
    this.onCardOpen = callbacks.onCardOpen || (() => {});
    this.onCardTrack = callbacks.onCardTrack || (() => {});
    this.onCardClose = callbacks.onCardClose || (() => {});
    this.onSelect = callbacks.onSelect || (() => {});

    this.active = true;
    this.dead = false;
    this.rafId = 0;
    this.frameMsValue = 0;

    this.entries = [];
    this.hitMeshes = [];
    this.textures = [];

    this.pointer = new THREE.Vector2(-99, -99);
    this.pointerInside = false;
    this.isOrbitDragging = false;
    this.isPointerOverCard = false;
    this.downPos = null;

    this.hoveredEntry = null;
    this.cardOpened = false;
    this.closeTimer = null;

    this.reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    this.raycaster = new THREE.Raycaster();
    this.clock = new THREE.Clock();

    this._initThree();
    this._bindEvents();
    this._animate();
  }

  _initThree() {
    const width = Math.max(this.container.clientWidth, 1);
    const height = Math.max(this.container.clientHeight, 1);

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(0xfbf5ea);

    this.camera = new THREE.PerspectiveCamera(45, width / height, 0.1, 180);
    this.camera.position.set(0, 0, 18);

    this.renderer = new THREE.WebGLRenderer({
      antialias: true,
      powerPreference: 'high-performance'
    });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(width, height);
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.container.appendChild(this.renderer.domElement);

    const ambient = new THREE.AmbientLight(0xffffff, 0.95);
    this.scene.add(ambient);

    const keyLight = new THREE.DirectionalLight(0xffffff, 1.15);
    keyLight.position.set(6, 10, 12);
    this.scene.add(keyLight);

    const rimLight = new THREE.DirectionalLight(0xfff4e0, 0.7);
    rimLight.position.set(-8, -5, -10);
    this.scene.add(rimLight);

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.06;
    this.controls.minDistance = 3.5;
    this.controls.maxDistance = 85;
    this.controls.enablePan = true;

    this.worldGroup = new THREE.Group();
    this.scene.add(this.worldGroup);

    const { canvas: titleCanvas, tex: titleTex } = createCenterTitleTexture('千言万语  新婚快乐');
    this.titleTexture = titleTex;
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => {
        if (this.dead) return;
        drawCenterTitleCanvas(titleCanvas, '千言万语  新婚快乐');
        titleTex.needsUpdate = true;
      });
    }
  }

  _bindEvents() {
    const dom = this.renderer.domElement;

    this._onControlStart = () => {
      this.isOrbitDragging = true;
    };
    this._onControlEnd = () => {
      this.isOrbitDragging = false;
    };
    this.controls.addEventListener('start', this._onControlStart);
    this.controls.addEventListener('end', this._onControlEnd);

    this._onPointerMove = (e) => {
      const rect = dom.getBoundingClientRect();
      this.pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      this.pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
      this.pointerInside = true;
    };

    this._onPointerLeave = () => {
      this.pointerInside = false;
      this.pointer.set(-99, -99);
      this._scheduleClose();
    };

    this._onPointerDown = (e) => {
      this.downPos = { x: e.clientX, y: e.clientY };
      if (e.pointerType === 'touch') {
        const rect = dom.getBoundingClientRect();
        this.pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
        this.pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
        this.pointerInside = true;
        this._pickHovered();
      }
    };

    this._onPointerUp = (e) => {
      if (!this.downPos) return;
      const dist = Math.hypot(e.clientX - this.downPos.x, e.clientY - this.downPos.y);
      this.downPos = null;
      if (dist > 6 || !this.active) return;

      const rect = dom.getBoundingClientRect();
      this.pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      this.pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
      const hitEntry = this._pickEntry();
      if (hitEntry) {
        this.onSelect(hitEntry.signature);
      }
    };

    this._onResize = () => this.resize();

    dom.addEventListener('pointermove', this._onPointerMove);
    dom.addEventListener('pointerleave', this._onPointerLeave);
    dom.addEventListener('pointerdown', this._onPointerDown);
    dom.addEventListener('pointerup', this._onPointerUp);
    window.addEventListener('resize', this._onResize);
  }

  resize() {
    if (this.dead) return;
    const width = Math.max(this.container.clientWidth, 1);
    const height = Math.max(this.container.clientHeight, 1);
    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    this.renderer.setSize(width, height);
    if (this.currentBounds) {
      const dist = computeCameraDistance(this.currentBounds, 45, width / height);
      this.camera.position.z = dist;
      this.controls.update();
    }
  }

  setActive(active) {
    this.active = active;
    if (!active) {
      this._clearHoverImmediate();
    } else {
      this.resize();
    }
  }

  setCardHovered(isHovered) {
    this.isPointerOverCard = isHovered;
    if (isHovered && this.closeTimer) {
      clearTimeout(this.closeTimer);
      this.closeTimer = null;
    } else if (!isHovered && !this.pointerInside) {
      this._scheduleClose();
    }
  }

  frameMs() {
    return this.frameMsValue;
  }

  _disposeEntries() {
    for (const entry of this.entries) {
      entry.group.traverse((obj) => {
        if (obj.geometry) obj.geometry.dispose();
        if (obj.material) {
          if (obj.material.map) obj.material.map.dispose();
          obj.material.dispose();
        }
      });
      this.worldGroup.remove(entry.group);
    }
    for (const tex of this.textures) {
      tex.dispose();
    }
    this.textures = [];
    this.entries = [];
    this.hitMeshes = [];
  }

  _buildVectorSignature(group, strokeData, entryId) {
    const strokesGroup = new THREE.Group();
    const luminousHex = toLuminousColor(strokeData.color, entryId);
    const color = new THREE.Color(luminousHex);
    const radius = Math.max(0.022, Math.min(0.044, (strokeData.strokeWidth || 3.4) * 0.0085));

    const material = new THREE.MeshStandardMaterial({
      color,
      emissive: color,
      emissiveIntensity: 0.12,
      roughness: 0.35,
      metalness: 0.15
    });

    const dotGeo = new THREE.SphereGeometry(radius, 8, 8);

    for (const rawStroke of strokeData.strokes || []) {
      if (!Array.isArray(rawStroke) || rawStroke.length === 0) continue;

      const deduped = [];
      for (const pt of rawStroke) {
        if (deduped.length === 0) {
          deduped.push(pt);
          continue;
        }
        const prev = deduped[deduped.length - 1];
        if (Math.hypot(pt.x - prev.x, pt.y - prev.y) >= 0.004) {
          deduped.push(pt);
        }
      }

      if (deduped.length === 0) continue;

      if (deduped.length === 1) {
        const dot = new THREE.Mesh(new THREE.SphereGeometry(radius * 1.35, 10, 10), material);
        dot.position.set(deduped[0].x, -deduped[0].y, 0);
        strokesGroup.add(dot);
        continue;
      }

      const points3d = deduped.map((pt, i) => {
        const t = i / Math.max(deduped.length - 1, 1);
        const zWave = Math.sin(t * Math.PI) * 0.08;
        return new THREE.Vector3(pt.x, -pt.y, zWave);
      });

      const curve = new THREE.CatmullRomCurve3(points3d);
      const segments = Math.max(12, Math.min(72, points3d.length * 2));
      const tubeGeo = new THREE.TubeGeometry(curve, segments, radius, 8, false);
      strokesGroup.add(new THREE.Mesh(tubeGeo, material));

      const startCap = new THREE.Mesh(dotGeo, material);
      startCap.position.copy(points3d[0]);
      strokesGroup.add(startCap);

      const endCap = new THREE.Mesh(dotGeo, material);
      endCap.position.copy(points3d[points3d.length - 1]);
      strokesGroup.add(endCap);
    }

    const box = new THREE.Box3().setFromObject(strokesGroup);
    const center = new THREE.Vector3();
    const size = new THREE.Vector3();
    box.getCenter(center);
    box.getSize(size);
    strokesGroup.position.sub(center);
    group.add(strokesGroup);

    return {
      luminousHex,
      hitW: Math.max(size.x + 0.52, 1.35),
      hitH: Math.max(size.y + 0.42, 0.85),
      highlightMaterial: material,
      isStandardMat: true
    };
  }

  _buildImageSignature(group, sig) {
    const luminousHex = toLuminousColor(null, sig.id);
    const ar = sig.draw && sig.draw.w && sig.draw.h ? sig.draw.w / sig.draw.h : 1.7;
    const planeW = ar >= 1 ? 1.85 : Math.max(0.9, 1.25 * ar);
    const planeH = ar >= 1 ? Math.max(0.65, 1.85 / ar) : 1.25;

    // Temporary placeholder texture replaced cleanly when PNG loads
    const fallbackTex = createTextSignatureTexture(sig.name, luminousHex);
    this.textures.push(fallbackTex);

    const mat = new THREE.MeshBasicMaterial({
      map: fallbackTex,
      transparent: true,
      side: THREE.DoubleSide,
      depthWrite: false
    });
    const mesh = new THREE.Mesh(new THREE.PlaneGeometry(planeW, planeH), mat);
    group.add(mesh);

    const img = new Image();
    img.onload = () => {
      if (this.dead) return;
      const luminousCanvas = buildLuminousImageCanvas(img);
      const tex = new THREE.CanvasTexture(luminousCanvas);
      tex.colorSpace = THREE.SRGBColorSpace;
      tex.needsUpdate = true;
      this.textures.push(tex);
      mat.map = tex;
      mat.needsUpdate = true;
    };
    img.src = sig.draw.url;

    return {
      luminousHex,
      hitW: Math.max(planeW + 0.35, 1.35),
      hitH: Math.max(planeH + 0.35, 0.85),
      highlightMaterial: mat,
      isStandardMat: false
    };
  }

  _buildTextSignature(group, sig) {
    const luminousHex = toLuminousColor(null, sig.id);
    const tex = createTextSignatureTexture(sig.name, luminousHex);
    this.textures.push(tex);

    const planeW = 1.95;
    const planeH = 0.82;
    const mat = new THREE.MeshBasicMaterial({
      map: tex,
      transparent: true,
      side: THREE.DoubleSide,
      depthWrite: false
    });
    const mesh = new THREE.Mesh(new THREE.PlaneGeometry(planeW, planeH), mat);
    group.add(mesh);

    return {
      luminousHex,
      hitW: planeW + 0.3,
      hitH: planeH + 0.28,
      highlightMaterial: mat,
      isStandardMat: false
    };
  }

  _buildEntryObject(sig, layoutNode) {
    const group = new THREE.Group();
    let built;

    if (sig.strokes && Array.isArray(sig.strokes.strokes) && sig.strokes.strokes.length > 0) {
      built = this._buildVectorSignature(group, sig.strokes, sig.id);
    } else if (sig.draw && sig.draw.url) {
      built = this._buildImageSignature(group, sig);
    } else {
      built = this._buildTextSignature(group, sig);
    }

    const hitPlaneGeo = new THREE.PlaneGeometry(built.hitW, built.hitH);
    const hitPlaneMat = new THREE.MeshBasicMaterial({
      transparent: true,
      opacity: 0,
      depthWrite: false,
      side: THREE.DoubleSide
    });
    const hitMesh = new THREE.Mesh(hitPlaneGeo, hitPlaneMat);
    group.add(hitMesh);

    group.position.set(layoutNode.x, layoutNode.y, layoutNode.z);
    group.rotation.set(layoutNode.rotX, layoutNode.rotY, 0);
    this.worldGroup.add(group);

    const entry = {
      signature: { ...sig, accentColor: built.luminousHex },
      layout: layoutNode,
      group,
      hitMesh,
      material: built.highlightMaterial,
      isStandardMat: built.isStandardMat,
      halfHeight: built.hitH * 0.5,
      flipState: 'idle',
      flipProgress: 0,
      scaleCurrent: 1
    };

    hitMesh.userData.entry = entry;
    this.hitMeshes.push(hitMesh);
    return entry;
  }

  _buildCenterTitleEntry() {
    const group = new THREE.Group();
    const titleH = 2.05;
    const titleW = titleH * (2600 / 280);

    const mat = new THREE.MeshBasicMaterial({
      map: this.titleTexture,
      transparent: true,
      side: THREE.DoubleSide,
      depthWrite: false
    });
    const mesh = new THREE.Mesh(new THREE.PlaneGeometry(titleW, titleH), mat);
    group.add(mesh);

    const hitMesh = new THREE.Mesh(
      new THREE.PlaneGeometry(titleW * 0.78, titleH * 0.88),
      new THREE.MeshBasicMaterial({
        transparent: true,
        opacity: 0,
        depthWrite: false,
        side: THREE.DoubleSide
      })
    );
    group.add(hitMesh);

    group.position.set(0, 0, 0);
    group.rotation.set(0, 0, 0);
    this.worldGroup.add(group);

    const entry = {
      isTitle: true,
      signature: null,
      layout: {
        x: 0,
        y: 0,
        z: 0,
        rotX: 0,
        rotY: 0,
        floatPhase: 0,
        floatSpeed: 0.65,
        floatAmp: 0.08
      },
      group,
      hitMesh,
      material: mat,
      isStandardMat: false,
      halfHeight: titleH * 0.5,
      flipState: 'idle',
      flipProgress: 0,
      scaleCurrent: 1
    };

    hitMesh.userData.entry = entry;
    this.hitMeshes.push(hitMesh);
    return entry;
  }

  setSignatures(list) {
    this._clearHoverImmediate();
    this._disposeEntries();

    const width = Math.max(this.container.clientWidth, 1);
    const height = Math.max(this.container.clientHeight, 1);
    const { nodes, bounds } = computeSpatialLayout(list, width, height);
    this.currentBounds = bounds;

    this.entries.push(this._buildCenterTitleEntry());

    for (let i = 0; i < list.length; i++) {
      this.entries.push(this._buildEntryObject(list[i], nodes[i]));
    }

    const camDist = computeCameraDistance(bounds, 45, width / height);
    this.camera.position.set(0, 0, camDist);
    this.controls.target.set(0, 0, 0);
    this.controls.update();
  }

  _scheduleClose() {
    if (this.closeTimer) return;
    this.closeTimer = setTimeout(() => {
      this.closeTimer = null;
      if (!this.isPointerOverCard) {
        this._clearHoverImmediate();
      }
    }, 130);
  }

  _clearHoverImmediate() {
    if (this.closeTimer) {
      clearTimeout(this.closeTimer);
      this.closeTimer = null;
    }
    if (this.hoveredEntry) {
      this.hoveredEntry.flipState = 'idle';
      this.hoveredEntry.flipProgress = 0;
      this.hoveredEntry = null;
    }
    if (this.cardOpened) {
      this.cardOpened = false;
      this.onCardClose();
    }
  }

  _getAnchorScreenPos(entry) {
    const rect = this.renderer.domElement.getBoundingClientRect();
    const worldPos = new THREE.Vector3(0, -entry.halfHeight - 0.14, 0);
    entry.group.updateMatrixWorld();
    worldPos.applyMatrix4(entry.group.matrixWorld);
    worldPos.project(this.camera);

    return {
      x: rect.left + (worldPos.x * 0.5 + 0.5) * rect.width,
      y: rect.top + (-worldPos.y * 0.5 + 0.5) * rect.height
    };
  }

  // 鼠标正下面的卡片。中间的「千言万语 新婚快乐」只是标题：扫过不翻面、不放大，直接挑它后面的卡片
  _pickEntry() {
    this.raycaster.setFromCamera(this.pointer, this.camera);
    const hits = this.raycaster.intersectObjects(this.hitMeshes, false);
    for (const hit of hits) {
      const entry = hit.object.userData.entry;
      if (entry && !entry.isTitle) return entry;
    }
    return null;
  }

  _pickHovered() {
    if (!this.active || !this.pointerInside || this.isOrbitDragging || this.hitMeshes.length === 0) {
      return;
    }

    const hitEntry = this._pickEntry();

    if (hitEntry) {
      if (this.closeTimer) {
        clearTimeout(this.closeTimer);
        this.closeTimer = null;
      }

      if (this.hoveredEntry !== hitEntry) {
        if (this.hoveredEntry) {
          this.hoveredEntry.flipState = 'idle';
          this.hoveredEntry.flipProgress = 0;
        }
        if (this.cardOpened) {
          this.cardOpened = false;
          this.onCardClose();
        }
        this.hoveredEntry = hitEntry;
        if (this.reducedMotion) {
          hitEntry.flipState = 'flipped';
          hitEntry.flipProgress = 1;
          this.cardOpened = true;
          this.onCardOpen(hitEntry.signature, this._getAnchorScreenPos(hitEntry));
        } else {
          hitEntry.flipState = 'flipping';
          hitEntry.flipProgress = 0;
        }
      }
      this.renderer.domElement.style.cursor = 'pointer';
    } else {
      this.renderer.domElement.style.cursor = 'grab';
      if (this.hoveredEntry && !this.isPointerOverCard) {
        this._scheduleClose();
      }
    }
  }

  _animate() {
    if (this.dead) return;
    this.rafId = requestAnimationFrame(() => this._animate());

    if (!this.active) return;

    const t0 = performance.now();
    const dt = Math.min(this.clock.getDelta(), 0.05);
    const elapsed = this.clock.elapsedTime;

    this.controls.update();
    this._pickHovered();

    for (const entry of this.entries) {
      const isHovered = entry === this.hoveredEntry;

      if (!this.reducedMotion) {
        const floatY = isHovered
          ? 0
          : Math.sin(elapsed * entry.layout.floatSpeed + entry.layout.floatPhase) *
            entry.layout.floatAmp;
        const targetY = entry.layout.y + floatY;
        entry.group.position.y += (targetY - entry.group.position.y) * Math.min(1, dt * 8);
      }

      if (entry.flipState === 'flipping') {
        entry.flipProgress = Math.min(1, entry.flipProgress + dt / 0.36);
        const eased = easeOutCubic(entry.flipProgress);
        entry.group.rotation.y = entry.layout.rotY + eased * Math.PI;

        if (entry.flipProgress >= 1) {
          entry.flipState = 'flipped';
          entry.group.rotation.y = entry.layout.rotY + Math.PI;
          if (isHovered && !this.cardOpened) {
            this.cardOpened = true;
            this.onCardOpen(entry.signature, this._getAnchorScreenPos(entry));
          }
        }
      } else if (entry.flipState === 'flipped' && isHovered) {
        entry.group.rotation.y = entry.layout.rotY + Math.PI;
      } else {
        entry.group.rotation.y += (entry.layout.rotY - entry.group.rotation.y) * Math.min(1, dt * 10);
      }

      const targetScale = isHovered ? 1.09 : 1.0;
      entry.scaleCurrent += (targetScale - entry.scaleCurrent) * Math.min(1, dt * 12);
      entry.group.scale.setScalar(entry.scaleCurrent);

      if (entry.isStandardMat) {
        const targetEmissive = isHovered ? 0.28 : 0.12;
        entry.material.emissiveIntensity +=
          (targetEmissive - entry.material.emissiveIntensity) * Math.min(1, dt * 10);
      }
    }

    if (this.hoveredEntry && this.cardOpened) {
      this.onCardTrack(this._getAnchorScreenPos(this.hoveredEntry));
    }

    this.renderer.render(this.scene, this.camera);
    this.frameMsValue = performance.now() - t0;
  }

  destroy() {
    this.dead = true;
    cancelAnimationFrame(this.rafId);
    this._clearHoverImmediate();
    this._disposeEntries();
    if (this.titleTexture) {
      this.titleTexture.dispose();
    }

    const dom = this.renderer.domElement;
    this.controls.removeEventListener('start', this._onControlStart);
    this.controls.removeEventListener('end', this._onControlEnd);
    dom.removeEventListener('pointermove', this._onPointerMove);
    dom.removeEventListener('pointerleave', this._onPointerLeave);
    dom.removeEventListener('pointerdown', this._onPointerDown);
    dom.removeEventListener('pointerup', this._onPointerUp);
    window.removeEventListener('resize', this._onResize);

    this.controls.dispose();
    this.renderer.dispose();
    dom.remove();
  }
}
