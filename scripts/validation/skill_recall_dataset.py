"""Build an operator-declared skill-recall.v1 dataset bound to a local store's skill IDs.

Strictly read-only against the target SQLite database; never creates a missing
database, modifies records, grants trust, or certifies dataset truth.
Generation and evaluation must run under the same feature-flag configuration
(in particular, --include-general requires SKILL_AUTHORING_ENABLED,
SKILL_VALIDATION_ENABLED, and SKILL_GENERAL_ADMISSION_ENABLED to be true).
"""
import argparse
from contextlib import closing
import copy
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile

from app.skill_general_library import enabled as general_enabled, query_fingerprint
from app.skill_local_catalog import INTERFACE, PLANE, SCOPES, specification
from app.skill_store import normalize_parameters, skill_fingerprint

_EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "docs" / "skills-next" / "examples"
_GENERAL_CASES = (
    ("B01", "manual-skill.json"),
    ("B02", "b02-manual-skill.json"),
    ("B03", "b03-manual-skill.json"),
)
_UNIT_ALIAS_SCOPES = (
    "managed-local-periodic-water-axial.v1",
    "managed-local-periodic-air-axial.v1",
)


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:48]


def _with_unit_aliases(params: dict) -> dict:
    aliased = copy.deepcopy(params)
    dx = aliased.pop("dx_m")
    if isinstance(dx, list):
        aliased["dx_mm"] = [round(float(v) * 1000.0, 9) for v in dx]
    else:
        aliased["dx_mm"] = round(float(dx) * 1000.0, 9)
    aliased["grid_size"] = aliased.pop("grid_shape")
    if normalize_parameters(aliased) != params:
        raise ValueError("unit_alias_normalization_mismatch")
    return aliased


def _find_active_q4(db: sqlite3.Connection, scenario_type: str, fingerprint: str) -> str | None:
    row = db.execute(
        """SELECT skill_id FROM simulation_skills
           WHERE scenario_type=? AND fingerprint=? AND status='active'
             AND quality_level='Q4' AND archived=0
           LIMIT 1""",
        (scenario_type, fingerprint),
    ).fetchone()
    return str(row[0]) if row is not None else None


def _lookup_active_q4(db: sqlite3.Connection, scenario_type: str, fingerprint: str, label: str) -> str:
    skill_id = _find_active_q4(db, scenario_type, fingerprint)
    if skill_id is None:
        raise ValueError(f"missing_expected_skill:{label}")
    return skill_id


def _assert_no_negative_collision(db: sqlite3.Connection, queries: list[dict]) -> None:
    for query in queries:
        if query["relevant_skill_ids"]:
            continue
        params = query["parameters"]
        if params.get("normalizer_version") == "normalizer_v2":
            fp = query_fingerprint(query["scenario_type"], params)
        else:
            fp = skill_fingerprint(query["scenario_type"], normalize_parameters(params))
        if _find_active_q4(db, query["scenario_type"], fp) is not None:
            raise ValueError(f"negative_query_matches_existing_skill:{query['id']}")


def _fixed_negatives() -> list[dict]:
    plane_spec = specification(PLANE)
    plane_p = plane_spec["parameters"]
    iface_spec = specification(INTERFACE)
    iface_p = iface_spec["parameters"]
    water_axial = specification("managed-local-periodic-water-axial.v1")["parameters"]
    air_oblique = specification("managed-local-periodic-air-oblique.v1")["parameters"]
    tissue_harm = specification("managed-local-periodic-soft_tissue-harmonic.v1")["parameters"]

    def clone(base: dict, **overrides) -> dict:
        out = copy.deepcopy(base)
        out.update(overrides)
        return out

    shifted_k = copy.deepcopy(tissue_harm["modal_wavenumber_rad_per_m"])
    shifted_k[0] = [round(v * 1.5, 9) for v in shifted_k[0]]

    dx = plane_p["dx_m"]
    dx_double = [round(v * 2.0, 9) for v in dx] if isinstance(dx, list) else round(dx * 2.0, 9)
    grid_double = [plane_p["grid_shape"][0] * 2, plane_p["grid_shape"][1]]

    return [
        {
            "id": "neg_01_plane_sound_speed_5x",
            "scenario_type": plane_spec["scene"],
            "parameters": clone(plane_p, sound_speed_m_s=plane_p["sound_speed_m_s"] * 5.0),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_02_plane_density_2x",
            "scenario_type": plane_spec["scene"],
            "parameters": clone(plane_p, density_kg_m3=plane_p["density_kg_m3"] * 2.0),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_03_plane_grid_changed",
            "scenario_type": plane_spec["scene"],
            "parameters": clone(plane_p, grid_shape=grid_double),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_04_plane_dx_changed",
            "scenario_type": plane_spec["scene"],
            "parameters": clone(plane_p, dx_m=dx_double),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_05_plane_tend_changed",
            "scenario_type": plane_spec["scene"],
            "parameters": clone(plane_p, t_end_s=plane_p["t_end_s"] * 2.0),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_06_plane_wrong_scenario",
            "scenario_type": "point_source_2d",
            "parameters": clone(plane_p),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_07_interface_secondary_speed",
            "scenario_type": iface_spec["scene"],
            "parameters": clone(iface_p, secondary_sound_speed_m_s=iface_p["secondary_sound_speed_m_s"] + 500.0),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_08_interface_position_shifted",
            "scenario_type": iface_spec["scene"],
            "parameters": clone(iface_p, interface_position_m=round(iface_p["interface_position_m"] + 0.005, 9)),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_09_interface_wrong_scenario",
            "scenario_type": "heterogeneous_2d",
            "parameters": clone(iface_p),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_10_periodic_water_boundary_pml",
            "scenario_type": "initial_pressure_2d",
            "parameters": clone(water_axial, boundary_condition="absorbing_pml"),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_11_periodic_air_speed_shifted",
            "scenario_type": "initial_pressure_2d",
            "parameters": clone(air_oblique, sound_speed_m_s=400.0),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_12_periodic_tissue_wavenumber_shifted",
            "scenario_type": "initial_pressure_2d",
            "parameters": clone(tissue_harm, modal_wavenumber_rad_per_m=shifted_k),
            "relevant_skill_ids": [],
        },
        {
            "id": "neg_13_unregistered_point_source",
            "scenario_type": "point_source_2d",
            "parameters": {
                "dimensions": 2,
                "solver_mode": "time_domain",
                "medium_type": "homogeneous_water",
                "sound_speed_m_s": 1500.0,
                "density_kg_m3": 1000.0,
                "frequency_hz": 500000.0,
                "dx_m": [0.0005, 0.0005],
                "grid_shape": [128, 128],
                "pml_size": 16,
                "t_end_s": 1.5e-5,
                "boundary_condition": "absorbing_pml",
            },
            "relevant_skill_ids": [],
        },
    ]


