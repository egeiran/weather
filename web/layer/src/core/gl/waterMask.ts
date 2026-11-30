/**
 * Sea mask for ocean layers (decision 0013). The pipeline carries wave values a few km over the
 * models' coarse land masks so they reach the coast; this mask cuts them at the basemap's own
 * coastline: the sea polygons of the basemap's vector source (OpenMapTiles `water`, class
 * `ocean`) are triangulated and drawn into an offscreen texture every frame. Fields, particles
 * and arrows of ocean layers are multiplied by it, so they end exactly at the drawn coastline.
 *
 * The polygons come from the tiles MapLibre is rendering (`querySourceFeatures`), so the mask
 * appears together with the basemap. Rebuilt (debounced) when the source's tiles change.
 */
import earcut from 'earcut';
import type { Map as MapLibreMap, MapSourceDataEvent } from 'maplibre-gl';

import {
  createBuffer,
  createProgram,
  createTarget,
  deleteTarget,
  type Program,
  type Target,
} from './util';

export interface WaterSource {
  source: string;
  sourceLayer: string;
}

/** Below this zoom the models' own coastline is finer than a pixel: no mask needed. */
export const SEA_MASK_MIN_ZOOM = 6;
const REBUILD_DELAY_MS = 60;
const SEA_FILTER = ['==', ['get', 'class'], 'ocean'];

const MASK_VS = /* glsl */ `#version 300 es
in vec2 a_pos;
uniform mat4 u_matrix;
void main() { gl_Position = u_matrix * vec4(a_pos, 0.0, 1.0); }`;

const MASK_FS = /* glsl */ `#version 300 es
precision mediump float;
out vec4 fragColor;
void main() { fragColor = vec4(1.0); }`;

/** GLSL for shaders that apply the mask (texture unit chosen by the caller). */
export const SEA_MASK_GLSL = /* glsl */ `
uniform sampler2D u_seaMask;
uniform float u_seaMaskOn;   // 1 = apply, 0 = everything passes
uniform vec2 u_seaMaskSize;  // drawing buffer size (px)
float seaMaskAt(vec2 fragXY) {
  return u_seaMaskOn > 0.5 ? texture(u_seaMask, fragXY / u_seaMaskSize).r : 1.0;
}
`;

/** Bind the mask for a program using SEA_MASK_GLSL; `tex` null switches it off. */
export function bindSeaMask(
  gl: WebGL2RenderingContext,
  prog: Program,
  tex: WebGLTexture | null,
  unit: number,
) {
  const on = prog.uniforms.u_seaMaskOn;
  if (!on) return;
  gl.uniform1f(on, tex ? 1 : 0);
  if (!tex) return;
  gl.activeTexture(gl.TEXTURE0 + unit);
  gl.bindTexture(gl.TEXTURE_2D, tex);
  gl.uniform1i(prog.uniforms.u_seaMask!, unit);
  gl.uniform2f(prog.uniforms.u_seaMaskSize!, gl.drawingBufferWidth, gl.drawingBufferHeight);
}

const mercX = (lon: number) => (lon + 180) / 360;
const mercY = (lat: number) => {
  const s = Math.sin((Math.max(-85.05, Math.min(85.05, lat)) * Math.PI) / 180);
  return 0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI);
};

type Ring = number[][];

/** Triangulate GeoJSON (Multi)Polygons in lon/lat into mercator triangles (x, y pairs). */
export function triangulate(geometries: { type: string; coordinates: unknown }[]): Float32Array {
  const out: number[] = [];
  for (const g of geometries) {
    const polys: Ring[][] =
      g.type === 'Polygon'
        ? [g.coordinates as Ring[]]
        : g.type === 'MultiPolygon'
          ? (g.coordinates as Ring[][])
          : [];
    for (const rings of polys) {
      const flat: number[] = [];
      const holes: number[] = [];
      rings.forEach((ring, i) => {
        if (i > 0) holes.push(flat.length / 2);
        for (const p of ring) flat.push(mercX(p[0]!), mercY(p[1]!));
      });
      const idx = earcut(flat, holes, 2);
      for (const k of idx) out.push(flat[2 * k]!, flat[2 * k + 1]!);
    }
  }
  return new Float32Array(out);
}

