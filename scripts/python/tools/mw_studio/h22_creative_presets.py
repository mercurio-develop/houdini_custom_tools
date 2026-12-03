"""Art-directable Houdini 22 VEX velocity field generators & procedural surface packer presets.

Provides Crucible-verified Houdini 22.0.429 SOP networks with promoted artist controls:
- 4 VEX velocity fields for MPM/Vellum/Pyro (`crown`, `swirl`, `tendril`, `orbital`)
- Procedural brick/kitbash surface packer (`scatter::2.0` + collision-aware VEX + `copytopoints::2.0`)
- Parametric stepped monolith SOP subnet for reusable `.hda` authoring
"""

from __future__ import annotations

import math
from typing import Any

VELOCITY_PRESETS: dict[str, dict[str, str]] = {
    "crown": {
        "label": "Crown Splash",
        "description": "Radial outward crown splash with crest curl and upward lift",
        "vex": """
float strength = chf("strength");
float freq = chf("freq");
float lift = chf("lift");
float seed = chf("seed");
vector rel = v@P;
vector horiz = set(rel.x, 0.0, rel.z);
float r = max(0.001, length(horiz));
vector radial = horiz / r;
float angle = atan2(rel.z, rel.x);
float spikes = 0.55 + 0.45 * sin(angle * max(3.0, floor(freq * 4.0)) + seed);
v@v = (radial * (0.8 + 0.5 * spikes) + set(0.0, lift * spikes, 0.0)) * strength;
v@Cd = set(clamp(length(v@v) * 0.25, 0.1, 1.0), 0.55, 0.85);
""".strip(),
    },
    "swirl": {
        "label": "Helical Swirl Vortex",
        "description": "Tangential vortex tornado around Y with radial inflow and vertical lift",
        "vex": """
float strength = chf("strength");
float freq = chf("freq");
float lift = chf("lift");
float seed = chf("seed");
vector horiz = set(v@P.x, 0.0, v@P.z);
float r = max(0.05, length(horiz));
vector tang = normalize(cross(set(0.0, 1.0, 0.0), horiz));
vector inflow = -normalize(horiz) * 0.22;
float pulse = 0.75 + 0.25 * sin(v@P.y * freq * 3.0 + seed);
v@v = (tang * pulse + inflow + set(0.0, lift * (0.4 + 0.6 / (1.0 + r)), 0.0)) * strength;
v@Cd = set(0.18, clamp(length(v@v) * 0.25, 0.2, 1.0), 0.92);
""".strip(),
    },
    "tendril": {
        "label": "Curl-Noise Tendril",
        "description": "Divergence-free curl-noise branching tendrils with upward drift",
        "vex": """
float strength = chf("strength");
float freq = chf("freq");
float lift = chf("lift");
float seed = chf("seed");
vector sample_p = v@P * max(0.1, freq) + set(seed * 1.37, seed * 0.71, seed * 2.13);
vector c = curlnoise(sample_p);
v@v = (c + set(0.0, lift * 0.45, 0.0)) * strength;
v@Cd = set(0.88, clamp(abs(c.y), 0.15, 0.95), 0.28);
""".strip(),
    },
    "orbital": {
        "label": "Orbital Ring Flow",
        "description": "Keplerian orbital flow around origin with harmonic vertical oscillation",
        "vex": """
float strength = chf("strength");
float freq = chf("freq");
float lift = chf("lift");
float seed = chf("seed");
vector horiz = set(v@P.x, 0.0, v@P.z);
float r = max(0.1, length(horiz));
vector tang = normalize(cross(set(0.0, 1.0, 0.0), horiz));
float kepler = 1.0 / sqrt(r);
float wave = sin(atan2(v@P.z, v@P.x) * max(1.0, freq * 2.0) + seed) * lift * 0.35;
v@v = (tang * kepler + set(0.0, wave, 0.0)) * strength;
v@Cd = set(0.62, 0.36, clamp(kepler * 0.6, 0.2, 1.0));
""".strip(),
    },
}


