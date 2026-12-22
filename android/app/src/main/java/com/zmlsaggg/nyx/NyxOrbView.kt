package com.zmlsaggg.nyx

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.graphics.SweepGradient
import android.view.View
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.min
import kotlin.math.sin

/**
 * Canvas recreation of Nyx's Nocturne orb: a volumetric glass sphere, aurora ribbons,
 * orbital particles and a cool specular rim. The state colours follow the Windows HUD.
 */
class NyxOrbView(context: Context) : View(context) {
    enum class Mode { IDLE, WORKING, VOICE, DONE, STOPPED }

    private data class Palette(val core: Int, val deep: Int, val accent: Int, val glow: Int)
    private val skins = listOf(
        Palette(Color.rgb(123, 116, 255), Color.rgb(27, 35, 91), Color.rgb(110, 211, 255), Color.rgb(112, 113, 255)),
        Palette(Color.rgb(188, 137, 255), Color.rgb(47, 26, 91), Color.rgb(255, 178, 232), Color.rgb(177, 104, 245)),
        Palette(Color.rgb(53, 161, 255), Color.rgb(13, 35, 90), Color.rgb(148, 230, 255), Color.rgb(33, 121, 255)),
        Palette(Color.rgb(255, 174, 105), Color.rgb(91, 40, 61), Color.rgb(255, 235, 190), Color.rgb(248, 130, 105)),
        Palette(Color.rgb(55, 215, 233), Color.rgb(10, 52, 83), Color.rgb(174, 255, 247), Color.rgb(28, 180, 218)),
        Palette(Color.rgb(100, 177, 255), Color.rgb(28, 32, 87), Color.rgb(255, 125, 196), Color.rgb(128, 114, 255)),
        Palette(Color.rgb(157, 125, 255), Color.rgb(36, 28, 78), Color.rgb(224, 169, 255), Color.rgb(117, 87, 225))
    )

