'use strict';
/**
 * Native WebGL2 100k+ Power Grid Topology Engine (zero external dependencies).
 * - Instanced SDF vector nodes: Main=Square, Distribution=Circle, Microgrid=5-Point Star, Boundary=Diamond
 * - Instanced edges + thick antialiased ribbon pass for cut/overload/highlighted partition edges
 * - GPU-driven energy flow particles + 4-stage live animation choreography
 * - 2D crisp overlay for pulsing crimson overload alerts, gold tie P/Q badges, zoom-LOD labels, radar ring
 * - O(1) typed-array CSR 2D spatial grid for instant hover & click picking on 100k+ nodes
 * - Automatic batched Canvas 2D fallback if WebGL2 context is unavailable
 */
(function (global) {
  const BUS_FLAG_BOUNDARY = 1 << 0;
  const BUS_FLAG_PCC = 1 << 1;
  const BUS_FLAG_MAIN_IF = 1 << 2;
  const BUS_FLAG_LV = 1 << 3;
  const BUS_FLAG_HAS_TIE = 1 << 4;

  const EDGE_FLAG_MAIN_DIST = 1 << 0;
  const EDGE_FLAG_DIST_MG = 1 << 1;
  const EDGE_FLAG_CUT = 1 << 2;
  const EDGE_FLAG_OVERLOAD = 1 << 3;
  const EDGE_FLAG_IDEAL = 1 << 4;
  const EDGE_FLAG_MG_INT = 1 << 5;
  const EDGE_FLAG_CROSS_PART = 1 << 6;

  const DTYPE_CTORS = {
    f32: Float32Array,
    i32: Int32Array,
    u32: Uint32Array,
    u16: Uint16Array,
    u8: Uint8Array,
  };

  function decodeGMS2(buffer) {
    const view = new DataView(buffer);
    if (buffer.byteLength < 8) throw new Error('无效的二进制拓扑帧');
    const magic = String.fromCharCode(view.getUint8(0), view.getUint8(1), view.getUint8(2), view.getUint8(3));
    if (magic !== 'GMS2') throw new Error(`不支持的二进制帧头：${magic}`);
    const headerLen = view.getUint32(4, true);
    const headerBytes = new Uint8Array(buffer, 8, headerLen);
    const header = JSON.parse(new TextDecoder('utf-8').decode(headerBytes));
    const baseOffset = 8 + headerLen;
    const arrays = {};
    for (const [name, desc] of Object.entries(header.arrays || {})) {
      const Ctor = DTYPE_CTORS[desc.dtype];
      if (!Ctor) continue;
      arrays[name] = new Ctor(buffer, baseOffset + desc.offset, desc.length);
    }
    return { header, arrays };
  }

  function hexToRgb255(hex) {
    const s = String(hex || '').replace('#', '');
    if (s.length === 6) {
      const n = parseInt(s, 16);
      if (Number.isFinite(n)) return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
    }
    return [56, 189, 248];
  }

  function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }

  // ── GLSL ES 3.00 Shaders ──────────────────────────────────────────────

  const EDGE_VS = `#version 300 es
  precision highp float;
  layout(location=0) in vec2 a_p0;
  layout(location=1) in vec2 a_p1;
  layout(location=2) in vec4 a_color;   // rgb u8 norm, a u8 norm (base alpha)
  layout(location=3) in vec4 a_meta;    // x=weight, y=wave0, z=wave1, w=depthMax
  layout(location=4) in vec2 a_parts;   // x=partFrom, y=partTo (-1 = main)
  layout(location=5) in float a_flags;  // bitmask float

  uniform vec2 u_res;
  uniform vec2 u_offset;
  uniform float u_scale;
  uniform float u_time;
  uniform float u_selectedPart;
  uniform int u_stage;        // 1=import, 2=partition, 3=solve, 4=flow
  uniform float u_stageT;     // 0..1 progress inside stage
  uniform int u_beat;         // stage 3: 0=elim, 1=coord, 2=backsub
  uniform float u_beatT;      // 0..1 progress inside beat
  uniform float u_lodAlpha;   // density damping for 100k zoomed out
  uniform vec4 u_layerMask;   // x=main, y=iface, z=dist, w=mg
  uniform float u_partCount;  // total partition count for staggered Stage 2 bloom

  out vec4 v_color;

  void main() {
    int fl = int(a_flags + 0.5);
    bool isMainDist = (fl & 1) != 0;
    bool isDistMg   = (fl & 2) != 0;
    bool isCut      = (fl & 4) != 0;
    bool isOverload = (fl & 8) != 0;
    bool isMgInt    = (fl & 32) != 0;
    bool isCross    = (fl & 64) != 0;
    bool isMainEdge = (a_parts.x < -0.5 && a_parts.y < -0.5 && !isMainDist && !isDistMg && !isMgInt);

    // Layer visibility filter
    bool vis = true;
    if (isMgInt || isDistMg) vis = u_layerMask.w > 0.5;
    else if (isMainDist) vis = u_layerMask.y > 0.5;
    else if (isMainEdge) vis = u_layerMask.x > 0.5;
    else vis = u_layerMask.z > 0.5;

    if (!vis) {
      gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
      v_color = vec4(0.0);
      return;
    }

    vec2 wp = (gl_VertexID == 0) ? a_p0 : a_p1;
    float wWave = (gl_VertexID == 0) ? a_meta.y : a_meta.z;
    vec2 sp = vec2(u_offset.x + wp.x * u_scale, u_offset.y - wp.y * u_scale);
    vec2 clip = vec2((sp.x / u_res.x) * 2.0 - 1.0, 1.0 - (sp.y / u_res.y) * 2.0);
    gl_Position = vec4(clip, 0.0, 1.0);

    vec3 col = a_color.rgb;
    float alpha = a_color.a;
    if (!isMainEdge && !isMainDist && !isDistMg && !isOverload && !isCross) {
      alpha *= u_lodAlpha;
    }

    // Stage 1: radial import reveal (avoid GLSL pow(negative, 2.0) = NaN!)
    if (u_stage == 1) {
      float reveal = u_stageT * 1.18;
      float d = a_meta.w;
      float band = smoothstep(d - 0.02, d + 0.06, reveal);
      float dv1 = (reveal - d) * 14.0;
      float front = exp(-(dv1 * dv1));
      col = mix(col, vec3(0.22, 0.85, 0.98), front * 0.75);
      alpha *= band * (1.0 + front * 1.4);
    }
    // Stage 2: partitioning (weak-coupling grading -> boundary lock & cut -> island coloring, NO radar!)
    else if (u_stage == 2) {
      float st2 = clamp(u_stageT, 0.0, 1.0);
      if (st2 < 0.32) {
        // Phase 1: grade edges by electrical coupling weight; weak edges blink amber as cut candidates
        float w = clamp(a_meta.x, 0.001, 1.0);
        bool isCand = isCut || isCross || isMainDist || isDistMg || (w < 0.34);
        float blink = 0.5 + 0.5 * sin(u_time * 9.0 + a_meta.w * 18.0);
        if (isMainDist || isDistMg || isCut || isCross) {
          col = mix(vec3(0.92, 0.68, 0.18), vec3(1.0, 0.86, 0.38), blink);
          alpha = 0.72 + 0.25 * blink;
        } else if (isCand) {
          col = mix(vec3(0.32, 0.34, 0.42), vec3(0.95, 0.58, 0.20), 0.55 * blink);
          alpha = (0.28 + 0.32 * blink) * max(u_lodAlpha, 0.42);
        } else {
          // Strong coupling backbone stays cool silver-slate
          col = mix(vec3(0.18, 0.29, 0.44), vec3(0.56, 0.78, 0.94), pow(w, 0.65));
          alpha = (0.22 + 0.48 * w) * (isMainEdge ? 1.15 : max(u_lodAlpha, 0.38));
        }
      } else if (st2 < 0.62) {
        // Phase 2: lock boundary nodes & sever cross-partition cut edges (interior muted dark slate)
        float t = (st2 - 0.32) / 0.30;
        if (isCut || isCross || isMainDist || isDistMg) {
          float pulse = 0.5 + 0.5 * sin(t * 28.0);
          col = isCut
            ? mix(vec3(1.0, 0.26, 0.36), vec3(1.0, 0.76, 0.22), 0.35 * pulse)
            : mix(vec3(0.98, 0.74, 0.16), vec3(1.0, 0.92, 0.52), 0.45 * pulse);
          alpha = 1.0;
        } else {
          col = vec3(0.11, 0.18, 0.29);
          alpha *= 0.16;
        }
      } else {
        // Phase 3: crisp block-by-block partition island coloring (boundaries stay locked gold)
        float t = (st2 - 0.62) / 0.38;
        float pid = max(a_parts.x, a_parts.y);
        float pSlot = (pid >= 0.0 && u_partCount > 1.0) ? fract(pid * 0.6180339) * 0.74 : 0.0;
        float lit = smoothstep(pSlot, pSlot + 0.16, t);
        if (isCut || isCross || isMainDist || isDistMg) {
          col = isCut ? vec3(1.0, 0.42, 0.36) : vec3(0.98, 0.76, 0.20);
          alpha = 0.94;
        } else if (isMainEdge) {
          col = vec3(0.28, 0.78, 1.0);
          alpha = 0.85;
        } else {
          col = mix(vec3(0.12, 0.20, 0.32), a_color.rgb, lit);
          alpha = mix(alpha * 0.16, min(1.0, alpha * 1.25), lit);
        }
      }
    }
    // Stage 3: Newton-Schur 3-beat alternating spotlight (outer green <-> core gold <-> outer blue!)
    else if (u_stage == 3) {
      float bt = clamp(u_beatT, 0.0, 1.0);
      float pulse = 0.55 + 0.45 * sin(bt * 3.1415926);
      if (u_beat == 0) {
        // Beat 1: ALL outer distribution/MG domains blaze EMERALD GREEN while Main Grid dims!
        if (isMainEdge) {
          col = vec3(0.14, 0.24, 0.38);
          alpha = 0.14;
        } else if (isCross || isMainDist || isDistMg) {
          col = vec3(0.45, 0.78, 0.68);
          alpha = 0.45;
        } else {
          float dv4 = (bt - wWave) * 3.2;
          float f = exp(-(dv4 * dv4));
          col = mix(vec3(0.0, 0.72, 0.58), vec3(0.25, 1.0, 0.86), 0.35 * pulse + 0.55 * f);
          alpha = clamp(max(alpha, 0.35) * (0.95 + 0.45 * pulse), 0.0, 0.96);
        }
      } else if (u_beat == 1) {
        // Beat 2: INVERT! Outer domains go DARK; Main Grid & ALL boundary ties blaze VIVID GOLD!
        if (isMainEdge || isCross || isMainDist || isDistMg || isCut) {
          col = mix(vec3(0.98, 0.72, 0.12), vec3(1.0, 0.94, 0.56), 0.55 * pulse);
          alpha = 1.0;
        } else {
          col = vec3(0.08, 0.14, 0.24);
          alpha *= 0.12;
        }
      } else {
        // Beat 3: Outer domains refresh bright ICE BLUE (back-substitution); core subtle blue
        if (isMainEdge) {
          col = vec3(0.22, 0.55, 0.85);
          alpha = 0.48;
        } else if (isCross || isMainDist || isDistMg) {
          col = vec3(0.65, 0.88, 1.0);
          alpha = 0.78;
        } else {
          float dv5 = ((1.0 - bt) - wWave) * 3.2;
          float f = exp(-(dv5 * dv5));
          col = mix(a_color.rgb, vec3(0.24, 0.82, 1.0), 0.52 * (1.0 - bt * 0.45) + 0.45 * f);
          alpha = clamp(max(alpha, 0.35) * (0.9 + 0.4 * pulse), 0.0, 0.96);
        }
      }
    }

    // Overload crimson pulse (stage 4 or post-solve)
    if (isOverload && u_stage == 4) {
      float blink = 0.5 + 0.5 * sin(u_time * 6.5);
      col = mix(vec3(0.95, 0.22, 0.30), vec3(1.0, 0.62, 0.66), blink * 0.6);
      alpha = 0.92;
    }

    // Partition highlight / background dimming
    if (u_selectedPart >= -0.5) {
      bool inA = abs(a_parts.x - u_selectedPart) < 0.25;
      bool inB = abs(a_parts.y - u_selectedPart) < 0.25;
      if (inA && inB) {
        float glow = 0.85 + 0.15 * sin(u_time * 4.0);
        col = mix(a_color.rgb, vec3(0.92, 0.99, 1.0), 0.22 * glow);
        alpha = 0.95;
      } else if (inA || inB) {
        col = vec3(0.98, 0.75, 0.22);
        alpha = 1.0;
      } else {
        float lum = dot(col, vec3(0.3, 0.59, 0.11));
        col = mix(vec3(lum * 0.45, lum * 0.58, lum * 0.78), col, 0.18);
        alpha = min(alpha, 0.11) * 0.65;
      }
    }

    v_color = vec4(col, clamp(alpha, 0.0, 1.0));
  }`;

  const EDGE_FS = `#version 300 es
  precision mediump float;
  in vec4 v_color;
  out vec4 outColor;
  void main() {
    if (v_color.a < 0.008) discard;
    outColor = v_color;
  }`;

  // Thick antialiased glowing ribbon edges (for cut edges, overloads, main grid, selected partition)
  const RIBBON_VS = `#version 300 es
  precision highp float;
  layout(location=0) in vec2 a_p0;
  layout(location=1) in vec2 a_p1;
  layout(location=2) in vec4 a_color;   // rgba float
  layout(location=3) in float a_width;  // screen px half-width (incl glow feather)

  uniform vec2 u_res;
  uniform vec2 u_offset;
  uniform float u_scale;

  out vec4 v_color;
  out vec2 v_uv; // y in [-1, 1] across width

  const vec2 QUAD[6] = vec2[6](
    vec2(0.0, -1.0), vec2(1.0, -1.0), vec2(1.0,  1.0),
    vec2(0.0, -1.0), vec2(1.0,  1.0), vec2(0.0,  1.0)
  );

  void main() {
    vec2 q = QUAD[gl_VertexID];
    vec2 s0 = vec2(u_offset.x + a_p0.x * u_scale, u_offset.y - a_p0.y * u_scale);
    vec2 s1 = vec2(u_offset.x + a_p1.x * u_scale, u_offset.y - a_p1.y * u_scale);
    vec2 d = s1 - s0;
    float len = max(length(d), 0.001);
    vec2 dir = d / len;
    vec2 nrm = vec2(-dir.y, dir.x);
    vec2 sp = mix(s0, s1, q.x) + nrm * (q.y * a_width);
    vec2 clip = vec2((sp.x / u_res.x) * 2.0 - 1.0, 1.0 - (sp.y / u_res.y) * 2.0);
    gl_Position = vec4(clip, 0.0, 1.0);
    v_color = a_color;
    v_uv = q;
  }`;

  const RIBBON_FS = `#version 300 es
  precision mediump float;
  in vec4 v_color;
  in vec2 v_uv;
  out vec4 outColor;
  void main() {
    float ad = abs(v_uv.y);
    float core = 1.0 - smoothstep(0.28, 0.56, ad);
    float halo = exp(-ad * ad * 4.5) * 0.45;
    float a = clamp(core + halo, 0.0, 1.0) * v_color.a;
    if (a < 0.01) discard;
    vec3 col = mix(v_color.rgb, vec3(1.0), core * 0.25);
    outColor = vec4(col, a);
  }`;

  // Instanced SDF vector nodes: 0=Circle (Dist), 1=Square (Main), 2=5-Star (MG), 3=Diamond (Boundary/PCC)
  const NODE_VS = `#version 300 es
  precision highp float;
  layout(location=0) in vec2 a_pos;
  layout(location=1) in vec3 a_color;    // u8 norm
  layout(location=2) in vec4 a_style;    // x=sizeHint(0..255), y=shape(0..3), z=layer(0..2), w=flags(u8)
  layout(location=3) in float a_part;    // -1 main, 0..P-1 partition
  layout(location=4) in vec2 a_timing;   // x=revealDepth, y=partWave

  uniform vec2 u_res;
  uniform vec2 u_offset;
  uniform float u_scale;
  uniform float u_dpr;
  uniform float u_time;
  uniform float u_selectedPart;
  uniform float u_selectedBus;
  uniform float u_hoverBus;
  uniform int u_stage;
  uniform float u_stageT;
  uniform int u_beat;
  uniform float u_beatT;
  uniform float u_busScale;     // LOD multiplier calibrated to bus count & zoom
  uniform vec4 u_layerMask;     // x=main, y=iface, z=dist, w=mg
  uniform float u_partCount;    // total partitions for staggered Stage 2 bloom

  out vec2 v_uv;
  out vec3 v_color;
  out float v_alpha;
  out float v_shape;
  out float v_highlight;
  out float v_flags;
  out float v_pxSize;

  const vec2 QUAD[6] = vec2[6](
    vec2(-1.0, -1.0), vec2( 1.0, -1.0), vec2( 1.0,  1.0),
    vec2(-1.0, -1.0), vec2( 1.0,  1.0), vec2(-1.0,  1.0)
  );

  void main() {
    int layer = int(a_style.z + 0.5);
    int fl = int(a_style.w + 0.5);
    bool isBound = (fl & 1) != 0;
    bool isPcc   = (fl & 2) != 0;
    bool isLv    = (fl & 8) != 0;
    bool isTie   = (fl & 16) != 0;
    bool isNbHi  = (fl & 128) != 0; // dynamic neighbor of selected partition

    bool vis = true;
    if (layer == 2) vis = u_layerMask.w > 0.5;
    else if (layer == 0) vis = u_layerMask.x > 0.5;
    else vis = (u_layerMask.z > 0.5) || (isPcc && u_layerMask.w > 0.5) || ((isBound || isTie) && u_layerMask.y > 0.5);

    if (!vis) {
      gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
      v_alpha = 0.0;
      return;
    }

    vec2 sp = vec2(u_offset.x + a_pos.x * u_scale, u_offset.y - a_pos.y * u_scale);
    // Cheap frustum cull with generous margin for star halos
    if (sp.x < -30.0 || sp.x > u_res.x + 30.0 || sp.y < -30.0 || sp.y > u_res.y + 30.0) {
      gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
      v_alpha = 0.0;
      return;
    }

    float shape = a_style.y;
    float baseR = (a_style.x * 0.06) * u_busScale;
    // Clamp smartly per role so main squares & MG 5-stars ALWAYS pop while 100k LV stays sharp
    float rPx;
    if (layer == 0) {
      rPx = (u_busScale < 0.85) ? clamp(baseR * 1.18, 2.8, 12.0) : clamp(baseR * 1.75, 4.4, 13.5);
    } else if (layer == 2) {
      rPx = (u_busScale < 0.85) ? clamp(baseR * 1.48, 3.8, 14.5) : clamp(baseR * 2.15, 5.8, 16.0);
    } else if (isPcc) {
      rPx = clamp(baseR * 1.45, 3.6, 11.0);
    } else if (isTie || isBound) {
      rPx = clamp(baseR * 1.15, 2.2, 8.8);
    } else if (isLv) {
      rPx = clamp(baseR * 0.72, 1.3, 6.2);
    } else {
      rPx = clamp(baseR * 0.94, 1.7, 7.6);
    }

    vec3 col = a_color;
    float alpha = (layer == 0 || layer == 2 || isPcc) ? 0.98 : (isLv ? 0.80 : 0.90);
    float hi = 0.0;

    // Stage 1: radial import ripple (safe dv*dv, zero GLSL pow(neg, 2.0) NaN!)
    if (u_stage == 1) {
      float reveal = clamp(u_stageT, 0.0, 1.0) * 1.18;
      float d = a_timing.x;
      float band = smoothstep(d - 0.02, d + 0.05, reveal);
      float dv1 = (reveal - d) * 14.0;
      float front = exp(-(dv1 * dv1));
      col = mix(col, vec3(0.45, 0.94, 1.0), front * 0.85);
      rPx *= (0.4 + 0.6 * band + front * 0.65);
      alpha *= band;
      hi = max(hi, front * 0.8);
    }
    // Stage 2: partitioning (candidate boundary search -> lock boundaries -> crisp island coloring, NO radar!)
    else if (u_stage == 2) {
      float st2 = clamp(u_stageT, 0.0, 1.0);
      bool isBoundaryNode = isTie || isPcc || (isBound && layer == 1);
      if (st2 < 0.32) {
        // Phase 1: cool grey-slate base; candidate boundary nodes blink crisp gold
        if (isBoundaryNode) {
          float blink = 0.5 + 0.5 * sin(u_time * 11.0 + a_timing.x * 24.0);
          col = mix(vec3(0.96, 0.70, 0.18), vec3(1.0, 0.92, 0.56), blink);
          rPx *= (1.35 + 0.50 * blink);
          alpha = 1.0;
          hi = 0.95;
        } else if (layer == 0) {
          col = vec3(0.30, 0.52, 0.74);
          alpha = 0.55;
        } else {
          col = vec3(0.24, 0.36, 0.50);
          alpha = isLv ? 0.30 : 0.44;
        }
      } else if (st2 < 0.62) {
        // Phase 2: interior dims deep navy; TRUE boundary nodes lock bright gold-red & enlarged
        if (isBoundaryNode) {
          float pulse = 0.5 + 0.5 * sin((st2 - 0.32) * 56.0);
          col = mix(vec3(1.0, 0.76, 0.14), vec3(1.0, 0.34, 0.38), 0.36 * pulse);
          rPx *= (1.65 + 0.52 * pulse);
          alpha = 1.0;
          hi = 1.15;
        } else if (layer == 0) {
          col = vec3(0.20, 0.42, 0.66);
          alpha = 0.42;
        } else {
          col = vec3(0.14, 0.22, 0.34);
          alpha = 0.14;
        }
      } else {
        // Phase 3: crisp block-by-block island coloring (each domain lights up whole!)
        float t = (st2 - 0.62) / 0.38;
        float pSlot = (a_part >= 0.0 && u_partCount > 1.0) ? fract(a_part * 0.6180339) * 0.74 : 0.0;
        float lit = (layer == 0) ? 1.0 : smoothstep(pSlot, pSlot + 0.16, t);
        float pop = (layer == 0) ? 0.0 : sin(lit * 3.1415926);
        if (isBoundaryNode) {
          col = mix(vec3(1.0, 0.78, 0.20), a_color, 0.32 * lit);
          rPx *= (1.35 - 0.20 * lit);
          alpha = 1.0;
          hi = 0.75;
        } else {
          col = mix(vec3(0.14, 0.22, 0.34), a_color, lit);
          col = mix(col, vec3(1.0), pop * 0.38);
          rPx *= (0.72 + 0.28 * lit + pop * 0.45);
          alpha = mix(0.14, alpha, lit);
          hi = max(hi, pop * 0.65);
        }
      }
    }
    // Stage 3: Newton-Schur 3-beat alternating spotlight (outer green <-> core gold <-> outer blue!)
    else if (u_stage == 3) {
      float bt = clamp(u_beatT, 0.0, 1.0);
      float pulse = 0.55 + 0.45 * sin(bt * 3.1415926);
      if (u_beat == 0) {
        // Beat 1: Outer dist/MG domains blaze EMERALD GREEN; Main Grid dimmed!
        if (layer == 0) {
          col = vec3(0.16, 0.28, 0.44);
          alpha = 0.18;
          rPx *= 0.85;
        } else {
          col = mix(vec3(0.0, 0.78, 0.62), vec3(0.32, 1.0, 0.88), 0.45 * pulse);
          rPx *= (1.05 + 0.24 * pulse);
          alpha = 0.92;
          hi = 0.45 * pulse;
        }
      } else if (u_beat == 1) {
        // Beat 2: INVERT! Outer dist/MG go DARK; Main Grid squares & boundary diamonds blaze GOLD!
        if (layer == 0 || isTie || isPcc || isBound) {
          col = mix(vec3(1.0, 0.76, 0.14), vec3(1.0, 0.95, 0.62), 0.55 * pulse);
          rPx *= (1.32 + 0.42 * pulse);
          alpha = 1.0;
          hi = 1.05;
        } else {
          col = vec3(0.09, 0.16, 0.26);
          alpha = 0.12;
          rPx *= 0.80;
        }
      } else {
        // Beat 3: Outer dist/MG refresh bright ICE BLUE (back-substitution voltage update)
        if (layer == 0) {
          col = vec3(0.28, 0.72, 1.0);
          alpha = 0.65;
        } else {
          col = mix(a_color, vec3(0.28, 0.85, 1.0), 0.58 * (1.0 - bt * 0.4));
          rPx *= (1.02 + 0.22 * pulse);
          alpha = 0.92;
          hi = 0.38 * pulse;
        }
      }
    }

    // Partition selection dimming + highlight
    if (u_selectedPart >= -0.5) {
      bool inSel = abs(a_part - u_selectedPart) < 0.25;
      if (inSel) {
        float p = 0.5 + 0.5 * sin(u_time * 4.2);
        rPx = max(rPx * 1.42, isLv ? 2.6 : 4.2);
        col = mix(a_color, vec3(0.95, 1.0, 1.0), 0.18 + 0.14 * p);
        alpha = 1.0;
        hi = 0.72 + 0.28 * p;
      } else if (isNbHi) {
        rPx = max(rPx * 1.35, 5.4);
        col = vec3(0.98, 0.76, 0.22);
        alpha = 1.0;
        hi = 0.9;
      } else {
        float lum = dot(col, vec3(0.3, 0.59, 0.11));
        col = mix(vec3(lum * 0.38, lum * 0.52, lum * 0.72), col, 0.16);
        alpha = 0.11;
      }
    }

    // Individual hovered / selected bus emphasis
    float idxF = float(gl_InstanceID);
    if (abs(idxF - u_hoverBus) < 0.25) {
      rPx = max(rPx * 1.55, 7.5);
      hi = 1.0;
      alpha = 1.0;
    }
    if (abs(idxF - u_selectedBus) < 0.25) {
      rPx = max(rPx * 1.75, 9.5);
      hi = 1.25;
      alpha = 1.0;
    }

    // Pad quad so SDF glow halo never clips
    float pad = (layer == 0 || layer == 2 || hi > 0.3) ? 1.85 : 1.35;
    vec2 q = QUAD[gl_VertexID];
    vec2 pScreen = sp + q * (rPx * pad);
    vec2 clip = vec2((pScreen.x / u_res.x) * 2.0 - 1.0, 1.0 - (pScreen.y / u_res.y) * 2.0);
    gl_Position = vec4(clip, 0.0, 1.0);

    v_uv = q * pad;
    v_color = col;
    v_alpha = alpha;
    v_shape = shape;
    v_highlight = hi;
    v_flags = a_style.w;
    v_pxSize = rPx * u_dpr;
  }`;

  const NODE_FS = `#version 300 es
  precision highp float;
  in vec2 v_uv;
  in vec3 v_color;
  in float v_alpha;
  in float v_shape;
  in float v_highlight;
  in float v_flags;
  in float v_pxSize;

  out vec4 outColor;

  // Exact IQ 5-point star SDF (centered at 0, outer radius r, inner factor rf)
  float sdStar5(vec2 p, float r, float rf) {
    const vec2 k1 = vec2(0.809016994375, -0.587785252292);
    const vec2 k2 = vec2(-k1.x, k1.y);
    p.y = -p.y; // point upright
    p.x = abs(p.x);
    p -= 2.0 * max(dot(k1, p), 0.0) * k1;
    p -= 2.0 * max(dot(k2, p), 0.0) * k2;
    p.x = abs(p.x);
    p.y -= r;
    vec2 ba = rf * vec2(-k1.y, k1.x) - vec2(0.0, 1.0);
    float h = clamp(dot(p, ba) / dot(ba, ba), 0.0, r);
    return length(p - ba * h) * sign(p.y * ba.x - p.x * ba.y);
  }

  float sdRoundBox(vec2 p, vec2 b, float r) {
    vec2 q = abs(p) - b + r;
    return length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - r;
  }

  float sdDiamond(vec2 p, float s) {
    vec2 q = abs(p);
    return (q.x + q.y - s) * 0.70710678;
  }

  void main() {
    if (v_alpha < 0.01) discard;
    float aa = max(1.1 / max(v_pxSize, 1.0), 0.05);
    int sh = int(v_shape + 0.5);
    int fl = int(v_flags + 0.5);
    bool isBound = (fl & 1) != 0;
    bool isPcc   = (fl & 2) != 0;
    bool isTie   = (fl & 16) != 0;

    float d;
    if (sh == 1) {
      // Main Grid: crisp rounded square
      d = sdRoundBox(v_uv, vec2(0.84, 0.84), 0.16);
    } else if (sh == 2) {
      // Microgrid: crisp 5-point star
      d = sdStar5(v_uv, 1.08, 0.46);
    } else if (sh == 3) {
      // Boundary / PCC: diamond
      d = sdDiamond(v_uv, 1.06);
    } else {
      // Distribution: circle
      d = length(v_uv) - 0.86;
    }

    float fill = 1.0 - smoothstep(-aa, aa, d);
    vec3 col = v_color;
    float a = fill * v_alpha;

    // Crisp vector inner border on Main squares, Microgrid stars, and Diamonds
    if (sh == 1) {
      float border = smoothstep(-0.26 - aa, -0.26 + aa, d) * fill;
      float outerGlow = exp(-max(d, 0.0) * 4.2) * 0.42 * v_alpha;
      col = mix(col, vec3(0.88, 0.97, 1.0), border * 0.78);
      // Dark crisp inner center dot accent at larger zoom
      float r2 = length(v_uv);
      col = mix(col, vec3(0.95, 0.99, 1.0), (1.0 - smoothstep(0.0, 0.36, r2)) * 0.35);
      a = max(a, outerGlow);
      if (fill < 0.5) col = vec3(0.22, 0.74, 1.0);
    } else if (sh == 2) {
      float border = smoothstep(-0.18 - aa, -0.18 + aa, d) * fill;
      float glow = exp(-max(d, 0.0) * 3.4) * 0.55 * v_alpha;
      col = mix(col, vec3(1.0, 0.96, 1.0), border * 0.65);
      a = max(a, glow);
      if (fill < 0.4) col = mix(v_color, vec3(0.82, 0.62, 1.0), 0.4);
    } else if (sh == 3) {
      float ring = smoothstep(-0.22 - aa, -0.22 + aa, d) * fill;
      float goldHalo = exp(-max(d, 0.0) * 4.5) * 0.45 * v_alpha;
      col = mix(col, vec3(0.99, 0.82, 0.32), ring * 0.88);
      a = max(a, goldHalo);
      if (fill < 0.4) col = vec3(0.98, 0.76, 0.22);
    } else if ((isPcc || isTie || isBound) && v_pxSize > 5.0) {
      float ring = smoothstep(-0.22 - aa, -0.22 + aa, d) * fill;
      col = mix(col, vec3(0.98, 0.78, 0.28), ring * 0.65);
    }

    // Highlight halo (selected bus / hover / selected partition pulse)
    if (v_highlight > 0.05) {
      float hGlow = exp(-max(d, 0.0) * 3.0) * min(0.75, v_highlight * 0.55);
      if (v_highlight > 1.05) {
        // Double white-gold selection ring
        float selRing = 1.0 - smoothstep(0.0, aa * 2.2, abs(d - 0.34));
        col = mix(col, vec3(1.0, 0.94, 0.62), selRing);
        a = max(a, selRing * 0.98);
      }
      a = max(a, hGlow);
    }

    if (a < 0.01) discard;
    outColor = vec4(col, clamp(a, 0.0, 1.0));
  }`;

  // GPU-driven animated energy flow streaks
  const PARTICLE_VS = `#version 300 es
  precision highp float;
  layout(location=0) in vec2 a_p0;
  layout(location=1) in vec2 a_p1;
  layout(location=2) in vec4 a_info;   // x=speed, y=seedPhase, z=sizePx, w=dir(+1/-1)
  layout(location=3) in vec4 a_color;  // rgba
  layout(location=4) in vec2 a_parts;  // partFrom, partTo
  layout(location=5) in float a_flags;

  uniform vec2 u_res;
  uniform vec2 u_offset;
  uniform float u_scale;
  uniform float u_time;
  uniform float u_selectedPart;
  uniform int u_stage;
  uniform int u_beat;
  uniform float u_beatT;
  uniform float u_speedMul;
  uniform vec4 u_layerMask;

  out vec2 v_uv;
  out vec4 v_color;

  const vec2 QUAD[6] = vec2[6](
    vec2(-1.0, -1.0), vec2( 1.0, -1.0), vec2( 1.0,  1.0),
    vec2(-1.0, -1.0), vec2( 1.0,  1.0), vec2(-1.0,  1.0)
  );

  void main() {
    if (u_stage == 1 || u_stage == 2) {
      gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
      v_color = vec4(0.0);
      return;
    }
    int fl = int(a_flags + 0.5);
    bool isMainDist = (fl & 1) != 0;
    bool isDistMg   = (fl & 2) != 0;
    bool isOverload = (fl & 8) != 0;
    bool isMgInt    = (fl & 32) != 0;
    bool isCross    = (fl & 64) != 0;
    bool isMainEdge = (a_parts.x < -0.5 && a_parts.y < -0.5 && !isMainDist && !isDistMg && !isMgInt);

    bool vis = true;
    if (isMgInt || isDistMg) vis = u_layerMask.w > 0.5;
    else if (isMainDist) vis = u_layerMask.y > 0.5;
    else if (isMainEdge) vis = u_layerMask.x > 0.5;
    else vis = u_layerMask.z > 0.5;
    if (!vis) {
      gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
      v_color = vec4(0.0);
      return;
    }

    vec2 s0 = vec2(u_offset.x + a_p0.x * u_scale, u_offset.y - a_p0.y * u_scale);
    vec2 s1 = vec2(u_offset.x + a_p1.x * u_scale, u_offset.y - a_p1.y * u_scale);
    vec2 d = s1 - s0;
    float len = length(d);
    float minLen = (u_stage == 3) ? 3.2 : 7.0;
    if (len < minLen) {
      gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
      v_color = vec4(0.0);
      return;
    }

    bool inSel = false;
    bool isTieSel = false;
    float alpha = a_color.a;
    vec3 col = a_color.rgb;
    float spd = a_info.x * u_speedMul;

    if (u_selectedPart >= -0.5) {
      bool inA = abs(a_parts.x - u_selectedPart) < 0.25;
      bool inB = abs(a_parts.y - u_selectedPart) < 0.25;
      if (inA && inB) {
        inSel = true;
        spd *= 1.8;
        alpha = 1.0;
        col = vec3(0.45, 0.98, 1.0);
      } else if (inA || inB) {
        isTieSel = true;
        spd *= 1.6;
        alpha = 1.0;
        col = vec3(1.0, 0.84, 0.28);
      } else {
        gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
        v_color = vec4(0.0);
        return;
      }
    }

    float dirSign = a_info.w;
    float t;
    if (u_stage == 3) {
      if (u_beat == 0) {
        if (isMainEdge || isCross) { gl_Position = vec4(2.0,2.0,0.0,1.0); v_color = vec4(0.0); return; }
        t = fract(u_beatT * 1.5 + a_info.y);
        col = vec3(0.1, 0.98, 0.84);
        alpha = 0.95;
      } else if (u_beat == 1) {
        if (!isMainEdge && !isCross && !isMainDist && !isDistMg) { gl_Position = vec4(2.0,2.0,0.0,1.0); v_color = vec4(0.0); return; }
        t = fract(u_beatT * 2.0 + a_info.y);
        col = vec3(1.0, 0.82, 0.26);
        alpha = 1.0;
      } else {
        if (isMainEdge || isCross) { gl_Position = vec4(2.0,2.0,0.0,1.0); v_color = vec4(0.0); return; }
        t = fract(1.0 - u_beatT * 1.5 + a_info.y);
        col = vec3(0.38, 0.86, 1.0);
        alpha = 0.95;
      }
    } else {
      float prog = fract(u_time * (spd / max(len, 42.0)) + a_info.y);
      t = (dirSign < 0.0) ? (1.0 - prog) : prog;
    }

    if (isOverload && u_stage == 4) {
      col = vec3(1.0, 0.36, 0.42);
      alpha = 1.0;
    }

    vec2 center = mix(s0, s1, t);
    if (center.x < -16.0 || center.x > u_res.x + 16.0 || center.y < -16.0 || center.y > u_res.y + 16.0) {
      gl_Position = vec4(2.0, 2.0, 0.0, 1.0);
      v_color = vec4(0.0);
      return;
    }

    vec2 dir = (d / len) * (dirSign < 0.0 ? -1.0 : 1.0);
    vec2 nrm = vec2(-dir.y, dir.x);
    float rad = a_info.z * ((inSel || isTieSel || isOverload) ? 1.45 : 1.0);
    float tail = min(len * 0.28, rad * 3.8);
    vec2 q = QUAD[gl_VertexID];
    vec2 sp = center + dir * (q.x * tail * 0.65) + nrm * (q.y * rad);
    vec2 clip = vec2((sp.x / u_res.x) * 2.0 - 1.0, 1.0 - (sp.y / u_res.y) * 2.0);
    gl_Position = vec4(clip, 0.0, 1.0);
    v_uv = q;
    v_color = vec4(col, alpha);
  }`;

  const PARTICLE_FS = `#version 300 es
  precision mediump float;
  in vec2 v_uv;
  in vec4 v_color;
  out vec4 outColor;
  void main() {
    if (v_color.a < 0.01) discard;
    // Bright teardrop head at x=+0.45 tapering smoothly backward to x=-1.0
    float headD = length(vec2((v_uv.x - 0.35) * 1.15, v_uv.y));
    float head = 1.0 - smoothstep(0.15, 0.68, headD);
    float trail = smoothstep(-1.0, 0.35, v_uv.x) * (1.0 - smoothstep(0.0, 0.72, abs(v_uv.y))) * 0.65;
    float a = max(head, trail) * v_color.a;
    if (a < 0.015) discard;
    vec3 col = mix(v_color.rgb, vec3(1.0), head * 0.55);
    outColor = vec4(col, a);
  }`;

  function compileShader(gl, type, src) {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      const msg = gl.getShaderInfoLog(sh) || 'shader compile error';
      gl.deleteShader(sh);
      throw new Error(msg);
    }
    return sh;
  }

  function createProgram(gl, vsSrc, fsSrc) {
    const p = gl.createProgram();
    const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
    const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
    gl.attachShader(p, vs);
    gl.attachShader(p, fs);
    gl.linkProgram(p);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
      const msg = gl.getProgramInfoLog(p) || 'program link error';
      gl.deleteProgram(p);
      throw new Error(msg);
    }
    return p;
  }

  // ── Uniform CSR 2D Spatial Grid (O(1) hit-test for 100k+ buses) ───────
  class SpatialGrid {
    constructor(dim = 192) {
      this.dim = dim;
      this.bounds = [-1, 1, -1, 1];
      this.offsets = null;
      this.indices = null;
      this.count = 0;
    }
    build(pos, count, bounds) {
      this.count = count;
      if (!count) { this.offsets = null; this.indices = null; return; }
      const d = this.dim;
      const x0 = bounds[0] - 1e-4, x1 = bounds[1] + 1e-4;
      const y0 = bounds[2] - 1e-4, y1 = bounds[3] + 1e-4;
      this.bounds = [x0, x1, y0, y1];
      const invX = d / Math.max(x1 - x0, 1e-6);
      const invY = d / Math.max(y1 - y0, 1e-6);
      const cells = d * d;
      const counts = new Uint32Array(cells);
      const cellOf = new Uint32Array(count);
      for (let i = 0; i < count; i++) {
        const cx = clamp(((pos[i * 2] - x0) * invX) | 0, 0, d - 1);
        const cy = clamp(((pos[i * 2 + 1] - y0) * invY) | 0, 0, d - 1);
        const c = cy * d + cx;
        cellOf[i] = c;
        counts[c]++;
      }
      const offsets = new Uint32Array(cells + 1);
      for (let c = 0; c < cells; c++) offsets[c + 1] = offsets[c] + counts[c];
      const cursor = offsets.slice(0, cells);
      const indices = new Uint32Array(count);
      for (let i = 0; i < count; i++) {
        const c = cellOf[i];
        indices[cursor[c]++] = i;
      }
      this.offsets = offsets;
      this.indices = indices;
    }
    queryNearest(pos, wx, wy, tolWorld, isVisibleFn) {
      if (!this.offsets || !this.count) return -1;
      const d = this.dim;
      const [x0, x1, y0, y1] = this.bounds;
      const invX = d / Math.max(x1 - x0, 1e-6);
      const invY = d / Math.max(y1 - y0, 1e-6);
      const cx0 = clamp(Math.floor((wx - tolWorld - x0) * invX), 0, d - 1);
      const cx1 = clamp(Math.floor((wx + tolWorld - x0) * invX), 0, d - 1);
      const cy0 = clamp(Math.floor((wy - tolWorld - y0) * invY), 0, d - 1);
      const cy1 = clamp(Math.floor((wy + tolWorld - y0) * invY), 0, d - 1);
      let best = -1;
      let bestD2 = tolWorld * tolWorld;
      const offs = this.offsets, inds = this.indices;
      for (let cy = cy0; cy <= cy1; cy++) {
        const row = cy * d;
        for (let cx = cx0; cx <= cx1; cx++) {
          const c = row + cx;
          const s = offs[c], e = offs[c + 1];
          for (let k = s; k < e; k++) {
            const idx = inds[k];
            if (isVisibleFn && !isVisibleFn(idx)) continue;
            const dx = pos[idx * 2] - wx;
            const dy = pos[idx * 2 + 1] - wy;
            const d2 = dx * dx + dy * dy;
            if (d2 < bestD2) { bestD2 = d2; best = idx; }
          }
        }
      }
      return best;
    }
  }

  // ── Main Engine Class ─────────────────────────────────────────────────
  class GridTopologyEngine {
    constructor(glCanvas, overlayCanvas, callbacks = {}) {
      this.canvas = glCanvas;
      this.overlay = overlayCanvas;
      this.octx = overlayCanvas.getContext('2d');
      this.cb = callbacks;

      this.width = 0;
      this.height = 0;
      this.dpr = Math.min(window.devicePixelRatio || 1, 2);
      this.scale = 100;
      this.offset = { x: 0, y: 0 };
      this.flyAnim = null;

      this.layers = { main: true, interface: true, distribution: true, microgrid: true };
      this.colorMode = 'partition'; // partition | voltage | vm | loading
      this.selectedPartIdx = -1;    // -1 none, 0..P-1
      this.selectedBusIdx = -1;
      this.selectedEdgeIdx = -1;
      this.hoverBusIdx = -1;
      this.hoverEdgeIdx = -1;
      this.searchMatches = null;    // Uint32Array of matched indices or null

      // 4-stage animation state
      this.stage = 4;               // 1=import, 2=partition, 3=solve, 4=flow
      this.stageT = 1.0;
      this.stageStartT = 0.0;
      this.stagePlaying = false;
      this.stageStartMs = 0;
      this.stageDurationMs = 1500;
      this.stageQueue = [];
      this.liveMode = null;         // null | 'partition-scan' | 'partition-cut' | 'solve'
      this.liveStartMs = 0;
      this.livePartCount = 0;
      this.livePhaseLabel = '';
      this.solveBeat = 0;           // 0=elim, 1=coord, 2=backsub
      this.solveBeatT = 0;
      this.solveIterIdx = 0;
      this.solveSpeed = 1.0;
      this.flowRunning = true;
      this.overloadBadgeRects = []; // clickable badges in screen px

      // Graph typed-array store
      this.g = null;
      this.busGrid = new SpatialGrid(192);
      this.partTieEdges = [];       // per partIdx -> array of cross-partition edgeIdx
      this.partNeighborBuses = [];  // per partIdx -> array of neighbor busIdx
      this.busToEdges = null;       // CSR adjacency for fast edge picking around hovered/clicked area

      // FPS tracking
      this._fpsFrames = 0;
      this._fpsLast = performance.now();
      this.fps = 60;
      this.rafId = null;
      this.dirty = true;
      this.isWebGL = false;
      this._initGL();
      this._bindContextRecovery();
      this._bindEvents();
      this._startLoop();
    }

    _bindContextRecovery() {
      this.canvas.addEventListener('webglcontextlost', (ev) => {
        ev.preventDefault();
        this.dirty = true;
      }, false);
      this.canvas.addEventListener('webglcontextrestored', () => {
        this._initGL();
        if (this.isWebGL && this.g) {
          this._rebuildStylesAndColors();
          this._uploadStaticAndDynamic();
          if (this.g.solved) this._rebuildParticles();
        }
        this.dirty = true;
      }, false);
    }

    _initGL() {
      let gl = null;
      try {
        gl = this.canvas.getContext('webgl2', {
          alpha: true,
          antialias: true,
          powerPreference: 'high-performance',
          preserveDrawingBuffer: false,
        });
      } catch (_) { gl = null; }

      if (!gl) {
        this.gl = null;
        this.isWebGL = false;
        this.ctx2d = this.canvas.getContext('2d');
        return;
      }
      try {
        this.gl = gl;
        this.edgeProg = createProgram(gl, EDGE_VS, EDGE_FS);
        this.ribbonProg = createProgram(gl, RIBBON_VS, RIBBON_FS);
        this.nodeProg = createProgram(gl, NODE_VS, NODE_FS);
        this.partProg = createProgram(gl, PARTICLE_VS, PARTICLE_FS);

        this.edgeVao = gl.createVertexArray();
        this.ribbonVao = gl.createVertexArray();
        this.nodeVao = gl.createVertexArray();
        this.partVao = gl.createVertexArray();
        this.bufs = {};
        for (const k of [
          'e_p0', 'e_p1', 'e_col', 'e_meta', 'e_parts', 'e_flags',
          'r_p0', 'r_p1', 'r_col', 'r_width',
          'n_pos', 'n_col', 'n_style', 'n_part', 'n_timing',
          'p_p0', 'p_p1', 'p_info', 'p_col', 'p_parts', 'p_flags',
        ]) this.bufs[k] = gl.createBuffer();

        this.ribbonCount = 0;
        this.particleCount = 0;

        this.uEdge = this._uniforms(this.edgeProg, [
          'u_res', 'u_offset', 'u_scale', 'u_time', 'u_selectedPart',
          'u_stage', 'u_stageT', 'u_beat', 'u_beatT', 'u_lodAlpha', 'u_layerMask', 'u_partCount',
        ]);
        this.uRibbon = this._uniforms(this.ribbonProg, ['u_res', 'u_offset', 'u_scale']);
        this.uNode = this._uniforms(this.nodeProg, [
          'u_res', 'u_offset', 'u_scale', 'u_dpr', 'u_time', 'u_selectedPart',
          'u_selectedBus', 'u_hoverBus', 'u_stage', 'u_stageT', 'u_beat', 'u_beatT',
          'u_busScale', 'u_layerMask', 'u_partCount',
        ]);
        this.uPart = this._uniforms(this.partProg, [
          'u_res', 'u_offset', 'u_scale', 'u_time', 'u_selectedPart',
          'u_stage', 'u_beat', 'u_beatT', 'u_speedMul', 'u_layerMask',
        ]);
        this.isWebGL = true;
      } catch (err) {
        console.warn('WebGL2 init fallback to Canvas2D:', err);
        this.gl = null;
        this.isWebGL = false;
        this.ctx2d = this.canvas.getContext('2d');
      }
    }

    _uniforms(prog, names) {
      const m = {};
      for (const n of names) m[n] = this.gl.getUniformLocation(prog, n);
      return m;
    }

    resize() {
      const rect = this.overlay.parentElement.getBoundingClientRect();
      const w = Math.max(1, Math.round(rect.width));
      const h = Math.max(1, Math.round(rect.height));
      if (this.width && this.height && (w !== this.width || h !== this.height)) {
        this.offset.x += (w - this.width) * 0.5;
        this.offset.y += (h - this.height) * 0.5;
      }
      this.width = w;
      this.height = h;
      this.dpr = Math.min(window.devicePixelRatio || 1, 2);
      const pw = Math.round(w * this.dpr);
      const ph = Math.round(h * this.dpr);
      if (this.canvas.width !== pw || this.canvas.height !== ph) {
        this.canvas.width = pw;
        this.canvas.height = ph;
      }
      if (this.overlay.width !== pw || this.overlay.height !== ph) {
        this.overlay.width = pw;
        this.overlay.height = ph;
      }
      if (this.gl) this.gl.viewport(0, 0, pw, ph);
      this.dirty = true;
    }

    clear() {
      this.g = null;
      this.selectedPartIdx = -1;
      this.selectedBusIdx = -1;
      this.selectedEdgeIdx = -1;
      this.hoverBusIdx = -1;
      this.hoverEdgeIdx = -1;
      this.ribbonCount = 0;
      this.particleCount = 0;
      this.stageQueue = [];
      this.stagePlaying = false;
      this.liveMode = null;
      this.dirty = true;
    }

    loadPreview(buffer) {
      const { header, arrays } = decodeGMS2(buffer);
      const n = header.bus_count;
      const m = header.edge_count;
      const names = new TextDecoder('utf-8').decode(arrays.bus_names || new Uint8Array(0)).split('\n');
      const busNamesLower = new Array(n);
      for (let i = 0; i < n; i++) busNamesLower[i] = (names[i] || '').toLowerCase();

      const partIdx = new Int32Array(n);
      partIdx.fill(-1);
      const busDepthArr = arrays.bus_depth || new Float32Array(n);
      const busWave = new Float32Array(n);
      for (let i = 0; i < n; i++) busWave[i] = clamp(1.0 - (busDepthArr[i] || 0), 0.0, 1.0);
      const ef = arrays.edge_flags || new Uint8Array(m);
      const previewTies = [];
      for (let i = 0; i < m; i++) {
        if (ef[i] & (EDGE_FLAG_MAIN_DIST | EDGE_FLAG_DIST_MG | EDGE_FLAG_CUT | EDGE_FLAG_CROSS_PART)) {
          previewTies.push(i);
        }
      }

      this.g = {
        solved: false,
        header,
        n,
        m,
        lineCount: header.line_count,
        trafoCount: header.trafo_count,
        bounds: header.bounds || [-1, 1, -1, 1],
        pos: arrays.pos,
        busKv: arrays.bus_kv,
        busLayer: arrays.bus_layer,
        busType: arrays.bus_type,
        busFlags: arrays.bus_flags,
        busFlagsOrig: new Uint8Array(arrays.bus_flags),
        busLoad: arrays.bus_load_mw,
        busSgen: arrays.bus_sgen_mw,
        busDepth: arrays.bus_depth,
        busWave,
        busNames: names,
        busNamesLower,
        partIdx,
        vm: null,
        va: null,
        busP: null,
        busQ: null,
        edgeFrom: arrays.edge_from,
        edgeTo: arrays.edge_to,
        edgeId: arrays.edge_id,
        edgeKind: arrays.edge_kind,
        edgeFlags: arrays.edge_flags,
        edgeWeight: arrays.edge_weight,
        edgeRate: arrays.edge_rate,
        edgeLoading: null,
        edgeP: null,
        edgeQ: null,
        edgePTo: null,
        edgeQTo: null,
        partCount: 0,
        partIds: [],
        partNames: [],
        partColors: [],
        partRgb: new Uint8Array(0),
        partTypes: [],
        partBusCounts: [],
        partCenters: [],
        partBounds: [],
        overloadEdges: new Uint32Array(0),
        cutEdges: new Uint32Array(previewTies),
        iterCount: 0,
        iterNumbers: [],
        iterResiduals: [],
        iterPartRes: new Float32Array(0),
        microgrids: header.microgrids || [],
        // Render caches
        nodeStyle: new Uint8Array(n * 4),
        nodeColor: new Uint8Array(n * 3),
        edgeColor: new Uint8Array(m * 4),
        // Map source edge id -> edgeIdx for fast lookup
        edgeIdMap: null,
      };

      this._buildEdgeLookup();
      this._buildBusAdjacency();
      this.busGrid.build(this.g.pos, n, this.g.bounds);
      this.selectedPartIdx = -1;
      this.selectedBusIdx = -1;
      this.selectedEdgeIdx = -1;
      this.hoverBusIdx = -1;
      this.partTieEdges = [];
      this.partNeighborBuses = [];

      this._rebuildStylesAndColors();
      if (this.isWebGL) this._uploadStaticAndDynamic();
      this.fit(false);
      // Fast snappy reveal on import (no sluggish waiting!)
      this.playStageSequence([{ stage: 1, durationMs: 420 }]);
      return header;
    }

    applyResult(buffer, mode = false) {
      if (!this.g) return null;
      this.liveMode = null;
      const { header, arrays } = decodeGMS2(buffer);
      const g = this.g;
      if (header.bus_count !== g.n || header.edge_count !== g.m) {
        throw new Error('求解结果与预览拓扑规模不匹配');
      }
      g.solved = true;
      if (arrays.pos && arrays.pos.length === g.n * 2) g.pos = arrays.pos;
      g.partIdx = arrays.part_idx;
      g.busFlags = new Uint8Array(arrays.bus_flags);
      g.busFlagsOrig = new Uint8Array(arrays.bus_flags);
      g.busWave = arrays.bus_wave;
      g.vm = arrays.vm;
      g.va = arrays.va;
      g.busP = arrays.bus_p;
      g.busQ = arrays.bus_q;
      g.edgeFlags = arrays.edge_flags;
      g.edgeLoading = arrays.edge_loading;
      g.edgeP = arrays.edge_p;
      g.edgeQ = arrays.edge_q;
      g.edgePTo = arrays.edge_p_to;
      g.edgeQTo = arrays.edge_q_to;
      g.partCount = header.part_count;
      g.partIds = header.part_ids || [];
      g.partNames = header.part_names || [];
      g.partColors = header.part_colors || [];
      g.partRgb = arrays.part_rgb || new Uint8Array(0);
      g.partTypes = header.part_types || [];
      g.partBusCounts = header.part_bus_counts || [];
      g.partCenters = header.part_centers || [];
      g.partBounds = header.part_bounds || [];
      g.overloadEdges = arrays.overload_edges || new Uint32Array(0);
      g.cutEdges = arrays.cut_edges || new Uint32Array(0);
      g.iterCount = header.iter_count || 0;
      g.iterNumbers = header.iter_numbers || [];
      g.iterResiduals = header.iter_residuals || [];
      g.iterPartRes = arrays.iter_part_res || new Float32Array(0);

      // Index cross-partition tie edges & neighbor endpoints per partition for instant highlight
      const pc = g.partCount;
      this.partTieEdges = Array.from({ length: pc }, () => []);
      const nbSets = Array.from({ length: pc }, () => new Set());
      for (let k = 0; k < g.cutEdges.length; k++) {
        const ei = g.cutEdges[k];
        const u = g.edgeFrom[ei], v = g.edgeTo[ei];
        const pa = g.partIdx[u], pb = g.partIdx[v];
        if (pa >= 0) { this.partTieEdges[pa].push(ei); nbSets[pa].add(v); }
        if (pb >= 0) { this.partTieEdges[pb].push(ei); nbSets[pb].add(u); }
      }
      this.partNeighborBuses = nbSets.map(s => Array.from(s));

      // Preserve neighbor highlight bit if a partition is currently selected
      this._refreshNeighborBits();
      this._rebuildStylesAndColors();
      if (this.isWebGL) {
        this._uploadStaticAndDynamic();
        this._rebuildParticles();
      }
      this.flowRunning = true;

      if (mode === true) {
        const iterDur = clamp((g.iterCount || 5) * 620, 1800, 4200);
        this.playStageSequence([
          { stage: 2, durationMs: 2600 },
          { stage: 3, durationMs: iterDur },
          { stage: 4, durationMs: 0 },
        ]);
      } else if (mode === 'bloom') {
        // Brisk real partition-color reveal (~0.95 s) straight into Stage 4 steady state
        this.playStageSequence([
          { stage: 2, startT: 0.62, durationMs: g.n > 20000 ? 1100 : 820 },
          { stage: 4, durationMs: 0 },
        ]);
      } else {
        this.setStage(4, 1.0, false);
      }
      return header;
    }

    _buildEdgeLookup() {
      const g = this.g;
      const map = new Map();
      for (let i = 0; i < g.m; i++) {
        map.set(`${g.edgeKind[i] ? 'trafo' : 'line'}:${g.edgeId[i]}`, i);
      }
      g.edgeIdMap = map;
    }

    _buildBusAdjacency() {
      const g = this.g;
      const deg = new Uint32Array(g.n);
      for (let i = 0; i < g.m; i++) { deg[g.edgeFrom[i]]++; deg[g.edgeTo[i]]++; }
      const offs = new Uint32Array(g.n + 1);
      for (let i = 0; i < g.n; i++) offs[i + 1] = offs[i] + deg[i];
      const cur = offs.slice(0, g.n);
      const adj = new Uint32Array(g.m * 2);
      for (let i = 0; i < g.m; i++) {
        adj[cur[g.edgeFrom[i]]++] = i;
        adj[cur[g.edgeTo[i]]++] = i;
      }
      this.busToEdges = { offs, adj };
    }

    _refreshNeighborBits() {
      const g = this.g;
      if (!g) return;
      g.busFlags.set(g.busFlagsOrig);
      if (this.selectedPartIdx >= 0 && this.selectedPartIdx < this.partNeighborBuses.length) {
        const nbs = this.partNeighborBuses[this.selectedPartIdx];
        for (let i = 0; i < nbs.length; i++) g.busFlags[nbs[i]] |= 128;
      }
      // Update style w byte
      const st = g.nodeStyle;
      for (let i = 0; i < g.n; i++) st[i * 4 + 3] = g.busFlags[i];
      if (this.isWebGL && this.gl && this.bufs.n_style) {
        const gl = this.gl;
        gl.bindBuffer(gl.ARRAY_BUFFER, this.bufs.n_style);
        gl.bufferSubData(gl.ARRAY_BUFFER, 0, st);
      }
    }

    _busColorRGB(i) {
      const g = this.g;
      const layer = g.busLayer[i];
      const kv = g.busKv[i];
      const mode = this.colorMode;

      if (mode === 'vm') {
        if (!g.vm || !Number.isFinite(g.vm[i])) return [112, 146, 178];
        const v = g.vm[i];
        if (v < 0.94 || v > 1.06) return [255, 77, 94];
        if (v < 0.97 || v > 1.03) return [245, 183, 49];
        return [0, 204, 168];
      }
      if (mode === 'voltage') {
        if (kv >= 200) return [245, 140, 82];
        if (kv >= 100) return [242, 200, 75];
        if (kv >= 35) return [46, 168, 255];
        if (kv >= 10) return [0, 196, 167];
        if (kv >= 1) return [72, 214, 152];
        return layer === 2 ? [196, 134, 255] : [132, 168, 232];
      }
      if (mode === 'loading') {
        if (layer === 0) return [64, 176, 255];
        if (layer === 2) return [192, 132, 252];
        return [92, 150, 198];
      }
      // Default: 'partition' — unique graph-colored RGB per partition!
      if (layer === 0) return [56, 189, 248]; // Crisp State Grid sky-blue squares for Main Grid
      const pi = g.partIdx[i];
      if (g.solved && pi >= 0 && pi * 3 + 2 < g.partRgb.length) {
        return [g.partRgb[pi * 3], g.partRgb[pi * 3 + 1], g.partRgb[pi * 3 + 2]];
      }
      // Pre-solve preview palette (elegant State Grid deep-blue hierarchy)
      if (layer === 2) return [196, 134, 255]; // Luminous violet 5-point stars for Microgrids
      if (g.busFlags[i] & BUS_FLAG_LV) return [42, 166, 174]; // Soft teal for 0.4 kV
      return [0, 198, 168]; // State Grid emerald-teal for MV backbone
    }

    _rebuildStylesAndColors() {
      const g = this.g;
      if (!g) return;
      const n = g.n, m = g.m;
      const st = g.nodeStyle, nc = g.nodeColor, ec = g.edgeColor;

      const denseMain = (g.layers?.main_bus_count || 0) > 120;
      const denseMg = (g.layers?.microgrid_bus_count || 0) > 80;
      for (let i = 0; i < n; i++) {
        const layer = g.busLayer[i];
        const fl = g.busFlags[i];
        const isPcc = (fl & BUS_FLAG_PCC) !== 0;
        const isMainIf = (fl & BUS_FLAG_MAIN_IF) !== 0;
        const isLv = (fl & BUS_FLAG_LV) !== 0;

        // SDF Shape: 0=Circle (Dist), 1=Square (Main), 2=5-Point Star (MG), 3=Diamond (Boundary/PCC)
        let shape = 0;
        let sizeHint = 40;
        if (layer === 0) { shape = 1; sizeHint = denseMain ? 56 : 88; }
        else if (layer === 2) { shape = 2; sizeHint = denseMg ? 64 : 92; }
        else if (isPcc || isMainIf) { shape = 3; sizeHint = denseMain ? 48 : 62; }
        else if (isLv) { shape = 0; sizeHint = 28; }
        else { shape = 0; sizeHint = denseMain ? 36 : 42; }

        st[i * 4] = sizeHint;
        st[i * 4 + 1] = shape;
        st[i * 4 + 2] = layer;
        st[i * 4 + 3] = fl;

        const [r, gr, b] = this._busColorRGB(i);
        nc[i * 3] = r; nc[i * 3 + 1] = gr; nc[i * 3 + 2] = b;
      }

      const mode = this.colorMode;
      const hasLv = (g.header?.layers?.lv_bus_count || 0) > 0;
      for (let i = 0; i < m; i++) {
        const u = g.edgeFrom[i], v = g.edgeTo[i];
        const fl = g.edgeFlags[i];
        const isMainDist = (fl & EDGE_FLAG_MAIN_DIST) !== 0;
        const isDistMg = (fl & EDGE_FLAG_DIST_MG) !== 0;
        const isCut = (fl & EDGE_FLAG_CUT) !== 0;
        const isOv = (fl & EDGE_FLAG_OVERLOAD) !== 0;
        const isMgInt = (fl & EDGE_FLAG_MG_INT) !== 0;
        const isMainE = g.busLayer[u] === 0 && g.busLayer[v] === 0;
        const isLvE = ((g.busFlags[u] | g.busFlags[v]) & BUS_FLAG_LV) !== 0;
        const ld = g.edgeLoading ? g.edgeLoading[i] : NaN;

        let r = 56, gr = 126, b = 178, a = isLvE ? 105 : 155;
        if (mode === 'loading') {
          if (Number.isFinite(ld)) {
            if (ld > 100) { r = 255; gr = 77; b = 94; a = 240; }
            else if (ld > 80) { r = 245; gr = 183; b = 49; a = 215; }
            else if (ld > 50) { r = 56; gr = 189; b = 248; a = 170; }
            else { r = 0; gr = 184; b = 156; a = 128; }
          } else { r = 64; gr = 94; b = 128; a = 72; }
        } else if (isOv && g.solved) {
          r = 255; gr = 77; b = 94; a = 245;
        } else if (isMainDist || isDistMg || (isCut && g.solved)) {
          r = 245; gr = 183; b = 49; a = 128;
        } else if (isMainE) {
          r = 82; gr = 186; b = 255; a = 225;
        } else if (isMgInt) {
          r = 192; gr = 132; b = 252; a = 215;
        } else if (mode === 'partition' && g.solved) {
          const pi = g.partIdx[u] >= 0 ? g.partIdx[u] : g.partIdx[v];
          if (pi >= 0 && pi * 3 + 2 < g.partRgb.length) {
            r = Math.round(g.partRgb[pi * 3] * 0.78);
            gr = Math.round(g.partRgb[pi * 3 + 1] * 0.78);
            b = Math.round(g.partRgb[pi * 3 + 2] * 0.78);
            a = isLvE ? (hasLv ? 98 : 140) : 168;
          }
        } else if (mode === 'voltage' || mode === 'vm') {
          r = (nc[u * 3] + nc[v * 3]) >> 1;
          gr = (nc[u * 3 + 1] + nc[v * 3 + 1]) >> 1;
          b = (nc[u * 3 + 2] + nc[v * 3 + 2]) >> 1;
          a = isLvE ? 96 : 148;
        } else {
          // Preview mode clean deep-blue lines
          r = isLvE ? 34 : 30; gr = isLvE ? 118 : 148; b = isLvE ? 148 : 178;
          a = isLvE ? 88 : 148;
        }
        ec[i * 4] = r; ec[i * 4 + 1] = gr; ec[i * 4 + 2] = b; ec[i * 4 + 3] = a;
      }

      if (this.isWebGL && this.gl && this.g) {
        const gl = this.gl;
        gl.bindBuffer(gl.ARRAY_BUFFER, this.bufs.n_col);
        gl.bufferData(gl.ARRAY_BUFFER, nc, gl.DYNAMIC_DRAW);
        gl.bindBuffer(gl.ARRAY_BUFFER, this.bufs.n_style);
        gl.bufferData(gl.ARRAY_BUFFER, st, gl.DYNAMIC_DRAW);
        gl.bindBuffer(gl.ARRAY_BUFFER, this.bufs.e_col);
        gl.bufferData(gl.ARRAY_BUFFER, ec, gl.DYNAMIC_DRAW);
        this._rebuildRibbons();
      }
      this.dirty = true;
    }

    _uploadStaticAndDynamic() {
      const gl = this.gl, g = this.g;
      const n = g.n, m = g.m;

      // Edge instanced arrays
      const ep0 = new Float32Array(m * 2);
      const ep1 = new Float32Array(m * 2);
      const emeta = new Float32Array(m * 4);
      const eparts = new Float32Array(m * 2);
      const eflags = new Float32Array(m);
      const pos = g.pos;
      for (let i = 0; i < m; i++) {
        const u = g.edgeFrom[i], v = g.edgeTo[i];
        ep0[i * 2] = pos[u * 2]; ep0[i * 2 + 1] = pos[u * 2 + 1];
        ep1[i * 2] = pos[v * 2]; ep1[i * 2 + 1] = pos[v * 2 + 1];
        emeta[i * 4] = g.edgeWeight[i];
        emeta[i * 4 + 1] = g.busWave[u];
        emeta[i * 4 + 2] = g.busWave[v];
        emeta[i * 4 + 3] = Math.max(g.busDepth[u], g.busDepth[v]);
        eparts[i * 2] = g.partIdx[u];
        eparts[i * 2 + 1] = g.partIdx[v];
        eflags[i] = g.edgeFlags[i];
      }

      gl.bindVertexArray(this.edgeVao);
      this._bindInst(this.bufs.e_p0, ep0, 0, 2, gl.FLOAT, false, gl.STATIC_DRAW);
      this._bindInst(this.bufs.e_p1, ep1, 1, 2, gl.FLOAT, false, gl.STATIC_DRAW);
      this._bindInst(this.bufs.e_col, g.edgeColor, 2, 4, gl.UNSIGNED_BYTE, true, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.e_meta, emeta, 3, 4, gl.FLOAT, false, gl.STATIC_DRAW);
      this._bindInst(this.bufs.e_parts, eparts, 4, 2, gl.FLOAT, false, gl.STATIC_DRAW);
      this._bindInst(this.bufs.e_flags, eflags, 5, 1, gl.FLOAT, false, gl.STATIC_DRAW);

      // Node instanced arrays
      const npart = new Float32Array(n);
      const ntiming = new Float32Array(n * 2);
      for (let i = 0; i < n; i++) {
        npart[i] = g.partIdx[i];
        ntiming[i * 2] = g.busDepth[i];
        ntiming[i * 2 + 1] = g.busWave[i];
      }
      gl.bindVertexArray(this.nodeVao);
      this._bindInst(this.bufs.n_pos, pos, 0, 2, gl.FLOAT, false, gl.STATIC_DRAW);
      this._bindInst(this.bufs.n_col, g.nodeColor, 1, 3, gl.UNSIGNED_BYTE, true, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.n_style, g.nodeStyle, 2, 4, gl.UNSIGNED_BYTE, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.n_part, npart, 3, 1, gl.FLOAT, false, gl.STATIC_DRAW);
      this._bindInst(this.bufs.n_timing, ntiming, 4, 2, gl.FLOAT, false, gl.STATIC_DRAW);

      gl.bindVertexArray(null);
      this._rebuildRibbons();
    }

    _bindInst(buf, data, loc, size, type, normalized, usage) {
      const gl = this.gl;
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, data, usage);
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, size, type, normalized, 0, 0);
      gl.vertexAttribDivisor(loc, 1);
    }

    _rebuildRibbons(nowSec = 0) {
      if (!this.isWebGL || !this.gl || !this.g) { this.ribbonCount = 0; return; }
      const g = this.g, gl = this.gl;
      const items = []; // [edgeIdx, r, gr, b, a, halfWidthPx]
      const selP = this.selectedPartIdx;
      const blink = 0.5 + 0.5 * Math.sin(nowSec * 6.5);

      // 1. Main grid crisp glowing backbone lines (when not dimmed)
      if (this.layers.main && selP < 0 && this.stage !== 1) {
        const isCoord = (this.stage === 3 && this.solveBeat === 1);
        const col = isCoord ? [0.99, 0.78, 0.24, 0.92] : [0.28, 0.74, 1.0, 0.55];
        const w = isCoord ? 3.8 : 2.1;
        for (let i = 0; i < g.m; i++) {
          if (g.busLayer[g.edgeFrom[i]] === 0 && g.busLayer[g.edgeTo[i]] === 0) {
            items.push([i, col[0], col[1], col[2], col[3], w]);
          }
        }
      }

      // 2. Stage 2 cut-edge golden/crimson laser flash (bold & unmistakable!)
      if (this.stage === 2 && this.stageT >= 0.30 && g.cutEdges.length && selP < 0) {
        const cap = Math.min(g.cutEdges.length, 4000);
        const inCutPhase = this.stageT < 0.62;
        const p = inCutPhase ? (0.5 + 0.5 * Math.sin((this.stageT - 0.30) * 44.0)) : 0.55;
        for (let k = 0; k < cap; k++) {
          const ei = g.cutEdges[k];
          const isTrueCut = (g.edgeFlags[ei] & EDGE_FLAG_CUT) !== 0;
          const hw = inCutPhase ? ((isTrueCut ? 4.4 : 3.2) + 2.8 * p) : (isTrueCut ? 3.2 : 2.1);
          const cg = inCutPhase ? (isTrueCut ? 0.25 + 0.25 * p : 0.52 + 0.30 * p) : 0.76;
          const cb = inCutPhase ? (isTrueCut ? 0.30 : 0.16) : 0.20;
          items.push([ei, 1.0, cg, cb, inCutPhase ? 0.98 : 0.76, hw]);
        }
      }

      // 3. Selected partition: thick glowing internal edges + vivid gold tie lines!
      if (selP >= 0) {
        const pr = g.partRgb[selP * 3] / 255 || 0.2;
        const pg = g.partRgb[selP * 3 + 1] / 255 || 0.85;
        const pb = g.partRgb[selP * 3 + 2] / 255 || 0.95;
        let added = 0;
        for (let i = 0; i < g.m; i++) {
          const pa = g.partIdx[g.edgeFrom[i]], pbI = g.partIdx[g.edgeTo[i]];
          if (pa === selP && pbI === selP) {
            items.push([i, Math.min(1, pr * 1.25), Math.min(1, pg * 1.25), Math.min(1, pb * 1.25), 0.92, 2.5]);
            if (++added >= 5000) break;
          }
        }
        const ties = this.partTieEdges[selP] || [];
        for (let k = 0; k < ties.length; k++) {
          items.push([ties[k], 1.0, 0.78, 0.22, 0.98, 3.8 + 1.0 * blink]);
        }
      }

      // 4. Overloaded branches: pulsing crimson ribbon (visible even from afar!)
      if (g.solved && g.overloadEdges.length && this.stage === 4) {
        const cap = Math.min(g.overloadEdges.length, 600);
        for (let k = 0; k < cap; k++) {
          const ei = g.overloadEdges[k];
          const dim = (selP >= 0 && g.partIdx[g.edgeFrom[ei]] !== selP && g.partIdx[g.edgeTo[ei]] !== selP);
          items.push([ei, 1.0, 0.24 + 0.24 * blink, 0.30 + 0.18 * blink, dim ? 0.30 : 0.96, dim ? 2.4 : (3.6 + 2.4 * blink)]);
        }
      }

      // 5. Selected individual edge highlight
      if (this.selectedEdgeIdx >= 0 && this.selectedEdgeIdx < g.m) {
        items.push([this.selectedEdgeIdx, 1.0, 0.96, 0.65, 1.0, 4.8]);
      }

      const cnt = items.length;
      this.ribbonCount = cnt;
      if (!cnt) return;
      const p0 = new Float32Array(cnt * 2);
      const p1 = new Float32Array(cnt * 2);
      const col = new Float32Array(cnt * 4);
      const wid = new Float32Array(cnt);
      const pos = g.pos;
      for (let k = 0; k < cnt; k++) {
        const [ei, r, gr, b, a, w] = items[k];
        const u = g.edgeFrom[ei], v = g.edgeTo[ei];
        p0[k * 2] = pos[u * 2]; p0[k * 2 + 1] = pos[u * 2 + 1];
        p1[k * 2] = pos[v * 2]; p1[k * 2 + 1] = pos[v * 2 + 1];
        col[k * 4] = r; col[k * 4 + 1] = gr; col[k * 4 + 2] = b; col[k * 4 + 3] = a;
        wid[k] = w;
      }
      gl.bindVertexArray(this.ribbonVao);
      this._bindInst(this.bufs.r_p0, p0, 0, 2, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.r_p1, p1, 1, 2, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.r_col, col, 2, 4, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.r_width, wid, 3, 1, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      gl.bindVertexArray(null);
    }

    _rebuildParticles() {
      if (!this.isWebGL || !this.gl || !this.g || !this.g.solved) { this.particleCount = 0; return; }
      const g = this.g, gl = this.gl;
      const maxParticles = g.m > 30000 ? 46000 : Math.min(g.m * 3, 18000);
      const chosen = [];
      const ep = g.edgeP, eq = g.edgeQ, ept = g.edgePTo, eqt = g.edgeQTo, eld = g.edgeLoading;
      const stride = g.m > 42000 ? Math.max(1, Math.floor(g.m / 24000)) : 1;

      for (let i = 0; i < g.m; i++) {
        const p = ep[i], q = eq[i];
        if (!Number.isFinite(p) || !Number.isFinite(q)) continue;
        const sf = Math.hypot(p, q);
        const st = Math.hypot(ept[i] || 0, eqt[i] || 0);
        const smax = Math.max(sf, st);
        if (smax < 1e-6) continue; // zero-current branch stays strictly stationary!

        const fl = g.edgeFlags[i];
        const isPriority = ((fl & (EDGE_FLAG_MAIN_DIST | EDGE_FLAG_DIST_MG | EDGE_FLAG_OVERLOAD | EDGE_FLAG_CROSS_PART | EDGE_FLAG_MG_INT)) !== 0)
          || (g.busLayer[g.edgeFrom[i]] === 0 && g.busLayer[g.edgeTo[i]] === 0)
          || !((g.busFlags[g.edgeFrom[i]] | g.busFlags[g.edgeTo[i]]) & BUS_FLAG_LV);
        const inSelP = (this.selectedPartIdx >= 0 && (g.partIdx[g.edgeFrom[i]] === this.selectedPartIdx || g.partIdx[g.edgeTo[i]] === this.selectedPartIdx));
        if (!isPriority && !inSelP && (i % stride !== 0)) continue;

        const dir = Math.abs(p) > 1e-6 ? Math.sign(p) : Math.abs(q) > 1e-6 ? Math.sign(q) : Math.sign(-(ept[i] || eqt[i] || 1));
        const ld = Number.isFinite(eld[i]) ? eld[i] : 20;
        const copies = (fl & EDGE_FLAG_OVERLOAD) ? 3 : (g.busLayer[g.edgeFrom[i]] === 0 && g.busLayer[g.edgeTo[i]] === 0) ? 2 : (g.m <= 8000 ? 2 : 1);
        for (let c = 0; c < copies; c++) {
          chosen.push([i, dir || 1, ld, smax, (c / copies + (i * 0.6180339887) % 1) % 1]);
          if (chosen.length >= maxParticles) break;
        }
        if (chosen.length >= maxParticles) break;
      }

      const cnt = chosen.length;
      this.particleCount = cnt;
      if (!cnt) return;
      const p0 = new Float32Array(cnt * 2);
      const p1 = new Float32Array(cnt * 2);
      const info = new Float32Array(cnt * 4);
      const col = new Float32Array(cnt * 4);
      const parts = new Float32Array(cnt * 2);
      const flags = new Float32Array(cnt);
      const pos = g.pos;

      for (let k = 0; k < cnt; k++) {
        const [ei, dir, ld, smax, phase] = chosen[k];
        const u = g.edgeFrom[ei], v = g.edgeTo[ei];
        const fl = g.edgeFlags[ei];
        p0[k * 2] = pos[u * 2]; p0[k * 2 + 1] = pos[u * 2 + 1];
        p1[k * 2] = pos[v * 2]; p1[k * 2 + 1] = pos[v * 2 + 1];
        const spd = 28 + Math.min(52, Math.log1p(smax) * 9 + ld * 0.18);
        const isMainE = g.busLayer[u] === 0 && g.busLayer[v] === 0;
        const sz = (fl & EDGE_FLAG_OVERLOAD) ? 2.6 : isMainE ? 2.2 : (fl & EDGE_FLAG_CROSS_PART) ? 2.1 : 1.55;
        info[k * 4] = spd;
        info[k * 4 + 1] = phase;
        info[k * 4 + 2] = sz;
        info[k * 4 + 3] = dir;
        if (fl & EDGE_FLAG_OVERLOAD) {
          col[k * 4] = 1.0; col[k * 4 + 1] = 0.34; col[k * 4 + 2] = 0.42; col[k * 4 + 3] = 0.96;
        } else if (fl & (EDGE_FLAG_MAIN_DIST | EDGE_FLAG_DIST_MG | EDGE_FLAG_CROSS_PART)) {
          col[k * 4] = 1.0; col[k * 4 + 1] = 0.80; col[k * 4 + 2] = 0.25; col[k * 4 + 3] = 0.92;
        } else if (fl & EDGE_FLAG_MG_INT) {
          col[k * 4] = 0.84; col[k * 4 + 1] = 0.60; col[k * 4 + 2] = 1.0; col[k * 4 + 3] = 0.90;
        } else if (isMainE) {
          col[k * 4] = 0.42; col[k * 4 + 1] = 0.88; col[k * 4 + 2] = 1.0; col[k * 4 + 3] = 0.90;
        } else {
          col[k * 4] = 0.15; col[k * 4 + 1] = 0.92; col[k * 4 + 2] = 0.82; col[k * 4 + 3] = 0.72;
        }
        parts[k * 2] = g.partIdx[u];
        parts[k * 2 + 1] = g.partIdx[v];
        flags[k] = fl;
      }
      gl.bindVertexArray(this.partVao);
      this._bindInst(this.bufs.p_p0, p0, 0, 2, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.p_p1, p1, 1, 2, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.p_info, info, 2, 4, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.p_col, col, 3, 4, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.p_parts, parts, 4, 2, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      this._bindInst(this.bufs.p_flags, flags, 5, 1, gl.FLOAT, false, gl.DYNAMIC_DRAW);
      gl.bindVertexArray(null);
    }

    // ── Public Controls ─────────────────────────────────────────────────
    setColorMode(mode) {
      this.colorMode = mode;
      this._rebuildStylesAndColors();
    }

    setLayer(name, enabled) {
      this.layers[name] = !!enabled;
      this.dirty = true;
      if (this.isWebGL) this._rebuildRibbons(performance.now() * 0.001);
    }

    setSelectedPartition(partIdx) {
      const next = (partIdx == null || partIdx < 0 || !this.g || partIdx >= this.g.partCount) ? -1 : partIdx;
      if (this.selectedPartIdx === next) return;
      this.selectedPartIdx = next;
      this._refreshNeighborBits();
      if (this.isWebGL) {
        this._rebuildRibbons(performance.now() * 0.001);
        this._rebuildParticles();
      }
      this.dirty = true;
    }

    setSelection(kind, idx, highlightPartition = true) {
      this.selectedBusIdx = (kind === 'bus') ? idx : -1;
      this.selectedEdgeIdx = (kind === 'line' || kind === 'trafo') ? idx : -1;
      if (highlightPartition && this.g && this.g.solved) {
        let pi = -1;
        if (kind === 'bus' && idx >= 0) pi = this.g.partIdx[idx];
        else if ((kind === 'line' || kind === 'trafo') && idx >= 0) {
          const pa = this.g.partIdx[this.g.edgeFrom[idx]];
          const pb = this.g.partIdx[this.g.edgeTo[idx]];
          pi = pa >= 0 ? pa : pb;
        }
        this.setSelectedPartition(pi);
      } else if (this.isWebGL) {
        this._rebuildRibbons(performance.now() * 0.001);
      }
      this.dirty = true;
    }

    clearHighlight() {
      this.selectedPartIdx = -1;
      this.selectedBusIdx = -1;
      this.selectedEdgeIdx = -1;
      this._refreshNeighborBits();
      if (this.isWebGL) {
        this._rebuildRibbons(performance.now() * 0.001);
        this._rebuildParticles();
      }
      this.dirty = true;
    }

    setSpeed(mul) {
      this.solveSpeed = Math.max(0.25, Math.min(4, Number(mul) || 1));
    }

    setStage(stage, progress = 1.0, playing = false) {
      this.liveMode = null;
      this.stageQueue = [];
      this.stage = stage;
      this.stageStartT = 0.0;
      this.stageT = clamp(progress, 0, 1);
      this.stagePlaying = playing;
      this.stageStartMs = performance.now();
      if (stage === 4) this.flowRunning = true;
      if (this.cb.onStageChange) this.cb.onStageChange(stage, this.stageT, this.solveIterIdx, this.solveBeat);
      this.dirty = true;
    }

    playStageSequence(seq) {
      if (!seq || !seq.length) return;
      this.liveMode = null;
      this.stageQueue = seq.slice(1);
      const first = seq[0];
      this.stage = first.stage;
      this.stageStartT = clamp(first.startT || 0.0, 0, 0.99);
      this.stageDurationMs = first.durationMs || 0;
      this.stageStartMs = performance.now();
      this.stageT = this.stageDurationMs > 0 ? this.stageStartT : 1.0;
      this.stagePlaying = this.stageDurationMs > 0;
      if (this.stage === 3) { this.solveIterIdx = 0; this.solveBeat = 0; this.solveBeatT = 0; }
      if (this.stage === 4) this.flowRunning = true;
      if (this.cb.onStageChange) this.cb.onStageChange(this.stage, this.stageT, this.solveIterIdx, this.solveBeat);
      this.dirty = true;
    }

    // ── Real-Time Live Solve Animations (synced directly to SSE backend phases) ──
    startLivePartitionScan() {
      if (!this.g) return;
      this.selectedPartIdx = -1;
      this._refreshNeighborBits();
      this.stageQueue = [];
      this.stagePlaying = false;
      this.liveMode = 'partition-scan';
      this.liveStartMs = performance.now();
      this.livePartCount = 0;
      this.livePhaseLabel = '分区中 · 识别弱耦合支路与边界节点';
      this.stage = 2;
      this.stageT = 0.01;
      this.g.iterNumbers = [];
      this.g.iterResiduals = [];
      this.g.iterCount = 0;
      this.dirty = true;
    }

    setLivePartitionCut(partCount = 0) {
      if (!this.g) return;
      this.stageQueue = [];
      this.stagePlaying = false;
      this.liveMode = 'partition-cut';
      this.liveStartMs = performance.now();
      this.livePartCount = partCount || this.g.partCount || 0;
      this.livePhaseLabel = this.livePartCount
        ? `切网完成 · ${this.livePartCount} 个计算域 · 已锁定边界节点`
        : '切网中 · 锁定边界节点与跨区割边';
      this.stage = 2;
      this.stageT = 0.34;
      this.dirty = true;
    }

    setLiveSolvePhase(iterNum = 1, beatIdx = 0, label = '') {
      if (!this.g) return;
      this.stageQueue = [];
      this.stagePlaying = false;
      this.liveMode = 'solve';
      this.liveStartMs = performance.now();
      this.stage = 3;
      this.solveBeat = clamp(beatIdx, 0, 2);
      this.solveBeatT = 0.05;
      this.solveIterIdx = Math.max(0, (this.g.iterResiduals?.length || 1) - 1);
      this.livePhaseLabel = label || `实时求解 · 第 ${iterNum} 轮`;
      this.dirty = true;
    }

    pushLiveIteration(iterNum, residualMva) {
      if (!this.g || !Number.isFinite(Number(residualMva))) return;
      if (!Array.isArray(this.g.iterNumbers)) this.g.iterNumbers = [];
      if (!Array.isArray(this.g.iterResiduals)) this.g.iterResiduals = [];
      this.g.iterNumbers.push(Number(iterNum) || this.g.iterNumbers.length + 1);
      this.g.iterResiduals.push(Number(residualMva));
      this.g.iterCount = this.g.iterResiduals.length;
      this.solveIterIdx = this.g.iterResiduals.length - 1;
      this.dirty = true;
    }

    stopLiveMode() {
      this.liveMode = null;
      this.livePhaseLabel = '';
      this.dirty = true;
    }

    setManualIteration(iterIdx, beat = 2) {
      if (!this.g) return;
      this.stageQueue = [];
      this.stagePlaying = false;
      this.stage = 3;
      const tot = Math.max(1, this.g.iterCount || 1);
      this.solveIterIdx = clamp(iterIdx, 0, tot - 1);
      this.solveBeat = clamp(beat, 0, 2);
      this.solveBeatT = 0.72;
      this.stageT = (this.solveIterIdx + (this.solveBeat + 0.72) / 3) / tot;
      if (this.cb.onStageChange) this.cb.onStageChange(3, this.stageT, this.solveIterIdx, this.solveBeat);
      this.dirty = true;
    }

    // ── Camera & Smooth FlyTo ───────────────────────────────────────────
    worldToScreen(wx, wy) {
      return { x: this.offset.x + wx * this.scale, y: this.offset.y - wy * this.scale };
    }
    screenToWorld(sx, sy) {
      return { x: (sx - this.offset.x) / this.scale, y: (this.offset.y - sy) / this.scale };
    }

    fit(animate = true) {
      if (!this.g || !this.width || !this.height) return;
      const [x0, x1, y0, y1] = this.g.bounds;
      this.flyToBounds(x0, x1, y0, y1, 0.09, animate);
    }

    flyToPartition(partIdx, animate = true) {
      if (!this.g || partIdx < 0 || partIdx >= this.g.partBounds.length) return;
      const [x0, x1, y0, y1] = this.g.partBounds[partIdx];
      this.flyToBounds(x0, x1, y0, y1, 0.24, animate);
    }

    flyToBus(busIdx, animate = true) {
      if (!this.g || busIdx < 0 || busIdx >= this.g.n) return;
      const x = this.g.pos[busIdx * 2], y = this.g.pos[busIdx * 2 + 1];
      const span = Math.max(this.g.bounds[1] - this.g.bounds[0], this.g.bounds[3] - this.g.bounds[2]);
      const pad = Math.max(0.08, span * (this.g.n > 20000 ? 0.025 : 0.06));
      this.flyToBounds(x - pad, x + pad, y - pad, y + pad, 0.15, animate);
    }

    flyToEdge(edgeIdx, animate = true) {
      if (!this.g || edgeIdx < 0 || edgeIdx >= this.g.m) return;
      const u = this.g.edgeFrom[edgeIdx], v = this.g.edgeTo[edgeIdx];
      const ux = this.g.pos[u * 2], uy = this.g.pos[u * 2 + 1];
      const vx = this.g.pos[v * 2], vy = this.g.pos[v * 2 + 1];
      const span = Math.max(this.g.bounds[1] - this.g.bounds[0], this.g.bounds[3] - this.g.bounds[2]);
      const minPad = Math.max(0.12, span * (this.g.n > 20000 ? 0.028 : 0.065));
      const pad = Math.max(minPad, Math.hypot(vx - ux, vy - uy) * 0.95);
      this.flyToBounds(Math.min(ux, vx) - pad, Math.max(ux, vx) + pad, Math.min(uy, vy) - pad, Math.max(uy, vy) + pad, 0.18, animate);
    }

    flyToBounds(x0, x1, y0, y1, padRatio = 0.12, animate = true) {
      if (!this.width || !this.height) return;
      const wSpan = Math.max(x1 - x0, 0.06);
      const hSpan = Math.max(y1 - y0, 0.06);
      const usableW = Math.max(60, this.width * (1 - padRatio * 2));
      const usableH = Math.max(60, this.height * (1 - padRatio * 2) - 24);
      const targetScale = clamp(Math.min(usableW / wSpan, usableH / hSpan), 2, 18000);
      const cx = 0.5 * (x0 + x1), cy = 0.5 * (y0 + y1);
      const tx = this.width * 0.5 - cx * targetScale;
      const ty = this.height * 0.5 + cy * targetScale + 8;
      if (!animate) {
        this.flyAnim = null;
        this.scale = targetScale;
        this.offset = { x: tx, y: ty };
        this.dirty = true;
        return;
      }
      this.flyAnim = {
        t0: performance.now(),
        dur: 420,
        s0: this.scale, s1: targetScale,
        ox0: this.offset.x, ox1: tx,
        oy0: this.offset.y, oy1: ty,
      };
      this.dirty = true;
    }

    zoomAt(factor, sx, sy) {
      this.flyAnim = null;
      const next = clamp(this.scale * factor, 2, 22000);
      const f = next / this.scale;
      this.offset.x = sx + (this.offset.x - sx) * f;
      this.offset.y = sy + (this.offset.y - sy) * f;
      this.scale = next;
      this.dirty = true;
    }

    // ── Hit-Testing (O(1) spatial grid) ─────────────────────────────────
    _busVisible(i) {
      const g = this.g;
      const layer = g.busLayer[i];
      if (layer === 2) return this.layers.microgrid;
      if (layer === 0) return this.layers.main;
      const fl = g.busFlags[i];
      return this.layers.distribution || ((fl & BUS_FLAG_PCC) && this.layers.microgrid) || ((fl & (BUS_FLAG_BOUNDARY | BUS_FLAG_HAS_TIE)) && this.layers.interface);
    }

    pickAt(sx, sy) {
      if (!this.g) return null;
      // 1. Check clickable flashing overload badges first!
      for (let i = 0; i < this.overloadBadgeRects.length; i++) {
        const b = this.overloadBadgeRects[i];
        if (sx >= b.x && sx <= b.x + b.w && sy >= b.y && sy <= b.y + b.h) {
          return { kind: this.g.edgeKind[b.ei] ? 'trafo' : 'line', idx: b.ei, id: this.g.edgeId[b.ei] };
        }
      }
      const w = this.screenToWorld(sx, sy);
      const tolBus = 11 / this.scale;
      const bi = this.busGrid.queryNearest(this.g.pos, w.x, w.y, tolBus, i => this._busVisible(i));
      if (bi >= 0) return { kind: 'bus', idx: bi, id: bi + 1 };

      // 2. Check overloaded & selected-partition tie edges first, then nearby edges via wider bus lookup
      const g = this.g;
      const segDist = (ei) => {
        const u = g.edgeFrom[ei], v = g.edgeTo[ei];
        const a = this.worldToScreen(g.pos[u * 2], g.pos[u * 2 + 1]);
        const b = this.worldToScreen(g.pos[v * 2], g.pos[v * 2 + 1]);
        const dx = b.x - a.x, dy = b.y - a.y;
        const t = clamp(((sx - a.x) * dx + (sy - a.y) * dy) / (dx * dx + dy * dy || 1), 0, 1);
        return Math.hypot(sx - a.x - t * dx, sy - a.y - t * dy);
      };
      let bestE = -1, bestD = 7.5;
      for (let k = 0; k < Math.min(g.overloadEdges.length, 300); k++) {
        const ei = g.overloadEdges[k], d = segDist(ei);
        if (d < bestD) { bestD = d; bestE = ei; }
      }
      if (bestE < 0 && g.m <= 6000) {
        for (let ei = 0; ei < g.m; ei++) {
          const d = segDist(ei);
          if (d < bestD) { bestD = d; bestE = ei; }
        }
      } else if (bestE < 0 && this.busToEdges) {
        const nearB = this.busGrid.queryNearest(g.pos, w.x, w.y, 44 / this.scale, null);
        if (nearB >= 0) {
          const { offs, adj } = this.busToEdges;
          for (let k = offs[nearB]; k < offs[nearB + 1]; k++) {
            const ei = adj[k], d = segDist(ei);
            if (d < bestD) { bestD = d; bestE = ei; }
          }
        }
      }
      if (bestE >= 0) return { kind: g.edgeKind[bestE] ? 'trafo' : 'line', idx: bestE, id: g.edgeId[bestE] };
      return null;
    }

    searchFirst(query) {
      if (!this.g || !query) return null;
      const g = this.g;
      const q = query.trim().toLowerCase();
      if (!q) return null;
      // Exact ID match
      if (/^\d+$/.test(q)) {
        const id = parseInt(q, 10);
        if (id >= 1 && id <= g.n) return { kind: 'bus', idx: id - 1, id };
        const li = g.edgeIdMap.get(`line:${id}`);
        if (li !== undefined) return { kind: 'line', idx: li, id };
        const ti = g.edgeIdMap.get(`trafo:${id}`);
        if (ti !== undefined) return { kind: 'trafo', idx: ti, id };
      }
      // Exact bus name
      for (let i = 0; i < g.n; i++) {
        if (g.busNamesLower[i] === q) return { kind: 'bus', idx: i, id: i + 1 };
      }
      // Substring bus name
      for (let i = 0; i < g.n; i++) {
        if (g.busNamesLower[i].includes(q)) return { kind: 'bus', idx: i, id: i + 1 };
      }
      // Edge name LINE-xxx / TRAFO-xxx
      const em = q.match(/^(line|trafo)-?(\d+)$/);
      if (em) {
        const idx = g.edgeIdMap.get(`${em[1]}:${em[2]}`);
        if (idx !== undefined) return { kind: em[1], idx, id: Number(em[2]) };
      }
      // Partition name match (e.g. P01 / M01)
      for (let pi = 0; pi < g.partCount; pi++) {
        if ((g.partNames[pi] || '').toLowerCase() === q || (g.partNames[pi] || '').toLowerCase().includes(q)) {
          for (let i = 0; i < g.n; i++) {
            if (g.partIdx[i] === pi) return { kind: 'bus', idx: i, id: i + 1, partIdx: pi };
          }
        }
      }
      return null;
    }

    // ── Pointer & Keyboard Binding ──────────────────────────────────────
    _bindEvents() {
      const el = this.overlay;
      let drag = null;
      let clickTimer = null;

      el.addEventListener('wheel', (ev) => {
        ev.preventDefault();
        const box = el.getBoundingClientRect();
        this.zoomAt(ev.deltaY < 0 ? 1.15 : 0.87, ev.clientX - box.left, ev.clientY - box.top);
      }, { passive: false });

      el.addEventListener('pointerdown', (ev) => {
        if (ev.button !== 0) return;
        this.flyAnim = null;
        drag = { x: ev.clientX, y: ev.clientY, ox: this.offset.x, oy: this.offset.y, moved: false };
        el.classList.add('dragging');
        el.setPointerCapture(ev.pointerId);
      });

      el.addEventListener('pointermove', (ev) => {
        const box = el.getBoundingClientRect();
        const sx = ev.clientX - box.left, sy = ev.clientY - box.top;
        if (drag) {
          const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
          if (Math.hypot(dx, dy) > 4) drag.moved = true;
          this.offset.x = drag.ox + dx;
          this.offset.y = drag.oy + dy;
          this.dirty = true;
          return;
        }
        // Lightweight O(1) hover hit test
        if (this.g) {
          const hit = this.pickAt(sx, sy);
          const hb = hit?.kind === 'bus' ? hit.idx : -1;
          const he = (hit && hit.kind !== 'bus') ? hit.idx : -1;
          if (hb !== this.hoverBusIdx || he !== this.hoverEdgeIdx) {
            this.hoverBusIdx = hb;
            this.hoverEdgeIdx = he;
            el.style.cursor = (hb >= 0 || he >= 0) ? 'pointer' : 'grab';
            this.dirty = true;
          }
        }
      });

      el.addEventListener('pointerleave', () => {
        if (this.hoverBusIdx !== -1 || this.hoverEdgeIdx !== -1) {
          this.hoverBusIdx = -1;
          this.hoverEdgeIdx = -1;
          this.dirty = true;
        }
      });

      el.addEventListener('pointerup', (ev) => {
        const wasMoved = drag?.moved;
        drag = null;
        el.classList.remove('dragging');
        if (wasMoved || !this.g) return;
        const box = el.getBoundingClientRect();
        const sx = ev.clientX - box.left, sy = ev.clientY - box.top;
        const hit = this.pickAt(sx, sy);
        if (ev.detail >= 2) {
          clearTimeout(clickTimer);
          if (hit) {
            if (hit.kind === 'bus' && this.g.solved && this.g.partIdx[hit.idx] >= 0) {
              this.setSelection('bus', hit.idx, true);
              this.flyToPartition(this.g.partIdx[hit.idx], true);
              if (this.cb.onSelect) this.cb.onSelect(hit, true);
            } else if (hit.kind === 'bus') {
              this.setSelection('bus', hit.idx, true);
              this.flyToBus(hit.idx, true);
              if (this.cb.onSelect) this.cb.onSelect(hit, true);
            } else {
              this.setSelection(hit.kind, hit.idx, true);
              this.flyToEdge(hit.idx, true);
              if (this.cb.onSelect) this.cb.onSelect(hit, true);
            }
          } else {
            this.fit(true);
          }
          return;
        }
        // Single-click: highlight entire partition WITHOUT jarring camera jump!
        if (hit) {
          this.setSelection(hit.kind, hit.idx, true);
          if (this.cb.onSelect) this.cb.onSelect(hit, false);
        } else {
          this.clearHighlight();
          if (this.cb.onClear) this.cb.onClear();
        }
      });

      el.addEventListener('pointercancel', () => { drag = null; el.classList.remove('dragging'); });
    }

    // ── Render Loop ─────────────────────────────────────────────────────
    _startLoop() {
      const step = (now) => {
        // Schedule next frame FIRST so a single transient draw error can NEVER freeze the canvas!
        this.rafId = requestAnimationFrame(step);
        this._fpsFrames++;
        if (now - this._fpsLast >= 600) {
          this.fps = Math.round((this._fpsFrames * 1000) / Math.max(1, now - this._fpsLast));
          this._fpsFrames = 0;
          this._fpsLast = now;
        }
        try {
          this._tickAnimations(now);
          const continuous = this.g && (
            this.liveMode !== null ||
            this.stagePlaying ||
            this.flyAnim ||
            this.selectedPartIdx >= 0 ||
            (this.g.solved && (this.flowRunning || this.g.overloadEdges.length > 0))
          );
          if (this.dirty || continuous) {
            this.dirty = false;
            this._render(now);
          }
        } catch (err) {
          console.error('Topology render frame error:', err);
        }
      };
      this.rafId = requestAnimationFrame(step);
    }

    _tickAnimations(now) {
      if (this.flyAnim) {
        const f = this.flyAnim;
        const u = clamp((now - f.t0) / f.dur, 0, 1);
        const e = 1 - Math.pow(1 - u, 3); // cubic ease-out
        this.scale = f.s0 + (f.s1 - f.s0) * e;
        this.offset.x = f.ox0 + (f.ox1 - f.ox0) * e;
        this.offset.y = f.oy0 + (f.oy1 - f.oy0) * e;
        if (u >= 1) this.flyAnim = null;
        this.dirty = true;
      }

      if (this.liveMode && this.g) {
        // rAF `now` (vsync start) can be a few ms earlier than performance.now() stamped on click!
        const dt = Math.max(0, now - this.liveStartMs);
        if (this.liveMode === 'partition-scan') {
          this.stage = 2;
          const cyc = (dt % 1250) / 1250;
          this.stageT = clamp(cyc * 0.31, 0.0, 0.31);
        } else if (this.liveMode === 'partition-cut') {
          this.stage = 2;
          const cyc = (dt % 900) / 900;
          this.stageT = clamp(0.33 + cyc * 0.28, 0.33, 0.61);
        } else if (this.liveMode === 'solve') {
          this.stage = 3;
          this.solveBeatT = clamp((dt % 480) / 480, 0.0, 1.0);
          this.stageT = this.solveBeatT;
        }
        this.dirty = true;
        return;
      }

      if (this.stagePlaying && this.stageDurationMs > 0) {
        const effDur = this.stageDurationMs / ((this.stage === 2 || this.stage === 3) ? this.solveSpeed : 1.0);
        const u = clamp((now - this.stageStartMs) / Math.max(120, effDur), 0, 1);
        const t = this.stageStartT + (1.0 - this.stageStartT) * u;
        this.stageT = t;
        if (this.stage === 3 && this.g) {
          const iters = Math.max(1, this.g.iterCount || 5);
          const totalBeats = iters * 3;
          const pos = Math.min(totalBeats - 1e-4, t * totalBeats);
          const bi = Math.floor(pos);
          this.solveIterIdx = Math.min(iters - 1, Math.floor(bi / 3));
          this.solveBeat = bi % 3;
          this.solveBeatT = pos - bi;
        }
        if (this.cb.onStageTick) this.cb.onStageTick(this.stage, this.stageT, this.solveIterIdx, this.solveBeat);
        if (u >= 1) {
          if (this.stageQueue.length > 0) {
            const nxt = this.stageQueue.shift();
            this.stage = nxt.stage;
            this.stageStartT = clamp(nxt.startT || 0.0, 0, 0.99);
            this.stageDurationMs = nxt.durationMs || 0;
            this.stageStartMs = now;
            this.stageT = this.stageDurationMs > 0 ? this.stageStartT : 1;
            this.stagePlaying = this.stageDurationMs > 0;
            if (this.stage === 3) { this.solveIterIdx = 0; this.solveBeat = 0; this.solveBeatT = 0; }
            if (this.stage === 4) this.flowRunning = true;
            if (this.cb.onStageChange) this.cb.onStageChange(this.stage, this.stageT, this.solveIterIdx, this.solveBeat);
          } else {
            this.stagePlaying = false;
            if (this.stage === 1 && !this.g?.solved) {
              this.stageT = 1.0;
            }
            if (this.cb.onStageChange) this.cb.onStageChange(this.stage, 1.0, this.solveIterIdx, this.solveBeat);
          }
        }
        this.dirty = true;
      }
    }

    _render(now) {
      if (!this.width || !this.height) return;
      const nowSec = now * 0.001;
      if (this.isWebGL) {
        this._renderWebGL(nowSec);
      } else {
        this._renderFallback2D(nowSec);
      }
      this._renderOverlay(nowSec);
    }

    _renderWebGL(nowSec) {
      const gl = this.gl, g = this.g;
      if (!gl || gl.isContextLost()) return;
      gl.viewport(0, 0, this.canvas.width, this.canvas.height);
      gl.clearColor(0.0, 0.0, 0.0, 0.0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      if (!g) return;

      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);

      const spanW = Math.max(g.bounds[1] - g.bounds[0], 1e-3);
      const fitScale = (this.width * 0.82) / spanW;
      const zoomRatio = this.scale / Math.max(fitScale, 1e-4);
      const isHuge = g.n > 20000;
      const lodAlpha = isHuge ? clamp(0.28 + Math.log2(Math.max(1, zoomRatio)) * 0.22, 0.28, 0.96) : clamp(0.65 + (zoomRatio - 1) * 0.15, 0.60, 0.98);
      const busScale = isHuge
        ? clamp(0.74 * Math.pow(Math.max(0.6, zoomRatio), 0.34), 0.55, 3.0)
        : clamp(1.08 * Math.pow(Math.max(0.6, zoomRatio), 0.28), 0.72, 2.8);
      const lm = [this.layers.main ? 1 : 0, this.layers.interface ? 1 : 0, this.layers.distribution ? 1 : 0, this.layers.microgrid ? 1 : 0];

      // Refresh pulsing ribbons cheaply when overloads/cut flash/selected partition are active
      if ((g.overloadEdges.length > 0 && this.stage === 4) || this.stage === 2 || (this.stage === 3 && this.solveBeat === 1) || this.selectedPartIdx >= 0) {
        this._rebuildRibbons(nowSec);
      }

      // 1. Base edges (100k edges in 1 instanced draw call!)
      gl.useProgram(this.edgeProg);
      gl.bindVertexArray(this.edgeVao);
      gl.uniform2f(this.uEdge.u_res, this.width, this.height);
      gl.uniform2f(this.uEdge.u_offset, this.offset.x, this.offset.y);
      gl.uniform1f(this.uEdge.u_scale, this.scale);
      gl.uniform1f(this.uEdge.u_time, nowSec);
      gl.uniform1f(this.uEdge.u_selectedPart, this.selectedPartIdx);
      gl.uniform1i(this.uEdge.u_stage, this.stage);
      gl.uniform1f(this.uEdge.u_stageT, this.stageT);
      gl.uniform1i(this.uEdge.u_beat, this.solveBeat);
      gl.uniform1f(this.uEdge.u_beatT, this.solveBeatT);
      gl.uniform1f(this.uEdge.u_lodAlpha, lodAlpha);
      gl.uniform4f(this.uEdge.u_layerMask, lm[0], lm[1], lm[2], lm[3]);
      gl.uniform1f(this.uEdge.u_partCount, Math.max(1, g.partCount || 1));
      gl.drawArraysInstanced(gl.LINES, 0, 2, g.m);

      // 2. Thick antialiased glow ribbons (main backbone / cut edges / overloads / selected partition)
      if (this.ribbonCount > 0) {
        gl.useProgram(this.ribbonProg);
        gl.bindVertexArray(this.ribbonVao);
        gl.uniform2f(this.uRibbon.u_res, this.width, this.height);
        gl.uniform2f(this.uRibbon.u_offset, this.offset.x, this.offset.y);
        gl.uniform1f(this.uRibbon.u_scale, this.scale);
        gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, this.ribbonCount);
      }

      // 3. GPU Energy Flow Particles (additive glow for premium dispatch look!)
      if (this.particleCount > 0 && g.solved && (this.stage === 3 || (this.stage === 4 && this.flowRunning))) {
        gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
        gl.useProgram(this.partProg);
        gl.bindVertexArray(this.partVao);
        gl.uniform2f(this.uPart.u_res, this.width, this.height);
        gl.uniform2f(this.uPart.u_offset, this.offset.x, this.offset.y);
        gl.uniform1f(this.uPart.u_scale, this.scale);
        gl.uniform1f(this.uPart.u_time, nowSec);
        gl.uniform1f(this.uPart.u_selectedPart, this.selectedPartIdx);
        gl.uniform1i(this.uPart.u_stage, this.stage);
        gl.uniform1i(this.uPart.u_beat, this.solveBeat);
        gl.uniform1f(this.uPart.u_beatT, this.solveBeatT);
        gl.uniform1f(this.uPart.u_speedMul, this.solveSpeed);
        gl.uniform4f(this.uPart.u_layerMask, lm[0], lm[1], lm[2], lm[3]);
        gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, this.particleCount);
        gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      }

      // 4. Instanced SDF vector nodes (ALL 100k+ nodes in 1 draw call!)
      gl.useProgram(this.nodeProg);
      gl.bindVertexArray(this.nodeVao);
      gl.uniform2f(this.uNode.u_res, this.width, this.height);
      gl.uniform2f(this.uNode.u_offset, this.offset.x, this.offset.y);
      gl.uniform1f(this.uNode.u_scale, this.scale);
      gl.uniform1f(this.uNode.u_dpr, this.dpr);
      gl.uniform1f(this.uNode.u_time, nowSec);
      gl.uniform1f(this.uNode.u_selectedPart, this.selectedPartIdx);
      gl.uniform1f(this.uNode.u_selectedBus, this.selectedBusIdx);
      gl.uniform1f(this.uNode.u_hoverBus, this.hoverBusIdx);
      gl.uniform1i(this.uNode.u_stage, this.stage);
      gl.uniform1f(this.uNode.u_stageT, this.stageT);
      gl.uniform1i(this.uNode.u_beat, this.solveBeat);
      gl.uniform1f(this.uNode.u_beatT, this.solveBeatT);
      gl.uniform1f(this.uNode.u_busScale, busScale);
      gl.uniform4f(this.uNode.u_layerMask, lm[0], lm[1], lm[2], lm[3]);
      gl.uniform1f(this.uNode.u_partCount, Math.max(1, g.partCount || 1));
      gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, g.n);

      gl.bindVertexArray(null);
    }

    _drawStar5Path(ctx, cx, cy, rOut, rIn) {
      ctx.beginPath();
      for (let i = 0; i < 10; i++) {
        const ang = -Math.PI / 2 + (i * Math.PI) / 5;
        const r = (i & 1) ? rIn : rOut;
        const x = cx + Math.cos(ang) * r, y = cy + Math.sin(ang) * r;
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.closePath();
    }

    _renderFallback2D(nowSec) {
      const ctx = this.ctx2d, g = this.g;
      if (!ctx) return;
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      ctx.clearRect(0, 0, this.width, this.height);
      if (!g) return;
      const pos = g.pos, selP = this.selectedPartIdx;
      const blink = 0.5 + 0.5 * Math.sin(nowSec * 6.5);
      // Batched edges
      ctx.lineWidth = g.n > 20000 ? 0.55 : 0.9;
      ctx.strokeStyle = selP >= 0 ? 'rgba(70,108,145,0.12)' : 'rgba(56,162,214,0.34)';
      ctx.beginPath();
      for (let i = 0; i < g.m; i++) {
        const u = g.edgeFrom[i], v = g.edgeTo[i];
        const x0 = this.offset.x + pos[u * 2] * this.scale, y0 = this.offset.y - pos[u * 2 + 1] * this.scale;
        const x1 = this.offset.x + pos[v * 2] * this.scale, y1 = this.offset.y - pos[v * 2 + 1] * this.scale;
        if ((x0 < -4 && x1 < -4) || (x0 > this.width + 4 && x1 > this.width + 4) || (y0 < -4 && y1 < -4) || (y0 > this.height + 4 && y1 > this.height + 4)) continue;
        ctx.moveTo(x0, y0); ctx.lineTo(x1, y1);
      }
      ctx.stroke();

      // Highlighted partition edges
      if (selP >= 0) {
        ctx.lineWidth = 1.9;
        ctx.strokeStyle = g.partColors[selP] || '#38bdf8';
        ctx.beginPath();
        for (let i = 0; i < g.m; i++) {
          const u = g.edgeFrom[i], v = g.edgeTo[i];
          if (g.partIdx[u] === selP && g.partIdx[v] === selP) {
            ctx.moveTo(this.offset.x + pos[u * 2] * this.scale, this.offset.y - pos[u * 2 + 1] * this.scale);
            ctx.lineTo(this.offset.x + pos[v * 2] * this.scale, this.offset.y - pos[v * 2 + 1] * this.scale);
          }
        }
        ctx.stroke();
        ctx.strokeStyle = '#f5b731';
        ctx.lineWidth = 2.6;
        ctx.beginPath();
        for (const ei of this.partTieEdges[selP] || []) {
          const u = g.edgeFrom[ei], v = g.edgeTo[ei];
          ctx.moveTo(this.offset.x + pos[u * 2] * this.scale, this.offset.y - pos[u * 2 + 1] * this.scale);
          ctx.lineTo(this.offset.x + pos[v * 2] * this.scale, this.offset.y - pos[v * 2 + 1] * this.scale);
        }
        ctx.stroke();
      }

      // Stage 2 cut-edge flash & coloring wave in Canvas 2D fallback too!
      if (this.stage === 2 && (g.solved || this.liveMode) && g.cutEdges.length && this.stageT >= 0.30) {
        const inCut = this.stageT < 0.62;
        const cp = 0.5 + 0.5 * Math.sin(this.stageT * 42.0);
        ctx.strokeStyle = inCut ? `rgba(255,${Math.round(130 + 75 * cp)},48,0.95)` : 'rgba(245,183,49,0.75)';
        ctx.lineWidth = inCut ? (2.6 + 2.2 * cp) : 1.8;
        ctx.beginPath();
        for (let k = 0; k < Math.min(g.cutEdges.length, 1500); k++) {
          const ei = g.cutEdges[k], u = g.edgeFrom[ei], v = g.edgeTo[ei];
          ctx.moveTo(this.offset.x + pos[u * 2] * this.scale, this.offset.y - pos[u * 2 + 1] * this.scale);
          ctx.lineTo(this.offset.x + pos[v * 2] * this.scale, this.offset.y - pos[v * 2 + 1] * this.scale);
        }
        ctx.stroke();
      }

      // Overloaded edges (only in steady-state Stage 4)
      if (g.solved && g.overloadEdges.length && this.stage === 4) {
        ctx.strokeStyle = `rgba(255,77,94,${0.65 + 0.35 * blink})`;
        ctx.lineWidth = 2.5 + blink;
        ctx.beginPath();
        for (let k = 0; k < Math.min(g.overloadEdges.length, 400); k++) {
          const ei = g.overloadEdges[k], u = g.edgeFrom[ei], v = g.edgeTo[ei];
          ctx.moveTo(this.offset.x + pos[u * 2] * this.scale, this.offset.y - pos[u * 2 + 1] * this.scale);
          ctx.lineTo(this.offset.x + pos[v * 2] * this.scale, this.offset.y - pos[v * 2 + 1] * this.scale);
        }
        ctx.stroke();
      }

      // Nodes
      const nc = g.nodeColor, step = 1;
      for (let i = 0; i < g.n; i += step) {
        if (!this._busVisible(i)) continue;
        const x = this.offset.x + pos[i * 2] * this.scale, y = this.offset.y - pos[i * 2 + 1] * this.scale;
        if (x < -12 || x > this.width + 12 || y < -12 || y > this.height + 12) continue;
        const dim = (selP >= 0 && g.partIdx[i] !== selP)
          || (this.stage === 2 && this.stageT >= 0.32 && this.stageT < 0.62 && g.busLayer[i] !== 0 && !(g.busFlags[i] & (BUS_FLAG_BOUNDARY | BUS_FLAG_HAS_TIE | BUS_FLAG_PCC)));
        const layer = g.busLayer[i];
        let fillC = dim ? 'rgba(90,120,152,0.14)' : `rgb(${nc[i * 3]},${nc[i * 3 + 1]},${nc[i * 3 + 2]})`;
        if (this.stage === 2 && (g.solved || this.liveMode) && layer !== 0) {
          const isBN = (g.busFlags[i] & (BUS_FLAG_BOUNDARY | BUS_FLAG_HAS_TIE | BUS_FLAG_PCC)) !== 0;
          if (this.stageT < 0.32) {
            fillC = isBN ? '#ffd147' : 'rgba(60, 92, 128, 0.36)';
          } else if (this.stageT < 0.62) {
            fillC = isBN ? '#ff7043' : 'rgba(30, 50, 76, 0.16)';
          } else {
            const lt = (this.stageT - 0.62) / 0.38;
            const pi = g.partIdx[i];
            const slot = pi >= 0 ? ((pi * 0.6180339) % 1) * 0.74 : 0;
            if (isBN) fillC = '#ffd147';
            else if (lt < slot) fillC = 'rgba(30, 50, 76, 0.16)';
          }
        } else if (this.stage === 3 && (g.solved || this.liveMode)) {
          const isBN = (g.busFlags[i] & (BUS_FLAG_BOUNDARY | BUS_FLAG_HAS_TIE | BUS_FLAG_PCC)) !== 0;
          if (this.solveBeat === 0) fillC = layer === 0 ? 'rgba(40,68,105,0.18)' : '#00e6b8';
          else if (this.solveBeat === 1) fillC = (layer === 0 || isBN) ? '#ffd147' : 'rgba(25,42,68,0.12)';
          else fillC = layer === 0 ? '#4ca8e8' : '#38bdf8';
        }
        ctx.fillStyle = fillC;
        if (layer === 0) {
          const s = dim ? 3.5 : 6.0;
          ctx.fillRect(x - s * 0.5, y - s * 0.5, s, s);
          if (!dim) { ctx.strokeStyle = '#e0f4ff'; ctx.lineWidth = 1; ctx.strokeRect(x - s * 0.5, y - s * 0.5, s, s); }
        } else if (layer === 2) {
          this._drawStar5Path(ctx, x, y, dim ? 3.5 : 6.8, dim ? 1.6 : 3.1);
          ctx.fill();
        } else {
          const r = g.n > 20000 ? (dim ? 1.0 : 1.45) : (dim ? 1.6 : 2.3);
          ctx.fillRect(x - r, y - r, r * 2, r * 2);
        }
      }
    }

    _renderOverlay(nowSec) {
      const ctx = this.octx;
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      ctx.clearRect(0, 0, this.width, this.height);
      this.overloadBadgeRects = [];
      const g = this.g;
      if (!g) return;

      const spanW = Math.max(g.bounds[1] - g.bounds[0], 1e-3);
      const fitScale = (this.width * 0.82) / spanW;
      const zoomRatio = this.scale / Math.max(fitScale, 1e-4);

      // Stage 1: clean reveal (no dashed radar circle!)

      // Stage 2: boundary-node probe diamonds & cut-edge severance markers (NO radar circle!)
      if (this.stage === 2 && (g.solved || this.liveMode)) {
        const st2 = clamp(this.stageT, 0, 1);
        const totalCuts = g.cutEdges.length;
        if (totalCuts > 0 && st2 < 0.68) {
          const maxMark = Math.min(totalCuts, 72);
          const stride = Math.max(1, Math.floor(totalCuts / maxMark));
          ctx.save();
          if (st2 < 0.32) {
            // Phase 1: probe diamonds sweeping sequentially across real candidate boundary nodes
            const u = clamp(st2 / 0.32, 0, 1);
            const activeHead = u * totalCuts;
            for (let k = 0; k < totalCuts; k += stride) {
              const ei = g.cutEdges[k];
              const distIdx = Math.abs(((k - activeHead + totalCuts) % totalCuts));
              const wrapped = Math.min(distIdx, totalCuts - distIdx);
              const hot = wrapped < totalCuts * 0.22;
              const uBus = g.edgeFrom[ei], vBus = g.edgeTo[ei];
              for (const bi of [uBus, vBus]) {
                if (g.busLayer[bi] === 0 && !hot) continue;
                const sp = this.worldToScreen(g.pos[bi * 2], g.pos[bi * 2 + 1]);
                if (sp.x < -12 || sp.x > this.width + 12 || sp.y < -12 || sp.y > this.height + 12) continue;
                const dSz = hot ? 7.5 : 4.2;
                ctx.strokeStyle = hot ? 'rgba(255, 214, 70, 0.96)' : 'rgba(245, 183, 49, 0.38)';
                ctx.lineWidth = hot ? 1.8 : 1.0;
                ctx.beginPath();
                ctx.moveTo(sp.x, sp.y - dSz);
                ctx.lineTo(sp.x + dSz, sp.y);
                ctx.lineTo(sp.x, sp.y + dSz);
                ctx.lineTo(sp.x - dSz, sp.y);
                ctx.closePath();
                ctx.stroke();
              }
            }
          } else {
            // Phase 2: lock boundary nodes with solid gold diamonds + dark gap & crimson X cut marks!
            const u = clamp((st2 - 0.32) / 0.30, 0, 1);
            const revealCount = Math.ceil(totalCuts * Math.min(1, u * 1.45));
            for (let k = 0; k < revealCount; k += stride) {
              const ei = g.cutEdges[k];
              const isTrueCut = (g.edgeFlags[ei] & EDGE_FLAG_CUT) !== 0;
              const a = g.edgeFrom[ei], b = g.edgeTo[ei];
              const pa = this.worldToScreen(g.pos[a * 2], g.pos[a * 2 + 1]);
              const pb = this.worldToScreen(g.pos[b * 2], g.pos[b * 2 + 1]);
              const mx = 0.5 * (pa.x + pb.x), my = 0.5 * (pa.y + pb.y);
              if (mx < -16 || mx > this.width + 16 || my < -16 || my > this.height + 16) continue;
              // Dark severance notch + crisp crimson/gold X right on the cut midpoint
              const cs = isTrueCut ? 6.0 : 3.8;
              ctx.fillStyle = 'rgba(4, 13, 27, 0.92)';
              ctx.beginPath();
              ctx.arc(mx, my, cs + 2.2, 0, Math.PI * 2);
              ctx.fill();
              ctx.strokeStyle = isTrueCut ? '#ff4d5e' : '#fbbf24';
              ctx.lineWidth = isTrueCut ? 2.1 : 1.45;
              ctx.beginPath();
              ctx.moveTo(mx - cs, my - cs); ctx.lineTo(mx + cs, my + cs);
              ctx.moveTo(mx + cs, my - cs); ctx.lineTo(mx - cs, my + cs);
              ctx.stroke();
              // Locked gold diamond rings on both boundary endpoints
              for (const ep of [pa, pb]) {
                const ds = isTrueCut ? 5.8 : 4.2;
                ctx.strokeStyle = '#ffd147';
                ctx.lineWidth = 1.3;
                ctx.beginPath();
                ctx.moveTo(ep.x, ep.y - ds); ctx.lineTo(ep.x + ds, ep.y);
                ctx.lineTo(ep.x, ep.y + ds); ctx.lineTo(ep.x - ds, ep.y);
                ctx.closePath();
                ctx.stroke();
              }
            }
          }
          ctx.restore();
        }
        // Floating sub-step progress pill (3 distinct partitioning steps)
        const stepTxt = this.liveMode && this.livePhaseLabel
          ? this.livePhaseLabel
          : st2 < 0.32
            ? '切网步骤 1 · 评估支路耦合度与候选边界节点'
            : st2 < 0.62
              ? `切网步骤 2 · 锁定边界节点并切断 ${totalCuts} 条跨区联络`
              : `切网步骤 3 · ${g.partCount} 个计算域逐块独立着色`;
        const accent = st2 < 0.32 ? '#f59e0b' : st2 < 0.62 ? '#ff5a67' : '#38bdf8';
        ctx.save();
        ctx.font = '600 12px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
        const tw = ctx.measureText(stepTxt).width;
        const bw = tw + 34, bh = 32;
        const bx = (this.width - bw) * 0.5, by = 58;
        ctx.fillStyle = 'rgba(4, 15, 34, 0.93)';
        ctx.strokeStyle = accent;
        ctx.lineWidth = 1.25;
        ctx.beginPath();
        ctx.roundRect(bx, by, bw, bh, 16);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = accent;
        ctx.beginPath();
        ctx.arc(bx + 14, by + 14, 3.8, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = '#edf6ff';
        ctx.fillText(stepTxt, bx + 24, by + 18);
        ctx.fillStyle = 'rgba(56,189,248,0.18)';
        ctx.fillRect(bx + 14, by + bh - 5, bw - 28, 2.2);
        ctx.fillStyle = accent;
        ctx.fillRect(bx + 14, by + bh - 5, (bw - 28) * st2, 2.2);
        ctx.restore();
      }

      // ── Special Flashing Overload Markers (>100%) ─────────────────────
      if (g.solved && g.overloadEdges.length > 0 && this.stage === 4) {
        const placedBadges = [];
        const maxRings = Math.min(g.overloadEdges.length, 60);
        const maxBadges = zoomRatio > 2.5 ? 28 : 12;
        const selP = this.selectedPartIdx;

        ctx.save();
        ctx.font = '600 10px ui-monospace, SFMono-Regular, Menlo, monospace';
        for (let k = 0; k < maxRings; k++) {
          const ei = g.overloadEdges[k];
          const u = g.edgeFrom[ei], v = g.edgeTo[ei];
          if (selP >= 0 && g.partIdx[u] !== selP && g.partIdx[v] !== selP) continue;
          const mx = 0.5 * (g.pos[u * 2] + g.pos[v * 2]);
          const my = 0.5 * (g.pos[u * 2 + 1] + g.pos[v * 2 + 1]);
          const sp = this.worldToScreen(mx, my);
          if (sp.x < -20 || sp.x > this.width + 20 || sp.y < -20 || sp.y > this.height + 20) continue;

          // Pulsing concentric crimson sonar ring
          const ph = (nowSec * 1.45 + k * 0.19) % 1;
          const ringR = Math.max(1, 5 + (ph < 0 ? ph + 1 : ph) * 16);
          ctx.strokeStyle = `rgba(255, 77, 94, ${(1 - ph) * 0.9})`;
          ctx.lineWidth = 1.7;
          ctx.beginPath();
          ctx.arc(sp.x, sp.y, ringR, 0, Math.PI * 2);
          ctx.stroke();

          // Sharp pulsing alert triangle core
          const pulse = 0.5 + 0.5 * Math.sin(nowSec * 6.5 + k);
          const tr = 4.8 + pulse * 1.3;
          ctx.fillStyle = `rgba(255, 58, 78, ${0.86 + 0.14 * pulse})`;
          ctx.strokeStyle = '#fff1f2';
          ctx.lineWidth = 1.1;
          ctx.beginPath();
          ctx.moveTo(sp.x, sp.y - tr);
          ctx.lineTo(sp.x + tr * 0.92, sp.y + tr * 0.72);
          ctx.lineTo(sp.x - tr * 0.92, sp.y + tr * 0.72);
          ctx.closePath();
          ctx.fill();
          ctx.stroke();

          // De-cluttered clickable % pill badge
          if (placedBadges.length < maxBadges) {
            const tooClose = placedBadges.some(p => Math.hypot(p.x - sp.x, p.y - sp.y) < (zoomRatio > 3 ? 42 : 68));
            if (!tooClose) {
              const ld = g.edgeLoading[ei];
              const txt = `⚠ ${ld.toFixed(0)}%`;
              const tw = ctx.measureText(txt).width + 10;
              const bx = sp.x + 8, by = sp.y - 16, bh = 16;
              ctx.fillStyle = 'rgba(84, 12, 24, 0.90)';
              ctx.strokeStyle = `rgba(255, 77, 94, ${0.7 + 0.3 * pulse})`;
              ctx.lineWidth = 1;
              ctx.beginPath();
              ctx.roundRect(bx, by, tw, bh, 4);
              ctx.fill();
              ctx.stroke();
              ctx.fillStyle = '#ffd6db';
              ctx.fillText(txt, bx + 5, by + 11.5);
              placedBadges.push({ x: sp.x, y: sp.y });
              this.overloadBadgeRects.push({ ei, x: bx - 10, y: by - 4, w: tw + 14, h: bh + 12 });
            }
          }
        }
        ctx.restore();
      }

      // ── Selected Partition Hull Tag & Golden Tie P/Q Badges ───────────
      if (this.selectedPartIdx >= 0 && g.solved && this.selectedPartIdx < g.partCount) {
        const pi = this.selectedPartIdx;
        const [x0, x1, y0, y1] = g.partBounds[pi];
        const tl = this.worldToScreen(x0, y1);
        const br = this.worldToScreen(x1, y0);
        const rx = tl.x - 14, ry = tl.y - 14;
        const rw = Math.max(28, br.x - tl.x + 28), rh = Math.max(28, br.y - tl.y + 28);
        const pCol = g.partColors[pi] || '#38bdf8';
        ctx.save();
        ctx.strokeStyle = pCol;
        ctx.globalAlpha = 0.62;
        ctx.lineWidth = 1.4;
        ctx.setLineDash([6, 4]);
        ctx.beginPath();
        ctx.roundRect(rx, ry, rw, rh, 10);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;

        const ties = this.partTieEdges[pi] || [];
        const tag = `${g.partNames[pi]} · ${g.partTypes[pi] === 'microgrid' ? '微网域' : '配网域'} · ${g.partBusCounts[pi]} 节点 · ${ties.length} 条联络线`;
        ctx.font = '600 11px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
        const tw = ctx.measureText(tag).width + 18;
        const tx = clamp(rx, 14, this.width - tw - 14);
        const ty = clamp(ry - 26, 52, this.height - 34);
        ctx.fillStyle = 'rgba(6, 20, 42, 0.92)';
        ctx.strokeStyle = pCol;
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.roundRect(tx, ty, tw, 22, 5);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = pCol;
        ctx.beginPath();
        ctx.arc(tx + 9, ty + 11, 3.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = '#e8f3ff';
        ctx.fillText(tag, tx + 16, ty + 15);

        // Golden tie P/Q pills (up to 10 non-overlapping)
        ctx.font = '600 10px ui-monospace, SFMono-Regular, Menlo, monospace';
        const tiePlaced = [];
        for (let k = 0; k < Math.min(ties.length, 16); k++) {
          const ei = ties[k];
          const u = g.edgeFrom[ei], v = g.edgeTo[ei];
          const sp = this.worldToScreen(0.5 * (g.pos[u * 2] + g.pos[v * 2]), 0.5 * (g.pos[u * 2 + 1] + g.pos[v * 2 + 1]));
          if (sp.x < 10 || sp.x > this.width - 60 || sp.y < 20 || sp.y > this.height - 20) continue;
          if (tiePlaced.some(p => Math.hypot(p.x - sp.x, p.y - sp.y) < 62)) continue;
          const p = g.edgeP[ei], q = g.edgeQ[ei];
          const otherP = g.partIdx[u] === pi ? g.partIdx[v] : g.partIdx[u];
          const nbName = otherP < 0 ? '主网' : (g.partNames[otherP] || `P${otherP + 1}`);
          const txt = Number.isFinite(p) ? `↔ ${nbName}  ${p.toFixed(1)} MW` : `↔ ${nbName}`;
          const pw = ctx.measureText(txt).width + 10;
          ctx.fillStyle = 'rgba(34, 24, 5, 0.90)';
          ctx.strokeStyle = 'rgba(245, 183, 49, 0.85)';
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.roundRect(sp.x - pw * 0.5, sp.y - 9, pw, 17, 4);
          ctx.fill();
          ctx.stroke();
          ctx.fillStyle = '#fde68a';
          ctx.fillText(txt, sp.x - pw * 0.5 + 5, sp.y + 3);
          tiePlaced.push(sp);
          if (tiePlaced.length >= 10) break;
        }
        ctx.restore();
      }

      // ── Auto Zoom-LOD Station / Node Names (zero checkbox clutter!) ───
      if (this.selectedPartIdx < 0) {
        ctx.save();
        const labeled = [];
        const canPlace = (x, y, minD) => !labeled.some(p => Math.abs(p.x - x) < minD && Math.abs(p.y - y) < 15);
        // Microgrid names & Main Grid 220/110kV labels on gentle zoom
        if (zoomRatio >= 1.18 && this.layers.microgrid && g.microgrids.length) {
          ctx.font = '600 10px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
          for (const mg of g.microgrids) {
            const pcc = (mg.pcc_bus || 1) - 1;
            if (pcc < 0 || pcc >= g.n) continue;
            const sp = this.worldToScreen(g.pos[pcc * 2], g.pos[pcc * 2 + 1]);
            if (sp.x < 10 || sp.x > this.width - 70 || sp.y < 20 || sp.y > this.height - 20) continue;
            if (!canPlace(sp.x, sp.y, 76)) continue;
            ctx.fillStyle = 'rgba(216, 180, 254, 0.92)';
            ctx.fillText(`★ ${mg.name}`, sp.x + 8, sp.y - 6);
            labeled.push(sp);
            if (labeled.length >= 18) break;
          }
        }
        if (zoomRatio >= 1.55 && this.layers.main) {
          ctx.font = '500 10px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
          for (let i = 0; i < g.n && labeled.length < 40; i++) {
            if (g.busLayer[i] !== 0) continue;
            const sp = this.worldToScreen(g.pos[i * 2], g.pos[i * 2 + 1]);
            if (sp.x < 10 || sp.x > this.width - 70 || sp.y < 20 || sp.y > this.height - 20) continue;
            if (!canPlace(sp.x, sp.y, 82)) continue;
            ctx.fillStyle = 'rgba(186, 230, 253, 0.88)';
            ctx.fillText(`${g.busNames[i]} ${g.busKv[i]}kV`, sp.x + 8, sp.y + 3);
            labeled.push(sp);
          }
        }
        // Individual distribution bus names on deep zoom
        if (zoomRatio >= (g.n > 20000 ? 11.0 : 4.2)) {
          ctx.font = '10px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
          const wTL = this.screenToWorld(0, 0), wBR = this.screenToWorld(this.width, this.height);
          const xMin = Math.min(wTL.x, wBR.x), xMax = Math.max(wTL.x, wBR.x);
          const yMin = Math.min(wTL.y, wBR.y), yMax = Math.max(wTL.y, wBR.y);
          for (let i = 0; i < g.n && labeled.length < 75; i++) {
            const wx = g.pos[i * 2], wy = g.pos[i * 2 + 1];
            if (wx < xMin || wx > xMax || wy < yMin || wy > yMax) continue;
            if (!this._busVisible(i)) continue;
            const sp = this.worldToScreen(wx, wy);
            if (!canPlace(sp.x, sp.y, 72)) continue;
            ctx.fillStyle = 'rgba(203, 226, 248, 0.82)';
            ctx.fillText(g.busNames[i], sp.x + 6, sp.y - 4);
            labeled.push(sp);
          }
        }
        ctx.restore();
      }

      // ── Stage 3: 3-Beat Newton-Schur Step Lamp + Live Residual Sparkline (NO radar circle!) ──
      if (this.stage === 3) {
        const beatDefs = [
          ['① 外围各区消元', '#00e6b8'],
          ['② 主网边界协调', '#ffd147'],
          ['③ 修正并行回代', '#38bdf8'],
        ];
        ctx.save();
        ctx.font = '600 11.5px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
        const padX = 12, gap = 8;
        const segW = beatDefs.map(([lbl]) => ctx.measureText(lbl).width + padX * 2);
        const totW = segW.reduce((a, b) => a + b, 0) + gap * 2 + 16;
        const bh = 30;
        let sx = (this.width - totW) * 0.5;
        const by = 58;
        ctx.fillStyle = 'rgba(4, 14, 32, 0.92)';
        ctx.strokeStyle = 'rgba(100, 160, 215, 0.34)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.roundRect(sx, by, totW, bh, 15);
        ctx.fill();
        ctx.stroke();
        sx += 8;
        beatDefs.forEach(([lbl, col], bi) => {
          const w = segW[bi];
          const active = this.solveBeat === bi;
          if (active) {
            ctx.fillStyle = col;
            ctx.beginPath();
            ctx.roundRect(sx, by + 4, w, bh - 8, 11);
            ctx.fill();
            ctx.fillStyle = '#041222';
          } else {
            ctx.fillStyle = 'rgba(138, 168, 200, 0.48)';
          }
          ctx.fillText(lbl, sx + padX, by + 19);
          sx += w + gap;
        });
        ctx.restore();
        if (g.iterResiduals.length > 0) {
          this._drawResidualSparkline(ctx, g);
        }
      }

      // ── Hovered / Selected Glass Tooltip ──────────────────────────────
      const tipBus = this.hoverBusIdx >= 0 ? this.hoverBusIdx : this.selectedBusIdx;
      if (tipBus >= 0 && tipBus < g.n) {
        const sp = this.worldToScreen(g.pos[tipBus * 2], g.pos[tipBus * 2 + 1]);
        if (sp.x >= -20 && sp.x <= this.width + 20 && sp.y >= -20 && sp.y <= this.height + 20) {
          const pi = g.partIdx[tipBus];
          const role = g.busLayer[tipBus] === 0 ? '■ 主网' : g.busLayer[tipBus] === 2 ? '★ 微网' : (g.busFlags[tipBus] & BUS_FLAG_PCC) ? '◆ PCC 边界' : '● 配网';
          const pName = pi >= 0 ? ` · ${g.partNames[pi]}` : (g.busLayer[tipBus] === 0 ? ' · 协调域' : '');
          const line1 = `${role} ${g.busNames[tipBus]} · ${g.busKv[tipBus]} kV${pName}`;
          const line2 = g.solved && g.vm && Number.isFinite(g.vm[tipBus])
            ? `V = ${g.vm[tipBus].toFixed(4)} pu · θ = ${g.va[tipBus].toFixed(2)}° · 负荷 ${g.busLoad[tipBus].toFixed(2)} MW`
            : `母线 #${tipBus + 1} · 负荷 ${g.busLoad[tipBus].toFixed(2)} MW · 待求解`;
          this._drawTooltip(ctx, sp.x + 12, sp.y - 12, line1, line2, pi >= 0 ? g.partColors[pi] : '#38bdf8');
        }
      } else if (this.hoverEdgeIdx >= 0 && this.hoverEdgeIdx < g.m) {
        const ei = this.hoverEdgeIdx;
        const u = g.edgeFrom[ei], v = g.edgeTo[ei];
        const sp = this.worldToScreen(0.5 * (g.pos[u * 2] + g.pos[v * 2]), 0.5 * (g.pos[u * 2 + 1] + g.pos[v * 2 + 1]));
        const kindTxt = g.edgeKind[ei] ? '变压器 T' : '线路 L';
        const line1 = `${kindTxt}-${g.edgeId[ei]} · ${g.busNames[u]} → ${g.busNames[v]}`;
        const ld = g.edgeLoading ? g.edgeLoading[ei] : NaN;
        const line2 = g.solved && Number.isFinite(g.edgeP[ei])
          ? `P = ${g.edgeP[ei].toFixed(2)} MW · Q = ${g.edgeQ[ei].toFixed(2)} Mvar${Number.isFinite(ld) ? ` · 负载率 ${ld.toFixed(1)}%` : ''}`
          : `额定容量 ${Number.isFinite(g.edgeRate[ei]) ? g.edgeRate[ei].toFixed(1) + ' MVA' : '未设'}`;
        this._drawTooltip(ctx, sp.x + 12, sp.y - 12, line1, line2, (Number.isFinite(ld) && ld > 100) ? '#ff4d5e' : '#f5b731');
      }

      // Subtle engine telemetry corner chip
      ctx.save();
      ctx.font = '500 10px ui-monospace, SFMono-Regular, Menlo, monospace';
      const tele = `${this.isWebGL ? 'WebGL2' : 'Canvas2D'} · ${g.n.toLocaleString()} 节点 · ${g.m.toLocaleString()} 支路 · ${zoomRatio.toFixed(1)}× · ${this.fps} FPS`;
      ctx.fillStyle = 'rgba(136, 168, 202, 0.72)';
      ctx.textAlign = 'right';
      ctx.fillText(tele, this.width - 14, this.height - 10);
      ctx.restore();
    }

    _drawTooltip(ctx, x, y, line1, line2, accent = '#38bdf8') {
      ctx.save();
      ctx.font = '600 11px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
      const w1 = ctx.measureText(line1).width;
      ctx.font = '500 10px ui-monospace, SFMono-Regular, Menlo, monospace';
      const w2 = ctx.measureText(line2).width;
      const bw = Math.max(w1, w2) + 20, bh = 38;
      const bx = clamp(x, 12, this.width - bw - 12);
      const by = clamp(y - bh, 52, this.height - bh - 26);
      ctx.fillStyle = 'rgba(4, 15, 34, 0.94)';
      ctx.strokeStyle = accent;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.roundRect(bx, by, bw, bh, 6);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = '#edf6ff';
      ctx.font = '600 11px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
      ctx.fillText(line1, bx + 10, by + 15);
      ctx.fillStyle = '#9ec2e6';
      ctx.font = '500 10px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillText(line2, bx + 10, by + 30);
      ctx.restore();
    }

    _drawResidualSparkline(ctx, g) {
      const vals = g.iterResiduals;
      const n = vals.length;
      if (!n) return;
      const w = 204, h = 72;
      const bx = this.width - w - 16, by = 56;
      const beatNames = ['① 局部并行消元', '② 边界等值协调', '③ 修正回传回代'];
      ctx.save();
      ctx.fillStyle = 'rgba(5, 18, 38, 0.90)';
      ctx.strokeStyle = 'rgba(56, 189, 248, 0.36)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect(bx, by, w, h, 8);
      ctx.fill();
      ctx.stroke();

      ctx.font = '600 10px "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
      ctx.fillStyle = this.solveBeat === 1 ? '#f5b731' : this.solveBeat === 0 ? '#00e6c3' : '#52c8ff';
      const curIter = g.iterNumbers[this.solveIterIdx] ?? (this.solveIterIdx + 1);
      ctx.fillText(`第 ${curIter} 轮 · 共 ${n} 轮 · ${beatNames[this.solveBeat]}`, bx + 10, by + 16);

      const logs = vals.map(v => Math.log10(Math.max(v, 1e-12)));
      const lo = Math.min(...logs) - 0.5, hi = Math.max(...logs) + 0.5, span = Math.max(hi - lo, 1);
      const gx0 = bx + 12, gx1 = bx + w - 12, gy0 = by + 26, gy1 = by + h - 18;
      ctx.strokeStyle = 'rgba(56, 189, 248, 0.25)';
      ctx.beginPath();
      for (let i = 0; i < n; i++) {
        const px = gx0 + (n === 1 ? 0.5 : i / (n - 1)) * (gx1 - gx0);
        const py = gy0 + ((hi - logs[i]) / span) * (gy1 - gy0);
        if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      }
      ctx.stroke();

      const upto = Math.min(n - 1, this.solveIterIdx);
      ctx.strokeStyle = '#00d8b6';
      ctx.lineWidth = 2;
      ctx.beginPath();
      for (let i = 0; i <= upto; i++) {
        const px = gx0 + (n === 1 ? 0.5 : i / (n - 1)) * (gx1 - gx0);
        const py = gy0 + ((hi - logs[i]) / span) * (gy1 - gy0);
        if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      }
      ctx.stroke();

      const cx = gx0 + (n === 1 ? 0.5 : upto / (n - 1)) * (gx1 - gx0);
      const cy = gy0 + ((hi - logs[upto]) / span) * (gy1 - gy0);
      ctx.fillStyle = '#f5b731';
      ctx.beginPath();
      ctx.arc(cx, cy, 3.6, 0, Math.PI * 2);
      ctx.fill();

      ctx.font = '500 9.5px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillStyle = '#9ac0e4';
      ctx.fillText(`残差 ${vals[upto].toExponential(2)} MVA`, bx + 10, by + h - 5);
      ctx.restore();
    }
  }

  global.GridTopologyEngine = GridTopologyEngine;
  global.decodeGMS2 = decodeGMS2;
  global.GMSS_FLAGS = {
    BUS_FLAG_BOUNDARY, BUS_FLAG_PCC, BUS_FLAG_MAIN_IF, BUS_FLAG_LV, BUS_FLAG_HAS_TIE,
    EDGE_FLAG_MAIN_DIST, EDGE_FLAG_DIST_MG, EDGE_FLAG_CUT, EDGE_FLAG_OVERLOAD, EDGE_FLAG_IDEAL, EDGE_FLAG_MG_INT, EDGE_FLAG_CROSS_PART,
  };
})(window);
