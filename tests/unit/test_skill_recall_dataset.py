"""Unit tests for the portable skill-recall.v1 dataset builder."""
import json
from pathlib import Path
import sqlite3

import pytest

from app.skill_general_library import VALIDATOR as GENERAL_VALIDATOR, query_fingerprint
from app.skill_local_catalog import SCOPES, specification
from app.skill_store import SkillStore, normalize_parameters, skill_fingerprint
from scripts.validation.skill_recall_dataset import build_dataset, main
from scripts.validation.skill_recall_evaluation import evaluate, read_dataset


def _seed_fixed_store(path: Path) -> tuple[SkillStore, dict[str, str]]:
    store = SkillStore(path)
    store.migrate()
    scope_to_id: dict[str, str] = {}
    for scope in SCOPES:
        spec = specification(scope)
        params = spec["parameters"]
        sid = store.create_candidate(
            scenario_type=spec["scene"],
            state_text=spec["state_text"],
            normalized_params=params,
            code_template="print('fixture')\n",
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
    import hashlib
    from app.skill_spec import prepare_skill_spec
    from app.skill_store import _canonical_json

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
            "parameters_sha256": hashlib.sha256(_canonical_json(norm).encode()).hexdigest(),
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


def _fingerprint_search(store: SkillStore):
    def _search(scene: str, params_json: str, limit: int):
        parsed = json.loads(params_json)
        if parsed.get("normalizer_version") == "normalizer_v2":
            fp = query_fingerprint(scene, parsed)
        else:
            fp = skill_fingerprint(scene, normalize_parameters(parsed))
        with store._read_db() as db:
            rows = db.execute(
                """SELECT skill_id FROM simulation_skills
                   WHERE scenario_type=? AND fingerprint=? AND status='active'
                     AND quality_level='Q4' AND archived=0 LIMIT ?""",
                (scene, fp, limit),
            ).fetchall()
        skills = [{"skill_id": r["skill_id"]} for r in rows]
        return {
            "skills": skills,
            "reason": "fixed_profile_metadata_only" if skills else "no_applicable_skill",
        }

    return _search


def test_default_dataset_builds_30_valid_queries_and_passes_recall_contract(tmp_path):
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
    # Exercises unit-alias normalization on at least one positive query.
    assert any("dx_mm" in q["parameters"] or "grid_size" in q["parameters"] for q in positives)

    report = evaluate(json.dumps(dataset, ensure_ascii=False), _fingerprint_search(store))
    assert report["query_count"] == 30
    assert report["positive_query_count"] == 17
    assert report["top3_hit_rate"] == 1.0
    assert report["false_result_query_rate"] == 0.0
    assert report["metric_targets_met"] is True
    assert report["annotation_truth_authenticated"] is False
    assert report["overall_contract_passed"] is False
    assert store.path.read_bytes() == before_bytes


def test_include_general_adds_b01_to_b03_positives_and_hard_negative(tmp_path):
    store, scope_to_id = _seed_fixed_store(tmp_path / "skills.db")
    case_to_id = _seed_general_examples(store)

    dataset = build_dataset(store.path, include_general=True)
    assert len(dataset["queries"]) == 34
    positives = [q for q in dataset["queries"] if q["relevant_skill_ids"]]
    negatives = [q for q in dataset["queries"] if not q["relevant_skill_ids"]]
    assert len(positives) == 20 and len(negatives) == 14
    expected_ids = set(scope_to_id.values()) | set(case_to_id.values())
    assert {q["relevant_skill_ids"][0] for q in positives} == expected_ids

    report = evaluate(json.dumps(dataset, ensure_ascii=False), _fingerprint_search(store))
    assert report["query_count"] == 34
    assert report["positive_query_count"] == 20
    assert report["top3_hit_rate"] == 1.0
    assert report["false_result_query_rate"] == 0.0
    assert report["metric_targets_met"] is True


def test_builder_fails_closed_on_missing_db_or_incomplete_skills(tmp_path):
    missing = tmp_path / "missing.db"
    with pytest.raises(ValueError, match="existing_skill_database_required"):
        build_dataset(missing)
    assert not missing.exists()

    store, scope_to_id = _seed_fixed_store(tmp_path / "incomplete.db")
    # Archiving or downgrading a required fixed skill must fail closed.
    first_id = next(iter(scope_to_id.values()))
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE simulation_skills SET status='questioned' WHERE skill_id=?", (first_id,))
    with pytest.raises(ValueError, match="missing_expected_skill"):
        build_dataset(store.path)

    # Asking for --include-general when B01-B03 are absent must fail closed.
    store2, _ = _seed_fixed_store(tmp_path / "fixed_only.db")
    with pytest.raises(ValueError, match="missing_expected_skill:B01"):
        build_dataset(store2.path, include_general=True)


def test_cli_writes_readable_skill_recall_v1_file(tmp_path):
    store, _ = _seed_fixed_store(tmp_path / "skills.db")
    out = tmp_path / "recall.json"
    code = main(["--database", str(store.path), "--output", str(out)])
    assert code == 0
    raw = read_dataset(str(out))
    parsed = json.loads(raw)
    assert parsed["version"] == "skill-recall.v1" and len(parsed["queries"]) == 30
