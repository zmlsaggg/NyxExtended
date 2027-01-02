//! GPU rendering: Direct3D 11 (nyx-next liquid-glass orb + Heimdall refracted glass pills),
//! Direct2D/DirectWrite for ultra-crisp wrapped text & icons, presented through DirectComposition
//! with premultiplied per-pixel alpha.

use windows::core::{s, Interface, Result, BOOL, HSTRING, PCSTR};
use windows::Win32::Foundation::*;
use windows::Win32::Graphics::Direct2D::Common::*;
use windows::Win32::Graphics::Direct2D::*;
use windows::Win32::Graphics::Direct3D::Fxc::*;
use windows::Win32::Graphics::Direct3D::*;
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::DirectComposition::*;
use windows::Win32::Graphics::DirectWrite::*;
use windows::Win32::Graphics::Dxgi::Common::*;
use windows::Win32::Graphics::Dxgi::*;
use windows::Win32::Graphics::Gdi::*;
use windows_numerics::{Matrix3x2, Vector2};

const SHADER: &str = include_str!("hud.hlsl");

#[derive(Clone, Copy, Debug, Default)]
pub struct Color {
    pub r: f32,
    pub g: f32,
    pub b: f32,
    pub a: f32,
}

impl Color {
    pub const fn rgba(r: f32, g: f32, b: f32, a: f32) -> Color {
        Color { r, g, b, a }
    }
    fn d2d(self) -> D2D1_COLOR_F {
        D2D1_COLOR_F { r: self.r, g: self.g, b: self.b, a: self.a }
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub struct Rect {
    pub x: f32,
    pub y: f32,
    pub w: f32,
    pub h: f32,
}

impl Rect {
    pub const fn new(x: f32, y: f32, w: f32, h: f32) -> Rect {
        Rect { x, y, w, h }
    }
    fn d2d(self) -> D2D_RECT_F {
        D2D_RECT_F { left: self.x, top: self.y, right: self.x + self.w, bottom: self.y + self.h }
    }
    pub fn contains(&self, x: f32, y: f32) -> bool {
        x >= self.x && y >= self.y && x < self.x + self.w && y < self.y + self.h
    }
}

/// Constant buffer layout; must match `Params` in `hud.hlsl`.
#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct HudParams {
    pub size: [f32; 2],
    pub scale: f32,
    pub time: f32,
    pub orb: [f32; 4],
    pub pill: [f32; 4],
    pub cap: [f32; 4],
    pub accent_a: [f32; 4],
    pub accent_b: [f32; 4],
    pub back_info: [f32; 4],
    pub form: [f32; 4],
    pub aux: [f32; 4],          // x: working (shimmer + particles on the bar), y: card glow
}

pub struct Fonts {
    pub input: IDWriteTextFormat,
    pub status: IDWriteTextFormat,
    pub caption: IDWriteTextFormat,
    pub icon: IDWriteTextFormat,
    pub headline: IDWriteTextFormat,   // answer card headline
    pub small: IDWriteTextFormat,      // pills, section labels
    pub center: IDWriteTextFormat,     // centred status ("Clicking…")
}

pub struct Gfx {
    device: ID3D11Device,
    ctx: ID3D11DeviceContext,
    swap: IDXGISwapChain1,
    _dcomp: IDCompositionDevice,
    _target: IDCompositionTarget,
    _visual: IDCompositionVisual,
    pub dc: ID2D1DeviceContext,
    pub dwrite: IDWriteFactory,
    pub fonts: Fonts,
    brush: ID2D1SolidColorBrush,
    target: Option<(ID2D1Bitmap1, ID3D11RenderTargetView)>,
    vs: ID3D11VertexShader,
    ps: ID3D11PixelShader,
    cb: ID3D11Buffer,
    sampler: ID3D11SamplerState,
    backdrop: Option<ID3D11ShaderResourceView>,
    blank: ID3D11ShaderResourceView,
    pub size: (u32, u32),
    pub back_size: (u32, u32),
}

fn compile(entry: PCSTR, target: PCSTR) -> Result<ID3DBlob> {
    let mut code = None;
    let mut errors = None;
    // Panel material is selected at runtime through HudParams.uAux.w.
    let src = SHADER.to_string();
    let r = unsafe {
        D3DCompile(
            src.as_ptr() as *const _,
            src.len(),
            s!("hud.hlsl"),
            None,
            None,
            entry,
            target,
            D3DCOMPILE_OPTIMIZATION_LEVEL3,
            0,
            &mut code,
            Some(&mut errors),
        )
    };
    if let Err(e) = r {
        if let Some(err) = errors {
            let msg = unsafe {
                std::slice::from_raw_parts(err.GetBufferPointer() as *const u8, err.GetBufferSize())
            };
            eprintln!("shader compile error: {}", String::from_utf8_lossy(msg));
        }
        return Err(e);
    }
    Ok(code.unwrap())
}

fn blob_bytes(b: &ID3DBlob) -> &[u8] {
    unsafe { std::slice::from_raw_parts(b.GetBufferPointer() as *const u8, b.GetBufferSize()) }
}

// Nocturne's UI face (assets/instrument.ttf, Instrument Sans), embedded and loaded privately.
const NOCTURNE_FONT: &[u8] = include_bytes!("../assets/instrument.ttf");
// 12-19: Geist (OFL, assets/GEIST-LICENSE.txt) is the bar's type, as in the launch film.
// NYX_BAR_FONT=instrument: the old Instrument Sans.
const GEIST_FONT: &[u8] = include_bytes!("../assets/geist.ttf");

fn use_geist() -> bool {
    std::env::var("NYX_BAR_FONT").map(|v| v != "instrument").unwrap_or(true)
}

fn nocturne_collection(dw: &IDWriteFactory) -> Result<IDWriteFontCollection> {
    unsafe {
        let f5: IDWriteFactory5 = dw.cast()?;
        let loader = f5.CreateInMemoryFontFileLoader()?;
        f5.RegisterFontFileLoader(&loader)?;
        let file = loader.CreateInMemoryFontFileReference(
            &f5,
            if use_geist() { GEIST_FONT.as_ptr() } else { NOCTURNE_FONT.as_ptr() } as *const _,
            if use_geist() { GEIST_FONT.len() } else { NOCTURNE_FONT.len() } as u32,
            None,
        )?;
        let builder: IDWriteFontSetBuilder1 = f5.CreateFontSetBuilder()?.cast()?;
        builder.AddFontFile(&file)?;
        let set = builder.CreateFontSet()?;
        let coll = f5.CreateFontCollectionFromFontSet(&set)?;
        Ok(coll.cast()?)
    }
}

fn nocturne_format(dw: &IDWriteFactory, coll: &IDWriteFontCollection, weight: DWRITE_FONT_WEIGHT, size: f32, wrap: bool) -> Result<IDWriteTextFormat> {
    let fmt = unsafe {
        dw.CreateTextFormat(
            &HSTRING::from(if use_geist() { "Geist" } else { "Instrument Sans" }),
            coll,
            weight,
            DWRITE_FONT_STYLE_NORMAL,
            DWRITE_FONT_STRETCH_NORMAL,
            size,
            &HSTRING::from("en-us"),
        )?
    };
    unsafe {
        fmt.SetWordWrapping(if wrap { DWRITE_WORD_WRAPPING_WRAP } else { DWRITE_WORD_WRAPPING_NO_WRAP })?;
        fmt.SetParagraphAlignment(if wrap { DWRITE_PARAGRAPH_ALIGNMENT_NEAR } else { DWRITE_PARAGRAPH_ALIGNMENT_CENTER })?;
    }
    Ok(fmt)
}

fn text_format(
    dw: &IDWriteFactory,
    families: &[&str],
    weight: DWRITE_FONT_WEIGHT,
    size: f32,
    wrap: bool,
) -> Result<IDWriteTextFormat> {
    let mut collection = None;
    unsafe { dw.GetSystemFontCollection(&mut collection, false)? };
    let collection = collection.unwrap();
    let mut family = families[families.len() - 1];
    for f in families {
        let mut idx = 0;
        let mut exists = BOOL(0);
        unsafe { collection.FindFamilyName(&HSTRING::from(*f), &mut idx, &mut exists)? };
        if exists.as_bool() {
            family = f;
            break;
        }
    }
    let fmt = unsafe {
        dw.CreateTextFormat(
            &HSTRING::from(family),
            None,
            weight,
            DWRITE_FONT_STYLE_NORMAL,
            DWRITE_FONT_STRETCH_NORMAL,
            size,
            &HSTRING::from("en-us"),
        )?
    };
    unsafe {
        fmt.SetWordWrapping(if wrap { DWRITE_WORD_WRAPPING_WRAP } else { DWRITE_WORD_WRAPPING_NO_WRAP })?;
        fmt.SetParagraphAlignment(if wrap { DWRITE_PARAGRAPH_ALIGNMENT_NEAR } else { DWRITE_PARAGRAPH_ALIGNMENT_CENTER })?;
    }
    Ok(fmt)
}

impl Gfx {
    pub fn new(hwnd: HWND, w: u32, h: u32) -> Result<Gfx> {
        unsafe {
            let mut device = None;
            let mut ctx = None;
            let levels = [D3D_FEATURE_LEVEL_11_0, D3D_FEATURE_LEVEL_10_1, D3D_FEATURE_LEVEL_10_0];
            let mut r = Err(windows::core::Error::empty());
            for driver in [D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_WARP] {
                r = D3D11CreateDevice(
                    None,
                    driver,
                    HMODULE::default(),
                    D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                    Some(&levels),
                    D3D11_SDK_VERSION,
                    Some(&mut device),
                    None,
                    Some(&mut ctx),
                );
                if r.is_ok() {
                    break;
                }
            }
            r?;
            let device: ID3D11Device = device.unwrap();
            let ctx: ID3D11DeviceContext = ctx.unwrap();
            let dxgi: IDXGIDevice = device.cast()?;
            let factory: IDXGIFactory2 = dxgi.GetAdapter()?.GetParent()?;

            let desc = DXGI_SWAP_CHAIN_DESC1 {
                Width: w.max(1),
                Height: h.max(1),
                Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                BufferUsage: DXGI_USAGE_RENDER_TARGET_OUTPUT,
                BufferCount: 2,
                Scaling: DXGI_SCALING_STRETCH,
                SwapEffect: DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL,
                AlphaMode: DXGI_ALPHA_MODE_PREMULTIPLIED,
                Flags: 0,
                ..Default::default()
            };
            let swap = factory.CreateSwapChainForComposition(&device, &desc, None)?;
            let dcomp: IDCompositionDevice = DCompositionCreateDevice(&dxgi)?;
            let target = dcomp.CreateTargetForHwnd(hwnd, true)?;
            let visual = dcomp.CreateVisual()?;
            visual.SetContent(&swap)?;
            target.SetRoot(&visual)?;
            dcomp.Commit()?;

            let d2d: ID2D1Factory1 = D2D1CreateFactory(D2D1_FACTORY_TYPE_SINGLE_THREADED, None)?;
            let d2d_device = d2d.CreateDevice(&dxgi)?;
            let dc = d2d_device.CreateDeviceContext(D2D1_DEVICE_CONTEXT_OPTIONS_NONE)?;
            dc.SetTextAntialiasMode(D2D1_TEXT_ANTIALIAS_MODE_GRAYSCALE);
            let brush = dc.CreateSolidColorBrush(&Color::rgba(1.0, 1.0, 1.0, 1.0).d2d(), None)?;

            let dwrite: IDWriteFactory = DWriteCreateFactory(DWRITE_FACTORY_TYPE_SHARED)?;
            let display = ["Segoe UI Variable Display", "Segoe UI"];
            let text = ["Segoe UI Variable Text", "Segoe UI"];
            let icons = ["Segoe Fluent Icons", "Segoe MDL2 Assets"];
            // Crisper text on the glass: symmetric natural rendering with a little extra contrast.
            if let Ok(rp) = dwrite.CreateCustomRenderingParams(1.8, 0.75, 0.0, DWRITE_PIXEL_GEOMETRY_FLAT, DWRITE_RENDERING_MODE_NATURAL_SYMMETRIC) {
                dc.SetTextRenderingParams(&rp);
            }
            let noc = nocturne_collection(&dwrite).ok();
            let pick = |w: DWRITE_FONT_WEIGHT, size: f32, wrap: bool, fallback: &[&str]| -> Result<IDWriteTextFormat> {
                match &noc {
                    Some(c) => nocturne_format(&dwrite, c, w, size, wrap),
                    None => text_format(&dwrite, fallback, w, size, wrap),
                }
            };
            let fonts = Fonts {
                input: pick(DWRITE_FONT_WEIGHT_NORMAL, 16.5, true, &text)?,
                status: pick(DWRITE_FONT_WEIGHT_NORMAL, 15.0, false, &display)?,
                caption: pick(DWRITE_FONT_WEIGHT_NORMAL, 15.0, true, &text)?,
                icon: text_format(&dwrite, &icons, DWRITE_FONT_WEIGHT_NORMAL, 15.0, false)?,
                headline: pick(DWRITE_FONT_WEIGHT_NORMAL, 17.5, true, &text)?,
                small: pick(DWRITE_FONT_WEIGHT_NORMAL, 12.5, false, &display)?,
                center: pick(DWRITE_FONT_WEIGHT_NORMAL, 15.5, false, &display)?,
            };
            fonts.icon.SetTextAlignment(DWRITE_TEXT_ALIGNMENT_CENTER)?;
            fonts.center.SetTextAlignment(DWRITE_TEXT_ALIGNMENT_CENTER)?;
            fonts.small.SetTextAlignment(DWRITE_TEXT_ALIGNMENT_CENTER)?;

            let vsb = compile(s!("vs"), s!("vs_4_0"))?;
            let psb = compile(s!("ps"), s!("ps_4_0"))?;
            let mut vs = None;
            device.CreateVertexShader(blob_bytes(&vsb), None, Some(&mut vs))?;
            let mut ps = None;
            device.CreatePixelShader(blob_bytes(&psb), None, Some(&mut ps))?;

            let cbd = D3D11_BUFFER_DESC {
                ByteWidth: std::mem::size_of::<HudParams>().next_multiple_of(16) as u32,
                Usage: D3D11_USAGE_DYNAMIC,
                BindFlags: D3D11_BIND_CONSTANT_BUFFER.0 as u32,
                CPUAccessFlags: D3D11_CPU_ACCESS_WRITE.0 as u32,
                ..Default::default()
            };
            let mut cb = None;
            device.CreateBuffer(&cbd, None, Some(&mut cb))?;

            let sd = D3D11_SAMPLER_DESC {
                Filter: D3D11_FILTER_MIN_MAG_MIP_LINEAR,
                AddressU: D3D11_TEXTURE_ADDRESS_CLAMP,
                AddressV: D3D11_TEXTURE_ADDRESS_CLAMP,
                AddressW: D3D11_TEXTURE_ADDRESS_CLAMP,
                MaxLOD: f32::MAX,
                ..Default::default()
            };
            let mut sampler = None;
            device.CreateSamplerState(&sd, Some(&mut sampler))?;
            let blank = Self::make_texture(&device, &ctx, &[0, 0, 0, 255], 1, 1)?;

            Ok(Gfx {
                device,
                ctx,
                swap,
                _dcomp: dcomp,
                _target: target,
                _visual: visual,
                dc,
                dwrite,
                fonts,
                brush,
                target: None,
                vs: vs.unwrap(),
                ps: ps.unwrap(),
                cb: cb.unwrap(),
                sampler: sampler.unwrap(),
                backdrop: None,
                blank,
                size: (w.max(1), h.max(1)),
                back_size: (1, 1),
            })
        }
    }

