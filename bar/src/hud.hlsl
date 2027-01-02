// Nyx HUD GPU shader:
// 1. Nyx-next liquid-glass 3D orb (volumetric sphere with refracted glass rim,
//    chromatic dispersion, swirling aurora/tide/coral plasma, specular glint,
//    and subtle 3D dot-matrix shimmer).
// 2. Heimdall-style liquid-glass top bar pill (SDF rim refraction + chromatic split +
//    frosted desktop backdrop + top specular sheen + soft elevation shadow).
// 3. Downward-expanding obsidian liquid-glass caption/reply panel below the pill.

cbuffer Params : register(b0)
{
    float2 uSize;        // render target size, px
    float  uScale;       // DPI scale
    float  uTime;        // animation clock (seconds)

    float4 uOrb;         // cx, cy, radius, mode (0=idle, 1=working, 2=voice, 3=done, 4=stopped)
    float4 uPill;        // x, y, w, h (px)
    float4 uCap;         // x, y, w, h (px); h <= 0 means hidden
    float4 uAccentA;     // primary orb/rim RGB, alpha
    float4 uAccentB;     // secondary orb RGB, pulse
    float4 uBackInfo;    // back_w, back_h, has_backdrop (0|1), opacity
    float4 uForm;        // morph from, to, progress 0..1, use accent B
    float4 uAux;         // x: working, y: answer-card glow, z: orb skin shader id, w: panel material (0 matte / 1 glass / 2 crystal / 3 plate off)
};

Texture2D    gBack : register(t0);
SamplerState gSamp : register(s0);

struct VSOut { float4 pos : SV_Position; };

VSOut vs(uint id : SV_VertexID)
{
    VSOut o;
    float2 uv = float2((id << 1) & 2, id & 2);
    o.pos = float4(uv * float2(2.0, -2.0) + float2(-1.0, 1.0), 0.0, 1.0);
    return o;
}

float sdRound(float2 p, float2 c, float2 h, float r)
{
    float2 q = abs(p - c) - h + r;
    return length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - r;
}

float3 frost(float2 px, float lod)
{
    float2 bs = max(uBackInfo.xy, float2(1.0, 1.0));
    float2 uv = saturate(px / bs);
    float2 t = exp2(lod) * 0.9 / bs;
    float3 s = gBack.SampleLevel(gSamp, uv, lod).rgb * 4.0;
    s += gBack.SampleLevel(gSamp, uv + float2( t.x, 0.0), lod).rgb * 2.0;
    s += gBack.SampleLevel(gSamp, uv + float2(-t.x, 0.0), lod).rgb * 2.0;
    s += gBack.SampleLevel(gSamp, uv + float2(0.0,  t.y), lod).rgb * 2.0;
    s += gBack.SampleLevel(gSamp, uv + float2(0.0, -t.y), lod).rgb * 2.0;
    s += gBack.SampleLevel(gSamp, uv + t, lod).rgb;
    s += gBack.SampleLevel(gSamp, uv - t, lod).rgb;
    s += gBack.SampleLevel(gSamp, uv + float2(t.x, -t.y), lod).rgb;
    s += gBack.SampleLevel(gSamp, uv + float2(-t.x, t.y), lod).rgb;
    return s / 16.0;
}

float luma(float3 c) { return dot(c, float3(0.2126, 0.7152, 0.0722)); }