    private val fill = Paint(Paint.ANTI_ALIAS_FLAG)
    private val rim = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE }
    private val line = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeJoin = Paint.Join.ROUND
    }
    private val dot = Paint(Paint.ANTI_ALIAS_FLAG)
    private val orbPath = Path()
    private val bounds = RectF()
    private var startedAt = System.nanoTime()
    private var mode = Mode.IDLE
    private var skinIndex = 0

    init {
        setLayerType(LAYER_TYPE_HARDWARE, null)
        contentDescription = "Nyx animated liquid glass orb"
    }

    fun setMode(value: Mode) {
        if (mode != value) {
            mode = value
            invalidate()
        }
    }

    fun setSkin(index: Int) {
        skinIndex = ((index % skins.size) + skins.size) % skins.size
        invalidate()
    }

    fun getSkin(): Int = skinIndex

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val side = min(width, height).toFloat()
        if (side <= 0f) return
        val cx = width * 0.5f
        val cy = height * 0.5f
        val r = side * 0.385f
        val t = (System.nanoTime() - startedAt) / 1_000_000_000.0
        val palette = activePalette()
        val pulse = 0.5f + 0.5f * sin(t * if (mode == Mode.VOICE) 4.2 else 1.65).toFloat()
        val accent = when (mode) {
            Mode.WORKING -> Color.rgb(65, 213, 237)
            Mode.VOICE -> Color.rgb(255, 84, 139)
            Mode.DONE -> Color.rgb(105, 229, 174)
            Mode.STOPPED -> Color.rgb(255, 166, 93)
            Mode.IDLE -> palette.accent
        }
        val glowColor = when (mode) {
            Mode.WORKING -> Color.rgb(49, 194, 242)
            Mode.VOICE -> Color.rgb(240, 66, 144)
            Mode.DONE -> Color.rgb(74, 222, 164)
            Mode.STOPPED -> Color.rgb(245, 139, 75)
            Mode.IDLE -> palette.glow
        }

        // Soft volumetric halo.
        fill.shader = RadialGradient(
            cx, cy, r * 1.72f,
            intArrayOf(withAlpha(glowColor, 0), withAlpha(glowColor, 34 + (pulse * 22).toInt()), withAlpha(glowColor, 0)),
            floatArrayOf(0f, 0.66f, 1f), Shader.TileMode.CLAMP
        )
        canvas.drawCircle(cx, cy, r * 1.72f, fill)
        fill.shader = null

        // Outer glass rim with the same cool-to-violet hue as the PC orb.
        rim.strokeWidth = r * 0.075f
        rim.shader = SweepGradient(
            cx, cy,
            intArrayOf(
                withAlpha(Color.WHITE, 210),
                withAlpha(accent, 245),
                withAlpha(palette.core, 210),
                withAlpha(Color.rgb(60, 75, 145), 170),
                withAlpha(Color.WHITE, 210)
            ),
            null
        )
        canvas.drawCircle(cx, cy, r * 0.985f, rim)
        rim.shader = null

        // Dark translucent body, lit from the upper-left.
        fill.shader = RadialGradient(
            cx - r * 0.28f, cy - r * 0.36f, r * 1.5f,
            intArrayOf(
                Color.rgb(151, 167, 224),
                blend(palette.core, Color.rgb(78, 94, 185), 0.42f),
                blend(palette.deep, Color.rgb(7, 10, 25), 0.58f),
                Color.rgb(5, 8, 21)
            ),
            floatArrayOf(0f, 0.28f, 0.73f, 1f),
            Shader.TileMode.CLAMP
        )
        canvas.drawCircle(cx, cy, r * 0.94f, fill)
        fill.shader = null

        canvas.save()
        orbPath.reset()
        orbPath.addCircle(cx, cy, r * 0.925f, Path.Direction.CW)
        canvas.clipPath(orbPath)

        // Aurora haze pockets moving inside the glass.
        drawHaze(canvas, cx + cos(t * 0.47).toFloat() * r * 0.26f, cy + sin(t * 0.39).toFloat() * r * 0.2f,
            r * 0.72f, accent, 70 + (pulse * 22).toInt())
        drawHaze(canvas, cx - cos(t * 0.31).toFloat() * r * 0.36f, cy - sin(t * 0.52).toFloat() * r * 0.24f,
            r * 0.55f, palette.core, 76)

        // Fine orbital ellipses give the sphere the layered 3D structure of Nocturne.
        for (i in 0..2) {
            canvas.save()
            canvas.rotate((t * (if (i == 1) -11.0 else 8.0) + i * 58.0).toFloat(), cx, cy)
            line.strokeWidth = if (i == 1) 1.2f else 0.8f
            line.color = withAlpha(if (i == 1) accent else Color.WHITE, if (i == 1) 84 else 44)
            bounds.set(cx - r * 0.78f, cy - r * (0.25f + i * 0.1f), cx + r * 0.78f, cy + r * (0.25f + i * 0.1f))
            canvas.drawOval(bounds, line)
            canvas.restore()
        }

        // Flowing aurora filaments, changing their curvature continuously.
        for (i in 0..3) {
            val phase = t * (0.48 + i * 0.09) + i * 1.6
            val path = Path().apply {
                moveTo(cx - r * 1.02f, cy + (sin(phase) * 0.26).toFloat() * r + (i - 1.5f) * r * 0.2f)
                cubicTo(
                    cx - r * 0.34f, cy + (sin(phase + 1.2) * 0.6).toFloat() * r,
                    cx + r * 0.25f, cy + (cos(phase + 0.7) * 0.48).toFloat() * r,
                    cx + r * 1.02f, cy + (sin(phase + 2.0) * 0.26).toFloat() * r + (1.5f - i) * r * 0.18f
                )
            }
            line.strokeWidth = if (i == 1) 2.8f else 1.4f
            line.shader = LinearGradient(
                cx - r, cy, cx + r, cy + r * 0.15f,
                intArrayOf(withAlpha(palette.core, 0), withAlpha(accent, 155), withAlpha(Color.WHITE, if (i == 1) 145 else 65), withAlpha(palette.core, 0)),
                null, Shader.TileMode.CLAMP
            )
            canvas.drawPath(path, line)
            line.shader = null
        }

        // Small animated particles orbit in front of and behind the plasma.
        for (i in 0 until 24) {
            val angle = (i * (2.0 * PI / 24.0) + t * (0.22 + (i % 5) * 0.035)) 
            val depth = sin(angle * 1.7 + i).toFloat()
            val x = cx + cos(angle).toFloat() * r * (0.73f + 0.11f * depth)
            val y = cy + sin(angle).toFloat() * r * (0.50f + 0.16f * depth)
            val radius = 0.75f + (i % 4) * 0.48f + maxOf(depth, 0f) * 0.8f
            val alpha = (55 + (depth + 1f) * 80).toInt().coerceIn(25, 210)
            dot.color = withAlpha(if (i % 4 == 0) accent else Color.WHITE, alpha)
            canvas.drawCircle(x, y, radius, dot)
        }
        canvas.restore()

        // Glass dome reflection and a crisp white key-light glint.
        fill.shader = RadialGradient(
            cx - r * 0.35f, cy - r * 0.48f, r * 0.77f,
            intArrayOf(withAlpha(Color.WHITE, 92), withAlpha(Color.WHITE, 24), withAlpha(Color.WHITE, 0)),
            floatArrayOf(0f, 0.27f, 1f), Shader.TileMode.CLAMP
        )
        canvas.drawCircle(cx, cy, r * 0.91f, fill)
        fill.shader = null

        rim.strokeWidth = 1.35f
        rim.color = withAlpha(Color.WHITE, 135)
        canvas.drawCircle(cx, cy, r * 0.943f, rim)
        rim.color = Color.WHITE
        rim.strokeWidth = 1f
        bounds.set(cx - r * 0.61f, cy - r * 0.71f, cx - r * 0.17f, cy - r * 0.53f)
        canvas.drawArc(bounds, 195f, 76f, false, rim)

        // Keep animation smooth without a permanently running timer.
        postInvalidateOnAnimation()
    }

    private fun drawHaze(canvas: Canvas, x: Float, y: Float, radius: Float, color: Int, alpha: Int) {
        fill.shader = RadialGradient(
            x, y, radius,
            intArrayOf(withAlpha(color, alpha), withAlpha(color, (alpha * 0.35f).toInt()), withAlpha(color, 0)),
            floatArrayOf(0f, 0.46f, 1f), Shader.TileMode.CLAMP
        )
        canvas.drawCircle(x, y, radius, fill)
        fill.shader = null
    }

    private fun activePalette(): Palette {
        val base = skins[skinIndex]
        return when (mode) {
            Mode.WORKING -> base.copy(accent = Color.rgb(65, 213, 237), glow = Color.rgb(49, 194, 242))
            Mode.VOICE -> base.copy(accent = Color.rgb(255, 84, 139), glow = Color.rgb(240, 66, 144))
            Mode.DONE -> base.copy(accent = Color.rgb(105, 229, 174), glow = Color.rgb(74, 222, 164))
            Mode.STOPPED -> base.copy(accent = Color.rgb(255, 166, 93), glow = Color.rgb(245, 139, 75))
            Mode.IDLE -> base
        }
    }

    private fun blend(a: Int, b: Int, ratio: Float): Int {
        val inverse = 1f - ratio
        return Color.rgb(
            (Color.red(a) * inverse + Color.red(b) * ratio).toInt(),
            (Color.green(a) * inverse + Color.green(b) * ratio).toInt(),
            (Color.blue(a) * inverse + Color.blue(b) * ratio).toInt()
        )
    }

    private fun withAlpha(color: Int, alpha: Int): Int =
        (color and 0x00ffffff) or (alpha.coerceIn(0, 255) shl 24)
}
