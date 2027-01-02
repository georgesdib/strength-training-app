//! The parameters of a programme rule. The host evaluates rules; the core reads the numbers.

use super::documents::Documents;
use super::node::Node;
use super::problem::Problems;
use serde_json::Value;

const DOCUMENT: &str = "programme_rules";

pub(crate) fn parameters<'a>(
    documents: Documents<'a>,
    rule: &str,
    problems: &mut Problems,
) -> Node<'a> {
    let rules = documents
        .required(DOCUMENT, problems)
        .and_then(|document| document.get("rules"))
        .and_then(Value::as_array);
    let found = rules
        .into_iter()
        .flatten()
        .find(|entry| entry.get("id").and_then(Value::as_str) == Some(rule));
    let node = Node::new(
        DOCUMENT,
        format!("{rule}.params"),
        found.and_then(|entry| entry.get("params")),
    );
    node.table(problems);
    node
}