// Prompt bar / reply panel: the orb's glass stretched onto a rounded rect. The desktop
// behind refracts through it (chromatic split near the edge), with the orb's grain, its
// white rim lit from the same key light, and its rainbow split along the far edge.
float nGrain(float2 p);
float gauss(float x);
float powpos(float x, float y);
float sdPanel(float2 px, float2 c, float2 h, float r) { return sdRound(px, c, h, r); }
float4 renderGlassPanel(float2 px, float4 box, float rad, float darkStrength, float rimAccent)
{
    // uAux.w > 2.5 ("None" style): no panel plate at all — the window stays transparent
    // there and only the orb, text and D2D controls are visible.
    if (box.z <= 1.0 || box.w <= 1.0 || uAux.w > 2.5)
        return float4(0.0, 0.0, 0.0, 0.0);
    float2 c = box.xy + box.zw * 0.5;
    float2 h = box.zw * 0.5;
    float d = sdPanel(px, c, h, rad);
    float cov = saturate(0.5 - d);
    if (cov <= 0.0)
        return float4(0.0, 0.0, 0.0, 0.0);

    float2 e = float2(1.0, 0.0);
    float2 nrm = float2(sdPanel(px + e.xy, c, h, rad) - sdPanel(px - e.xy, c, h, rad),
                        sdPanel(px + e.yx, c, h, rad) - sdPanel(px - e.yx, c, h, rad));
    nrm /= max(length(nrm), 1e-4);
    float depth = max(-d, 0.0) / uScale;                 // dip from the edge
    // A thick rounded lens: the surface curves over the outer ~28 dip, so the desktop bends
    // strongly at the rim and settles toward the middle (was a thin 18-dip ramp: read flat).
    float bev = saturate(1.0 - depth / 28.0);
    float bend = bev * bev * (3.0 - 2.0 * bev);

    float3 obsidian = float3(0.060, 0.062, 0.074);
    float3 col = obsidian;
    // Matte keeps the previous slate surface exactly; glass and crystal reveal more of the desktop.
    if (uAux.w < 0.5)
    {
        col = float3(0.082, 0.082, 0.094) + nGrain(floor(px)) * 0.021;
        float edgeLine = smoothstep(1.45, 0.45, depth);
        float top = saturate(-nrm.y);
        col += (float3(0.071, 0.071, 0.075) + 0.019 * top) * edgeLine;
        float matteA = cov * 0.985;
        return float4(col * matteA, matteA);
    }
    if (uBackInfo.z > 0.5)
    {
        float2 sp = px - nrm * bend * 30.0 * uScale;
        float ca = (1.0 + bend * 4.5) * uScale;
        float3 b;
        b.r = frost(sp + nrm * ca, 3.4).r;
        b.g = frost(sp, 3.4).g;
        b.b = frost(sp - nrm * ca, 3.4).b;
        float crystal = step(1.5, uAux.w);
        float smokeGlass = lerp(0.34, 0.58, saturate(depth / 22.0));
        float smokeCrystal = lerp(0.13, 0.34, saturate(depth / 22.0));
        float smoke = lerp(smokeGlass, smokeCrystal, crystal);
        col = lerp(b * 0.62, obsidian, smoke);
    }
    col += nGrain(floor(px)) * lerp(0.018, 0.008, step(1.5, uAux.w));

    float theta = -0.44;
    float la = dot(nrm, float2(cos(theta), sin(theta)));
    float lb = dot(nrm, float2(sin(theta), -cos(theta)));
    float light = powpos(la * 0.70 - lb * 0.714, 22.0);
    float split = powpos(la * 0.62 - lb * 0.785, 10.0) + 0.53 * powpos(-la * 0.7 - lb * 0.714, 25.0);
    float rim = gauss(depth / 0.75);
    float3 cool = float3(0.694, 0.8, 1.0);
    float3 rainbow = float3(gauss((depth - 1.4) / 0.7), gauss((depth - 2.2) / 0.7), gauss((depth - 3.0) / 0.8));
    col += cool * rim * (0.55 + 0.45 * light) + rainbow * split * 0.6;

    float top = saturate(-nrm.y);
    col += float3(1.0, 1.0, 1.0) * gauss((depth - 2.6) / 2.2) * powpos(top, 2.0) * 0.10;

    float og = exp(-length(px - uOrb.xy) / (90.0 * uScale));
    col += cool * og * (rim * 0.7 + bend * 0.06) * rimAccent;

    float panelAlpha = cov * lerp(0.90, 0.76, step(1.5, uAux.w));
    return float4(col * panelAlpha, panelAlpha);
}

// Working: a light sweep across the bar and the orb's particles travelling round its rim.
float2 panelPoint(float s, float2 c, float2 h, float rad)
{
    // Walk the rectangle's perimeter, then pull the point onto the rounded outline.
    float P = 4.0 * (h.x + h.y);
    float u = s * P;
    float2 q;
    if (u < 2.0 * h.x) q = float2(c.x - h.x + u, c.y - h.y);
    else if (u < 2.0 * h.x + 2.0 * h.y) q = float2(c.x + h.x, c.y - h.y + (u - 2.0 * h.x));
    else if (u < 4.0 * h.x + 2.0 * h.y) q = float2(c.x + h.x - (u - 2.0 * h.x - 2.0 * h.y), c.y + h.y);
    else q = float2(c.x - h.x, c.y + h.y - (u - 4.0 * h.x - 2.0 * h.y));
    for (int k = 0; k < 2; k++)
    {
        float2 e = float2(1.0, 0.0);
        float dd = sdPanel(q, c, h, rad);
        float2 g = float2(sdPanel(q + e.xy, c, h, rad) - sdPanel(q - e.xy, c, h, rad),
                          sdPanel(q + e.yx, c, h, rad) - sdPanel(q - e.yx, c, h, rad));
        q -= g / max(length(g), 1e-4) * dd;
    }
    return q;
}

float4 activeFx(float2 px, float4 box, float rad)
{
    if (uAux.x < 0.5 || box.z <= 1.0)
        return float4(0.0, 0.0, 0.0, 0.0);
    float2 c = box.xy + box.zw * 0.5;
    float2 h = box.zw * 0.5;
    float d = sdPanel(px, c, h, rad);
    if (d > 3.0 * uScale)
        return float4(0.0, 0.0, 0.0, 0.0);
    float3 steel = float3(0.694, 0.8, 1.0);      // the orb's COOL
    // A slanted band of light gliding left to right: faint in the glass, brighter on the rim.
    float span = box.z + 260.0 * uScale;
    float x0 = box.x - 130.0 * uScale + frac(uTime * 0.42) * span;
    float band = gauss((px.x - x0 - (px.y - c.y) * 0.7) / (52.0 * uScale));
    float inside = saturate(0.5 - d);
    float rimLine = gauss(d / (1.1 * uScale));
    float3 col = steel * band * (inside * 0.06 + rimLine * 0.70);
    float a = band * (inside * 0.03 + rimLine * 0.45);
    return float4(col, saturate(a));
}

