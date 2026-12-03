"""mw_studio: prompt-to-Houdini 22 build, verify, render and APEX rig tools.

Ported from mw-asset-factory stages 09 (Studio Copilot), 10 (docs catalog + video harness)
and 11 (APEX auto-rig) at dev 1f9292e; that app keeps only its asset library.
Import submodules directly (`from tools.mw_studio.h22_agent_sandbox import run_verified_build`);
nothing is imported eagerly so `hou`-free callers stay headless-safe.
"""