    fn make_texture(
        device: &ID3D11Device,
        ctx: &ID3D11DeviceContext,
        bgra: &[u8],
        w: u32,
        h: u32,
    ) -> Result<ID3D11ShaderResourceView> {
        unsafe {
            let desc = D3D11_TEXTURE2D_DESC {
                Width: w,
                Height: h,
                MipLevels: 0,
                ArraySize: 1,
                Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                Usage: D3D11_USAGE_DEFAULT,
                BindFlags: (D3D11_BIND_SHADER_RESOURCE.0 | D3D11_BIND_RENDER_TARGET.0) as u32,
                CPUAccessFlags: 0,
                MiscFlags: D3D11_RESOURCE_MISC_GENERATE_MIPS.0 as u32,
            };
            let mut tex = None;
            device.CreateTexture2D(&desc, None, Some(&mut tex))?;
            let tex = tex.unwrap();
            ctx.UpdateSubresource(&tex, 0, None, bgra.as_ptr() as *const _, w * 4, 0);
            let mut srv = None;
            device.CreateShaderResourceView(&tex, None, Some(&mut srv))?;
            let srv = srv.unwrap();
            ctx.GenerateMips(&srv);
            Ok(srv)
        }
    }

    /// Capture the live desktop pixels behind `(x, y, w, h)` for real liquid-glass refraction.
    pub fn capture_backdrop(&mut self, x: i32, y: i32, w: u32, h: u32) {
        if w == 0 || h == 0 {
            return;
        }
        unsafe {
            let screen_dc = GetDC(None);
            if screen_dc.is_invalid() {
                return;
            }
            let mem_dc = CreateCompatibleDC(Some(screen_dc));
            if mem_dc.is_invalid() {
                let _ = ReleaseDC(None, screen_dc);
                return;
            }
            let bmi = BITMAPINFO {
                bmiHeader: BITMAPINFOHEADER {
                    biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                    biWidth: w as i32,
                    biHeight: -(h as i32), // top-down
                    biPlanes: 1,
                    biBitCount: 32,
                    biCompression: BI_RGB.0,
                    ..Default::default()
                },
                ..Default::default()
            };
            let mut bits: *mut std::ffi::c_void = std::ptr::null_mut();
            let dib = CreateDIBSection(Some(mem_dc), &bmi, DIB_RGB_COLORS, &mut bits, None, 0);
            if let Ok(dib) = dib {
                if !dib.is_invalid() && !bits.is_null() {
                    let old = SelectObject(mem_dc, HGDIOBJ(dib.0));
                    if BitBlt(mem_dc, 0, 0, w as i32, h as i32, Some(screen_dc), x, y, SRCCOPY | CAPTUREBLT).is_ok() {
                        let slice = std::slice::from_raw_parts(bits as *const u8, (w * h * 4) as usize);
                        if let Ok(srv) = Self::make_texture(&self.device, &self.ctx, slice, w, h) {
                            self.backdrop = Some(srv);
                            self.back_size = (w, h);
                        }
                    }
                    SelectObject(mem_dc, old);
                    let _ = DeleteObject(HGDIOBJ(dib.0));
                }
            }
            let _ = DeleteDC(mem_dc);
            let _ = ReleaseDC(None, screen_dc);
        }
    }