float hash21(float2 p)
{
    p = frac(p * float2(123.34, 456.21));
    p += dot(p, p + 45.32);
    return frac(p.x * p.y);
}

// Spectral rainbow ramp (red -> orange -> yellow -> green -> cyan -> blue -> violet)
float3 spectral(float t)
{
    float3 c = 0.5 + 0.5 * cos(6.28318 * (t + float3(0.00, 0.33, 0.67)));
    return saturate(c);
}

// Nocturne (nyx-native.exe) orb, ported 1:1 from nocturne-native/src/optics.wgsl:
// kind 2 = the agent orb (dielectric sphere, strands, film, fire, rim, rainbow split, grain),
// kind 3 = the 180-point morph forms, drawn here INSIDE the sphere.
float nGrain(float2 p)
{
    float3 v = frac(p.xyx * 0.1031);
    v += dot(v, v.yzx + 33.33);
    return frac((v.x + v.y) * v.z) - 0.5;
}
float gauss(float x) { return exp(-x * x); }
float powpos(float x, float y) { return pow(max(0.0, x), y); }

float hash11(float x) { return frac(sin(x * 12.9898) * 43758.5453); }

// 12-18: one form per thing the agent does (thinking, clicking, typing, scrolling, waiting,
// checking, finding), all in the same 180 points so they morph into each other.
float3 nFormMore(int id, uint i, float t)
{
    float f = (float(i) + 0.5) / 180.0;
    float h = f * 2.0 - 1.0;
    float a = float(i) * 2.399963;
    if (id == 17)                       // thinking: a gyroscope of three tilted rings
    {
        uint ring = i % 3u;
        float th = float(i / 3u) / 60.0 * 6.28318 + t * (1.1 + 0.35 * float(ring));
        float R = 31.0 - float(ring) * 5.0;
        float3 q = float3(R * cos(th), R * sin(th), 0.0);
        float ax = float(ring) * 1.05 + t * 0.45;
        float ay = float(ring) * 2.1 + t * 0.31;
        q = float3(q.x, q.y * cos(ax) - q.z * sin(ax), q.y * sin(ax) + q.z * cos(ax));
        q = float3(q.x * cos(ay) + q.z * sin(ay), q.y, -q.x * sin(ay) + q.z * cos(ay));
        return float3(q.x, q.y, q.z / R);
    }
    if (id == 18)                       // clicking: rings rippling out from the click point
    {
        uint ring = i % 3u;
        float ph = frac(t * 0.95 + float(ring) / 3.0);
        float th = float(i / 3u) / 60.0 * 6.28318 + float(ring) * 0.7;
        float R = 3.0 + ph * 36.0;
        float wob = 1.2 * sin(th * 5.0 + t * 4.0);
        return float3((R + wob) * cos(th), (R + wob) * sin(th), 1.0 - 1.9 * ph);
    }
    if (id == 19)                       // typing: a keyboard, keys pressed one after another
    {
        uint key = i / 6u;              // 30 keys, 6 points each
        float row = float(key / 10u), col = float(key % 10u);
        float2 p = float2((col - 4.5) * 7.4 + (row - 1.0) * 2.5, (row - 1.0) * 10.0);
        float2 o = float2((float(i % 3u) - 1.0) * 1.9, (float((i / 3u) % 2u) - 0.5) * 2.4);
        float beat = floor(t * 7.0);
        float k1 = floor(hash11(beat) * 30.0), k0 = floor(hash11(beat - 1.0) * 30.0);
        float since = frac(t * 7.0);
        float hit = (float(key) == k1 ? 1.0 - since * 0.6 : 0.0) + (float(key) == k0 ? 0.4 * (1.0 - since) : 0.0);
        return float3(p + o * (1.0 - 0.35 * hit) + float2(0.0, 2.2 * hit), -0.25 + 1.25 * hit);
    }
    if (id == 20)                       // scrolling: columns of points flowing down
    {
        float c = float(i % 6u);
        float ph = frac(float(i / 6u) / 30.0 + t * (0.55 + 0.08 * c));
        return float3((c - 2.5) * 10.5 + 1.5 * sin(ph * 6.28 + c), 33.0 - ph * 66.0, sin(ph * 3.14159) * 1.6 - 0.6);
    }
    if (id == 21)                       // waiting: an hourglass, sand running through
    {
        float s = frac(t * 0.22);
        if (i < 64u)
        {
            float u = (float(i) + 0.5) / 64.0 * 2.0 - 1.0;
            float sd = (i % 2u) == 0u ? 1.0 : -1.0;
            return float3(sd * (3.0 + abs(u) * 20.0), u * 30.0, 0.2);
        }
        if (i < 84u)
        {
            float ph = frac(float(i - 64u) / 20.0 + t * 1.6);
            return float3(0.6 * sin(ph * 30.0), -2.0 + ph * 24.0, 1.0);
        }
        float u = (float(i - 84u) + 0.5) / 96.0;
        bool top = u > s;
        float level = top ? (u - s) / max(1.0 - s, 0.01) : u / max(s, 0.01);
        float w = level * 17.0;
        float x = (hash11(float(i)) * 2.0 - 1.0) * w;
        float y = top ? -4.0 - (1.0 - level) * 22.0 * (1.0 - s * 0.6) : 28.0 - level * 20.0 * max(s, 0.15);
        return float3(x, y, 0.7);
    }
    if (id == 22)                       // checking: a grid with a scan line passing over it
    {
        float gx = float(i % 15u), gy = float(i / 15u);
        float2 p = float2((gx - 7.0) * 4.9, (gy - 5.5) * 5.6);
        float sy = (frac(t * 0.6) * 2.0 - 1.0) * 40.0;
        float lit = gauss((p.y - sy) / 4.5);
        return float3(p * (1.0 + 0.06 * lit), -0.55 + 1.55 * lit);
    }
    if (id == 23)                       // finding: a magnifier sweeping over the page
    {
        float2 c = float2(-5.0 + 9.0 * sin(t * 1.1), -5.0 + 6.0 * sin(t * 1.7));
        if (i < 130u)
        {
            float th = float(i) / 130.0 * 6.28318 + t * 0.8;
            return float3(c + 15.0 * float2(cos(th), sin(th)), sin(th + t * 2.0));
        }
        float u = float(i - 130u) / 50.0;
        float2 dir = float2(0.7071, 0.7071);
        return float3(c + dir * (16.0 + u * 20.0) + float2(-dir.y, dir.x) * ((float(i % 2u) - 0.5) * 3.0), 0.6);
    }
    return float3(h * 30.0, 0.0, 0.0);
}

