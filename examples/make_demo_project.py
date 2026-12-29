# -*- coding: utf-8 -*-
"""Generate a small synthetic demo project for JJJieWQD-Cltrl.

The output is intentionally tiny and contains NO real experimental or paper
data. It is used by the example projects file, README screenshots and smoke
tests so that every chart family can be previewed without Abaqus installed.

Usage:
    python examples/make_demo_project.py
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "demo_project"
HEIGHT_MM = 6.1
AREA_MM2 = 100.0
MASS_G = 0.732  # 100 mm^2 * 6.1 mm * 1.2e-3 g/mm^3

JOBS = [
    # job, speed mm/s, peak stress MPa, peak strain %, plateau ratio, auxetic level
    ("DEMO_FAST_3MPS", 3000.0, 11.4, 4.6, 0.72, 0.42),
    ("DEMO_MID_0P3MPS", 300.0, 10.3, 5.0, 0.69, 0.48),
    ("DEMO_SLOW_0P03MPS", 30.0, 9.8, 5.2, 0.66, 0.49),
]
STRAINS = [i * 0.5 for i in range(71)]  # 0 .. 35% in 0.5% steps (also enables CFE >= 30%)
MAX_STRAIN = 35.0


def stress_curve(strain_pct: float, peak: float, eps_p: float, ratio: float) -> float:
    if strain_pct <= eps_p:
        import math
        return peak * math.sin((math.pi / 2.0) * (strain_pct / eps_p))
    base = peak * ratio
    dens_start = 8.0
    if strain_pct > dens_start:
        base += 0.55 * peak * ((strain_pct - dens_start) / (MAX_STRAIN - dens_start)) ** 2
    return base


def write_inp(job: str, duration_s: float) -> None:
    text = f"""*Heading