    pub fn has_backdrop(&self) -> bool {
        self.backdrop.is_some()
    }

    fn ensure_target(&mut self) -> Result<()> {
        if self.target.is_some() {
            return Ok(());
        }
        unsafe {
            let tex: ID3D11Texture2D = self.swap.GetBuffer(0)?;
            let mut rtv = None;
            self.device.CreateRenderTargetView(&tex, None, Some(&mut rtv))?;
            let surface: IDXGISurface = tex.cast()?;
            let props = D2D1_BITMAP_PROPERTIES1 {
                pixelFormat: D2D1_PIXEL_FORMAT {
                    format: DXGI_FORMAT_B8G8R8A8_UNORM,
                    alphaMode: D2D1_ALPHA_MODE_PREMULTIPLIED,
                },
                dpiX: 96.0,
                dpiY: 96.0,
                bitmapOptions: D2D1_BITMAP_OPTIONS_TARGET | D2D1_BITMAP_OPTIONS_CANNOT_DRAW,
                colorContext: std::mem::ManuallyDrop::new(None),
            };
            let bmp = self.dc.CreateBitmapFromDxgiSurface(&surface, Some(&props))?;
            self.target = Some((bmp, rtv.unwrap()));
        }
        Ok(())
    }

    pub fn resize(&mut self, w: u32, h: u32) -> Result<()> {
        let w = w.max(1);
        let h = h.max(1);
        if self.size == (w, h) {
            return Ok(());
        }
        unsafe {
            // Release every reference to the old back buffer before ResizeBuffers.
            let _ = self.dc.SetTarget(None);
            self.target = None;
            self.ctx.Flush();
            self.swap.ResizeBuffers(0, w, h, DXGI_FORMAT_UNKNOWN, DXGI_SWAP_CHAIN_FLAG(0))?;
        }
        self.size = (w, h);
        self.ensure_target()
    }

