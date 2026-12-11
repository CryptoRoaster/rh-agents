"""The backend registry is the one source: complete, consistent with the code, the
workflow policy and ARCHITECTURE.md, and never claiming a state it cannot show."""

import re
from pathlib import Path

from src.agents.registry import AGENTS, AUXILIARY, BACKEND, COMPONENTS, TEN, public, workflow_slot
from src.core.models import AgentRole
from src.orchestration.workflow.policy import CURRENT_WORKFLOW

ARCHITECTURE = BACKEND.parent / "ARCHITECTURE.md"


def test_exactly_the_ten_roles_each_once() -> None:
    names = [item.name for item in AGENTS]
    assert sorted(names) == sorted(TEN) and len(names) == 10
    assert {role.value for role in AgentRole} <= set(TEN) | set(AUXILIARY)
    assert len(COMPONENTS) == 11 and COMPONENTS[-1].name == "EXECUTOR"


def test_every_capability_module_and_test_path_exists() -> None:
    for item in AGENTS:
        state = public(item, None)["state"]
        assert state["implementation"]["state"] == "IMPLEMENTED", item.name
        assert state["tests"]["state"] == "PRESENT", (item.name, state["tests"])
        for capability in item.capabilities:
            assert (BACKEND / (capability.module.replace(".", "/") + ".py")).exists() or (
                BACKEND / capability.module.replace(".", "/")
            ).is_dir()


def test_workflow_slots_come_from_the_policy() -> None:
    for requirement in CURRENT_WORKFLOW.requirements:
        owner = [item for item in AGENTS if item.evidence_type == requirement.evidence_type]
        if requirement.role.value in TEN:
            assert len(owner) == 1 and owner[0].name == requirement.role.value
            slot = workflow_slot(owner[0])
            assert slot is not None
            assert slot["safety_critical"] == requirement.safety_critical
            assert slot["required"] == requirement.required


def test_no_state_is_claimed_without_evidence() -> None:
    for item in AGENTS:
        state = public(item, None)["state"]
        assert state["runtime"]["state"] == "NO_RUNTIME_EVIDENCE"
        assert state["activation"]["state"] == "DISABLED_BY_DEFAULT"
        assert state["offline_validation"]["state"] == "NOT_VALIDATED"
        if item.interface_test_doubles:
            assert state["interface_test_doubles"]["state"] == "INTERFACE_TEST_DOUBLE"


def test_model_backed_capabilities_say_they_did_not_run_offline() -> None:
    for item in AGENTS:
        for capability in item.capabilities:
            if capability.scope == "SOLANA_OFFLINE":
                assert capability.model in {"NONE", "NOT_RUN_OFFLINE"}


def test_architecture_table_matches_the_registry() -> None:
    text = ARCHITECTURE.read_text()
    rows = dict(re.findall(r"^\| (\w+) \| [^|]+ \| ([^|]+) \|$", text, flags=re.MULTILINE))
    for item in AGENTS:
        assert rows.get(item.name, "").strip() == item.architecture, item.name
    assert "EXECUTOR" in rows


def test_the_frontend_keeps_no_registry_of_its_own() -> None:
    frontend = BACKEND.parent / "frontend" / "lib"
    assert not (frontend / "agent-status.ts").exists()
    assert Path(frontend / "agents-api.ts").exists()


def test_the_labelled_ui_fixture_still_matches_the_registry() -> None:
    import json

    fixture = json.loads(
        (BACKEND.parent / "frontend" / "tests" / "fixtures" / "agents-api.json").read_text()
    )
    assert fixture["_label"].startswith("SYNTHETIC UI FIXTURE")
    served = {
        item["name"]: [cap["id"] for cap in item["capabilities"]]
        for item in fixture["registry"]["agents"]
    }
    assert served == {item.name: [cap.id for cap in item.capabilities] for item in AGENTS}