float3 nForm(int id, uint i, float t)
{
    if (id >= 17)
        return nFormMore(id, i, t);
    float band = float(i % 4u);
    float f = (float(i) + 0.5) / 180.0;
    float h = f * 2.0 - 1.0;
    float a = float(i) * 2.399963;
    float angle = a + t * 1.4;
    float side = band >= 2.0 ? 1.0 : -1.0;
    if (id == 1) return float3(h * 34.0, (band - 1.5) * 15.0 + 4.0 * sin(t * 3.0 + a * 0.023), cos(h * 2.21 - t * 3.0 + band));
    if (id == 2) return float3(side * (34.0 - abs(h) * 20.0 + 4.0 * sin(t * 3.0)) + 3.0 * float(i % 2u), h * 29.0, cos(h * 3.14159 + side * t * 3.0));
    if (id == 3) return float3(band == 3.0 ? -19.0 + 15.0 * h + 6.0 * sin(t * 3.0) : h * (32.0 + band), (band - 1.5) * 14.0, cos(t * 4.0 - h * 3.0 - band * 1.7));
    if (id == 4 || id == 15)
    {
        float y = side * pow(sin(f * 3.14159), 2.0) * (20.0 + 4.0 * cos(t * 3.0)) + 2.0 * sin(a);
        return float3(h * 39.0, id == 15 ? y * sin(t * 3.0 + f * 7.0) : y, sin(h * 4.0 - t * 4.0 + side));
    }
    if (id == 5 || id == 6)
    {
        float d = id == 6 ? -1.0 : 1.0;
        float2 p = float2(h * 22.0, (1.0 - abs(h)) * 20.0 * d - 5.0 + d * 8.0 + 2.0 * sin(a));
        if (band == 1.0) p = float2(4.0 * cos(a + t * 2.0), h * 20.0 - 5.0);
        p.y += sin(t * 3.0) * 5.0;
        if (band == 0.0) p = float2(33.0 * cos(angle), 30.0 + 6.0 * sin(angle));
        return float3(p, sin(p.y * 0.09 - t * 4.0 * d + a * 0.06));
    }
    if (id == 7)
    {
        float b = f * 5.34 + 0.42;
        float2 p = (31.0 + 3.0 * sin(a + t * 3.0)) * float2(cos(b), sin(b));
        if (band == 0.0) p = float2(28.0 + h * 10.0, 12.0 - abs(h) * 11.0);
        return float3(p, cos(b - t * 3.0 + band * 0.6));
    }
    if (id == 8) return float3(h * 33.0, 20.0 - abs(h + 0.33) * 33.0 + (band - 1.5) * 2.0, sin(a));
    if (id == 9) return float3(side * 14.0 + float(i % 2u) * 6.0 - 3.0, h * 28.0, sin(a));
    if (id == 10) return float3((32.0 + band * 2.0 + 3.0 * sin(t * 3.0 + a * 4.0)) * float2(cos(a), sin(a)), cos(2.0 * a - t * 3.0));
    if (id == 11) return float3(h * 24.0, side * h * 24.0 + 2.0 * sin(a), sin(a));
    if (id == 12)
    {
        float2 p = band == 0.0 ? float2(12.0 * cos(a) + 7.0 * sin(t), 12.0 * sin(a)) : float2(h * 39.0, side * 21.0 * cos(h * 1.571));
        return float3(p, 0.3 + 0.7 * cos(h * 3.0 - t * 2.0));
    }
    if (id == 13 || id == 16)
    {
        float bar = floor(f * 9.0);
        float height = 8.0 + (26.0 - abs(bar - 4.0) * 5.0) * (0.56 + 0.44 * sin(bar * 1.4 + t * 5.0));
        return float3((bar - 4.0) * 8.5, (frac(f * 9.0) * 2.0 - 1.0) * height, cos(bar * 0.71 - t * 3.0));
    }
    if (id == 14)
    {
        uint j = uint(f * 36.0);
        float2 p = (float2(float(j % 6u), float(j / 6u)) - 2.5) * 12.0;
        return float3(p + 2.0 * float2(cos(a), sin(a)), cos((p.x + p.y) * 0.08 - t * 3.0));
    }
    float radius = 31.0 + 4.0 * sin(angle * 3.0 - t * 2.0) + band * 2.0;
    return float3(radius * cos(angle),
                  radius * sin(angle) * (0.88 + 0.11 * cos(2.0 * t + band * 0.9)) + 4.0 * cos(angle + t + band),
                  sin(angle * 2.0 - 6.0 * t + band * 0.84));
}

