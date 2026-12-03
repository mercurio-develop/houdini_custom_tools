"""Single source-of-truth Houdini 22.0.429 MaterialX + UsdPreviewSurface authoring & audit module.

Replaces duplicated ad-hoc MTLX writers across kitbash/*.py and fixes all 6 audited bugs:
  1. Explicit `colorSpace` (`srgb_texture` vs `raw`) on every `ND_image_*` file input.
  2. Physically accurate dielectric defaults (`base=1.0`, `metalness=0.0`, `specular=1.0`, `IOR=1.5`).
  3. Houdini 22.0.429-verified normal chain (`ND_image_vector3` raw -> `ND_normalmap_float` -> normal),
     plus optional AO multiply, emission, opacity, and `ND_displacement_float`.
  4. Shared explicit `ND_geompropvalue_vector2` (`st`/`uv`) wired to every `ND_image_*.inputs:texcoord`.
  5. Multi-material `UsdGeom.Subset` (`familyName="materialBind"`) preservation helper.
  6. Dual `ND_standard_surface_surfaceshader` (default) and `ND_open_pbr_surface_surfaceshader` support.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

ShaderModel = Literal["standard_surface", "open_pbr"]

VALID_MTLX_SURFACE_IDS = frozenset({
    "ND_standard_surface_surfaceshader",
    "ND_open_pbr_surface_surfaceshader",
    "ND_surface_unlit",
})

BROKEN_NORMALMAP_IDS = frozenset({"ND_normalmap", "ND_normalmap_vector3"})
VALID_NORMALMAP_IDS = frozenset({"ND_normalmap_float", "ND_normalmap_vector2"})

COLOR_CHANNELS = frozenset({"basecolor", "albedo", "diffuse", "emission"})
DATA_CHANNELS = frozenset({"roughness", "metallic", "metalness", "normal", "ao", "opacity", "displacement", "height"})


@dataclass(frozen=True)
class PbrMaterialSpec:
    """Normalized PBR material specification for dual UsdPreviewSurface + MaterialX authoring."""

    name: str
    tex_maps: dict[str, str] = field(default_factory=dict)
    fallback_rgb: tuple[float, float, float] = (0.5, 0.5, 0.5)
    roughness_default: float = 0.45
    metalness_default: float = 0.0
    ior: float = 1.5
    uv_primvar: str = "st"
    shader_model: ShaderModel = "standard_surface"
    normal_scale: float = 1.0
    displacement_scale: float = 0.02
    wrap_mode: str = "repeat"


def _set_file_input(shader: Any, asset_path: str, *, color_space: str) -> Any:
    """Create `inputs:file` with explicit OpenUSD colorSpace metadata for MaterialX."""
    from pxr import Sdf

    inp = shader.CreateInput("file", Sdf.ValueTypeNames.Asset)
    inp.Set(Sdf.AssetPath(asset_path))
    inp.GetAttr().SetColorSpace(color_space)
    return inp


def _mtlx_image_shader(
    stage: Any,
    shader_path: str,
    *,
    node_id: str,
    asset_path: str,
    color_space: str,
    out_type: Any,
    uv_output: Any,
) -> Any:
    """Define a MaterialX `ND_image_*` shader with explicit `colorSpace` and connected `texcoord`."""
    from pxr import Sdf, UsdShade

    sh = UsdShade.Shader.Define(stage, shader_path)
    sh.CreateIdAttr(node_id)
    _set_file_input(sh, asset_path, color_space=color_space)
    if uv_output is not None:
        sh.CreateInput("texcoord", Sdf.ValueTypeNames.Float2).ConnectToSource(uv_output)
    return sh.CreateOutput("out", out_type)


def _preview_uv_texture(
    stage: Any,
    shader_path: str,
    *,
    asset_path: str,
    source_color_space: str,
    st_output: Any,
    out_name: str,
    out_type: Any,
    fallback: tuple[float, float, float, float] | None = None,
    wrap_mode: str = "repeat",
    scale_bias_normal: bool = False,
) -> Any:
    """Define a `UsdUVTexture` shader for Hydra Storm / WebGL / Blender compatibility."""
    from pxr import Gf, Sdf, UsdShade

    sh = UsdShade.Shader.Define(stage, shader_path)
    sh.CreateIdAttr("UsdUVTexture")
    sh.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(Sdf.AssetPath(asset_path))
    sh.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set(source_color_space)
    sh.CreateInput("wrapS", Sdf.ValueTypeNames.Token).Set(wrap_mode)
    sh.CreateInput("wrapT", Sdf.ValueTypeNames.Token).Set(wrap_mode)
    if st_output is not None:
        sh.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(st_output)
    if fallback is not None:
        sh.CreateInput("fallback", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(*fallback))
    if scale_bias_normal:
        sh.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(2.0, 2.0, 2.0, 1.0))
        sh.CreateInput("bias", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(-1.0, -1.0, -1.0, 0.0))
    return sh.CreateOutput(out_name, out_type)


def author_pbr_material(stage: Any, mat_path: str, spec: PbrMaterialSpec) -> Any:
    """Author a usdchecker-strict Material with both UsdPreviewSurface and H22 MaterialX branches."""
    from pxr import Gf, Sdf, UsdShade

    tex_maps = {k.lower(): v for k, v in (spec.tex_maps or {}).items() if v}
    mat = UsdShade.Material.Define(stage, mat_path)

    # ── 1. UsdPreviewSurface branch (Hydra Storm / WebGL / Blender) ──────────
    pbr = UsdShade.Shader.Define(stage, f"{mat_path}/PreviewSurface")
    pbr.CreateIdAttr("UsdPreviewSurface")
    pbr.CreateInput("ior", Sdf.ValueTypeNames.Float).Set(float(spec.ior))

    st_out = None
    if tex_maps:
        st_r = UsdShade.Shader.Define(stage, f"{mat_path}/PrimvarST")
        st_r.CreateIdAttr("UsdPrimvarReader_float2")
        st_r.CreateInput("varname", Sdf.ValueTypeNames.String).Set(spec.uv_primvar)
        st_out = st_r.CreateOutput("result", Sdf.ValueTypeNames.Float2)

    if "basecolor" in tex_maps:
        pbr.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).ConnectToSource(
            _preview_uv_texture(
                stage,
                f"{mat_path}/BaseColorTex",
                asset_path=tex_maps["basecolor"],
                source_color_space="sRGB",
                st_output=st_out,
                out_name="rgb",
                out_type=Sdf.ValueTypeNames.Float3,
                fallback=(*spec.fallback_rgb, 1.0),
                wrap_mode=spec.wrap_mode,
            )
        )
    else:
        pbr.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(*spec.fallback_rgb))

    if "roughness" in tex_maps:
        pbr.CreateInput("roughness", Sdf.ValueTypeNames.Float).ConnectToSource(
            _preview_uv_texture(
                stage,
                f"{mat_path}/RoughnessTex",
                asset_path=tex_maps["roughness"],
                source_color_space="raw",
                st_output=st_out,
                out_name="r",
                out_type=Sdf.ValueTypeNames.Float,
                fallback=(spec.roughness_default, spec.roughness_default, spec.roughness_default, 1.0),
                wrap_mode=spec.wrap_mode,
            )
        )
    else:
        pbr.CreateInput("roughness", Sdf.ValueTypeNames.Float).Set(float(spec.roughness_default))

    if "metallic" in tex_maps:
        pbr.CreateInput("metallic", Sdf.ValueTypeNames.Float).ConnectToSource(
            _preview_uv_texture(
                stage,
                f"{mat_path}/MetallicTex",
                asset_path=tex_maps["metallic"],
                source_color_space="raw",
                st_output=st_out,
                out_name="r",
                out_type=Sdf.ValueTypeNames.Float,
                fallback=(spec.metalness_default, spec.metalness_default, spec.metalness_default, 1.0),
                wrap_mode=spec.wrap_mode,
            )
        )
    else:
        pbr.CreateInput("metallic", Sdf.ValueTypeNames.Float).Set(float(spec.metalness_default))

    if "normal" in tex_maps:
        pbr.CreateInput("normal", Sdf.ValueTypeNames.Normal3f).ConnectToSource(
            _preview_uv_texture(
                stage,
                f"{mat_path}/NormalTex",
                asset_path=tex_maps["normal"],
                source_color_space="raw",
                st_output=st_out,
                out_name="rgb",
                out_type=Sdf.ValueTypeNames.Float3,
                wrap_mode=spec.wrap_mode,
                scale_bias_normal=True,
            )
        )

    if "ao" in tex_maps:
        pbr.CreateInput("occlusion", Sdf.ValueTypeNames.Float).ConnectToSource(
            _preview_uv_texture(
                stage,
                f"{mat_path}/AoTex",
                asset_path=tex_maps["ao"],
                source_color_space="raw",
                st_output=st_out,
                out_name="r",
                out_type=Sdf.ValueTypeNames.Float,
                wrap_mode=spec.wrap_mode,
            )
        )

    if "emission" in tex_maps:
        pbr.CreateInput("emissiveColor", Sdf.ValueTypeNames.Color3f).ConnectToSource(
            _preview_uv_texture(
                stage,
                f"{mat_path}/EmissionTex",
                asset_path=tex_maps["emission"],
                source_color_space="sRGB",
                st_output=st_out,
                out_name="rgb",
                out_type=Sdf.ValueTypeNames.Float3,
                wrap_mode=spec.wrap_mode,
            )
        )

    if "opacity" in tex_maps:
        pbr.CreateInput("opacity", Sdf.ValueTypeNames.Float).ConnectToSource(
            _preview_uv_texture(
                stage,
                f"{mat_path}/OpacityTex",
                asset_path=tex_maps["opacity"],
                source_color_space="raw",
                st_output=st_out,
                out_name="r",
                out_type=Sdf.ValueTypeNames.Float,
                wrap_mode=spec.wrap_mode,
            )
        )

    mat.CreateSurfaceOutput().ConnectToSource(pbr.CreateOutput("surface", Sdf.ValueTypeNames.Token))

    # ── 2. MaterialX 1.39.5 branch (Houdini 22.0.429 Karma XPU native) ───────
    is_open_pbr = spec.shader_model == "open_pbr"
    mtlx = UsdShade.Shader.Define(stage, f"{mat_path}/MtlxSurface")
    mtlx.CreateIdAttr(
        "ND_open_pbr_surface_surfaceshader" if is_open_pbr else "ND_standard_surface_surfaceshader"
    )

    # Physically accurate base & specular weights (never omit base=1.0, never default metalness=0.45)
    mtlx.CreateInput("base_weight" if is_open_pbr else "base", Sdf.ValueTypeNames.Float).Set(1.0)
    mtlx.CreateInput("specular_weight" if is_open_pbr else "specular", Sdf.ValueTypeNames.Float).Set(1.0)
    mtlx.CreateInput("specular_ior" if is_open_pbr else "specular_IOR", Sdf.ValueTypeNames.Float).Set(float(spec.ior))

    uv_out = None
    if tex_maps:
        mtlx_uv = UsdShade.Shader.Define(stage, f"{mat_path}/MtlxUV")
        mtlx_uv.CreateIdAttr("ND_geompropvalue_vector2")
        mtlx_uv.CreateInput("geomprop", Sdf.ValueTypeNames.String).Set(spec.uv_primvar)
        uv_out = mtlx_uv.CreateOutput("out", Sdf.ValueTypeNames.Float2)

    # Base color (+ optional AO multiply in linear space)
    if "basecolor" in tex_maps:
        bc_out = _mtlx_image_shader(
            stage,
            f"{mat_path}/MtlxBaseColor",
            node_id="ND_image_color3",
            asset_path=tex_maps["basecolor"],
            color_space="srgb_texture",
            out_type=Sdf.ValueTypeNames.Color3f,
            uv_output=uv_out,
        )
        if "ao" in tex_maps:
            ao_out = _mtlx_image_shader(
                stage,
                f"{mat_path}/MtlxAO",
                node_id="ND_image_color3",
                asset_path=tex_maps["ao"],
                color_space="raw",
                out_type=Sdf.ValueTypeNames.Color3f,
                uv_output=uv_out,
            )
            mul = UsdShade.Shader.Define(stage, f"{mat_path}/MtlxBaseColorAO")
            mul.CreateIdAttr("ND_multiply_color3")
            mul.CreateInput("in1", Sdf.ValueTypeNames.Color3f).ConnectToSource(bc_out)
            mul.CreateInput("in2", Sdf.ValueTypeNames.Color3f).ConnectToSource(ao_out)
            mtlx.CreateInput("base_color", Sdf.ValueTypeNames.Color3f).ConnectToSource(
                mul.CreateOutput("out", Sdf.ValueTypeNames.Color3f)
            )
        else:
            mtlx.CreateInput("base_color", Sdf.ValueTypeNames.Color3f).ConnectToSource(bc_out)
    else:
        mtlx.CreateInput("base_color", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(*spec.fallback_rgb))

    # Roughness (raw)
    if "roughness" in tex_maps:
        r_out = _mtlx_image_shader(
            stage,
            f"{mat_path}/MtlxRoughness",
            node_id="ND_image_float",
            asset_path=tex_maps["roughness"],
            color_space="raw",
            out_type=Sdf.ValueTypeNames.Float,
            uv_output=uv_out,
        )
        mtlx.CreateInput("specular_roughness", Sdf.ValueTypeNames.Float).ConnectToSource(r_out)
    else:
        mtlx.CreateInput("specular_roughness", Sdf.ValueTypeNames.Float).Set(float(spec.roughness_default))

    # Metalness (raw; defaults cleanly to 0.0 for dielectrics)
    metal_in_name = "base_metalness" if is_open_pbr else "metalness"
    if "metallic" in tex_maps:
        m_out = _mtlx_image_shader(
            stage,
            f"{mat_path}/MtlxMetallic",
            node_id="ND_image_float",
            asset_path=tex_maps["metallic"],
            color_space="raw",
            out_type=Sdf.ValueTypeNames.Float,
            uv_output=uv_out,
        )
        mtlx.CreateInput(metal_in_name, Sdf.ValueTypeNames.Float).ConnectToSource(m_out)
    else:
        mtlx.CreateInput(metal_in_name, Sdf.ValueTypeNames.Float).Set(float(spec.metalness_default))

    # Tangent-space Normal map via H22-verified ND_normalmap_float (Sdr-compliant Float3 ports)
    if "normal" in tex_maps:
        n_img_out = _mtlx_image_shader(
            stage,
            f"{mat_path}/MtlxNormalImg",
            node_id="ND_image_vector3",
            asset_path=tex_maps["normal"],
            color_space="raw",
            out_type=Sdf.ValueTypeNames.Float3,
            uv_output=uv_out,
        )
        n_map = UsdShade.Shader.Define(stage, f"{mat_path}/MtlxNormalMap")
        n_map.CreateIdAttr("ND_normalmap_float")
        n_map.CreateInput("in", Sdf.ValueTypeNames.Float3).ConnectToSource(n_img_out)
        n_map.CreateInput("scale", Sdf.ValueTypeNames.Float).Set(float(spec.normal_scale))
        n_map.CreateInput("space", Sdf.ValueTypeNames.String).Set("tangent")
        n_out = n_map.CreateOutput("out", Sdf.ValueTypeNames.Float3)
        mtlx.CreateInput("geometry_normal" if is_open_pbr else "normal", Sdf.ValueTypeNames.Float3).ConnectToSource(
            n_out
        )

    # Emission (sRGB texture)
    if "emission" in tex_maps:
        e_out = _mtlx_image_shader(
            stage,
            f"{mat_path}/MtlxEmission",
            node_id="ND_image_color3",
            asset_path=tex_maps["emission"],
            color_space="srgb_texture",
            out_type=Sdf.ValueTypeNames.Color3f,
            uv_output=uv_out,
        )
        mtlx.CreateInput("emission_luminance" if is_open_pbr else "emission", Sdf.ValueTypeNames.Float).Set(1.0)
        mtlx.CreateInput("emission_color", Sdf.ValueTypeNames.Color3f).ConnectToSource(e_out)

    # Opacity (raw)
    if "opacity" in tex_maps:
        if is_open_pbr:
            op_out = _mtlx_image_shader(
                stage,
                f"{mat_path}/MtlxOpacity",
                node_id="ND_image_float",
                asset_path=tex_maps["opacity"],
                color_space="raw",
                out_type=Sdf.ValueTypeNames.Float,
                uv_output=uv_out,
            )
            mtlx.CreateInput("geometry_opacity", Sdf.ValueTypeNames.Float).ConnectToSource(op_out)
        else:
            op_out = _mtlx_image_shader(
                stage,
                f"{mat_path}/MtlxOpacity",
                node_id="ND_image_color3",
                asset_path=tex_maps["opacity"],
                color_space="raw",
                out_type=Sdf.ValueTypeNames.Color3f,
                uv_output=uv_out,
            )
            mtlx.CreateInput("opacity", Sdf.ValueTypeNames.Color3f).ConnectToSource(op_out)

    mat.CreateSurfaceOutput("mtlx").ConnectToSource(mtlx.CreateOutput("out", Sdf.ValueTypeNames.Token))

    # Optional MaterialX Displacement output
    if "displacement" in tex_maps:
        d_img_out = _mtlx_image_shader(
            stage,
            f"{mat_path}/MtlxDispImg",
            node_id="ND_image_float",
            asset_path=tex_maps["displacement"],
            color_space="raw",
            out_type=Sdf.ValueTypeNames.Float,
            uv_output=uv_out,
        )
        disp = UsdShade.Shader.Define(stage, f"{mat_path}/MtlxDisplacement")
        disp.CreateIdAttr("ND_displacement_float")
        disp.CreateInput("displacement", Sdf.ValueTypeNames.Float).ConnectToSource(d_img_out)
        disp.CreateInput("scale", Sdf.ValueTypeNames.Float).Set(float(spec.displacement_scale))
        mat.CreateDisplacementOutput("mtlx").ConnectToSource(disp.CreateOutput("out", Sdf.ValueTypeNames.Token))

    return mat


def author_solid_material(
    stage: Any,
    mat_path: str,
    *,
    rgb: tuple[float, float, float],
    roughness: float = 0.5,
    metalness: float = 0.0,
    ior: float = 1.5,
    shader_model: ShaderModel = "standard_surface",
) -> Any:
    """Author a clean solid dual UsdPreviewSurface + MaterialX material (studio floors, debug BMS, clay)."""
    name = Path(mat_path).name or "SolidMaterial"
    return author_pbr_material(
        stage,
        mat_path,
        PbrMaterialSpec(
            name=name,
            tex_maps={},
            fallback_rgb=rgb,
            roughness_default=roughness,
            metalness_default=metalness,
            ior=ior,
            shader_model=shader_model,
        ),
    )


def bind_material_subsets(
    mesh_prim: Any,
    face_material_map: dict[str, list[int]],
    material_prims: dict[str, Any],
) -> int:
    """Bind per-face UsdGeom.Subsets (`familyName='materialBind'`) cleanly onto a UsdGeom.Mesh."""
    from pxr import UsdGeom, UsdShade, Vt

    if not face_material_map:
        return 0
    mesh = UsdGeom.Mesh(mesh_prim)
    UsdGeom.Subset.SetFamilyType(mesh, UsdShade.Tokens.materialBind, UsdGeom.Tokens.partition)
    bound = 0
    for mat_key, face_indices in face_material_map.items():
        if not face_indices:
            continue
        mat = material_prims.get(mat_key)
        if mat is None:
            continue
        safe = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in mat_key).strip("_") or f"mat_{bound}"
        if safe[0].isdigit():
            safe = f"m_{safe}"
        subset = UsdGeom.Subset.CreateGeomSubset(
            mesh,
            f"mat_{safe}",
            UsdGeom.Tokens.face,
            Vt.IntArray([int(i) for i in face_indices]),
            UsdShade.Tokens.materialBind,
        )
        UsdShade.MaterialBindingAPI.Apply(subset.GetPrim()).Bind(mat)
        bound += 1
    return bound


_CANONICAL_SHADER_CHANNEL: dict[str, str] = {
    "mtlxbasecolor": "basecolor",
    "basecolortex": "basecolor",
    "diffusetex": "basecolor",
    "mtlxroughness": "roughness",
    "roughnesstex": "roughness",
    "mtlxmetallic": "metallic",
    "metallictex": "metallic",
    "mtlxnormalimg": "normal",
    "normaltex": "normal",
    "mtlxao": "ao",
    "aotex": "ao",
    "mtlxemission": "emission",
    "emissiontex": "emission",
    "mtlxopacity": "opacity",
    "opacitytex": "opacity",
    "mtlxdispimg": "displacement",
}


def _infer_image_channel(shader_name: str, file_path: str) -> str:
    sn = shader_name.lower()
    if sn in _CANONICAL_SHADER_CHANNEL:
        return _CANONICAL_SHADER_CHANNEL[sn]
    fname = Path(file_path).stem.lower() if file_path else ""
    if any(fname.endswith(suf) for suf in ("_basecolor", "_base_color", "_albedo", "_diffuse", "_diff", "_color")):
        return "basecolor"
    blob = f"{sn} {fname}"
    if any(k in blob for k in ("_normal", "_nrm", "_nor", "normal")):
        return "normal"
    if any(k in blob for k in ("_rough", "_rgh", "roughness")):
        return "roughness"
    if any(k in blob for k in ("_metal", "_met", "metallic", "metalness")):
        return "metallic"
    if any(k in blob for k in ("_emit", "emissive", "emission")):
        return "emission"
    if any(k in blob for k in ("_opac", "_alpha", "opacity")):
        return "opacity"
    if any(k in blob for k in ("_disp", "_height", "displacement")):
        return "displacement"
    if any(k in blob for k in ("_ao", "occlusion")):
        return "ao"
    return "basecolor"


def audit_stage_mtlx(stage_or_path: Any) -> dict[str, Any]:
    """Run the 6-point Houdini 22.0.429 MaterialX health audit on an OpenUSD stage or file path."""
    from pxr import Usd, UsdGeom, UsdShade

    if isinstance(stage_or_path, (str, Path)):
        stage = Usd.Stage.Open(str(stage_or_path))
        source_path = str(stage_or_path)
    else:
        stage = stage_or_path
        source_path = str(stage.GetRootLayer().realPath or "")

    materials: list[Any] = []
    surface_shaders: list[str] = []
    mesh_count = 0
    geom_subset_count = 0

    cs_issues: list[str] = []
    dielectric_issues: list[str] = []
    normal_issues: list[str] = []
    uv_issues: list[str] = []
    shader_id_issues: list[str] = []
    subset_issues: list[str] = []

    image_nodes_checked = 0

    for prim in stage.Traverse():
        if prim.IsA(UsdGeom.Mesh):
            mesh_count += 1
        elif prim.IsA(UsdGeom.Subset):
            sub = UsdGeom.Subset(prim)
            if sub.GetFamilyNameAttr().Get() == UsdShade.Tokens.materialBind:
                geom_subset_count += 1
        elif prim.IsA(UsdShade.Material):
            materials.append(prim)

    for mat_prim in materials:
        mat = UsdShade.Material(mat_prim)
        m_path = str(mat_prim.GetPath())
        mtlx_out = mat.GetSurfaceOutput("mtlx")
        if not mtlx_out or not mtlx_out.HasConnectedSource():
            shader_id_issues.append(f"{m_path}: missing outputs:mtlx:surface connection")
            continue

        src_api, _, _ = mtlx_out.GetConnectedSource()
        surf_prim = src_api.GetPrim()
        surf_sh = UsdShade.Shader(surf_prim)
        surf_id = str(surf_sh.GetIdAttr().Get() or "")
        surface_shaders.append(surf_id)
        if surf_id not in VALID_MTLX_SURFACE_IDS:
            shader_id_issues.append(f"{m_path}: unrecognized MTLX surface id '{surf_id}'")

        # Check 2: dielectric defaults (base=1.0, never hardcoded unmapped metalness 0.45 / 0.15)
        if surf_id == "ND_standard_surface_surfaceshader":
            base_in = surf_sh.GetInput("base")
            base_val = base_in.Get() if base_in and not base_in.HasConnectedSource() else None
            if base_in is None or (base_val is not None and float(base_val) < 0.99):
                dielectric_issues.append(f"{m_path}: standard_surface missing base=1.0 (got {base_val})")
            m_in = surf_sh.GetInput("metalness")
            if m_in and not m_in.HasConnectedSource():
                mv = m_in.Get()
                if mv is not None and 0.05 < float(mv) < 0.95:
                    dielectric_issues.append(f"{m_path}: suspicious unmapped metalness={mv:.2f} (legacy dielectric bug)")
        elif surf_id == "ND_open_pbr_surface_surfaceshader":
            bw_in = surf_sh.GetInput("base_weight")
            bw_val = bw_in.Get() if bw_in and not bw_in.HasConnectedSource() else None
            if bw_in is None or (bw_val is not None and float(bw_val) < 0.99):
                dielectric_issues.append(f"{m_path}: open_pbr missing base_weight=1.0 (got {bw_val})")
            m_in = surf_sh.GetInput("base_metalness")
            if m_in and not m_in.HasConnectedSource():
                mv = m_in.Get()
                if mv is not None and 0.05 < float(mv) < 0.95:
                    dielectric_issues.append(f"{m_path}: suspicious unmapped base_metalness={mv:.2f}")

        # Inspect child shaders inside this Material scope
        has_preview_normal = False
        has_mtlx_normal = False
        for child in mat_prim.GetChildren():
            if not child.IsA(UsdShade.Shader):
                continue
            csh = UsdShade.Shader(child)
            cid = str(csh.GetIdAttr().Get() or "")
            cname = child.GetName()
            if cid == "UsdPreviewSurface":
                pn = csh.GetInput("normal")
                if pn and pn.HasConnectedSource():
                    has_preview_normal = True
            elif cid in BROKEN_NORMALMAP_IDS:
                normal_issues.append(f"{child.GetPath()}: invalid H22 node id '{cid}' (must be ND_normalmap_float)")
            elif cid in VALID_NORMALMAP_IDS:
                has_mtlx_normal = True
            elif cid.startswith("ND_image_"):
                image_nodes_checked += 1
                f_in = csh.GetInput("file")
                f_path = str(f_in.Get().path if (f_in and f_in.Get()) else "")
                cs = str(f_in.GetAttr().GetColorSpace() or "") if f_in else ""
                chan = _infer_image_channel(cname, f_path)
                if not cs:
                    cs_issues.append(f"{child.GetPath()}: empty colorSpace on {chan} texture")
                elif chan in COLOR_CHANNELS and "srgb" not in cs.lower():
                    cs_issues.append(f"{child.GetPath()}: expected srgb_texture on {chan}, got '{cs}'")
                elif chan in DATA_CHANNELS and cs.lower() not in ("raw", "none", "lin_rec709"):
                    cs_issues.append(f"{child.GetPath()}: expected raw on {chan}, got '{cs}'")
                tc = csh.GetInput("texcoord")
                if not tc or not tc.HasConnectedSource():
                    uv_issues.append(f"{child.GetPath()}: missing connected texcoord (ND_geompropvalue_vector2)")

        if has_preview_normal and not has_mtlx_normal:
            normal_issues.append(f"{m_path}: PreviewSurface has normal map but MTLX branch omits ND_normalmap_float")

    # Check 5: multi-material GeomSubset collapse detection
    # If >1 material exists on a single-mesh asset without variant sets and 0 GeomSubsets, flag collapse.
    has_material_variant = any(
        p.GetVariantSets().HasVariantSet("material") or p.GetVariantSets().HasVariantSet("look")
        for p in stage.Traverse()
    )
    if len(materials) > 1 and mesh_count == 1 and geom_subset_count == 0 and not has_material_variant:
        subset_issues.append(
            f"Single mesh with {len(materials)} materials but 0 materialBind UsdGeom.Subsets (multi-material collapse)"
        )

    if not materials:
        shader_id_issues.append("Stage contains 0 UsdShade.Material prims")

    checks = {
        "colorspace": {
            "label": "ND_image colorSpace",
            "ok": len(cs_issues) == 0,
            "issues": cs_issues,
            "summary": f"{image_nodes_checked} image nodes verified" if not cs_issues else cs_issues[0],
        },
        "dielectric_defaults": {
            "label": "Base & Metalness fallback",
            "ok": len(dielectric_issues) == 0,
            "issues": dielectric_issues,
            "summary": "base=1.0, metalness=0.0 dielectric-safe" if not dielectric_issues else dielectric_issues[0],
        },
        "normal_chain": {
            "label": "H22 Normal Map Chain",
            "ok": len(normal_issues) == 0,
            "issues": normal_issues,
            "summary": "ND_normalmap_float valid" if not normal_issues else normal_issues[0],
        },
        "uv_primvar": {
            "label": "Explicit UV Primvar",
            "ok": len(uv_issues) == 0,
            "issues": uv_issues,
            "summary": "ND_geompropvalue_vector2 wired" if not uv_issues else uv_issues[0],
        },
        "geom_subsets": {
            "label": "Multi-Material GeomSubsets",
            "ok": len(subset_issues) == 0,
            "issues": subset_issues,
            "summary": f"{geom_subset_count} subset(s) / {len(materials)} mat(s)" if not subset_issues else subset_issues[0],
        },
        "shader_ids": {
            "label": "H22 Surface Shader IDs",
            "ok": len(shader_id_issues) == 0,
            "issues": shader_id_issues,
            "summary": ", ".join(sorted(set(surface_shaders))) if not shader_id_issues else shader_id_issues[0],
        },
    }

    checks_passed = sum(1 for c in checks.values() if c["ok"])
    return {
        "ok": checks_passed == len(checks),
        "path": source_path,
        "material_count": len(materials),
        "mesh_count": mesh_count,
        "geom_subset_count": geom_subset_count,
        "image_nodes_checked": image_nodes_checked,
        "surface_shaders": sorted(set(surface_shaders)),
        "checks_passed": checks_passed,
        "checks_total": len(checks),
        "checks": checks,
    }
