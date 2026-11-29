import {
  computeSpatialLayout,
  toLuminousColor,
  buildLuminousImageCanvas
} from './layout.js';

const SVG_NS = 'http://www.w3.org/2000/svg';

function strokesToSvgPath(strokes) {
  const parts = [];
  for (const stroke of strokes || []) {
    if (!Array.isArray(stroke) || stroke.length === 0) continue;
    if (stroke.length === 1) {
      const p = stroke[0];
      parts.push(`M ${p.x} ${p.y} l 0.001 0`);
      continue;
    }
    parts.push(`M ${stroke[0].x} ${stroke[0].y}`);
    for (let i = 1; i < stroke.length - 1; i++) {
      const midX = ((stroke[i].x + stroke[i + 1].x) / 2).toFixed(4);
      const midY = ((stroke[i].y + stroke[i + 1].y) / 2).toFixed(4);
      parts.push(`Q ${stroke[i].x} ${stroke[i].y} ${midX} ${midY}`);
    }
    const last = stroke[stroke.length - 1];
    parts.push(`L ${last.x} ${last.y}`);
  }
  return parts.join(' ');
}

function createTextSvg(name, color) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', 'sig-2d-svg');
  svg.setAttribute('viewBox', '-1.12 -0.62 2.24 1.24');

  const label = String(name || '').trim() || '祝福';
  const fontSize = label.length <= 4 ? 0.42 : label.length <= 8 ? 0.31 : 0.23;

  const text = document.createElementNS(SVG_NS, 'text');
  text.setAttribute('x', '0');
  text.setAttribute('y', '-0.02');
  text.setAttribute('text-anchor', 'middle');
  text.setAttribute('dominant-baseline', 'middle');
  text.setAttribute('fill', color);
  text.setAttribute('font-size', String(fontSize));
  text.setAttribute('font-weight', '600');
  text.setAttribute('font-family', '"KaiTi","STKaiti","Kaiti SC","Noto Serif SC",serif');
  text.style.filter = 'drop-shadow(0 2px 4px rgba(43, 37, 33, 0.12))';
  text.textContent = label;

  const swash = document.createElementNS(SVG_NS, 'path');
  swash.setAttribute('d', 'M -0.68 0.32 Q 0 0.22 0.68 0.30');
  swash.setAttribute('fill', 'none');
  swash.setAttribute('stroke', color);
  swash.setAttribute('stroke-width', '0.032');
  swash.setAttribute('stroke-linecap', 'round');
  swash.style.opacity = '0.82';

  svg.appendChild(text);
  svg.appendChild(swash);
  return svg;
}

export class Stage2D {
  constructor(container, callbacks = {}) {
    this.container = container;
    this.onCardOpen = callbacks.onCardOpen || (() => {});
    this.onCardTrack = callbacks.onCardTrack || (() => {});
    this.onCardClose = callbacks.onCardClose || (() => {});
    this.onSelect = callbacks.onSelect || (() => {});

    this.active = false;
    this.dead = false;
    this.signatures = [];
    this.activeNode = null;
    this.cardOpened = false;
    this.closeTimer = null;
    this.flipFallbackTimer = null;
    this.isPointerOverCard = false;

    this.panX = 0;
    this.panY = 0;
    this.zoom = 1;
    this.isPanning = false;
    this.panStart = { x: 0, y: 0 };

    this.reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    this.viewport = document.createElement('div');
    this.viewport.className = 'wall-stage-2d-viewport';
    this.container.appendChild(this.viewport);

    this._bindEvents();
  }