// 180 morph points, composited in instance order like the wgpu pass. q is in form units.
float4 nParticles(float2 q, float t)
{
    int from = int(uForm.x), to = int(uForm.y);
    float progress = uForm.z;
    float3 tint = uAccentB.rgb;             // Nocturne hue(form)
    float4 acc = float4(0.0, 0.0, 0.0, 0.0);   // premultiplied
    [loop] for (uint i = 0u; i < 180u; i++)
    {
        float a = float(i) * 2.399963;
        float k = clamp((progress - float(i) / 180.0 * 0.24) / 0.76, 0.0, 1.0);
        float3 pt = nForm(to, i, t);
        if (k < 1.0)
        {
            pt = lerp(nForm(from, i, t), pt, smoothstep(0.0, 1.0, k));
            pt.xy += 10.0 * sin(k * 3.14159) * float2(cos(a), sin(a));
        }
        float z = pt.z;
        float2 uv = (q - pt.xy) / ((3.5 + 0.65 * z) * 1.45);
        float l = length(uv);
        if (l >= 0.91) continue;
        float alpha = (1.0 - smoothstep(0.13, 0.91, l)) * (0.53 + 0.46 * z);
        float3 c = lerp(tint, float3(1.0, 1.0, 1.0), smoothstep(0.1, 0.8, z));
        acc = float4(c * alpha, alpha) + acc * (1.0 - alpha);
    }
    return acc;
}

float3 skinWheel(float h)
{
    return 0.54 + 0.46 * cos(6.28318 * (h + float3(0.0, 0.3333, 0.6667)));
}