export class WaterMask {
  private prog: Program;
  private buf: WebGLBuffer | null = null;
  private count = 0;
  private target: Target | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private src: WaterSource | null = null;
  private built = false;

  constructor(
    private gl: WebGL2RenderingContext,
    private map: MapLibreMap,
    private getSource: () => WaterSource | null,
  ) {
    this.prog = createProgram(gl, MASK_VS, MASK_FS);
    map.on('sourcedata', this.onSourceData);
    map.on('moveend', this.schedule);
    map.on('styledata', this.schedule);
    this.schedule();
  }

  private onSourceData = (e: MapSourceDataEvent) => {
    const src = this.src ?? this.getSource();
    if (src && e.sourceId === src.source) this.schedule();
  };

  private schedule = () => {
    if (this.timer !== null) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      this.rebuild();
    }, REBUILD_DELAY_MS);
  };

  private rebuild() {
    this.src = this.getSource();
    const map = this.map;
    if (!this.src || !map.getSource(this.src.source) || map.getZoom() < SEA_MASK_MIN_ZOOM - 0.5) {
      // No water source, or zoomed out so far that the mask is not used (and would be costly).
      this.built = false;
      return;
    }
    let tris: Float32Array;
    try {
      const features = map.querySourceFeatures(this.src.source, {
        sourceLayer: this.src.sourceLayer,
        filter: SEA_FILTER as never,
      });
      tris = triangulate(features.map((f) => f.geometry as never));
    } catch {
      this.built = false;
      return;
    }
    const gl = this.gl;
    if (!this.buf) this.buf = createBuffer(gl, tris, gl.DYNAMIC_DRAW);
    else {
      gl.bindBuffer(gl.ARRAY_BUFFER, this.buf);
      gl.bufferData(gl.ARRAY_BUFFER, tris, gl.DYNAMIC_DRAW);
    }
    this.count = tris.length / 2;
    this.built = true;
    map.triggerRepaint();
  }

  /** Whether a mask can be drawn (a water source exists in the style). */
  get available(): boolean {
    return this.built;
  }

  /**
   * Draw the mask for this frame into its own target (call in prerender: the offscreen pass).
   * Returns the texture, or null when no mask applies (no water source).
   */
  draw(matrix: Float32Array): WebGLTexture | null {
    if (!this.built) return null;
    const gl = this.gl;
    const w = gl.drawingBufferWidth;
    const h = gl.drawingBufferHeight;
    if (!this.target || this.target.width !== w || this.target.height !== h) {
      deleteTarget(gl, this.target);
      this.target = createTarget(gl, w, h, gl.NEAREST);
    }
    gl.bindFramebuffer(gl.FRAMEBUFFER, this.target.fbo);
    gl.viewport(0, 0, w, h);
    gl.disable(gl.BLEND);
    gl.disable(gl.DEPTH_TEST);
    gl.disable(gl.STENCIL_TEST);
    gl.disable(gl.CULL_FACE);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    if (this.count > 0 && this.buf) {
      gl.useProgram(this.prog.program);
      gl.bindBuffer(gl.ARRAY_BUFFER, this.buf);
      const loc = this.prog.attribs.a_pos!;
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
      gl.uniformMatrix4fv(this.prog.uniforms.u_matrix!, false, matrix);
      gl.drawArrays(gl.TRIANGLES, 0, this.count);
    }
    return this.target.tex;
  }

  destroy() {
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    this.map.off('sourcedata', this.onSourceData);
    this.map.off('moveend', this.schedule);
    this.map.off('styledata', this.schedule);
    const gl = this.gl;
    gl.deleteProgram(this.prog.program);
    if (this.buf) gl.deleteBuffer(this.buf);
    deleteTarget(gl, this.target);
    this.buf = null;
    this.target = null;
    this.built = false;
  }
}
