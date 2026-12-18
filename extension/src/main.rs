//! The native Clojure extension worker.
//!
//! Tools under the `clj` namespace, one static prompt, and a JVM per
//! project. The host admits the worker, the jail and the permissions; this
//! binary only reads arguments and speaks the Clojure library's JSON lines.

use std::path::Path;

use serde_json::Value;
use vis_extension::{CallContext, Error, Extension, HandlerFuture, Result, Tool, manifest};
use vis_lang_clojure_native::{declaration, hooks, tools};

/// The namespace every Clojure tool answers under.
const NAMESPACE: &str = "clj";

/// One declared tool: its row of `tools.json`, and the call behind it.
struct CljTool {
    row: &'static Value,
}

impl Tool for CljTool {
    fn namespace(&self) -> Option<&'static str> {
        Some(NAMESPACE)
    }

    fn id(&self) -> &'static str {
        self.row["id"]
            .as_str()
            .expect("a declared tool names itself")
    }

    fn call<'a>(&'a self, context: &'a CallContext, arguments: Value) -> HandlerFuture<'a> {
        Box::pin(async move {
            let args = declaration::normalize(self.row, arguments)?;
            tools::call(context, self.id(), args)
                .await
                .map(vis_lang::present)
        })
    }

    fn declaration(&self) -> Result<Value> {
        Ok(self.row.clone())
    }
}

/// The extension: every declared tool, the edit hooks and the prompt beside them.
fn extension() -> Extension {
    declaration::ROWS
        .iter()
        .fold(Extension::new(), |extension, row| {
            extension.tool(CljTool { row })
        })
        .hook("before_block", |cx, _args| {
            Box::pin(async move { hooks::before_block(cx).await })
        })
        .hook("after_edit", |cx, args| {
            Box::pin(async move {
                let _ = &args;
                hooks::after_edit(cx).await
            })
        })
        .prompt(include_str!("prompt.txt"))
        .context(|cx, _facts| Box::pin(async move { hooks::context(cx).await }))
}

/// The package metadata the manifest is built from.
fn metadata() -> Result<Value> {
    serde_json::from_str(include_str!("package.json")).map_err(|_| Error::InvalidResult)
}

fn main() -> Result<()> {
    if manifest::command(&extension(), metadata()?, Path::new("vis-extension.json"))? {
        return Ok(());
    }
    vis_extension::serve(extension())
}