// Alternate assistant-inspired skins. These are original procedural designs rather than
// imported logos/assets: each uses a different silhouette, motion and light structure.
// Original procedural recreations of recognizable assistant visual languages.
float4 renderSkinOrb(float2 px, float theme)
{
    float R = uOrb.z;
    if (R <= 1.0) return float4(0.0, 0.0, 0.0, 0.0);
    float2 p = (px - uOrb.xy) / R;
    float r = length(p);
    if (r > 1.28) return float4(0.0, 0.0, 0.0, 0.0);
    float t = uTime, a = atan2(p.y, p.x), state = uOrb.w;
    float pulse = 0.5 + 0.5 * sin(t * (state > 1.5 && state < 2.5 ? 5.2 : 2.2));
    float3 col = float3(0.015, 0.025, 0.06);
    float alpha = 0.0, glow = 0.0;
    if (theme < 1.5) // Alice: Yandex-inspired violet sphere and rounded hollow triangular mark
    {
        float breathe = 0.5 + 0.5 * sin(t * 1.35);
        float spin = 0.055 * sin(t * 0.32);
        float2 q = float2(p.x * cos(spin) - p.y * sin(spin),
                          p.x * sin(spin) + p.y * cos(spin));
        float disc = 1.0 - smoothstep(0.925 + 0.012 * breathe, 1.015, r);
        float rim = exp(-abs(r - 0.91) * 34.0);
        float radial = saturate(0.5 + 0.5 * q.y);
        float sweep = 0.5 + 0.5 * sin(atan2(q.y, q.x) * 2.0 - t * 0.72);
        float3 violet = lerp(float3(0.31, 0.055, 0.78), float3(0.47, 0.20, 1.0), radial);
        violet = lerp(violet, float3(0.75, 0.12, 0.92), sweep * 0.18);
        violet += float3(0.14, 0.10, 0.30) * exp(-length(q - float2(-0.34, 0.48)) * 4.0);
        // Three softly rounded sides, wider at the base, form the hollow Alice emblem.
        float y01 = saturate((q.y + 0.255) / 0.57);
        float outerHalf = 0.315 * (1.0 - y01) + 0.012;
        float innerHalf = max(0.0, 0.205 * (1.0 - saturate((q.y + 0.155) / 0.385)));
        float verticalOuter = smoothstep(-0.285, -0.245, q.y) * (1.0 - smoothstep(0.265, 0.315, q.y));
        float verticalInner = smoothstep(-0.19, -0.15, q.y) * (1.0 - smoothstep(0.15, 0.19, q.y));
        float outerMark = (1.0 - smoothstep(outerHalf - 0.018, outerHalf + 0.018, abs(q.x))) * verticalOuter;
        float innerMark = (1.0 - smoothstep(innerHalf - 0.015, innerHalf + 0.015, abs(q.x))) * verticalInner;
        float mark = saturate(outerMark - innerMark);
        float markGlow = exp(-abs(abs(q.x) - outerHalf) * 24.0) * verticalOuter;
        float glint = exp(-length(q - float2(-0.38, 0.56)) * 26.0);
        col = violet + float3(0.18, 0.12, 0.30) * rim;
        col += float3(0.68, 0.42, 1.0) * (markGlow * 0.28 + glint * 0.42);
        col = lerp(col, float3(1.0, 0.985, 1.0), mark);
        alpha = disc;
        glow = rim * 0.52 + markGlow * 0.2 + glint * 0.22;
    }
    else if (theme < 2.5) // Cortana: electric-blue concentric ring
    {
        float wobble = 0.018 * sin(t * 1.7);
        float outer = exp(-abs(r - (0.66 + wobble)) * 62.0);
        float inner = exp(-abs(r - (0.49 - wobble * 0.5)) * 72.0);
        float core = exp(-r * 5.0) * 0.12;
        float arcMask = 0.72 + 0.28 * sin(a * 2.0 + t * 0.55);
        glow = outer * arcMask + inner * 0.82 + core;
        col = float3(0.02, 0.22, 0.76) + float3(0.08, 0.50, 1.0) * glow;
        col += float3(0.36, 0.82, 1.0) * (outer * 0.65 + inner * 0.42);
        alpha = saturate(glow * 0.88 + exp(-abs(r - 0.58) * 9.0) * 0.12);
    }
    else if (theme < 3.5) // Siri: translucent glass orb with crossing animated pink, green and cyan ribbons
    {
        float rot = 0.12 * sin(t * 0.28);
        float2 q = float2(p.x * cos(rot) - p.y * sin(rot),
                          p.x * sin(rot) + p.y * cos(rot));
        float x = q.x, y = q.y;
        float inside = 1.0 - smoothstep(0.69, 0.94, r);
        float drift = t * 1.18;
        float curvePink = 0.16 * sin(x * 3.15 - drift) + 0.075 * x;
        float curveCyan = -0.19 * sin(x * 2.75 + drift * 0.78) - 0.10 * x + 0.015;
        float curveGreen = 0.16 * sin(y * 3.2 + drift * 0.86) + 0.055 * y;
        float pink = exp(-abs(y - curvePink) * 34.0) * inside;
        float cyan = exp(-abs(y - curveCyan) * 38.0) * inside;
        float green = exp(-abs(x - curveGreen) * 34.0) * inside;
        float crossing = exp(-length(q) * 5.2);
        float innerGlow = exp(-length(q - float2(0.0, 0.02)) * 7.0);
        float rim = exp(-abs(r - 0.91) * 28.0);
        float spec = exp(-length(q - float2(-0.34, 0.48)) * 23.0);
        float3 glass = float3(0.018, 0.035, 0.105) + float3(0.035, 0.10, 0.22) * (1.0 - r);
        float3 ribbons = float3(1.0, 0.19, 0.48) * pink
                       + float3(0.10, 0.94, 0.65) * green
                       + float3(0.12, 0.72, 1.0) * cyan;
        col = glass + ribbons * 0.72 + ribbons * crossing * 0.25;
        col += float3(0.46, 0.78, 1.0) * (rim * 0.38 + spec * 0.5);
        col += float3(0.82, 0.92, 1.0) * innerGlow * 0.18;
        col += skinWheel(frac(a / 6.28318 + t * 0.035)) * rim * 0.12;
        glow = pink * 0.75 + green * 0.72 + cyan * 0.8 + innerGlow * 0.28;
        alpha = saturate(inside * (0.32 + glow * 0.62) + rim * 0.18 + spec * 0.08);
    }
    else if (theme < 4.5) // Alexa: cyan-blue ring and speech tail
    {
        float ring = exp(-abs(r - (0.58 + 0.018 * sin(t * 1.8))) * 68.0);
        float tailLine = abs(p.y - (0.62 - (p.x - 0.24) * 0.72));
        float tail = exp(-tailLine * 48.0) * step(0.16, p.x) * (1.0 - step(0.56, p.x))
                   * step(0.20, p.y) * (1.0 - step(0.67, p.y));
        float highlight = exp(-abs(r - 0.60) * 18.0) * (0.5 + 0.5 * cos(a - t * 0.5));
        glow = ring + tail * 0.9;
        col = float3(0.0, 0.16, 0.28) + float3(0.0, 0.72, 0.98) * (ring + tail);
        col += float3(0.28, 0.90, 1.0) * highlight * 0.5;
        alpha = saturate(glow * 0.86 + highlight * 0.12);
    }
    else if (theme < 5.5) // Google Assistant: four animated brand-colour dots
    {
        float rot = t * 0.28;
        float2 q = float2(p.x * cos(rot) - p.y * sin(rot), p.x * sin(rot) + p.y * cos(rot));
        float blue = 1.0 - smoothstep(0.105, 0.155, length(q - float2(0.0, -0.34)));
        float red = 1.0 - smoothstep(0.105, 0.155, length(q - float2(0.34, 0.0)));
        float yellow = 1.0 - smoothstep(0.105, 0.155, length(q - float2(0.0, 0.34)));
        float green = 1.0 - smoothstep(0.105, 0.155, length(q - float2(-0.34, 0.0)));
        float scale = 0.92 + 0.12 * pulse;
        blue = saturate(blue * scale); red = saturate(red * scale);
        yellow = saturate(yellow * scale); green = saturate(green * scale);
        col = float3(0.0, 0.0, 0.0);
        col += float3(0.12, 0.48, 0.96) * blue;
        col += float3(0.92, 0.20, 0.20) * red;
        col += float3(0.98, 0.72, 0.12) * yellow;
        col += float3(0.16, 0.68, 0.34) * green;
        glow = blue + red + yellow + green; alpha = saturate(glow);
    }
    else // Bixby: blue-violet folded eye/ribbon mark
    {
        float curve = 0.24 * sin(p.x * 3.4 - t * 0.72);
        float upper = exp(-abs(p.y - curve - 0.17) * 24.0) * exp(-abs(p.x) * 2.0);
        float lower = exp(-abs(p.y + curve + 0.17) * 24.0) * exp(-abs(p.x) * 2.0);
        float leftFold = exp(-abs(p.x + 0.38 + 0.10 * sin(p.y * 5.0 + t)) * 24.0) * exp(-abs(p.y) * 2.2);
        float rightFold = exp(-abs(p.x - 0.38 - 0.10 * sin(p.y * 5.0 + t)) * 24.0) * exp(-abs(p.y) * 2.2);
        glow = upper * 0.8 + lower * 0.8 + leftFold * 0.34 + rightFold * 0.34;
        col = float3(0.035, 0.10, 0.34) + float3(0.10, 0.42, 0.96) * glow;
        col += float3(0.22, 0.78, 1.0) * (upper + lower) * 0.28;
        alpha = saturate(glow * 0.78);
    }
    float speaking = (state > 1.5 && state < 2.5) ? 1.0 : 0.0;
    float working = (state > 0.5 && state < 1.5) ? 1.0 : 0.0;
    float done = (state > 2.5 && state < 3.5) ? 1.0 : 0.0;
    col *= 1.0 + speaking * 0.16 * pulse + working * 0.12 * (1.0 - pulse) + done * 0.08;
    alpha = saturate(alpha + speaking * 0.05 * pulse + working * 0.04 * pulse);
    float halo = exp(-abs(r - 1.02) * 22.0) * (0.10 + 0.12 * pulse);
    col += skinWheel(frac(a / 6.28318 + t * 0.02)) * halo;
    alpha = saturate(alpha + halo * 0.25);
    return float4(col * alpha, alpha);
}