    pub fn layout_text(
        &self,
        text: &str,
        fmt: &IDWriteTextFormat,
        max_w: f32,
        max_h: f32,
    ) -> Result<(IDWriteTextLayout, f32, f32)> {
        let wide: Vec<u16> = text.encode_utf16().collect();
        unsafe {
            let layout = self.dwrite.CreateTextLayout(&wide, fmt, max_w.max(1.0), max_h.max(1.0))?;
            let mut m = DWRITE_TEXT_METRICS::default();
            layout.GetMetrics(&mut m)?;
            Ok((layout, m.widthIncludingTrailingWhitespace, m.height))
        }
    }

    pub fn frame(&mut self, mut params: HudParams, dpi: f32, content: impl FnOnce(&Gfx)) -> Result<()> {
        self.ensure_target()?;
        let (bmp, rtv) = self.target.clone().unwrap();
        unsafe {
            params.size = [self.size.0 as f32, self.size.1 as f32];
            params.back_info[0] = self.back_size.0 as f32;
            params.back_info[1] = self.back_size.1 as f32;
            params.back_info[2] = if self.backdrop.is_some() { 1.0 } else { 0.0 };

            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.ctx.Map(&self.cb, 0, D3D11_MAP_WRITE_DISCARD, 0, Some(&mut mapped))?;
            std::ptr::copy_nonoverlapping(&params, mapped.pData as *mut HudParams, 1);
            self.ctx.Unmap(&self.cb, 0);

            self.ctx.OMSetRenderTargets(Some(&[Some(rtv.clone())]), None);
            // Fully transparent clear: the swap chain is DXGI_ALPHA_MODE_PREMULTIPLIED
            // presented through DirectComposition, so alpha 0 everywhere the shader and
            // D2D drew nothing — no rectangular backing behind the orb or the panel.
            self.ctx.ClearRenderTargetView(&rtv, &[0.0, 0.0, 0.0, 0.0]);
            let vp = D3D11_VIEWPORT {
                TopLeftX: 0.0,
                TopLeftY: 0.0,
                Width: self.size.0 as f32,
                Height: self.size.1 as f32,
                MinDepth: 0.0,
                MaxDepth: 1.0,
            };
            self.ctx.RSSetViewports(Some(&[vp]));
            self.ctx.IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
            self.ctx.IASetInputLayout(None);
            self.ctx.VSSetShader(&self.vs, None);
            self.ctx.PSSetShader(&self.ps, None);
            self.ctx.PSSetConstantBuffers(0, Some(&[Some(self.cb.clone())]));
            let srv = self.backdrop.clone().unwrap_or_else(|| self.blank.clone());
            self.ctx.PSSetShaderResources(0, Some(&[Some(srv)]));
            self.ctx.PSSetSamplers(0, Some(&[Some(self.sampler.clone())]));
            self.ctx.Draw(3, 0);
            self.ctx.OMSetRenderTargets(None, None);

            self.dc.SetTarget(&bmp);
            self.dc.SetDpi(dpi, dpi);
            self.dc.BeginDraw();
            self.dc.SetTransform(&Matrix3x2::identity());
            content(self);
            let r = self.dc.EndDraw(None, None);
            self.dc.SetTarget(None);
            r?;
            self.swap.Present(1, DXGI_PRESENT(0)).ok()?;
        }
        Ok(())
    }

