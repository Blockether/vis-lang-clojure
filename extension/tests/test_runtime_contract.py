"""Check the shared tool catalog and compare both runtimes on the same inputs."""

import json
import os
import runpy
import shutil
import subprocess
from dataclasses import fields, is_dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from vis_lang_clojure import bridge, jail, tools

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "vis-extension.json"


def _contract():
    return json.loads(CONTRACT.read_text())


def _schema_dir():
    location = os.environ.get("VIS_CONTRACT_SCHEMA_DIR")
    if not location:
        pytest.skip("Set VIS_CONTRACT_SCHEMA_DIR to the Vis contract schema directory.")
    return Path(location)


def test_catalog_matches_python_registration():
    declaration = runpy.run_path(str(ROOT / "extension.py"))[
        "extension"
    ].to_declaration()
    registered = {
        row["name"]: row["tag"] for row in declaration["symbols"][0]["methods"]
    }
    catalog = _contract()
    assert {row["id"]: row["tag"] for row in catalog["tools"]} == registered
    assert len(catalog["tools"]) == len(registered) == 8
    assert catalog["prompts"]["python"] == declaration["prompt"]
    for implementation in catalog["implementations"].values():
        assert (ROOT / implementation["entry"]).is_file()


def test_contract_schema():
    directory = _schema_dir()
    jsonschema = pytest.importorskip("jsonschema")
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT202012

    schemas = (json.loads(path.read_text()) for path in directory.glob("*.json"))
    registry = Registry().with_resources(
        (
            schema["$id"],
            Resource.from_contents(schema, default_specification=DRAFT202012),
        )
        for schema in schemas
        if "$id" in schema
    )
    extension = json.loads((directory / "extension.json").read_text())
    jsonschema.Draft202012Validator(extension, registry=registry).validate(_contract())


def _wire(data):
    if is_dataclass(data):
        return {field.name: _wire(getattr(data, field.name)) for field in fields(data)}
    if isinstance(data, (tuple, list)):
        return [_wire(value) for value in data]
    return data


def _python(example, root, monkeypatch):
    requests = []

    def call(verb, arg, *, root, op="", **kwargs):
        assert root == str(project)
        requests.append(arg)
        key = f"{verb}:{op}" if op else verb
        if key in example.get("failures", {}):
            raise bridge.ClojureError(example["failures"][key])
        return example["answers"][key]

    project = root
    monkeypatch.setattr(bridge, "call", call)
    monkeypatch.setattr(bridge, "serves", lambda root: False)
    monkeypatch.setattr(bridge, "served", lambda: [])
    monkeypatch.setattr(tools, "time", SimpleNamespace(monotonic=lambda: 0.0))
    clj = tools.ClojureTools(workspace_root=lambda: project)
    method = getattr(clj, example["tool"])
    try:
        result = method(*example.get("positional", []), **example["options"])
    except (ValueError, TypeError, RuntimeError) as exc:
        return {"error": str(exc), "requests": requests}
    return {"result": _wire(result), "requests": requests}


def _babashka(root):
    bb = shutil.which("bb")
    if not bb:
        pytest.skip("Install Babashka to test both runtimes.")
    args = [bb]
    classpath = "src:resources:test:test-resources"
    if library := os.environ.get("VIS_LANG_INTERFACE_BB_SRC"):
        args += ["--config", os.devnull]
        classpath += os.pathsep + library
    child = subprocess.run(
        [
            *args,
            "-cp",
            classpath,
            "-m",
            "vis-lang-clojure.core-test",
            "parity",
            str(root),
        ],
        cwd=ROOT / "babashka",
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return json.loads(child.stdout)


def _validator():
    if not os.environ.get("VIS_CONTRACT_SCHEMA_DIR"):
        return None
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((_schema_dir() / "language-result.json").read_text())

    def check(result_ref, data):
        pointer = result_ref.split("#", 1)[1]
        jsonschema.Draft202012Validator(
            {"$defs": schema["$defs"], "$ref": f"#{pointer}"}
        ).validate(data)

    return check


def test_babashka_and_python_return_the_same_json(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "deps.edn").write_text("{}\n")
    examples = json.loads((ROOT / "tests/fixtures/tool_parity.json").read_text())
    found = _babashka(root)
    assert len(found) == len(examples)
    refs = {tool["id"]: tool["result"]["$ref"] for tool in _contract()["tools"]}
    validate = _validator()
    for example, actual in zip(examples, found, strict=True):
        expected = _python(example, root, monkeypatch)
        if "error" in example:
            assert example["error"] in expected["error"]
            assert example["error"] in actual["error"]
            assert actual["requests"] == expected["requests"]
        else:
            assert actual == expected, example["tool"]
            if validate:
                validate(refs[example["tool"]], actual["result"])


def test_jvm_preamble_matches_python(tmp_path):
    expected = Path(jail.preamble(tmp_path)).parent
    resources = ROOT / "babashka/resources/vis_lang_clojure"
    for installed, bundled in (
        ("VisTrust.java", "VisTrust.java"),
        ("jvm-preamble.sh", "jvm-preamble.sh"),
        ("bin/java", "java-launcher"),
    ):
        assert (expected / installed).read_bytes() == (resources / bundled).read_bytes()
