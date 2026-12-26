package com.zmlsaggg.nyx

import android.content.Context
import android.graphics.Color
import android.graphics.PixelFormat
import android.opengl.GLES20
import android.opengl.GLSurfaceView
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.View
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.FloatBuffer

/**
 * OpenGL ES port of the desktop Nyx orb shader.
 * The default identity uses the glass/refraction/plasma renderer and the 180-point
 * morph system. Alternate identities retain their own procedural motion and geometry.
 */
class NyxOrbView(context: Context) : GLSurfaceView(context) {
    enum class Mode { IDLE, WORKING, VOICE, DONE, STOPPED }

    private val orbRenderer = OrbRenderer()
    @Volatile private var currentSkin = 0
    private val frameHandler = Handler(Looper.getMainLooper())
    private val frameTicker = object : Runnable {
        override fun run() {
            if (isAttachedToWindow) {
                if (visibility == View.VISIBLE && windowVisibility == View.VISIBLE) {
                    requestRender()
                }
                frameHandler.postDelayed(this, 33L)
            }
        }
    }

    init {
        setEGLContextClientVersion(2)
        setEGLConfigChooser(8, 8, 8, 8, 16, 0)
        holder.setFormat(PixelFormat.TRANSLUCENT)
        setBackgroundColor(Color.TRANSPARENT)
        setRenderer(orbRenderer)
        preserveEGLContextOnPause = true
        renderMode = GLSurfaceView.RENDERMODE_WHEN_DIRTY
        contentDescription = "Nyx orb: " + SKIN_NAMES[0]
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        frameHandler.removeCallbacks(frameTicker)
        frameHandler.post(frameTicker)
    }

    override fun onDetachedFromWindow() {
        frameHandler.removeCallbacks(frameTicker)
        super.onDetachedFromWindow()
    }

    fun setMode(value: Mode) {
        orbRenderer.mode = value.ordinal
        requestRender()
    }

    fun setSkin(index: Int) {
        currentSkin = ((index % SKIN_NAMES.size) + SKIN_NAMES.size) % SKIN_NAMES.size
        orbRenderer.skin = currentSkin
        contentDescription = "Nyx orb: " + SKIN_NAMES[currentSkin]
        requestRender()
    }

    fun getSkin(): Int = currentSkin
    fun getSkinName(): String = SKIN_NAMES[currentSkin]