    pub fn fill_round(&self, r: Rect, radius: f32, c: Color) {
        unsafe {
            self.brush.SetColor(&c.d2d());
            let rr = D2D1_ROUNDED_RECT { rect: r.d2d(), radiusX: radius, radiusY: radius };
            self.dc.FillRoundedRectangle(&rr, &self.brush);
        }
    }

    pub fn stroke_round(&self, r: Rect, radius: f32, width: f32, c: Color) {
        unsafe {
            self.brush.SetColor(&c.d2d());
            let rr = D2D1_ROUNDED_RECT { rect: r.d2d(), radiusX: radius, radiusY: radius };
            self.dc.DrawRoundedRectangle(&rr, &self.brush, width, None);
        }
    }

    pub fn fill_ellipse(&self, cx: f32, cy: f32, rx: f32, ry: f32, c: Color) {
        unsafe {
            self.brush.SetColor(&c.d2d());
            let el = D2D1_ELLIPSE { point: Vector2 { X: cx, Y: cy }, radiusX: rx, radiusY: ry };
            self.dc.FillEllipse(&el, &self.brush);
        }
    }

    pub fn stroke_ellipse(&self, cx: f32, cy: f32, rx: f32, ry: f32, width: f32, c: Color) {
        unsafe {
            self.brush.SetColor(&c.d2d());
            let el = D2D1_ELLIPSE { point: Vector2 { X: cx, Y: cy }, radiusX: rx, radiusY: ry };
            self.dc.DrawEllipse(&el, &self.brush, width, None);
        }
    }

