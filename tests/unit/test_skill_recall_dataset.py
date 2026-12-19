"""Unit tests for the portable skill-recall.v1 dataset builder."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3

import pytest

from app import config, skill_retrieval
from app.skill_general_library import VALIDATOR as GENERAL_VALIDATOR
from app.skill_local_catalog import SCOPES, specification
from app.skill_spec import prepare_skill_spec
from app.skill_store import SkillStore, _canonical_json, normalize_parameters
from scripts.validation.skill_recall_dataset import _UNIT_ALIAS_SCOPES, _slug, build_dataset, main
from scripts.validation.skill_recall_evaluation import evaluate, read_dataset


def _seed_fixed_store(path: Path) -> tuple[SkillStore, dict[str, str]]:
    store = SkillStore(path)
    store.migrate()
    scope_to_id: dict[str, str] = {}
    for scope in SCOPES:
        spec = specification(scope)
        params = spec["parameters"]
        param_sha = hashlib.sha256(_canonical_json(params).encode("utf-8")).hexdigest()
        sid = store.create_candidate(
            scenario_type=spec["scene"],
            state_text=spec["state_text"],
            normalized_params=params,
            code_template="print('fixture')\n",
            preconditions={"dimensions": 2, "parameters_sha256": param_sha},
            postconditions={"verdict": "normal", "fixed_analytic_pass": True},
            physics_evidence={"scope": scope},
            source_run_id="seed-" + scope,
            validator_version=scope,
            quality_level="Q2",
        )
        with store._db_existing_write() as db:
            db.execute(
                "UPDATE simulation_skills SET status='active', quality_level='Q4' WHERE skill_id=?",
                (sid,),
            )
        scope_to_id[scope] = sid
    return store, scope_to_id


def _seed_general_examples(store: SkillStore) -> dict[str, str]:
    store.migrate_skill_authoring()
    examples = Path(__file__).resolve().parents[2] / "docs" / "skills-next" / "examples"
    case_to_id: dict[str, str] = {}
    for case, filename in (
        ("B01", "manual-skill.json"),
        ("B02", "b02-manual-skill.json"),
        ("B03", "b03-manual-skill.json"),
    ):
        spec = json.loads((examples / filename).read_text(encoding="utf-8"))
        spec_for_store = dict(spec, code_template="print('general-fixture')\n")
        prepared = prepare_skill_spec(_canonical_json(spec_for_store))
        norm = prepared["normalized_parameters"]
        preconds = {
            "dimensions": 2,
            "parameters_sha256": hashlib.sha256(_canonical_json(norm).encode("utf-8")).hexdigest(),
        }
        with store._db_existing_write() as db:
            db.execute("BEGIN IMMEDIATE")
            sid = store.create_candidate(
                scenario_type=prepared["spec"]["scenario_type"],
                state_text=prepared["spec"]["name"],
                normalized_params=prepared["spec"]["parameters"],
                code_template=prepared["spec"]["code_template"],
                preconditions=preconds,
                postconditions={"verdict": "normal", "validation_scope": "exact_magnitude_reference"},
                physics_evidence={"spec": prepared["spec"], "normalizer_version": "normalizer_v2"},
                source_run_id="seed-" + case,
                validator_version=GENERAL_VALIDATOR,
                quality_level="Q2",
                _prepared_spec=prepared["spec"],
                _existing_connection=db,
            )
            db.execute(
                "UPDATE simulation_skills SET status='active', quality_level='Q4' WHERE skill_id=?",
                (sid,),
            )
        case_to_id[case] = sid
    return case_to_id


def _shortlist_search(store: SkillStore):
    """Exercise the real production _request + _shortlist precondition matcher."""

    def _search(scene: str, params_json: str, limit: int):
        normalized = skill_retrieval._request(scene, params_json, limit)
        with store._read_db() as db:
            rows = skill_retrieval._shortlist(store, db, scene, normalized, limit)
        skills = [{"skill_id": r["skill_id"]} for r in rows]
        return {
            "skills": skills,
            "reason": "fixed_profile_metadata_only" if skills else "no_applicable_skill",
        }

    return _search


def test_default_dataset_builds_30_valid_queries_and_passes_real_shortlist(tmp_path):
    store, scope_to_id = _seed_fixed_store(tmp_path / "skills.db")
    before_bytes = store.path.read_bytes()

    dataset = build_dataset(store.path)
    assert dataset["version"] == "skill-recall.v1"
    assert dataset["annotation_status"] == "operator_declared"
    assert len(dataset["queries"]) == 30
    positives = [q for q in dataset["queries"] if q["relevant_skill_ids"]]
    negatives = [q for q in dataset["queries"] if not q["relevant_skill_ids"]]
    assert len(positives) == 17 and len(negatives) == 13
    assert {q["relevant_skill_ids"][0] for q in positives} == set(scope_to_id.values())

    by_id = {q["id"]: q for q in positives}
    for scope in _UNIT_ALIAS_SCOPES:
        matching = [q for qid, q in by_id.items() if qid.endswith("_" + _slug(scope))]
        assert len(matching) == 1
        params = matching[0]["parameters"]
        assert "dx_mm" in params and "grid_size" in params
        assert normalize_parameters(params) == specification(scope)["parameters"]

    report = evaluate(json.dumps(dataset, ensure_ascii=False), _shortlist_search(store))
    assert report["query_count"] == 30
    assert report["positive_query_count"] == 17
    assert report["top3_hit_rate"] == 1.0
    assert report["false_result_query_rate"] == 0.0
    assert report["metric_targets_met"] is True
    assert report["annotation_truth_authenticated"] is False
    assert report["overall_contract_passed"] is False
    assert store.path.read_bytes() == before_bytes


def test_include_general_requires_flags_and_passes_real_shortlist(tmp_path, monkeypatch):
    store, scope_to_id = _seed_fixed_store(tmp_path / "skills.db")
    case_to_id = _seed_general_examples(store)

    monkeypatch.setattr(config, "SKILL_AUTHORING_ENABLED", False)
    monkeypatch.setattr(config, "SKILL_VALIDATION_ENABLED", False)
    monkeypatch.setattr(config, "SKILL_GENERAL_ADMISSION_ENABLED", False)
    with pytest.raises(ValueError, match="general_admission_flags_required"):
        build_dataset(store.path, include_general=True)

    monkeypatch.setattr(config, "SKILL_AUTHORING_ENABLED", True)
    monkeypatch.setattr(config, "SKILL_VALIDATION_ENABLED", True)
    monkeypatch.setattr(config, "SKILL_GENERAL_ADMISSION_ENABLED", True)

    out = tmp_path / "recall-34.json"
    assert main(["--database", str(store.path), "--include-general", "--output", str(out)]) == 0
    raw = read_dataset(str(out))
    dataset = json.loads(raw)
    assert len(dataset["queries"]) == 34
    positives = [q for q in dataset["queries"] if q["relevant_skill_ids"]]
    negatives = [q for q in dataset["queries"] if not q["relevant_skill_ids"]]
    assert len(positives) == 20 and len(negatives) == 14
    expected_ids = set(scope_to_id.values()) | set(case_to_id.values())
    assert {q["relevant_skill_ids"][0] for q in positives} == expected_ids

    report = evaluate(raw, _shortlist_search(store))
    assert report["query_count"] == 34
    assert report["positive_query_count"] == 20
    assert report["top3_hit_rate"] == 1.0
    assert report["false_result_query_rate"] == 0.0
    assert report["metric_targets_met"] is True


def test_builder_fails_closed_on_missing_db_lifecycle_states_and_negative_collision(tmp_path, monkeypatch):
    missing = tmp_path / "missing.db"
    with pytest.raises(ValueError, match="existing_skill_database_required"):
        build_dataset(missing)
    assert not missing.exists()

    for label, sql in (
        ("questioned", "UPDATE simulation_skills SET status='questioned' WHERE skill_id=?"),
        ("archived", "UPDATE simulation_skills SET archived=1 WHERE skill_id=?"),
        ("q3_grade", "UPDATE simulation_skills SET quality_level='Q3' WHERE skill_id=?"),
    ):
        store, scope_to_id = _seed_fixed_store(tmp_path / f"{label}.db")
        first_id = next(iter(scope_to_id.values()))
        with closing(sqlite3.connect(store.path)) as db:
            db.execute(sql, (first_id,))
            db.commit()
        with pytest.raises(ValueError, match="missing_expected_skill"):
            build_dataset(store.path)

    # Asking for --include-general when B01-B03 are absent must fail closed.
    monkeypatch.setattr(config, "SKILL_AUTHORING_ENABLED", True)
    monkeypatch.setattr(config, "SKILL_VALIDATION_ENABLED", True)
    monkeypatch.setattr(config, "SKILL_GENERAL_ADMISSION_ENABLED", True)
    store_fixed, _ = _seed_fixed_store(tmp_path / "fixed_only.db")
    with pytest.raises(ValueError, match="missing_expected_skill:B01"):
        build_dataset(store_fixed.path, include_general=True)

    # Seeding an active Q4 skill matching a negative query must fail closed.
    store_collide, _ = _seed_fixed_store(tmp_path / "collide.db")
    neg_params = {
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
    }
    param_sha = hashlib.sha256(_canonical_json(normalize_parameters(neg_params)).encode("utf-8")).hexdigest()
    cid = store_collide.create_candidate(
        scenario_type="point_source_2d",
        state_text="colliding point source",
        normalized_params=neg_params,
        code_template="print('collide')\n",
        preconditions={"dimensions": 2, "parameters_sha256": param_sha},
        postconditions={"verdict": "normal", "fixed_analytic_pass": True},
        physics_evidence={"scope": "synthetic-collision"},
        source_run_id="seed-collide",
        validator_version="synthetic-collision",
        quality_level="Q2",
    )
    with store_collide._db_existing_write() as db:
        db.execute("UPDATE simulation_skills SET status='active', quality_level='Q4' WHERE skill_id=?", (cid,))
    with pytest.raises(ValueError, match="negative_query_matches_existing_skill:neg_13_unregistered_point_source"):
        build_dataset(store_collide.path)


def test_cli_writes_file_and_refuses_missing_db_or_overwrite(tmp_path):
    assert main(["--database", str(tmp_path / "missing.db")]) == 1

    store, _ = _seed_fixed_store(tmp_path / "skills.db")
    before_bytes = store.path.read_bytes()
    assert main(["--database", str(store.path), "--output", str(store.path)]) == 1
    assert store.path.read_bytes() == before_bytes

    # Hard-link alias pointing to the same SQLite inode must also be refused
    # without corrupting or replacing the underlying database bytes.
    hardlink = tmp_path / "hardlink-alias.json"
    os.link(store.path, hardlink)
    assert main(["--database", str(store.path), "--output", str(hardlink)]) == 1
    assert store.path.read_bytes() == before_bytes
    assert hardlink.read_bytes() == before_bytes
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"

    # Sidecar SQLite journal/WAL paths must also be refused.
    wal_path = Path(str(store.path) + "-wal")
    wal_path.write_bytes(b"wal-bytes")
    wal_alias = tmp_path / "wal-hardlink.json"
    os.link(wal_path, wal_alias)
    assert main(["--database", str(store.path), "--output", str(wal_alias)]) == 1
    assert wal_path.read_bytes() == b"wal-bytes"

    # Symlink alias pointing to the database must also be refused safely.
    symlink = tmp_path / "symlink-alias.json"
    os.symlink(store.path, symlink)
    assert main(["--database", str(store.path), "--output", str(symlink)]) == 1
    assert store.path.read_bytes() == before_bytes

    # Ancestor directories that would occupy SQLite sidecar paths (-wal/-shm/-journal)
    # must be refused BEFORE mkdir, leaving no directory behind and DB reopenable.
    wal_path.unlink()
    for suffix in ("-wal", "-shm", "-journal"):
        reserved = Path(str(store.path) + suffix)
        if reserved.exists():
            reserved.unlink()
        nested_out = reserved / "nested" / "recall.json"
        assert main(["--database", str(store.path), "--output", str(nested_out)]) == 1
        assert not reserved.exists()
        assert not nested_out.exists()
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert db.execute("SELECT COUNT(*) FROM simulation_skills").fetchone()[0] == 17

    out = tmp_path / "recall.json"
    assert main(["--database", str(store.path), "--output", str(out)]) == 0
    parsed = json.loads(read_dataset(str(out)))
    assert parsed["version"] == "skill-recall.v1" and len(parsed["queries"]) == 30