  _bindEvents() {
    this._onPointerDown = (e) => {
      if (!this.active) return;
      if (e.target.closest('.sig-2d-node')) return;
      this.isPanning = true;
      this.container.classList.add('is-panning');
      this.panStart = { x: e.clientX - this.panX, y: e.clientY - this.panY };
    };

    this._onPointerMove = (e) => {
      if (!this.isPanning) return;
      this.panX = e.clientX - this.panStart.x;
      this.panY = e.clientY - this.panStart.y;
      this._applyTransform();
      if (this.activeNode && this.cardOpened) {
        this.onCardTrack(this._getAnchorPos(this.activeNode));
      }
    };

    this._onPointerUp = () => {
      if (!this.isPanning) return;
      this.isPanning = false;
      this.container.classList.remove('is-panning');
    };

    this._onWheel = (e) => {
      if (!this.active) return;
      e.preventDefault();
      const rect = this.container.getBoundingClientRect();
      const cx = e.clientX - rect.left;
      const cy = e.clientY - rect.top;

      const factor = e.deltaY < 0 ? 1.1 : 0.91;
      const nextZoom = Math.min(2.6, Math.max(0.65, this.zoom * factor));
      const ratio = nextZoom / this.zoom;

      this.panX = cx - (cx - this.panX) * ratio;
      this.panY = cy - (cy - this.panY) * ratio;
      this.zoom = nextZoom;
      this._applyTransform();

      if (this.activeNode && this.cardOpened) {
        this.onCardTrack(this._getAnchorPos(this.activeNode));
      }
    };

    this._onResize = () => {
      if (this.active && this.signatures.length > 0) {
        this.render();
      }
    };

    this.container.addEventListener('pointerdown', this._onPointerDown);
    window.addEventListener('pointermove', this._onPointerMove);
    window.addEventListener('pointerup', this._onPointerUp);
    this.container.addEventListener('wheel', this._onWheel, { passive: false });
    window.addEventListener('resize', this._onResize);
  }

  _applyTransform() {
    this.viewport.style.transform = `translate3d(${this.panX}px, ${this.panY}px, 0) scale(${this.zoom})`;
  }

  resetView() {
    this.panX = 0;
    this.panY = 0;
    this.zoom = 1;
    this._applyTransform();
  }

  setActive(active) {
    this.active = active;
    if (!active) {
      this._clearHoverImmediate();
    } else {
      this.resetView();
      this.render();
    }
  }

  setCardHovered(isHovered) {
    this.isPointerOverCard = isHovered;
    if (isHovered && this.closeTimer) {
      clearTimeout(this.closeTimer);
      this.closeTimer = null;
    } else if (!isHovered) {
      this._scheduleClose();
    }
  }

  setSignatures(list) {
    this.signatures = list;
    this.render();
  }

  _getAnchorPos(nodeEl) {
    const rect = nodeEl.getBoundingClientRect();
    return {
      x: rect.left + rect.width / 2,
      y: rect.bottom + 8
    };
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
    if (this.flipFallbackTimer) {
      clearTimeout(this.flipFallbackTimer);
      this.flipFallbackTimer = null;
    }
    if (this._pendingTransCleanup) {
      this._pendingTransCleanup();
      this._pendingTransCleanup = null;
    }
    if (this.activeNode) {
      this.activeNode.classList.remove('is-active');
      this.activeNode = null;
    }
    if (this.cardOpened) {
      this.cardOpened = false;
      this.onCardClose();
    }
  }

  _activateNode(nodeEl, sig) {
    if (this.closeTimer) {
      clearTimeout(this.closeTimer);
      this.closeTimer = null;
    }

    if (this.activeNode === nodeEl) {
      return;
    }

    this._clearHoverImmediate();
    this.activeNode = nodeEl;
    nodeEl.classList.add('is-active');

    if (!sig) return;

    const openCard = () => {
      if (this.activeNode !== nodeEl || this.cardOpened) return;
      this.cardOpened = true;
      this.onCardOpen(sig, this._getAnchorPos(nodeEl));
    };

    if (this.reducedMotion) {
      openCard();
      return;
    }

    const flipper = nodeEl.querySelector('.sig-2d-flipper');

    const onTransEnd = (e) => {
      if (e.propertyName !== 'transform') return;
      if (this.flipFallbackTimer) {
        clearTimeout(this.flipFallbackTimer);
        this.flipFallbackTimer = null;
      }
      this._pendingTransCleanup = null;
      openCard();
    };

    flipper.addEventListener('transitionend', onTransEnd);
    this._pendingTransCleanup = () => flipper.removeEventListener('transitionend', onTransEnd);
    this.flipFallbackTimer = setTimeout(openCard, 380);
  }