    private inner class OrbRenderer : GLSurfaceView.Renderer {
        @Volatile var mode: Int = 0
        @Volatile var skin: Int = 0
        private var program = 0
        private var resolutionX = 1
        private var resolutionY = 1
        private val startedAt = System.nanoTime()
        private var previousForm = 0f
        private var targetForm = 0f
        private var transitionStarted = 0f

        private val vertices: FloatBuffer = ByteBuffer
            .allocateDirect(8 * 4)
            .order(ByteOrder.nativeOrder())
            .asFloatBuffer()
            .apply {
                put(floatArrayOf(-1f, -1f, 1f, -1f, -1f, 1f, 1f, 1f))
                position(0)
            }

        override fun onSurfaceCreated(
            gl: javax.microedition.khronos.opengles.GL10?,
            config: javax.microedition.khronos.egl.EGLConfig?
        ) {
            GLES20.glClearColor(0f, 0f, 0f, 0f)
            GLES20.glDisable(GLES20.GL_DEPTH_TEST)
            GLES20.glEnable(GLES20.GL_BLEND)
            GLES20.glBlendFunc(GLES20.GL_ONE, GLES20.GL_ONE_MINUS_SRC_ALPHA)
            program = buildProgram()
        }

        override fun onSurfaceChanged(
            gl: javax.microedition.khronos.opengles.GL10?,
            width: Int,
            height: Int
        ) {
            resolutionX = width.coerceAtLeast(1)
            resolutionY = height.coerceAtLeast(1)
            GLES20.glViewport(0, 0, resolutionX, resolutionY)
        }

        override fun onDrawFrame(gl: javax.microedition.khronos.opengles.GL10?) {
            GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
            if (program == 0) return

            val time = (System.nanoTime() - startedAt) / 1_000_000_000f
            val nextForm = mode.coerceIn(0, 4).toFloat()
            if (nextForm != targetForm) {
                previousForm = targetForm
                targetForm = nextForm
                transitionStarted = time
            }
            val progress = ((time - transitionStarted) / 0.76f).coerceIn(0f, 1f)

            GLES20.glUseProgram(program)
            val position = GLES20.glGetAttribLocation(program, "aPosition")
            vertices.position(0)
            GLES20.glEnableVertexAttribArray(position)
            GLES20.glVertexAttribPointer(position, 2, GLES20.GL_FLOAT, false, 0, vertices)
            GLES20.glUniform2f(
                GLES20.glGetUniformLocation(program, "uResolution"),
                resolutionX.toFloat(),
                resolutionY.toFloat()
            )
            GLES20.glUniform1f(GLES20.glGetUniformLocation(program, "uTime"), time)
            GLES20.glUniform1f(GLES20.glGetUniformLocation(program, "uMode"), mode.toFloat())
            GLES20.glUniform1f(GLES20.glGetUniformLocation(program, "uSkin"), skin.toFloat())
            GLES20.glUniform1f(GLES20.glGetUniformLocation(program, "uFormFrom"), previousForm)
            GLES20.glUniform1f(GLES20.glGetUniformLocation(program, "uFormTo"), targetForm)
            GLES20.glUniform1f(GLES20.glGetUniformLocation(program, "uFormProgress"), progress)
            GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
            GLES20.glDisableVertexAttribArray(position)
        }

        private fun buildProgram(): Int {
            val vertexShader = compileShader(GLES20.GL_VERTEX_SHADER, VERTEX_SHADER)
            val fragmentShader = compileShader(GLES20.GL_FRAGMENT_SHADER, FRAGMENT_SHADER)
            if (vertexShader == 0 || fragmentShader == 0) return 0
            val result = GLES20.glCreateProgram()
            GLES20.glAttachShader(result, vertexShader)
            GLES20.glAttachShader(result, fragmentShader)
            GLES20.glLinkProgram(result)
            val status = IntArray(1)
            GLES20.glGetProgramiv(result, GLES20.GL_LINK_STATUS, status, 0)
            GLES20.glDeleteShader(vertexShader)
            GLES20.glDeleteShader(fragmentShader)
            if (status[0] == 0) {
                Log.e("NyxOrbView", "Orb shader link failed: " + GLES20.glGetProgramInfoLog(result))
                GLES20.glDeleteProgram(result)
                return 0
            }
            return result
        }

        private fun compileShader(type: Int, source: String): Int {
            val shader = GLES20.glCreateShader(type)
            GLES20.glShaderSource(shader, source)
            GLES20.glCompileShader(shader)
            val status = IntArray(1)
            GLES20.glGetShaderiv(shader, GLES20.GL_COMPILE_STATUS, status, 0)
            if (status[0] == 0) {
                Log.e("NyxOrbView", "Orb shader compile failed: " + GLES20.glGetShaderInfoLog(shader))
                GLES20.glDeleteShader(shader)
                return 0
            }
            return shader
        }
    }

