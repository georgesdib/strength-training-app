//! Reading one document value by value, naming the exact place of anything wrong.

use super::problem::Problems;
use super::settings::is_integer;
use super::text;
use serde_json::{Map, Value};

/// A place in a document, which may hold nothing. A reader returns a placeholder after
/// reporting a problem, so one pass finds every error.
#[derive(Debug, Clone)]
pub(crate) struct Node<'a> {
    document: &'a str,
    path: String,
    value: Option<&'a Value>,
}

impl<'a> Node<'a> {
    pub(crate) fn new(
        document: &'a str,
        path: impl Into<String>,
        value: Option<&'a Value>,
    ) -> Self {
        Self {
            document,
            path: path.into(),
            value: value.filter(|value| !value.is_null()),
        }
    }

    pub(crate) fn value(&self) -> Option<&'a Value> {
        self.value
    }

    pub(crate) fn exists(&self) -> bool {
        self.value.is_some()
    }

    pub(crate) fn problem(&self, problems: &mut Problems, message: impl Into<String>) {
        problems.push(self.document, &self.path, message);
    }

    /// The child under `name`, present or not.
    pub(crate) fn at(&self, name: &str) -> Self {
        let separator = if self.path.is_empty() { "" } else { "." };
        Self::new(
            self.document,
            format!("{}{separator}{name}", self.path),
            self.value.and_then(|value| value.get(name)),
        )
    }

    fn required(&self, problems: &mut Problems, kind: &str) -> Option<&'a Value> {
        if self.value.is_none() {
            self.problem(problems, format!("is required ({kind})"));
        }
        self.value
    }

    pub(crate) fn number(&self, problems: &mut Problems) -> f64 {
        match self.required(problems, "a number").map(Value::as_f64) {
            Some(Some(number)) => number,
            Some(None) => {
                self.problem(problems, "must be a number");
                0.0
            }
            None => 0.0,
        }
    }

    pub(crate) fn integer(&self, problems: &mut Problems) -> i64 {
        match self.required(problems, "a whole number") {
            Some(value) if is_integer(value) => value.as_i64().unwrap_or(i64::MAX),
            Some(_) => {
                self.problem(problems, "must be a whole number");
                0
            }
            None => 0,
        }
    }

    pub(crate) fn integer_from(&self, problems: &mut Problems, minimum: i64) -> i64 {
        let value = self.integer(problems);
        if self.exists() && value < minimum {
            self.problem(problems, format!("must be at least {minimum}"));
        }
        value
    }

    pub(crate) fn boolean(&self, problems: &mut Problems) -> bool {
        match self.required(problems, "true or false").map(Value::as_bool) {
            Some(Some(flag)) => flag,
            Some(None) => {
                self.problem(problems, "must be true or false");
                false
            }
            None => false,
        }
    }

    pub(crate) fn text(&self, problems: &mut Problems) -> String {
        match self.required(problems, "text").map(Value::as_str) {
            Some(Some(text)) => text.to_string(),
            Some(None) => {
                self.problem(problems, "must be text");
                String::new()
            }
            None => String::new(),
        }
    }

    pub(crate) fn one_of(&self, problems: &mut Problems, allowed: &[&str]) -> String {
        let value = self.text(problems);
        if self.exists() && !allowed.contains(&value.as_str()) {
            let allowed: Vec<String> = allowed.iter().map(ToString::to_string).collect();
            self.problem(
                problems,
                format!("must be one of {}", text::choices(&allowed)),
            );
        }
        value
    }

    /// The items of a required list.
    pub(crate) fn items(&self, problems: &mut Problems) -> Vec<Node<'a>> {
        match self.required(problems, "a list").map(Value::as_array) {
            Some(Some(items)) => items
                .iter()
                .enumerate()
                .map(|(index, item)| {
                    Self::new(self.document, format!("{}[{index}]", self.path), Some(item))
                })
                .collect(),
            Some(None) => {
                self.problem(problems, "must be a list");
                Vec::new()
            }
            None => Vec::new(),
        }
    }

    pub(crate) fn texts(&self, problems: &mut Problems) -> Vec<String> {
        self.items(problems)
            .iter()
            .map(|item| item.text(problems))
            .collect()
    }

    /// The entries of a required table, in document order.
    pub(crate) fn entries(&self, problems: &mut Problems) -> Vec<(String, Node<'a>)> {
        match self.table(problems) {
            Some(table) => table
                .keys()
                .map(|name| (name.clone(), self.at(name)))
                .collect(),
            None => Vec::new(),
        }
    }

    pub(crate) fn table(&self, problems: &mut Problems) -> Option<&'a Map<String, Value>> {
        let value = self.required(problems, "a table")?;
        if value.as_object().is_none() {
            self.problem(problems, "must be a table");
        }
        value.as_object()
    }
}