    pub fn draw_line(&self, p0: Vector2, p1: Vector2, width: f32, c: Color) {
        unsafe {
            self.brush.SetColor(&c.d2d());
            self.dc.DrawLine(p0, p1, &self.brush, width, None);
        }
    }

    pub fn draw_text(&self, text: &str, fmt: &IDWriteTextFormat, r: Rect, c: Color) {
        let wide: Vec<u16> = text.encode_utf16().collect();
        unsafe {
            self.brush.SetColor(&c.d2d());
            self.dc.DrawText(&wide, fmt, &r.d2d(), &self.brush, D2D1_DRAW_TEXT_OPTIONS_CLIP, DWRITE_MEASURING_MODE_NATURAL);
        }
    }

    pub fn draw_layout_clipped(&self, layout: &IDWriteTextLayout, x: f32, y: f32, c: Color, clip: Rect) {
        unsafe {
            self.dc.PushAxisAlignedClip(&clip.d2d(), D2D1_ANTIALIAS_MODE_PER_PRIMITIVE);
            self.brush.SetColor(&c.d2d());
            self.dc.DrawTextLayout(Vector2 { X: x, Y: y }, layout, &self.brush, D2D1_DRAW_TEXT_OPTIONS_CLIP);
            self.dc.PopAxisAlignedClip();
        }
    }

    pub fn draw_layout(&self, layout: &IDWriteTextLayout, x: f32, y: f32, c: Color) {
        unsafe {
            self.brush.SetColor(&c.d2d());
            self.dc.DrawTextLayout(Vector2 { X: x, Y: y }, layout, &self.brush, D2D1_DRAW_TEXT_OPTIONS_CLIP);
        }
    }
}