  render() {
    this._clearHoverImmediate();
    this.viewport.innerHTML = '';

    const width = Math.max(this.container.clientWidth || window.innerWidth, 1);
    const height = Math.max(this.container.clientHeight || window.innerHeight, 1);
    const { nodes } = computeSpatialLayout(this.signatures, width, height);

    // 中间的「有一说一 感谢相遇」只是标题：不挂悬浮事件，鼠标扫过不翻面
    const titleNode = document.createElement('div');
    titleNode.className = 'sig-2d-node wall-2d-title-node';
    titleNode.style.left = '50%';
    titleNode.style.top = '50%';
    titleNode.innerHTML =
      '<div class="sig-2d-flipper"><div class="wall-2d-center-title"><span>有一说一</span><span>感谢相遇</span></div></div>';
    this.viewport.appendChild(titleNode);

    const densityScale = this.signatures.length > 60 ? 0.7 : this.signatures.length > 30 ? 0.85 : 1;
    const nodeW = Math.round(
      (width < 600
        ? Math.max(88, Math.min(130, width * 0.25))
        : Math.max(114, Math.min(180, width * 0.135))) * densityScale
    );
    const nodeH = Math.round(nodeW * 0.54);

    for (let i = 0; i < this.signatures.length; i++) {
      const sig = this.signatures[i];
      const layout = nodes[i];
      const accentColor = toLuminousColor(sig.strokes?.color, sig.id);
      const enriched = { ...sig, accentColor };

      const nodeEl = document.createElement('div');
      nodeEl.className = 'sig-2d-node';
      nodeEl.style.left = `${(layout.x2d * 100).toFixed(2)}%`;
      nodeEl.style.top = `${(layout.y2d * 100).toFixed(2)}%`;
      nodeEl.style.width = `${nodeW}px`;
      nodeEl.style.height = `${nodeH}px`;

      const flipper = document.createElement('div');
      flipper.className = 'sig-2d-flipper';

      if (sig.strokes && Array.isArray(sig.strokes.strokes) && sig.strokes.strokes.length > 0) {
        const svg = document.createElementNS(SVG_NS, 'svg');
        svg.setAttribute('class', 'sig-2d-svg');
        svg.setAttribute('viewBox', '-1.12 -0.62 2.24 1.24');

        const path = document.createElementNS(SVG_NS, 'path');
        path.setAttribute('d', strokesToSvgPath(sig.strokes.strokes));
        path.setAttribute('fill', 'none');
        path.setAttribute('stroke', accentColor);
        path.setAttribute(
          'stroke-width',
          String(Math.max(0.038, (sig.strokes.strokeWidth || 3.4) * 0.013))
        );
        path.setAttribute('stroke-linecap', 'round');
        path.setAttribute('stroke-linejoin', 'round');
        path.style.filter = 'drop-shadow(0 2px 4px rgba(43, 37, 33, 0.12))';
        svg.appendChild(path);
        flipper.appendChild(svg);
      } else if (sig.draw && sig.draw.url) {
        const placeholder = createTextSvg(sig.name, accentColor);
        flipper.appendChild(placeholder);

        const img = new Image();
        img.onload = () => {
          if (this.dead || !flipper.isConnected) return;
          const canvas = buildLuminousImageCanvas(img);
          canvas.className = 'sig-2d-canvas';
          flipper.innerHTML = '';
          flipper.appendChild(canvas);
        };
        img.src = sig.draw.url;
      } else {
        flipper.appendChild(createTextSvg(sig.name, accentColor));
      }

      nodeEl.appendChild(flipper);

      nodeEl.addEventListener('pointerenter', () => {
        if (!this.active) return;
        this._activateNode(nodeEl, enriched);
      });

      nodeEl.addEventListener('pointerleave', () => {
        if (!this.active) return;
        this._scheduleClose();
      });

      nodeEl.addEventListener('click', (e) => {
        if (!this.active) return;
        e.stopPropagation();
        this.onSelect(enriched);
      });

      this.viewport.appendChild(nodeEl);
    }
  }

  destroy() {
    this.dead = true;
    this._clearHoverImmediate();
    this.container.removeEventListener('pointerdown', this._onPointerDown);
    window.removeEventListener('pointermove', this._onPointerMove);
    window.removeEventListener('pointerup', this._onPointerUp);
    this.container.removeEventListener('wheel', this._onWheel);
    window.removeEventListener('resize', this._onResize);
    this.viewport.remove();
  }
}