float4 renderGlassOrb(float2 px)
{
    if (uAux.z > 0.5) return renderSkinOrb(px, uAux.z);
    float R = uOrb.z;                       // sphere radius in px
    if (R <= 1.0)
        return float4(0.0, 0.0, 0.0, 0.0);
    float half_ = R / 0.826;                // kind 2 draws the sphere at 0.826 of its rect
    float2 p = (px - uOrb.xy) / half_;
    if (abs(p.x) > 1.0 || abs(p.y) > 1.0)
        return float4(0.0, 0.0, 0.0, 0.0);
    float t = uTime;
    float n = nGrain(floor(px));
    float3 tint = float3(0.694, 0.8, 1.0);  // Nocturne COOL

    float2 xy = p / 0.826;
    float r = length(xy);
    float z = sqrt(max(0.0, 1.0 - r * r));
    float2 d = xy / max(r, 0.001);
    float theta = -0.44;
    float a = dot(d, float2(cos(theta), sin(theta)));
    float b = dot(d, float2(sin(theta), -cos(theta)));
    float soft = powpos(-a * 0.76 + b * 0.65, 5.0);
    float pin = powpos(-a * 0.60 + b * 0.80, 85.0);
    float light = powpos(a * 0.70 - b * 0.714, 22.0);
    float split = powpos(a * 0.62 - b * 0.785, 10.0) + 0.53 * powpos(-a * 0.7 - b * 0.714, 25.0);
    float edge = gauss((r - 0.904) / 0.068);
    float rim = gauss((r - 0.97) / 0.036);
    float refr = gauss((1.0 - z - 0.37 - 0.088 * b) / 0.049) * (soft * 0.2 + light * 0.16);
    float3 rainbow = float3(gauss((r - 0.941) / 0.033), gauss((r - 0.904) / 0.03), gauss((r - 0.875) / 0.037));
    float3 reflection = (rim * (0.24 + 0.43 * soft + 0.66 * light)
                       + edge * (0.6 * pin + 0.18 * soft + 0.26 * powpos(a * 0.9 + b * 0.436, 9.0)) + refr)
                       * float3(0.91, 0.97, 1.1) + rainbow * split;

    float pitch = 0.64 * sin(t * 0.61);
    float tilt = 0.38 * cos(t * 0.88);
    float x = xy.x * cos(pitch) + z * sin(pitch);
    float y = xy.y * cos(tilt) + (z * cos(pitch) - xy.x * sin(pitch)) * sin(tilt);
    float wave = 0.4 * sin(3.7 * x + t) + 0.32 * cos(3.1 * y - t * 0.76) + 0.15 * sin(6.0 * z - t * 0.9);
    float arc = y + 0.56 * x + 0.13 * sin(6.0 * x + t * 0.5) + wave * 0.65;
    float strand = 1.0 / (1.0 + powpos(abs(arc + 0.26 * sin(5.0 * arc + t)) * 19.0, 2.0));
    float film = 1.0 / (1.0 + arc * arc * 25.0);
    float fire = 1.0 / (1.0 + powpos(abs(xy.y - 0.46 + 0.5 * xy.x + 0.13 * cos(t + 4.0 * z)) * 9.0, 2.0));
    float key = powpos(dot(xy, float2(-0.48, -0.85)) + 0.12 * z, 6.0);
    float3 color = (0.028 + n * 0.072 + 0.06 * (1.0 - z) + 0.40 * strand * film + 0.37 * fire * fire * fire).xxx
                 + tint * ((strand * 0.46 + film * 0.25 + fire * 0.18 + 0.04) * (0.6 + 0.4 * z) + key * 0.86 + rim * 0.39)
                 + reflection * 0.56;

    // The working forms live inside the glass: 54 form units = the sphere radius.
    if (r < 1.0)
    {
        float4 pt = nParticles(xy * 54.0, t);
        color *= 0.62;                       // settle the strands so the points read first
        color = pt.rgb * 1.15 + color * (1.0 - pt.a);
        color += reflection * 0.28;          // glass stays in front of the points
    }

    float feather = 1.8 / (half_ * 2.0);
    float mask = 1.0 - smoothstep(1.0 - feather, 1.0 + feather, r);
    float3 rgb = lerp(tint, color, mask);
    float alpha = max(mask, 0.18 * exp(-abs(r - 1.0) * 22.0));
    return float4(rgb * alpha, alpha);
}

