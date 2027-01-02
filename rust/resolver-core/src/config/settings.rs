//! Setting definitions: what can be edited, where each default lives and which values are allowed.
//!
//! The definitions are the `settings_registry` document. Nothing here knows an individual
//! setting, a muscle group or an injury region.

use super::documents::{key_for_source, Documents};
use super::problem::Problems;
use super::text;
use serde::Serialize;
use serde_json::{Map, Number, Value};

const REGISTRY: &str = "settings_registry";
const DEFAULTS: &str = "settings_defaults";
/// The defaults document for settings that no other document owns.
const DEFAULTS_SOURCE: &str = "settings-defaults.v1.yaml";
const SCHEMA_VERSION: &str = "1.0.0";
const REQUIRED: [&str; 8] = [
    "key",
    "group",
    "label",
    "kind",
    "source",
    "default_path",
    "class",
    "description",
];
const OPTIONAL: [&str; 6] = [
    "fields",
    "default_where",
    "minimum",
    "maximum",
    "choices",
    "choices_from",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    Bool,
    Int,
    Float,
    Str,
    List,
    Table,
}

impl Kind {
    fn parse(name: &str) -> Option<Self> {
        Some(match name {
            "bool" => Self::Bool,
            "int" => Self::Int,
            "float" => Self::Float,
            "str" => Self::Str,
            "list" => Self::List,
            "table" => Self::Table,
            _ => return None,
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Classification {
    PrescriptionPolicy,
    GuardedSafety,
    Display,
}

impl Classification {
    fn parse(name: &str) -> Option<Self> {
        Some(match name {
            "prescription_policy" => Self::PrescriptionPolicy,
            "guarded_safety" => Self::GuardedSafety,
            "display" => Self::Display,
            _ => return None,
        })
    }
}

/// One editable setting.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SettingDefinition {
    pub key: String,
    pub group: String,
    pub label: String,
    pub kind: Kind,
    pub default: Value,
    pub source: String,
    pub classification: Classification,
    pub description: String,
    pub minimum: Option<Number>,
    pub maximum: Option<Number>,
    pub choices: Vec<String>,
}

impl SettingDefinition {
    /// Why `value` is not allowed for this setting, in words the settings page can show.
    pub(crate) fn check(&self, value: &Value) -> Result<(), String> {
        let key = &self.key;
        let number = match self.kind {
            Kind::Bool if !value.is_boolean() => return Err(format!("{key} must be a boolean")),
            Kind::Str => {
                let Some(text) = value.as_str() else {
                    return Err(format!("{key} must be a string"));
                };
                if !self.choices.is_empty() && !self.choices.iter().any(|choice| choice == text) {
                    return Err(format!(
                        "{key} must be one of {}",
                        text::choices(&self.choices)
                    ));
                }
                return Ok(());
            }
            Kind::Table if !value.is_object() => return Err(format!("{key} must be a table")),
            Kind::List if !value.is_array() => return Err(format!("{key} must be a list")),
            Kind::Bool | Kind::Table | Kind::List => return Ok(()),
            Kind::Int if !is_integer(value) => return Err(format!("{key} must be an integer")),
            Kind::Float if !value.is_number() => return Err(format!("{key} must be a number")),
            Kind::Int | Kind::Float => value.as_f64().unwrap_or(f64::NAN),
        };
        if let Some(minimum) = self.minimum.as_ref().and_then(Number::as_f64) {
            if number < minimum {
                return Err(format!("{key} must be >= {}", text::general(minimum)));
            }
        }
        if let Some(maximum) = self.maximum.as_ref().and_then(Number::as_f64) {
            if number > maximum {
                return Err(format!("{key} must be <= {}", text::general(maximum)));
            }
        }
        Ok(())
    }
}

pub(crate) fn is_integer(value: &Value) -> bool {
    value.is_i64() || value.is_u64()
}

/// The groups that have a landmark setting: those of the shipped volume document. A group that
/// only the local overlay names adds no setting.
pub(crate) fn landmark_groups(documents: Documents, problems: &mut Problems) -> Vec<String> {
    let Some(volume) = documents.required("volume", problems) else {
        return Vec::new();
    };
    keys_of(volume, "volume", "landmarks", problems)
}

fn keys_of(document: &Value, name: &str, field: &str, problems: &mut Problems) -> Vec<String> {
    if let Some(table) = document.get(field).and_then(Value::as_object) {
        table.keys().cloned().collect()
    } else {
        problems.push(name, field, "must be a table");
        Vec::new()
    }
}

/// Every editable setting, in the order the settings page shows them.
pub(crate) fn definitions(
    documents: Documents,
    groups: &[String],
    problems: &mut Problems,
) -> Vec<SettingDefinition> {
    let Some(registry) = documents.required(REGISTRY, problems) else {
        return Vec::new();
    };
    for (name, document) in [
        (REGISTRY, Some(registry)),
        (DEFAULTS, documents.required(DEFAULTS, problems)),
    ] {
        if let Some(document) = document {
            if document.get("schema_version").and_then(Value::as_str) != Some(SCHEMA_VERSION) {
                problems.push(name, "schema_version", format!("must be {SCHEMA_VERSION}"));
            }
        }
    }
    let mut entries: Vec<Value> = list(registry, "settings", problems).to_vec();
    for template in list(registry, "templates", problems) {
        entries.extend(expand(template, documents, groups, problems));
    }
    let mut found: Vec<SettingDefinition> = Vec::with_capacity(entries.len());
    for entry in &entries {
        let Some(definition) = definition(entry, documents, problems) else {
            continue;
        };
        if found.iter().any(|other| other.key == definition.key) {
            problems.push(REGISTRY, &definition.key, "this setting is defined twice");
        } else {
            found.push(definition);
        }
    }
    check_defaults_document(documents, &found, problems);
    found
}

fn list<'a>(document: &'a Value, field: &str, problems: &mut Problems) -> &'a [Value] {
    if let Some(items) = document.get(field).and_then(Value::as_array) {
        items
    } else {
        problems.push(REGISTRY, field, "must be a list");
        &[]
    }
}

/// Expand one template over the groups or regions that configuration declares.
fn expand(
    template: &Value,
    documents: Documents,
    groups: &[String],
    problems: &mut Problems,
) -> Vec<Value> {
    let over = template.get("over").and_then(Value::as_str).unwrap_or("");
    let Some(entry) = template.get("entry").and_then(Value::as_object) else {
        problems.push(
            REGISTRY,
            format!("templates.{over}"),
            "the template has no entry",
        );
        return Vec::new();
    };
    match over {
        "landmark_groups" => {
            let variants = template.get("variants").and_then(Value::as_array);
            let Some(variants) = variants else {
                problems.push(
                    REGISTRY,
                    "templates.landmark_groups",
                    "variants must be a list",
                );
                return Vec::new();
            };
            groups
                .iter()
                .flat_map(|group| {
                    variants.iter().map(move |variant| {
                        let name = variant.get("name").and_then(Value::as_str).unwrap_or("");
                        let tail = variant.get("path").and_then(Value::as_array);
                        fill(
                            entry,
                            &[("group", group), ("name", name)],
                            tail.map_or(&[], Vec::as_slice),
                        )
                    })
                })
                .collect()
        }
        "injury_regions" => {
            let regions = documents
                .0
                .get("injuries")
                .and_then(|document| document.get("regions"))
                .and_then(Value::as_object);
            regions
                .into_iter()
                .flatten()
                .map(|(region, rule)| {
                    let label = rule.get("label").and_then(Value::as_str).unwrap_or(region);
                    fill(entry, &[("region", region), ("region_label", label)], &[])
                })
                .collect()
        }
        _ => {
            problems.push(
                REGISTRY,
                "templates",
                format!("unknown template list '{over}'"),
            );
            Vec::new()
        }
    }
}

fn fill(entry: &Map<String, Value>, names: &[(&str, &str)], tail: &[Value]) -> Value {
    let substitute = |text: &str| {
        names.iter().fold(text.to_string(), |text, (name, value)| {
            text.replace(&format!("{{{name}}}"), value)
        })
    };
    let mut filled = entry.clone();
    for field in ["key", "label", "description"] {
        if let Some(Value::String(text)) = filled.get_mut(field) {
            *text = substitute(text);
        }
    }
    if let Some(Value::Array(path)) = filled.get_mut("default_path") {
        for step in path.iter_mut() {
            if let Value::String(text) = step {
                *text = substitute(text);
            }
        }
        path.extend_from_slice(tail);
    }
    Value::Object(filled)
}

fn definition(
    entry: &Value,
    documents: Documents,
    problems: &mut Problems,
) -> Option<SettingDefinition> {
    let key = entry
        .get("key")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let Some(fields) = entry.as_object() else {
        problems.push(REGISTRY, "settings", "every setting must be a table");
        return None;
    };
    let missing: Vec<&str> = REQUIRED
        .into_iter()
        .filter(|name| fields.get(*name).is_none_or(Value::is_null))
        .collect();
    let unknown: Vec<&str> = fields
        .keys()
        .map(String::as_str)
        .filter(|name| !REQUIRED.contains(name) && !OPTIONAL.contains(name))
        .collect();
    if !missing.is_empty() || !unknown.is_empty() {
        problems.push(
            REGISTRY,
            key,
            format!(
                "missing [{}], unknown [{}]",
                missing.join(", "),
                unknown.join(", ")
            ),
        );
        return None;
    }
    let text = |name: &str| fields[name].as_str().unwrap_or("").to_string();
    let (kind, class, source) = (text("kind"), text("class"), text("source"));
    let (Some(kind), Some(classification), Some(document)) = (
        Kind::parse(&kind),
        Classification::parse(&class),
        key_for_source(&source),
    ) else {
        problems.push(
            REGISTRY,
            key,
            format!("bad kind, class or source ('{kind}', '{class}', '{source}')"),
        );
        return None;
    };
    let body = documents.required(document, problems)?;
    let Some(default) = default_value(body, fields).and_then(|value| coerce(kind, value)) else {
        problems.push(
            document,
            key,
            format!(
                "the default of this setting is missing: {}",
                default_place(fields)
            ),
        );
        return None;
    };
    let choices = if fields.get("choices_from").and_then(Value::as_str) == Some("injury_regions") {
        let injuries = documents.required("injuries", problems)?;
        keys_of(injuries, "injuries", "regions", problems)
    } else {
        let listed = fields.get("choices").and_then(Value::as_array);
        listed
            .into_iter()
            .flatten()
            .filter_map(|choice| choice.as_str().map(str::to_string))
            .collect()
    };
    let bound = |name: &str| match fields.get(name) {
        Some(Value::Number(number)) => Some(number.clone()),
        _ => None,
    };
    let definition = SettingDefinition {
        group: text("group"),
        label: text("label"),
        description: text("description"),
        minimum: bound("minimum"),
        maximum: bound("maximum"),
        key,
        kind,
        default,
        source,
        classification,
        choices,
    };
    if let Err(message) = definition.check(&definition.default) {
        problems.push(document, &definition.key, message);
    }
    Some(definition)
}

/// Follow `default_path`, then apply `default_where` and `fields`.
fn default_value(document: &Value, entry: &Map<String, Value>) -> Option<Value> {
    let mut node = document;
    for step in entry["default_path"].as_array()? {
        node = match step {
            // A table picks the list item that has those fields.
            Value::Object(wanted) => node.as_array()?.iter().find(|item| {
                wanted
                    .iter()
                    .all(|(name, value)| item.get(name) == Some(value))
            })?,
            Value::String(name) => node.get(name)?,
            Value::Number(index) => node.get(usize::try_from(index.as_u64()?).ok()?)?,
            _ => return None,
        };
    }
    let mut value = node.clone();
    if let Some(flag) = entry.get("default_where").and_then(Value::as_array) {
        let [section, flag] = flag.as_slice() else {
            return None;
        };
        let (section, flag) = (section.as_str()?, flag.as_str()?);
        let mut marked = value.as_object()?.iter().filter(|(_, item)| {
            item.get(section).and_then(|part| part.get(flag)) == Some(&Value::Bool(true))
        });
        let name = marked.next()?.0.clone();
        if marked.next().is_some() {
            return None;
        }
        value = Value::String(name);
    }
    if let Some(fields) = entry.get("fields").and_then(Value::as_array) {
        let table = value.as_object()?;
        let mut kept = Map::new();
        for field in fields {
            let field = field.as_str()?;
            kept.insert(field.to_string(), table.get(field)?.clone());
        }
        value = Value::Object(kept);
    }
    (!value.is_null()).then_some(value)
}

/// Where a default is read, as a reader of the document would write it.
fn default_place(entry: &Map<String, Value>) -> String {
    let word = |value: &Value| value.as_str().map_or(value.to_string(), str::to_string);
    let listed = |name: &str| {
        entry
            .get(name)
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
    };
    let steps: Vec<String> = listed("default_path")
        .map(|step| match step {
            Value::Object(wanted) => wanted.values().map(word).collect::<Vec<_>>().join("/"),
            other => word(other),
        })
        .collect();
    let fields: Vec<String> = listed("fields").map(word).collect();
    match (steps.is_empty(), fields.is_empty()) {
        (_, true) => steps.join("."),
        (true, false) => format!("one of {}", fields.join(", ")),
        (false, false) => format!("{} or one of {}", steps.join("."), fields.join(", ")),
    }
}

/// A whole number in a `float` setting reads as a float, so a saved plan always shows one form.
fn coerce(kind: Kind, value: Value) -> Option<Value> {
    match kind {
        Kind::Float => value.as_f64().and_then(Number::from_f64).map(Value::Number),
        _ => Some(value),
    }
}

/// The defaults document must hold exactly the settings that name it as their source.
fn check_defaults_document(
    documents: Documents,
    definitions: &[SettingDefinition],
    problems: &mut Problems,
) {
    let Some(document) = documents.0.get(DEFAULTS) else {
        return;
    };
    for key in keys_of(document, DEFAULTS, "defaults", problems) {
        let known = definitions
            .iter()
            .any(|setting| setting.source == DEFAULTS_SOURCE && setting.key == key);
        if !known {
            problems.push(DEFAULTS, key, "no setting is defined for this default");
        }
    }
}