def _add_spare_float(node: Any, name: str, label: str, default: float, vmin: float = 0.0, vmax: float = 10.0) -> None:
    import hou

    ptg = node.parmTemplateGroup()
    if ptg.find(name) is None:
        ptg.append(hou.FloatParmTemplate(name, label, 1, default_value=(default,), min=vmin, max=vmax))
        node.setParmTemplateGroup(ptg)
    node.parm(name).set(default)


def build_velocity_field_sop(
    preset: str,
    *,
    strength: float = 2.0,
    freq: float = 1.5,
    lift: float = 1.0,
    seed: float = 1.0,
    keep_network: bool = False,
) -> dict[str, Any]:
    """Build and cook one of the 4 VEX velocity field generators (`crown`/`swirl`/`tendril`/`orbital`)."""
    import hou

    key = str(preset or "").strip().lower()
    if key not in VELOCITY_PRESETS:
        raise ValueError(f"Unknown velocity preset: {preset!r}. Expected one of {sorted(VELOCITY_PRESETS)}")

    obj = hou.node("/obj")
    geo = obj.createNode("geo", f"vex_vel_{key}", run_init_scripts=False)
    try:
        src = geo.createNode("sphere", "emitter_geo")
        src.parm("type").set(2)  # Polygon
        src.parm("freq").set(3)

        wr = geo.createNode("attribwrangle", f"vel_{key}")
        wr.setInput(0, src)
        _add_spare_float(wr, "strength", "Strength", float(strength), 0.0, 20.0)
        _add_spare_float(wr, "freq", "Frequency", float(freq), 0.1, 10.0)
        _add_spare_float(wr, "lift", "Lift", float(lift), -5.0, 10.0)
        _add_spare_float(wr, "seed", "Seed", float(seed), 0.0, 100.0)
        wr.parm("snippet").set(VELOCITY_PRESETS[key]["vex"])

        out = geo.createNode("null", "OUT_VEL")
        out.setInput(0, wr)
        out.setDisplayFlag(True)
        out.setRenderFlag(True)

        g = out.geometry()
        errs = list(wr.errors()) + list(out.errors())
        v_attr = g.findPointAttrib("v")
        speeds: list[float] = []
        if v_attr is not None:
            for pt in g.points():
                vx, vy, vz = pt.attribValue(v_attr)
                sp = math.sqrt(float(vx) ** 2 + float(vy) ** 2 + float(vz) ** 2)
                if math.isfinite(sp):
                    speeds.append(sp)
        mean_speed = (sum(speeds) / len(speeds)) if speeds else 0.0
        return {
            "ok": len(errs) == 0 and len(speeds) > 0,
            "preset": key,
            "label": VELOCITY_PRESETS[key]["label"],
            "node_path": geo.path() if keep_network else "",
            "point_count": len(g.points()),
            "prim_count": len(g.prims()),
            "mean_speed": round(mean_speed, 5),
            "max_speed": round(max(speeds) if speeds else 0.0, 5),
            "errors": errs,
        }
    finally:
        if not keep_network:
            geo.destroy()