** Synthetic demo input for JJJieWQD-Cltrl UI preview only.
** Not a solver-ready mesh - do not submit to Abaqus.
*Part, name=SPECIMEN
*Node
1, 0.0, 0.0, 0.0
2, 10.0, 0.0, 10.0
3, 10.0, 6.1, 10.0
4, 0.0, 6.1, 0.0
*Element, type=C3D4
1, 1, 2, 3, 4
*End Part
*Assembly, name=Assembly
*Instance, name=SPECIMEN-1, part=SPECIMEN
*End Instance
*End Assembly
*Dynamic, Explicit
, {duration_s:.7g}
*Boundary
SPECIMEN-1.2, 2, 2, -2.135
"""
    (ROOT / f"{job}.inp").write_text(text, encoding="utf-8")


def write_sta(job: str, duration_s: float, ke_series: list[float], ie_series: list[float]) -> None:
    lines = ["Abaqus/Explicit 2025 - synthetic demo status file", ""]
    n = len(ke_series)
    for idx in range(1, n + 1):
        frac = idx / (n - 1)
        step_t = duration_s * frac
        wall = f"00:00:{idx:02d}"
        dt = max(duration_s / 400.0, 1e-7)
        lines.append(
            f"{idx:8d}  {step_t:11.4E}  {step_t:11.4E}   {wall}  {dt:10.3E}"
            f"  {2451 + idx:6d}  {ke_series[idx - 1]:11.4E}  {ie_series[idx - 1]:11.4E}"
        )
    lines.append("")
    lines.append("THE ANALYSIS HAS COMPLETED SUCCESSFULLY")
    (ROOT / f"{job}.sta").write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_job(job: str, speed: float, peak: float, eps_p: float, ratio: float, aux: float) -> dict:
    duration = HEIGHT_MM * (MAX_STRAIN / 100.0) / speed  # full stroke / speed (mm/s) -> s
    rows = []
    ea = 0.0
    prev_force = 0.0
    prev_disp = 0.0
    max_stress = 0.0
    ke_ie_after_3 = 0.0
    for e in STRAINS:
        disp = HEIGHT_MM * e / 100.0
        s = stress_curve(e, peak, eps_p, ratio)
        max_stress = max(max_stress, s)
        force_avg = s * AREA_MM2
        # tiny top/bottom imbalance so the load-balance chart has data
        imbalance = 1.0 + 0.004 * (0.5 - e / (2.0 * MAX_STRAIN))
        load_top = force_avg * imbalance
        load_bot = force_avg / imbalance
        ea += 0.5 * (force_avg + prev_force) * (disp - prev_disp) * 0.001  # N*mm -> J
        ke_ratio = min(0.03, 0.0008 + 0.0007 * e) if e >= 3.0 else max(0.0004, 0.0008 * e)
        if e >= 3.0:
            ke_ie_after_3 = max(ke_ie_after_3, ke_ratio * 100.0)
        allie = max(ea * 0.93, 1e-6)
        allke = allie * ke_ratio
        allpd = allie * 0.66
        allse = allie * 0.24
        allvd = allie * 0.06
        allae = allie * 0.02
        allwk = ea * 1.02
        time_s = duration * e / MAX_STRAIN
        rows.append({
            "time_s": f"{time_s:.7g}", "shortening_mm": f"{disp:.6g}",
            "nominal_strain_pct": f"{e:.4g}",
            "load_top_n": f"{load_top:.5g}", "load_bot_n": f"{load_bot:.5g}",
            "load_avg_n": f"{force_avg:.5g}",
            "v2_top_mm_s": f"{-speed:.5g}",
            "ALLIE": f"{allie:.6g}", "ALLKE": f"{allke:.6g}", "ALLPD": f"{allpd:.6g}",
            "ALLSE": f"{allse:.6g}", "ALLAE": f"{allae:.6g}", "ALLVD": f"{allvd:.6g}",
            "ALLWK": f"{allwk:.6g}",
        })
        prev_force, prev_disp = force_avg, disp

    fields = list(rows[0].keys())
    with (ROOT / f"{job}_curve.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    edir = ROOT / "extracted" / job
    edir.mkdir(parents=True, exist_ok=True)
    summary = {
        "job": job,
        "nominal_height_mm": HEIGHT_MM,
        "nominal_area_mm2": AREA_MM2,
        "mass_g": MASS_G,
        "density_t_mm3": 1.2e-9,
        "loading_speed_mm_s": speed,
        "note": "Synthetic demo data for UI preview; not experimental or paper data.",
    }
    (edir / f"{job}_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    frames = []
    for e in [i * 1.0 for i in range(36)]:
        nuyx_mag = min(aux + 0.004 * max(0.0, e - 10.0), 0.58)
        nu_yx = -(0.14 + (nuyx_mag - 0.14) * min(e, 10.0) / 10.0)
        nu_yz = -(0.04 + 0.007 * min(e, 10.0) + 0.001 * max(0.0, e - 10.0))
        frames.append({
            "time_s": round(duration * e / MAX_STRAIN, 8),
            "axial_strain": round(-e / 100.0, 6),
            "nu_yx": round(nu_yx, 5), "nu_yz": round(nu_yz, 5),
            "eps_x": round(-nu_yx * e / 100.0, 6),
            "eps_z": round(-nu_yz * e / 100.0, 6),
            "width_x_change_mm": round(-nu_yx * (e / 100.0) * 20.0, 5),
            "width_z_change_mm": round(-nu_yz * (e / 100.0) * 12.0, 5),
        })
    (edir / f"{job}_lateral_frames.json").write_text(
        json.dumps({"frames": frames}, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    layer_rows = []
    for e in [i * 5.0 for i in range(8)]:
        for layer in range(1, 5):
            wobble = 1.0 + 0.12 * ((layer - 2.5) / 1.5) * (0.4 + e / MAX_STRAIN)
            ey = -(e / 100.0) * wobble
            nuyx_mag = min(aux + 0.004 * max(0.0, e - 10.0), 0.58)
            nuyx = -(0.14 + (nuyx_mag - 0.14) * min(e, 10.0) / 10.0) * (0.92 + 0.04 * layer)
            nuyz = -(0.04 + 0.007 * min(e, 10.0) + 0.001 * max(0.0, e - 10.0)) * (0.92 + 0.03 * layer)
            layer_rows.append({
                "global_strain_pct": f"{e:.3f}", "layer_from_bottom": layer,
                "ey": f"{ey:.6f}", "ex": f"{-nuyx * e / 100.0 * -1:.6f}",
                "ez": f"{-nuyz * e / 100.0 * -1:.6f}",
                "nu_yx_inc": f"{nuyx:.5f}", "nu_yz_inc": f"{nuyz:.5f}",
                "time_s": f"{duration * e / MAX_STRAIN:.6g}",
            })
    with (edir / f"{job}_layers.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(layer_rows[0].keys()))
        w.writeheader(); w.writerows(layer_rows)

    peeq_rows = []
    for e in STRAINS:
        peeq = 0.001 + 0.0065 * e
        peeq_rows.append({
            "strain_pct": f"{e:.3f}", "time_s": f"{duration * e / MAX_STRAIN:.6g}",
            "peeq_max": f"{peeq:.6f}", "warn_peak": f"{peeq * 1.18:.6f}",
            "other_peak": f"{peeq * 0.61:.6f}",
        })
    with (edir / f"{job}_peeq.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(peeq_rows[0].keys()))
        w.writeheader(); w.writerows(peeq_rows)

    write_inp(job, duration)
    # STA energy columns use the same rough internal-energy evolution
    ke_sta = [max(ea * (0.002 + 0.0004 * idx) * 0.93, 1e-6) for idx in range(len(STRAINS))]
    ie_sta = [max(ea * 0.93 * idx / (len(STRAINS) - 1), 1e-6) for idx in range(len(STRAINS))]
    write_sta(job, duration, ke_sta, ie_sta)

    nuyx_final = -(0.14 + (min(aux + 0.004 * 25.0, 0.58) - 0.14))
    return {
        "job": job, "peak_stress_MPa": round(max_stress, 4),
        "peak_force_N": round(max_stress * AREA_MM2, 3),
        "final_ea_J": round(ea, 5), "SEA_J_per_g": round(ea / MASS_G, 5),
        "max_ke_ie_after_3pct": round(ke_ie_after_3 / 100.0, 5),
        "nu_yx_final": round(nuyx_final, 4),
        "nu_yz_final": round(-(0.04 + 0.07 + 0.025), 4),
    }


def main() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    metrics = []
    for spec in JOBS:
        metrics.append(build_job(*spec))
    fields = ["job", "peak_stress_MPa", "peak_force_N", "final_ea_J", "SEA_J_per_g",
              "max_ke_ie_after_3pct", "nu_yx_final", "nu_yz_final", "mass_g",
              "height_mm", "area_mm2", "note"]
    with (ROOT / "METRICS_DEMO.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for m in metrics:
            m.update({"mass_g": MASS_G, "height_mm": HEIGHT_MM, "area_mm2": AREA_MM2,
                      "note": "synthetic demo data"})
            w.writerow(m)
    (ROOT / "README.md").write_text(
        "# Demo Project (Synthetic)\n\n"
        "This folder contains **synthetic** Abaqus-like files generated by\n"
        "`examples/make_demo_project.py`. They exist only so JJJieWQD-Cltrl can be\n"
        "previewed without Abaqus and are **not** solver-ready input decks or real\n"
        "experimental/paper results.\n\n"
        "Three demo jobs (`DEMO_FAST_3MPS`, `DEMO_MID_0P3MPS`, `DEMO_SLOW_0P03MPS`)\n"
        "run to 35% nominal strain (synthetic) so all 18 per-job chart families\n"
        "and 13 project-level comparison charts can be previewed.\n",
        encoding="utf-8",
    )
    print(f"demo project written: {ROOT}")


if __name__ == "__main__":
    main()