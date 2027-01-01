"""Tests verifying Home Assistant Marketplace and Platinum quality scale compliance."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import yaml

INTEGRATION_DIR = Path("custom_components/ekz_tariffs")
TRANSLATIONS_DIR = INTEGRATION_DIR / "translations"

EXPECTED_RULES = {
    # Bronze (20)
    "action-setup",
    "appropriate-polling",
    "brands",
    "common-modules",
    "config-flow",
    "config-flow-test-coverage",
    "dependency-transparency",
    "docs-actions",
    "docs-conditions",
    "docs-high-level-description",
    "docs-installation-instructions",
    "docs-removal-instructions",
    "docs-triggers",
    "entity-event-setup",
    "entity-unique-id",
    "has-entity-name",
    "runtime-data",
    "test-before-configure",
    "test-before-setup",
    "unique-config-entry",
    # Silver (10)
    "action-exceptions",
    "config-entry-unloading",
    "docs-configuration-parameters",
    "docs-installation-parameters",
    "entity-unavailable",
    "integration-owner",
    "log-when-unavailable",
    "parallel-updates",
    "reauthentication-flow",
    "test-coverage",
    # Gold (21)
    "devices",
    "diagnostics",
    "discovery",
    "discovery-update-info",
    "docs-data-update",
    "docs-examples",
    "docs-known-limitations",
    "docs-supported-devices",
    "docs-supported-functions",
    "docs-troubleshooting",
    "docs-use-cases",
    "dynamic-devices",
    "entity-category",
    "entity-device-class",
    "entity-disabled-by-default",
    "entity-translations",
    "exception-translations",
    "icon-translations",
    "reconfiguration-flow",
    "repair-issues",
    "stale-devices",
    # Platinum (3)
    "async-dependency",
    "inject-websession",
    "strict-typing",
}


def _collect_keys(data: dict[str, Any], prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            keys.update(_collect_keys(v, path))
        else:
            keys.add(path)
    return keys


def test_manifest_marketplace_and_platinum_metadata() -> None:
    manifest = json.loads((INTEGRATION_DIR / "manifest.json").read_text("utf-8"))
    keys = list(manifest.keys())
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])
    assert manifest["domain"] == "ekz_tariffs"
    assert manifest["quality_scale"] == "platinum"
    assert manifest["categories"] == ["energy.energy_prices"]
    assert manifest["connectivity"] == ["cloud"]
    assert manifest["codeowners"]
    assert manifest["documentation"].startswith("https://")
    assert manifest["issue_tracker"].startswith("https://")
    assert manifest["version"]


def test_hacs_json_and_brand_assets() -> None:
    hacs = json.loads(Path("hacs.json").read_text("utf-8"))
    assert hacs["name"] == "EKZ Dynamic Tariffs"
    assert "CH" in hacs["country"]
    assert (INTEGRATION_DIR / "brand" / "icon.png").is_file()
    assert (INTEGRATION_DIR / "brand" / "icon@2x.png").is_file()


def test_quality_scale_yaml_covers_all_54_rules_for_platinum() -> None:
    data = yaml.safe_load((INTEGRATION_DIR / "quality_scale.yaml").read_text("utf-8"))
    rules = data["rules"]
    assert set(rules.keys()) == EXPECTED_RULES

    for rule_name, value in rules.items():
        if isinstance(value, str):
            assert value == "done", f"{rule_name} must be done or exempt"
        else:
            assert value["status"] in {"done", "exempt"}
            assert isinstance(value["comment"], str) and value["comment"].strip()


def test_translations_are_complete_and_in_sync() -> None:
    en = json.loads((TRANSLATIONS_DIR / "en.json").read_text("utf-8"))
    en_keys = _collect_keys(en)

    for lang in ("de", "fr", "it"):
        other = json.loads((TRANSLATIONS_DIR / f"{lang}.json").read_text("utf-8"))
        assert _collect_keys(other) == en_keys, f"{lang}.json keys differ from en.json"


def test_icons_json_and_no_hardcoded_entity_icons() -> None:
    icons = json.loads((INTEGRATION_DIR / "icons.json").read_text("utf-8"))
    en = json.loads((TRANSLATIONS_DIR / "en.json").read_text("utf-8"))

    for platform, entries in icons["entity"].items():
        for key, spec in entries.items():
            assert key in en["entity"][platform], f"Unknown icon key {platform}.{key}"
            assert spec["default"].startswith("mdi:")
            for state_icon in spec.get("state", {}).values():
                assert state_icon.startswith("mdi:")
                assert state_icon != spec["default"]

    for service_name, spec in icons["services"].items():
        assert service_name in en["services"]
        assert spec["service"].startswith("mdi:")

    for py_file in INTEGRATION_DIR.glob("*.py"):
        tree = ast.parse(py_file.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assert target.id != "_attr_icon", f"_attr_icon in {py_file}"
            if isinstance(node, ast.FunctionDef):
                assert node.name != "icon", f"icon property in {py_file}"


def test_every_platform_defines_parallel_updates() -> None:
    from custom_components.ekz_tariffs import binary_sensor, button, calendar, sensor

    assert sensor.PARALLEL_UPDATES == 0
    assert binary_sensor.PARALLEL_UPDATES == 0
    assert calendar.PARALLEL_UPDATES == 0
    assert button.PARALLEL_UPDATES == 1


def test_readme_has_marketplace_markers_and_platinum_doc_sections() -> None:
    readme = Path("readme.md").read_text("utf-8")
    assert "<!-- ha-marketplace:exclude-start -->" in readme
    assert "<!-- ha-marketplace:exclude-end -->" in readme
    assert "marketplace_repository" in readme
    assert "config_flow_start" in readme
    for heading in (
        "## Use Cases",
        "## Supported Tariffs & Scope",
        "## Installation",
        "## Configuration",
        "## Data Updates",
        "## Supported Functionality",
        "## Actions",
        "## Examples",
        "## Known Limitations",
        "## Troubleshooting",
        "## Removing the Integration",
    ):
        assert heading in readme, f"Missing README section: {heading}"