float4 over(float4 top, float4 bot)
{
    return top + bot * (1.0 - top.a);
}

float4 ps(VSOut i) : SV_Target
{
    float2 px = i.pos.xy;
    // Transcript box: the same glass as the bar (it rendered as flat grey frosting).
    float4 cap  = renderGlassPanel(px, uCap, min(uCap.w * 0.5, 20.0 * uScale), 0.64, 0.45);
    float prad  = min(uPill.w * 0.5, 24.0 * uScale);
    float4 pill = renderGlassPanel(px, uPill, prad, 0.64, 0.45);
    float4 fx   = activeFx(px, uPill, prad);
    float4 orb  = renderGlassOrb(px);
    // Alice-like press feedback: an animated ripple expands across the orb after a tap.
    float pulse = saturate(uForm.w);
    if (pulse > 0.001)
    {
        float radial = length((px - uOrb.xy) / max(uOrb.z, 1.0));
        float waveRadius = lerp(1.18, 0.16, pulse);
        float ring = exp(-abs(radial - waveRadius) * 34.0) * pulse;
        float ringAlpha = saturate(ring * 0.58);
        float4 ripple = float4(uAccentA.rgb * ringAlpha, ringAlpha);
        orb = over(ripple, orb);
    }
    float4 res  = over(orb, over(fx, over(pill, cap)));
    return res * uBackInfo.w;
}