def build_dataset(database: str | Path, *, include_general: bool = False) -> dict:
    if include_general and not general_enabled():
        raise ValueError(
            "general_admission_flags_required:"
            "SKILL_AUTHORING_ENABLED,SKILL_VALIDATION_ENABLED,SKILL_GENERAL_ADMISSION_ENABLED"
        )
    db_path = Path(database)
    if not db_path.is_file():
        raise ValueError("existing_skill_database_required")

    queries: list[dict] = []
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")

        for idx, scope in enumerate(SCOPES, start=1):
            spec = specification(scope)
            fp = skill_fingerprint(spec["scene"], spec["parameters"])
            skill_id = _lookup_active_q4(db, spec["scene"], fp, scope)
            if scope in _UNIT_ALIAS_SCOPES:
                params = _with_unit_aliases(spec["parameters"])
            else:
                params = copy.deepcopy(spec["parameters"])
            queries.append(
                {
                    "id": f"pos_{idx:02d}_{_slug(scope)}",
                    "scenario_type": spec["scene"],
                    "parameters": params,
                    "relevant_skill_ids": [skill_id],
                }
            )

        queries.extend(_fixed_negatives())

        if include_general:
            b02_spec = None
            for case_id, filename in _GENERAL_CASES:
                spec = json.loads((_EXAMPLES_DIR / filename).read_text(encoding="utf-8"))
                if case_id == "B02":
                    b02_spec = spec
                envelope = {
                    "normalizer_version": "normalizer_v2",
                    "parameters": copy.deepcopy(spec["parameters"]),
                    "result_spec": copy.deepcopy(spec["result_spec"]),
                }
                fp = query_fingerprint(spec["scenario_type"], envelope)
                skill_id = _lookup_active_q4(db, spec["scenario_type"], fp, case_id)
                queries.append(
                    {
                        "id": f"pos_general_{case_id.lower()}",
                        "scenario_type": spec["scenario_type"],
                        "parameters": envelope,
                        "relevant_skill_ids": [skill_id],
                    }
                )
            b02_neg_params = copy.deepcopy(b02_spec["parameters"])
            b02_neg_params["material_regions"][0]["sound_speed_m_s"] = 2600
            queries.append(
                {
                    "id": "neg_14_general_b02_inclusion_speed_shifted",
                    "scenario_type": b02_spec["scenario_type"],
                    "parameters": {
                        "normalizer_version": "normalizer_v2",
                        "parameters": b02_neg_params,
                        "result_spec": copy.deepcopy(b02_spec["result_spec"]),
                    },
                    "relevant_skill_ids": [],
                }
            )

        _assert_no_negative_collision(db, queries)

    return {
        "version": "skill-recall.v1",
        "annotation_status": "operator_declared",
        "queries": queries,
    }


def _protected_db_paths(database: Path) -> list[Path]:
    resolved = database.resolve()
    candidates = [database, resolved]
    for base in (database, resolved):
        for suffix in ("-wal", "-shm", "-journal"):
            candidates.append(Path(str(base) + suffix))
    return candidates


def _check_output_target(output: Path, database: Path) -> None:
    protected = _protected_db_paths(database)
    protected_resolved = {p.resolve() for p in protected}
    candidates = [output, *output.parents]
    resolved_candidates = [output.resolve(), *output.resolve().parents]
    if any(c in protected_resolved for c in resolved_candidates):
        raise ValueError("output_cannot_overwrite_database")
    for candidate in candidates:
        if os.path.exists(candidate):
            for p in protected:
                if os.path.exists(p) and os.path.samefile(candidate, p):
                    raise ValueError("output_cannot_overwrite_database")
    if os.path.lexists(output):
        mode = os.lstat(output).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError("output_regular_file_required")


def _write_output_safely(output: Path, database: Path, payload: bytes) -> None:
    _check_output_target(output, database)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".skill-recall-", suffix=".tmp", dir=str(output.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        _check_output_target(output, database)
        os.replace(tmp_name, output)
    except BaseException:
        if os.path.lexists(tmp_name):
            os.unlink(tmp_name)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--include-general", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.output is not None:
            _check_output_target(args.output, args.database)
        dataset = build_dataset(args.database, include_general=args.include_general)
        encoded = json.dumps(dataset, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        if args.output is not None:
            _write_output_safely(args.output, args.database, encoded.encode("utf-8"))
        else:
            sys.stdout.write(encoded)
        return 0
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
        sys.stderr.write(json.dumps({"error": str(exc)}, ensure_ascii=False) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
