"""Vis entrypoint. The tools themselves live in vis_lang_clojure."""

import logging
from functools import wraps

from blockether import vis
from vis_lang_interface import presentation
from vis_lang_interface.syntax import SyntaxGuard

from vis_lang_clojure.bridge import grantable, shared_paths, toolchain_paths
from vis_lang_clojure.repair import repair_source
from vis_lang_clojure.tools import (
    LANGUAGE,
    SYNTAX_SUFFIXES,
    ClojureTools,
    _check_syntax,
)

extension = vis.Extension()


class _Handlers(ClojureTools):
    """Bindings for the extension worker."""


def _async_method(fn):
    """Wrap the worker entry point, not the library API."""

    @wraps(fn)
    async def handler(*args, **kwargs):
        return fn(*args, **kwargs)

    return handler


def _bind(
    name,
    label,
    build,
    *,
    show_start=True,
    describe=None,
):
    """Attach one Activity presentation to a method of ClojureTools."""
    setattr(
        _Handlers,
        name,
        extension.method(
            activity=presentation.activity(
                label, build, show_start=show_start, describe=describe
            ),
        )(_async_method(getattr(ClojureTools, name))),
    )


_given_code = presentation.code_argument("clojure")


def _evaluated_code(args, kwargs):
    """Show the code of an evaluation in the layout that its result shows."""
    tools = args[0] if args and isinstance(args[0], ClojureTools) else None
    code = kwargs.get("code", args[1] if len(args) > 1 else None)
    if tools is None or not isinstance(code, str):
        return _given_code(args, kwargs)
    try:
        code = tools._shown_code(code, str(kwargs.get("cwd") or ""))
    except Exception as exc:
        logging.getLogger(__name__).warning("Running code layout failed: %s", exc)
    return _given_code((), {"code": code})


_bind(
    "format_code",
    "Format Clojure code",
    lambda result: presentation.format_presentation("Format Clojure code", result),
    show_start=False,
)
_bind(
    "lint_code",
    "Lint Clojure code",
    lambda result: presentation.lint_presentation("Lint Clojure code", result),
)
_bind(
    "run_tests",
    "Run Clojure tests",
    lambda result: presentation.test_presentation("Run Clojure tests", result),
)
_bind(
    "repl_start",
    "Start Clojure REPL",
    lambda result: presentation.session_presentation("Start Clojure REPL", result),
)
_bind(
    "repl_status",
    "Check Clojure REPL",
    lambda result: presentation.session_presentation("Check Clojure REPL", result),
    show_start=False,
)
_bind(
    "repl_stop",
    "Stop Clojure REPL",
    lambda result: presentation.session_presentation("Stop Clojure REPL", result),
    show_start=False,
)
_bind(
    "repl_connect",
    "Attach to Clojure REPL",
    lambda result: presentation.session_presentation("Attach to Clojure REPL", result),
)
_repl_eval_activity = presentation.activity(
    "Evaluate in Clojure REPL",
    lambda result: presentation.repl_presentation("Evaluate in Clojure REPL", result),
    describe=_evaluated_code,
)
setattr(
    _Handlers,
    "repl_eval",
    extension.method(activity=_repl_eval_activity)(
        _async_method(ClojureTools.repl_eval)
    ),
)


PROMPT = """- Clojure format, lint and test -> use these verbs, not shell.
- Format -> clj.format_code (`is_written=True` to write).
- Lint -> clj.lint_code (includes reflection warnings).
- Test -> clj.run_tests (`coverage=True` lists gaps per file). With a live REPL, reload changed namespaces with `(require ... :reload)` or stop it first.
- Evaluate -> clj.repl_eval after clj.repl_start or clj.repl_connect.
- REPL stays alive between calls -> clj.repl_status to check, clj.repl_stop to end."""

# Keeps the files the Clojure reader reads parseable, across Python writes.
GUARD = SyntaxGuard(
    LANGUAGE, SYNTAX_SUFFIXES, _check_syntax, repair=repair_source, background=True
)

# Vis gives these paths only to this extension's own processes.
# Bind can request access to existing caches, but cannot create them.
for path in toolchain_paths():
    extension.grant(
        path, reason="Run the JDK and the Clojure CLI for the Clojure tools."
    )
for path in grantable(shared_paths()):
    extension.grant(
        path,
        "read_write",
        reason="Share the Maven, git and tools.deps caches with the person's tools.",
    )

extension.expose(
    _Handlers(workspace_root=vis.context.workspace_root),
    name="clj",
)
extension.prompt = PROMPT
extension.callback("context")(GUARD.ctx)
extension.hook(id="before_block")(GUARD.before_block)
extension.hook(id="after_edit")(GUARD.after_edit)