    companion object {
        val SKIN_NAMES = listOf("Nyx", "Alice", "Cortana", "Siri", "Alexa", "Google Assistant", "Bixby")

        private const val VERTEX_SHADER = """
            attribute vec2 aPosition;
            void main() {
                gl_Position = vec4(aPosition, 0.0, 1.0);
            }
        """

        private const val FRAGMENT_SHADER = """
            precision highp float;
            uniform vec2 uResolution;
            uniform float uTime;
            uniform float uMode;
            uniform float uSkin;
            uniform float uFormFrom;
            uniform float uFormTo;
            uniform float uFormProgress;

            float gauss(float x) { return exp(-x * x); }
            float powpos(float x, float y) { return pow(max(0.0, x), y); }
            float hash11(float x) { return fract(sin(x * 12.9898) * 43758.5453); }

            float nGrain(vec2 p) {
                vec3 v = fract(p.xyx * 0.1031);
                v += dot(v, v.yzx + 33.33);
                return fract((v.x + v.y) * v.z) - 0.5;
            }

            vec3 skinWheel(float h) {
                return 0.54 + 0.46 * cos(6.28318 * (h + vec3(0.0, 0.3333, 0.6667)));
            }

            vec3 pointForForm(float form, int i, float t) {
                float fi = float(i);
                float band = mod(fi, 4.0);
                float f = (fi + 0.5) / 180.0;
                float h = f * 2.0 - 1.0;
                float a = fi * 2.399963;
                float angle = a + t * 1.4;

                if (form < 0.5) {
                    float radius = 31.0 + 4.0 * sin(angle * 3.0 - t * 2.0) + band * 2.0;
                    return vec3(radius * cos(angle),
                        radius * sin(angle) * (0.88 + 0.11 * cos(2.0 * t + band * 0.9)) + 4.0 * cos(angle + t + band),
                        sin(angle * 2.0 - 6.0 * t + band * 0.84));
                }

                if (form < 1.5) {
                    float ring = mod(fi, 3.0);
                    float th = floor(fi / 3.0) / 60.0 * 6.28318 + t * (1.1 + 0.35 * ring);
                    float radius = 31.0 - ring * 5.0;
                    vec3 q = vec3(radius * cos(th), radius * sin(th), 0.0);
                    float ax = ring * 1.05 + t * 0.45;
                    float ay = ring * 2.1 + t * 0.31;
                    float qy = q.y * cos(ax) - q.z * sin(ax);
                    float qz = q.y * sin(ax) + q.z * cos(ax);
                    float qx = q.x * cos(ay) + qz * sin(ay);
                    qz = -q.x * sin(ay) + qz * cos(ay);
                    return vec3(qx, qy, qz / radius);
                }

                if (form < 2.5) {
                    float ring = mod(fi, 3.0);
                    float ph = fract(t * 0.95 + ring / 3.0);
                    float th = floor(fi / 3.0) / 60.0 * 6.28318 + ring * 0.7;
                    float radius = 3.0 + ph * 36.0;
                    float wobble = 1.2 * sin(th * 5.0 + t * 4.0);
                    return vec3((radius + wobble) * cos(th), (radius + wobble) * sin(th), 1.0 - 1.9 * ph);
                }

                if (form < 3.5) {
                    float gx = mod(fi, 15.0);
                    float gy = floor(fi / 15.0);
                    vec2 p = vec2((gx - 7.0) * 4.9, (gy - 5.5) * 5.6);
                    float scanY = (fract(t * 0.6) * 2.0 - 1.0) * 40.0;
                    float lit = gauss((p.y - scanY) / 4.5);
                    return vec3(p * (1.0 + 0.06 * lit), -0.55 + 1.55 * lit);
                }

                float sand = fract(t * 0.22);
                if (i < 64) {
                    float u = (fi + 0.5) / 64.0 * 2.0 - 1.0;
                    float side = mod(fi, 2.0) < 1.0 ? 1.0 : -1.0;
                    return vec3(side * (3.0 + abs(u) * 20.0), u * 30.0, 0.2);
                }
                if (i < 84) {
                    float ph = fract(float(i - 64) / 20.0 + t * 1.6);
                    return vec3(0.6 * sin(ph * 30.0), -2.0 + ph * 24.0, 1.0);
                }
                float u = (float(i - 84) + 0.5) / 96.0;
                bool top = u > sand;
                float level = top ? (u - sand) / max(1.0 - sand, 0.01) : u / max(sand, 0.01);
                float width = level * 17.0;
                float x = (hash11(fi) * 2.0 - 1.0) * width;
                float y = top ? -4.0 - (1.0 - level) * 22.0 * (1.0 - sand * 0.6) : 28.0 - level * 20.0 * max(sand, 0.15);
                return vec3(x, y, 0.7);
            }

            vec4 nParticles(vec2 q, float t) {
                vec4 accum = vec4(0.0);
                vec3 tint = vec3(0.694, 0.8, 1.0);
                for (int i = 0; i < 180; i++) {
                    float fi = float(i);
                    float angle = fi * 2.399963;
                    float k = clamp((uFormProgress - fi / 180.0 * 0.24) / 0.76, 0.0, 1.0);
                    vec3 fromPoint = pointForForm(uFormFrom, i, t);
                    vec3 toPoint = pointForForm(uFormTo, i, t);
                    vec3 point = mix(fromPoint, toPoint, smoothstep(0.0, 1.0, k));
                    point.xy += 10.0 * sin(k * 3.14159) * vec2(cos(angle), sin(angle));
                    float z = point.z;
                    vec2 uv = (q - point.xy) / ((3.5 + 0.65 * z) * 1.45);
                    float radius = length(uv);
                    if (radius >= 0.91) continue;
                    float alpha = (1.0 - smoothstep(0.13, 0.91, radius)) * clamp(0.53 + 0.46 * z, 0.0, 1.0);
                    vec3 color = mix(tint, vec3(1.0), smoothstep(0.1, 0.8, z));
                    accum = vec4(color * alpha, alpha) + accum * (1.0 - alpha);
                }
                return accum;
            }

            vec4 renderSkinOrb(vec2 px, float theme, float state) {
                float radius = min(uResolution.x, uResolution.y) * 0.385;
                vec2 p = (px - uResolution * 0.5) / radius;
                float r = length(p);
                if (r > 1.28) return vec4(0.0);
                float t = uTime;
                float a = atan(p.y, p.x);
                float pulse = 0.5 + 0.5 * sin(t * ((state > 1.5 && state < 2.5) ? 5.2 : 2.2));
                vec3 col = vec3(0.015, 0.025, 0.06);
                float alpha = 0.0;
                float glow = 0.0;

                if (theme < 1.5) {
                    // Alice: layered amethyst/indigo aurora with a rotating four-petal energy core.
                    // No flat purple disc or static letter: the light behaves like a living voice orb.
                    float phase = a * 2.0 + r * 9.0 - t * 1.18
                        + 0.42 * sin(a * 3.0 - t * 0.72);
                    float petalA = exp(-powpos(abs(r - (0.48 + 0.11 * sin(a * 2.0 - t * 0.85))) / 0.075, 2.0));
                    float petalB = exp(-powpos(abs(r - (0.31 + 0.055 * sin(a * 4.0 + t * 0.64))) / 0.052, 2.0));
                    float ribbonA = exp(-abs(sin(phase)) * 7.0) * exp(-abs(r - 0.61) * 2.4);
                    float ribbonB = exp(-abs(sin(phase * 0.73 + 1.2)) * 8.0) * exp(-abs(r - 0.77) * 3.8);
                    float core = exp(-r * 4.6);
                    float centerSpark = exp(-abs(sin(a * 2.0 - t * 0.9)) * 15.0) * exp(-r * 7.5);
                    float rim = exp(-abs(r - 0.94) * 24.0);
                    float pulseCore = 0.86 + 0.14 * pulse;
                    vec3 violet = vec3(0.56, 0.22, 1.0);
                    vec3 indigo = vec3(0.20, 0.30, 0.92);
                    vec3 hue = mix(violet, indigo, 0.5 + 0.5 * sin(phase * 0.42 + t * 0.36));
                    glow = petalA * 0.72 + petalB * 0.58 + ribbonA * 0.72 + ribbonB * 0.55 + core * 0.44;
                    col = vec3(0.018, 0.012, 0.075)
                        + hue * (petalA * 0.82 + petalB * 0.62 + ribbonA * 0.78 + ribbonB * 0.52 + core * 0.24);
                    col += vec3(0.55, 0.43, 1.0) * (centerSpark * 0.78 + rim * 0.20);
                    col += vec3(0.16, 0.54, 1.0) * ribbonB * 0.24;
                    col *= pulseCore;
                    alpha = clamp(glow * 0.82 + centerSpark * 0.20 + rim * 0.12, 0.0, 1.0);
                } else if (theme < 2.5) {
                    float wobble = 0.018 * sin(t * 1.7);
                    float outer = exp(-abs(r - (0.66 + wobble)) * 62.0);
                    float inner = exp(-abs(r - (0.49 - wobble * 0.5)) * 72.0);
                    float core = exp(-r * 5.0) * 0.12;
                    float arcMask = 0.72 + 0.28 * sin(a * 2.0 + t * 0.55);
                    glow = outer * arcMask + inner * 0.82 + core;
                    col = vec3(0.02, 0.22, 0.76) + vec3(0.08, 0.50, 1.0) * glow;
                    col += vec3(0.36, 0.82, 1.0) * (outer * 0.65 + inner * 0.42);
                    alpha = clamp(glow * 0.88 + exp(-abs(r - 0.58) * 9.0) * 0.12, 0.0, 1.0);
                } else if (theme < 3.5) {
                    // Siri: a luminous opal lens with broad, fluid spectrum ribbons and a moving glass edge.
                    // The color rolls around the sphere instead of forming two thin static-looking rings.
                    float phase = a * 2.25 + r * 11.6 - t * 1.48
                        + 0.58 * sin(a * 3.0 - t * 0.72) + 0.22 * cos(a * 5.0 + t * 0.48);
                    float ribbonA = exp(-abs(sin(phase)) * 5.6) * exp(-powpos((r - 0.57) / 0.27, 2.0));
                    float ribbonB = exp(-abs(sin(phase * 0.72 + 1.35)) * 6.8) * exp(-powpos((r - 0.34) / 0.22, 2.0));
                    float ribbonC = exp(-abs(sin(phase * 1.31 - 1.8)) * 7.6) * exp(-powpos((r - 0.78) / 0.13, 2.0));
                    float core = exp(-r * 3.65);
                    float lens = 1.0 - smoothstep(0.84, 1.02, r);
                    float rim = exp(-powpos((r - 0.92) / 0.055, 2.0));
                    float spec = powpos(dot(p, normalize(vec2(-0.48, -0.86))) + 0.18, 12.0) * lens;
                    vec3 hue = skinWheel(fract(a / 6.28318 + 0.055 * t + 0.075 * sin(r * 7.0 - t)));
                    vec3 hueFlow = skinWheel(fract(phase / 6.28318 + t * 0.025));
                    vec3 spectral = mix(hue, hueFlow, 0.48);
                    glow = ribbonA * 0.72 + ribbonB * 0.62 + ribbonC * 0.44 + core * 0.34;
                    col = vec3(0.018, 0.024, 0.075)
                        + spectral * (ribbonA * 0.78 + ribbonB * 0.68 + ribbonC * 0.52 + core * 0.22);
                    col += vec3(0.72, 0.83, 1.0) * (rim * 0.36 + spec * 0.34);
                    col += vec3(1.0, 0.30, 0.66) * ribbonA * 0.10;
                    col += vec3(0.12, 0.70, 1.0) * ribbonB * 0.10;
                    col *= 0.78 + 0.22 * pulse;
                    alpha = clamp((glow * 0.88 + core * 0.14 + rim * 0.12) * lens, 0.0, 1.0);
                } else if (theme < 4.5) {
                    float ring = exp(-abs(r - (0.58 + 0.018 * sin(t * 1.8))) * 68.0);
                    float tailLine = abs(p.y - (0.62 - (p.x - 0.24) * 0.72));
                    float tail = exp(-tailLine * 48.0) * step(0.16, p.x) * (1.0 - step(0.56, p.x)) * step(0.20, p.y) * (1.0 - step(0.67, p.y));
                    float highlight = exp(-abs(r - 0.60) * 18.0) * (0.5 + 0.5 * cos(a - t * 0.5));
                    glow = ring + tail * 0.9;
                    col = vec3(0.0, 0.16, 0.28) + vec3(0.0, 0.72, 0.98) * (ring + tail);
                    col += vec3(0.28, 0.90, 1.0) * highlight * 0.5;
                    alpha = clamp(glow * 0.86 + highlight * 0.12, 0.0, 1.0);
                } else if (theme < 5.5) {
                    float rot = t * 0.28;
                    vec2 q = vec2(p.x * cos(rot) - p.y * sin(rot), p.x * sin(rot) + p.y * cos(rot));
                    float blue = 1.0 - smoothstep(0.105, 0.155, length(q - vec2(0.0, -0.34)));
                    float red = 1.0 - smoothstep(0.105, 0.155, length(q - vec2(0.34, 0.0)));
                    float yellow = 1.0 - smoothstep(0.105, 0.155, length(q - vec2(0.0, 0.34)));
                    float green = 1.0 - smoothstep(0.105, 0.155, length(q - vec2(-0.34, 0.0)));
                    float scale = 0.92 + 0.12 * pulse;
                    blue = clamp(blue * scale, 0.0, 1.0);
                    red = clamp(red * scale, 0.0, 1.0);
                    yellow = clamp(yellow * scale, 0.0, 1.0);
                    green = clamp(green * scale, 0.0, 1.0);
                    col = vec3(0.0);
                    col += vec3(0.12, 0.48, 0.96) * blue;
                    col += vec3(0.92, 0.20, 0.20) * red;
                    col += vec3(0.98, 0.72, 0.12) * yellow;
                    col += vec3(0.16, 0.68, 0.34) * green;
                    glow = blue + red + yellow + green;
                    alpha = clamp(glow, 0.0, 1.0);
                } else {
                    float curve = 0.24 * sin(p.x * 3.4 - t * 0.72);
                    float upper = exp(-abs(p.y - curve - 0.17) * 24.0) * exp(-abs(p.x) * 2.0);
                    float lower = exp(-abs(p.y + curve + 0.17) * 24.0) * exp(-abs(p.x) * 2.0);
                    float leftFold = exp(-abs(p.x + 0.38 + 0.10 * sin(p.y * 5.0 + t)) * 24.0) * exp(-abs(p.y) * 2.2);
                    float rightFold = exp(-abs(p.x - 0.38 - 0.10 * sin(p.y * 5.0 + t)) * 24.0) * exp(-abs(p.y) * 2.2);
                    glow = upper * 0.8 + lower * 0.8 + leftFold * 0.34 + rightFold * 0.34;
                    col = vec3(0.035, 0.10, 0.34) + vec3(0.10, 0.42, 0.96) * glow;
                    col += vec3(0.22, 0.78, 1.0) * (upper + lower) * 0.28;
                    alpha = clamp(glow * 0.78, 0.0, 1.0);
                }

                float speaking = (state > 1.5 && state < 2.5) ? 1.0 : 0.0;
                float working = (state > 0.5 && state < 1.5) ? 1.0 : 0.0;
                float done = (state > 2.5 && state < 3.5) ? 1.0 : 0.0;
                col *= 1.0 + speaking * 0.16 * pulse + working * 0.12 * (1.0 - pulse) + done * 0.08;
                alpha = clamp(alpha + speaking * 0.05 * pulse + working * 0.04 * pulse, 0.0, 1.0);
                float halo = exp(-abs(r - 1.02) * 22.0) * (0.10 + 0.12 * pulse);
                col += skinWheel(fract(a / 6.28318 + t * 0.02)) * halo;
                alpha = clamp(alpha + halo * 0.25, 0.0, 1.0);
                return vec4(col * alpha, alpha);
            }

            vec4 renderGlassOrb(vec2 px) {
                float radius = min(uResolution.x, uResolution.y) * 0.385;
                if (radius <= 1.0) return vec4(0.0);

                vec2 xy = (px - uResolution * 0.5) / radius;
                float r = length(xy);
                if (r > 1.08) return vec4(0.0);
                float z = sqrt(max(0.0, 1.0 - r * r));
                vec2 d = xy / max(r, 0.001);
                float theta = -0.44;
                float a = dot(d, vec2(cos(theta), sin(theta)));
                float b = dot(d, vec2(sin(theta), -cos(theta)));
                float soft = powpos(-a * 0.76 + b * 0.65, 5.0);
                float pin = powpos(-a * 0.60 + b * 0.80, 85.0);
                float light = powpos(a * 0.70 - b * 0.714, 22.0);
                float split = powpos(a * 0.62 - b * 0.785, 10.0) + 0.53 * powpos(-a * 0.7 - b * 0.714, 25.0);
                float edge = gauss((r - 0.904) / 0.068);
                float rim = gauss((r - 0.97) / 0.036);
                float refr = gauss((1.0 - z - 0.37 - 0.088 * b) / 0.049) * (soft * 0.2 + light * 0.16);
                vec3 rainbow = vec3(gauss((r - 0.941) / 0.033), gauss((r - 0.904) / 0.03), gauss((r - 0.875) / 0.037));
                vec3 reflection = (rim * (0.24 + 0.43 * soft + 0.66 * light)
                    + edge * (0.6 * pin + 0.18 * soft + 0.26 * powpos(a * 0.9 + b * 0.436, 9.0)) + refr)
                    * vec3(0.91, 0.97, 1.1) + rainbow * split;

                float pitch = 0.64 * sin(uTime * 0.61);
                float tilt = 0.38 * cos(uTime * 0.88);
                float x = xy.x * cos(pitch) + z * sin(pitch);
                float y = xy.y * cos(tilt) + (z * cos(pitch) - xy.x * sin(pitch)) * sin(tilt);
                float wave = 0.4 * sin(3.7 * x + uTime) + 0.32 * cos(3.1 * y - uTime * 0.76) + 0.15 * sin(6.0 * z - uTime * 0.9);
                float arc = y + 0.56 * x + 0.13 * sin(6.0 * x + uTime * 0.5) + wave * 0.65;
                float strand = 1.0 / (1.0 + powpos(abs(arc + 0.26 * sin(5.0 * arc + uTime)) * 19.0, 2.0));
                float film = 1.0 / (1.0 + arc * arc * 25.0);
                float fire = 1.0 / (1.0 + powpos(abs(xy.y - 0.46 + 0.5 * xy.x + 0.13 * cos(uTime + 4.0 * z)) * 9.0, 2.0));
                float key = powpos(dot(xy, vec2(-0.48, -0.85)) + 0.12 * z, 6.0);
                float grain = nGrain(floor(px));
                vec3 tint = vec3(0.694, 0.8, 1.0);
                vec3 color = vec3(0.028 + grain * 0.072 + 0.06 * (1.0 - z)
                    + 0.40 * strand * film + 0.37 * fire * fire * fire)
                    + tint * ((strand * 0.46 + film * 0.25 + fire * 0.18 + 0.04)
                    * (0.6 + 0.4 * z) + key * 0.86 + rim * 0.39)
                    + reflection * 0.56;

                if (r < 1.0) {
                    vec4 points = nParticles(xy * 54.0, uTime);
                    color *= 0.62;
                    color = points.rgb * 1.15 + color * (1.0 - points.a);
                    color += reflection * 0.28;
                }
                float feather = 1.8 / (radius * 2.0);
                float mask = 1.0 - smoothstep(1.0 - feather, 1.0 + feather, r);
                vec3 rgb = mix(tint, color, mask);
                float alpha = max(mask, 0.18 * exp(-abs(r - 1.0) * 22.0));
                return vec4(rgb * alpha, alpha);
            }

            void main() {
                vec2 px = vec2(gl_FragCoord.x, uResolution.y - gl_FragCoord.y);
                vec4 result = uSkin > 0.5
                    ? renderSkinOrb(px, uSkin, uMode)
                    : renderGlassOrb(px);
                gl_FragColor = result;
            }
        """
    }
}
