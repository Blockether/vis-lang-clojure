"""Keep structural repair separate from full Clojure reader validation."""

import json
from pathlib import Path

import pytest
from blockether import vis

from vis_lang_clojure import bridge, reader
from vis_lang_clojure.repair import repair_code, repair_source

CASES = json.loads((Path(__file__).parent / "fixtures/reader_repairs.json").read_text())


@pytest.mark.parametrize(
    "case", CASES, ids=lambda case: repr(case["input"]["source"][:36])
)
def test_repair_matches_the_full_reader_reference(case):
    result = repair_source(**case["input"], parses_clean=case["reads"].__getitem__)
    if case["expected"] is None:
        assert result is None
    else:
        assert result is not None
        assert result.source == case["expected"]["content"]
        assert list(result.notes) == case["expected"]["notes"]


def test_balanced_delimiters_do_not_replace_a_reader_verdict():
    assert (
        repair_source("{:a 1 :a 2", spans=((1, 1),), parses_clean=lambda _: False)
        is None
    )


def test_a_reader_failure_does_not_authorize_a_repair():
    def unavailable(source):
        raise RuntimeError("Reader unavailable")

    with pytest.raises(RuntimeError, match="Reader unavailable"):
        repair_source("(a", spans=((1, 1),), parses_clean=unavailable)


def test_code_to_evaluate_gets_the_closers_its_indentation_shows():
    code = "(defn twice [x]\n  (let [y (inc x)]\n    (* y 2))\n(twice 1)"
    repaired, why = repair_code(code, parses_clean=reader.parses_clean)
    assert repaired is not None
    assert repaired.source == code.replace("2))", "2)))")
    assert (repaired.notes, why) == (("line 3 added `)` → `(* y 2)))`",), "")


def test_code_to_evaluate_with_a_surplus_closer_gets_only_a_reason():
    repaired, why = repair_code("(+ 1 2))", parses_clean=reader.parses_clean)
    assert repaired is None
    assert why == (
        "the delimiter repair would delete `)` in this code: "
        "it closes more than it opens, or an opener was lost"
    )


def test_a_lost_closer_stays_with_the_opener_that_the_edit_added():
    # A patch wrapped a map in `merge` and lost the closer of the outer call.
    # The repair put that closer back after the map, so `merge` ended too early.
    original = (
        "(export! trajectory\n"
        "         {:prompt prompt\n"
        "          :subagents (council-subagents (:session-id result))})\n"
    )
    source = (
        "(export! trajectory\n"
        "         (merge {:prompt prompt\n"
        "                 :subagents (council-subagents (:session-id result))}\n"
        "                (persisted-session (:session-id result)))\n"
    )
    repaired = repair_source(
        source, original=original, spans=((2, 4),), parses_clean=reader.parses_clean
    )
    assert repaired is not None
    assert repaired.source == source.replace("result)))\n", "result))))\n")
    assert repaired.notes == (
        "line 4 added `)` → `(persisted-session (:session-id result))))`",
    )


@pytest.fixture
def extension(monkeypatch, tmp_path, load_entry):
    valid = {"(a)\n", "(b)\n", "(ns app)\n"}

    def check(verb, arg, *, root, timeout_s):
        assert verb == "check"
        return {
            "files": len(arg["sources"]),
            "problems": [
                {"file": name, "line": 1, "column": 1, "message": "Reader error"}
                for name, source in arg["sources"].items()
                if source not in valid
            ],
        }

    (tmp_path / "deps.edn").write_text("{}\n")
    monkeypatch.setattr(bridge, "call", check)
    monkeypatch.setattr(vis.context, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(
        vis.context, "workspace_files", lambda: list(tmp_path.glob("*"))
    )
    package = load_entry()["extension"]
    _, callbacks = package._declaration()
    normalized = package._package.normalized
    return {
        "hooks": [callbacks[row["handler"]] for row in normalized["hooks"]],
        "ctx": callbacks[normalized["context"]["handler"]],
    }


def test_hook_repairs_a_file_only_after_the_block(extension, tmp_path):
    path = tmp_path / "core.clj"
    path.write_text("(a)\n")
    before, after = extension["hooks"]
    call = {"op": "py3", "args": [{"code": "pass"}], "result": {}}
    before(call)
    path.write_text("(b\n")
    assert path.read_text() == "(b\n"
    after(call)
    # The next block waits for repair. Context only waits for a short time.
    before(call)
    context = extension["ctx"]()
    assert path.read_text() == "(b)\n"
    assert "clojure_syntax_errors" not in context
    assert context["clojure_syntax_repairs"]


def test_hook_keeps_an_unrepairable_write_visible(extension, tmp_path):
    path = tmp_path / "core.clj"
    path.write_text("(a)\n")
    before, after = extension["hooks"]
    call = {"op": "py3", "args": [], "result": {}}
    before(call)
    path.write_text("(a]\n")
    after(call)
    assert path.read_text() == "(a]\n"
    before(call)
    assert extension["ctx"]()["clojure_syntax_errors"]
