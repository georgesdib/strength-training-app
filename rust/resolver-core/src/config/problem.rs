//! Configuration errors, collected rather than thrown one at a time.

use serde::{Deserialize, Serialize};

/// One thing wrong with the configuration, and where it is.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConfigError {
    /// Document key (`volume`, `thresholds`, ...), or `settings_profile` for a saved setting.
    pub document: String,
    /// Dotted path inside the document, or the setting's key.
    pub key: String,
    pub message: String,
}

/// Every error found so far. Readers push here and return a placeholder, so one pass reports all
/// of them; [`Problems::finish`] guarantees that no placeholder leaves the module.
#[derive(Debug, Default)]
pub(crate) struct Problems(Vec<ConfigError>);

impl Problems {
    pub(crate) fn push(
        &mut self,
        document: impl Into<String>,
        key: impl Into<String>,
        message: impl Into<String>,
    ) {
        let error = ConfigError {
            document: document.into(),
            key: key.into(),
            message: message.into(),
        };
        if !self.0.contains(&error) {
            self.0.push(error);
        }
    }

    pub(crate) fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    pub(crate) fn into_errors(self) -> Vec<ConfigError> {
        self.0
    }

    pub(crate) fn finish<T>(self, value: T) -> Result<T, Vec<ConfigError>> {
        if self.0.is_empty() {
            Ok(value)
        } else {
            Err(self.0)
        }
    }
}
