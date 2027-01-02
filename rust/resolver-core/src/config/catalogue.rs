//! Exercises and session templates. They depend on the documents only, so a saved setting can
//! never stop the host from recognising an exercise.

use super::collections::{self, Collection};
use super::demands::{self, Demands};
use super::documents::Documents;
use super::exercises::{self, Exercise, NameRules, Ratings};
use super::node::Node;
use super::patterns::{self, Patterns};
use super::problem::{ConfigError, Problems};
use super::role_quality::{self, RoleQuality};
use super::schemes::{self, Schemes};
use super::sessions::{self, Known, Sessions};
use super::taxonomy;
use serde::Serialize;

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Catalogue {
    /// In document order. Everything else refers to an exercise by its id.
    pub exercises: Vec<Exercise>,
    pub names: NameRules,
    pub demands: Demands,
    pub patterns: Patterns,
    pub collections: Vec<Collection>,
    pub schemes: Schemes,
    pub role_quality: RoleQuality,
    pub sessions: Sessions,
}

pub(crate) fn resolve(documents: Documents) -> Result<Catalogue, Vec<ConfigError>> {
    fn root<'a>(documents: Documents<'a>, key: &'a str, problems: &mut Problems) -> Node<'a> {
        Node::new(key, "", documents.required(key, problems))
    }
    let mut problems = Problems::default();
    let problems_in = &mut problems;
    let vocabulary = taxonomy::vocabulary(&root(documents, "taxonomy", problems_in), problems_in);
    let ids = &vocabulary.exercises;
    let demands = demands::read(documents, ids, problems_in);
    let role_quality =
        role_quality::read(&root(documents, "role_quality", problems_in), problems_in);
    let patterns = patterns::read(
        &root(documents, "patterns", problems_in),
        &vocabulary.exercise_patterns,
        problems_in,
    );
    let exercises = exercises::read(
        documents,
        ids,
        &Ratings {
            patterns: &patterns,
            demands: &demands,
            stimulus_rubric: &role_quality.stimulus_rubric,
        },
        problems_in,
    );
    let collections = collections::read(
        &root(documents, "catalogue", problems_in),
        &exercises,
        &patterns,
        problems_in,
    );
    let sessions = sessions::read(
        documents,
        &Known {
            exercises: &exercises,
            ids,
            patterns: &patterns,
            collections: &collections,
        },
        problems_in,
    );
    let catalogue = Catalogue {
        names: exercises::name_rules(documents, ids, problems_in),
        schemes: schemes::read(&root(documents, "schemes", problems_in), ids, problems_in),
        exercises,
        demands,
        patterns,
        collections,
        role_quality,
        sessions,
    };
    problems.finish(catalogue)
}
