"""Karma/husk preview render, usdchecker and USD extents helpers for mw_studio.

Subset of mw-asset-factory `kitbash/mtlx_repair.py` @ dev 1f9292e (the library repair CLI stays there).
"""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

from tools.mw_studio.mtlx_author import author_solid_material

HUSK_BIN = "/opt/hfs22.0/bin/husk"


USDCHECKER_BIN = "/opt/hfs22.0/bin/usdchecker"


def _run_usdchecker(usd_path: Path) -> tuple[bool, str]:
    p = subprocess.run(
        [USDCHECKER_BIN, "--strict", str(usd_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    out = (p.stdout + "\n" + p.stderr).strip()
    return (p.returncode == 0 and "Success!" in p.stdout), out


def _compute_extents_m(usd_path: Path) -> list[float]:
    from pxr import Usd, UsdGeom

    st = Usd.Stage.Open(str(usd_path))
    cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    root = st.GetDefaultPrim() or st.GetPseudoRoot()
    rng = cache.ComputeWorldBound(root).ComputeAlignedRange()
    if rng.IsEmpty():
        return [1.0, 1.0, 1.0]
    sz = rng.GetSize()
    return [max(0.05, float(sz[0])), max(0.05, float(sz[1])), max(0.05, float(sz[2]))]


def _render_single_karma(usd_path: Path, ext_m: list[float], out_png: Path, *, res: int = 320, spp: int = 8) -> tuple[bool, str]:
    from pxr import Gf, Usd, UsdGeom, UsdLux, UsdShade, Vt

    wrap = out_png.parent / f"_karma_wrap_{out_png.stem}.usda"
    if wrap.exists():
        wrap.unlink()

    st = Usd.Stage.CreateNew(str(wrap))
    UsdGeom.SetStageUpAxis(st, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(st, 1.0)
    st.SetTimeCodesPerSecond(24.0)
    w = UsdGeom.Xform.Define(st, "/World")
    st.SetDefaultPrim(w.GetPrim())

    ax = UsdGeom.Xform.Define(st, "/World/Asset")
    ax.GetPrim().GetReferences().AddReference(str(usd_path.resolve()))

    rad = max(0.5 * math.sqrt(ext_m[0] ** 2 + ext_m[1] ** 2 + ext_m[2] ** 2), 0.2)
    cy = ext_m[1] * 0.5
    dist = rad * 2.55

    g = UsdGeom.Mesh.Define(st, "/World/Ground")
    gs = rad * 8.0
    g.CreatePointsAttr(
        Vt.Vec3fArray([
            Gf.Vec3f(-gs, -0.005, -gs),
            Gf.Vec3f(gs, -0.005, -gs),
            Gf.Vec3f(gs, -0.005, gs),
            Gf.Vec3f(-gs, -0.005, gs),
        ])
    )
    g.CreateFaceVertexCountsAttr(Vt.IntArray([4]))
    g.CreateFaceVertexIndicesAttr(Vt.IntArray([0, 1, 2, 3]))
    gm = author_solid_material(st, "/World/GMat", rgb=(0.18, 0.18, 0.18), roughness=0.82, metalness=0.0)
    UsdShade.MaterialBindingAPI.Apply(g.GetPrim()).Bind(gm)

    dome = UsdLux.DomeLight.Define(st, "/lights/dome")
    dome.CreateIntensityAttr(1.3)
    dome.CreateColorAttr(Gf.Vec3f(0.88, 0.92, 1.0))
    sun = UsdLux.DistantLight.Define(st, "/lights/key")
    sun.CreateIntensityAttr(3.5)
    sun.CreateColorAttr(Gf.Vec3f(1.0, 0.92, 0.82))
    sun.AddRotateXYZOp().Set(Gf.Vec3f(-32.0, 42.0, 0.0))

    cam = UsdGeom.Camera.Define(st, "/cameras/studio")
    cam.CreateFocalLengthAttr(50.0)
    cam.CreateHorizontalApertureAttr(36.0)
    cam.CreateVerticalApertureAttr(36.0)
    cam.CreateClippingRangeAttr(Gf.Vec2f(max(0.01, dist * 0.01), max(500.0, dist * 20.0)))
    eye = Gf.Vec3d(dist * 0.72, cy + dist * 0.45, dist * 0.72)
    vm = Gf.Matrix4d().SetLookAt(eye, Gf.Vec3d(0.0, cy, 0.0), Gf.Vec3d(0.0, 1.0, 0.0))
    cam.AddTransformOp().Set(vm.GetInverse())
    st.GetRootLayer().Save()

    renderer_used = ""
    ok = False
    for r in ("BRAY_HdKarmaXPU", "BRAY_HdKarma"):
        proc = subprocess.run(
            [
                HUSK_BIN,
                "--renderer",
                r,
                "--camera",
                "/cameras/studio",
                "--res",
                str(res),
                str(res),
                "--pixel-samples",
                str(spp),
                "--output",
                str(out_png),
                str(wrap),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if proc.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 1500:
            ok = True
            renderer_used = r
            break
    wrap.unlink(missing_ok=True)
    return ok, renderer_used