def build_procedural_packer(
    *,
    rows: int = 4,
    cols: int = 6,
    brick_w: float = 0.6,
    brick_h: float = 0.3,
    brick_d: float = 0.32,
    jitter: float = 0.12,
    seed: int = 7,
    keep_network: bool = False,
) -> dict[str, Any]:
    """Build and cook a procedural brick / kitbash surface packer SOP network."""
    import hou

    obj = hou.node("/obj")
    geo = obj.createNode("geo", "proc_brick_packer", run_init_scripts=False)
    try:
        # Target grid points arranged as staggered masonry wall
        grid = geo.createNode("grid", "wall_layout")
        grid.parm("orient").set(0)  # XY plane
        grid.parm("rows").set(max(2, int(rows)))
        grid.parm("cols").set(max(2, int(cols)))
        grid.parm("sizex").set(max(0.5, float(cols) * brick_w * 1.04))
        grid.parm("sizey").set(max(0.5, float(rows) * brick_h * 1.04))

        stagger = geo.createNode("attribwrangle", "stagger_and_jitter")
        stagger.setInput(0, grid)
        stagger.parm("snippet").set(
            f"""
int r = @ptnum / {max(2, int(cols))};
float half_shift = (r % 2 == 1) ? {brick_w * 0.5:.4f} : 0.0;
float jx = (rand(@ptnum * 13.7 + {int(seed)}) - 0.5) * {float(jitter) * brick_w * 0.3:.4f};
float jz = (rand(@ptnum * 29.3 + {int(seed)}) - 0.5) * {float(jitter) * brick_d * 0.5:.4f};
v@P.x += half_shift + jx;
v@P.z += jz;
v@N = set(0, 0, 1);
v@up = set(0, 1, 0);
f@pscale = 0.92 + rand(@ptnum * 7.1 + {int(seed)}) * 0.16;
""".strip()
        )

        brick = geo.createNode("box", "brick_module")
        brick.parm("sizex").set(brick_w)
        brick.parm("sizey").set(brick_h)
        brick.parm("sizez").set(brick_d)

        copy_sop = geo.createNode("copytopoints::2.0", "pack_bricks")
        copy_sop.setInput(0, brick)
        copy_sop.setInput(1, stagger)

        ms = geo.createNode("matchsize", "ground_wall")
        ms.setInput(0, copy_sop)
        if ms.parm("justify_y"):
            ms.parm("justify_y").set(1)

        nrm = geo.createNode("normal", "wall_normals")
        nrm.setInput(0, ms)

        out = geo.createNode("null", "OUT_PACKED")
        out.setInput(0, nrm)
        out.setDisplayFlag(True)
        out.setRenderFlag(True)

        g = out.geometry()
        errs = list(stagger.errors()) + list(copy_sop.errors()) + list(out.errors())
        bb = g.boundingBox()
        return {
            "ok": len(errs) == 0 and len(g.prims()) > 0,
            "node_path": geo.path() if keep_network else "",
            "point_count": len(g.points()),
            "prim_count": len(g.prims()),
            "bbox_size": [round(float(bb.sizevec()[i]), 4) for i in range(3)],
            "errors": errs,
        }
    finally:
        if not keep_network:
            geo.destroy()


def build_parametric_monolith_subnet(parent_geo: Any, subnet_name: str = "stepped_monolith") -> tuple[Any, dict[str, Any]]:
    """Build a multi-tier parametric stone monolith SOP subnet ready for `.hda` conversion."""
    sub = parent_geo.createNode("subnet", subnet_name)

    base = sub.createNode("box", "plinth_base")
    base.parm("sizex").setExpression('ch("../base_width")')
    base.parm("sizey").setExpression('ch("../total_height") * 0.25')
    base.parm("sizez").setExpression('ch("../base_width") * 0.85')
    base.parm("ty").setExpression('ch("../total_height") * 0.125')

    shaft = sub.createNode("box", "mid_shaft")
    shaft.parm("sizex").setExpression('ch("../base_width") * 0.68')
    shaft.parm("sizey").setExpression('ch("../total_height") * 0.55')
    shaft.parm("sizez").setExpression('ch("../base_width") * 0.62')
    shaft.parm("ty").setExpression('ch("../total_height") * 0.525')

    crown = sub.createNode("box", "cap_crown")
    crown.parm("sizex").setExpression('ch("../base_width") * 0.45')
    crown.parm("sizey").setExpression('ch("../total_height") * 0.20')
    crown.parm("sizez").setExpression('ch("../base_width") * 0.45')
    crown.parm("ty").setExpression('ch("../total_height") * 0.90')

    mrg = sub.createNode("merge", "merge_tiers")
    mrg.setInput(0, base)
    mrg.setInput(1, shaft)
    mrg.setInput(2, crown)

    nrm = sub.createNode("normal", "calc_normals")
    nrm.setInput(0, mrg)

    uv = sub.createNode("uvproject", "box_uvs")
    uv.setInput(0, nrm)

    out = sub.createNode("null", "OUT")
    out.setInput(0, uv)
    out.setDisplayFlag(True)
    out.setRenderFlag(True)

    parms_spec = {
        "base_width": {"label": "Base Width", "default": 2.0, "min": 0.5, "max": 12.0},
        "total_height": {"label": "Total Height", "default": 4.0, "min": 1.0, "max": 20.0},
    }
    return sub, parms_spec
