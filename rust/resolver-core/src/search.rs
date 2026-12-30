//! Exhaustive search over complete assignments, with pruning.
//!
//! The search space is the product of dwell-ordered pools, one choice
//! per *unit*: a slot, or a choose-one group (exactly one alternative
//! slot, with its own scheme and pool, is emitted). Units are assigned
//! most-constrained-first (fewest options, ties by template order —
//! template order is structural session shape, not candidate order)
//! and the order is recorded in diagnostics. Options within a unit
//! are tried in dwell-rank order (choose-one rank ties by the seeded
//! candidate draw, then canonical ids), so the first complete
//! assignment found is already a strong best-so-far if the node
//! budget binds. Seeded ordering therefore also decides which
//! best-so-far a binding budget returns; the exhaustive winner only
//! changes on exact hierarchy/rank ties at a fixed seed, via the seeded
//! assignment tie key in the evaluator core. Because rank cost derives
//! from the seeded ordering, a different seed can change the winner when
//! all components above rank cost tie.
//!
//! Pruning, all sound (never removes the winner):
//!
//! - **Spinal:** the running scaled total (distinct exercises, set/intensity band factors
//!   only) plus already-spent must stay within the cap; a candidate
//!   with unknown spinal cost is pruned because feasibility cannot be
//!   proved for it.
//! - **Required-pattern feasibility:** required patterns must remain
//!   matchable to distinct units, counting assigned covering units
//!   and unassigned units that still have a covering option.
//! - **Lexicographic bounding:** if even the optimistic band/top-set
//!   prefix (band reachable given remaining units' set ranges;
//!   top-set not certainly penalised) ranks below the best-so-far's
//!   prefix, no completion can win, because later hierarchy components
//!   cannot overcome a prefix deficit. When the optimistic prefix
//!   only ties the best-so-far, an optimistic role-class vector is
//!   compared too: exact classes where they are already determined
//!   (assigned main criteria; secondary complementarity once the main
//!   lift is assigned; per-criterion maxima over an unassigned main
//!   unit's options) and scale maxima elsewhere, ignoring the
//!   interactions (coverage, redundancy, volume) that can only lower
//!   the actual classes. Component-wise optimism makes the vector
//!   lexicographically at least any completion's, so pruning when it
//!   ranks below the best-so-far is sound. The bound is skipped when
//!   a unit could emit more than one role (its role-vector shape is
//!   not fixed) or shapes differ from the best-so-far's.
//!
//! Leaves are compared by the evaluator's allocation-light
//! [`evaluator::KeyCore`]; the winning assignment is re-evaluated in
//! full by the caller for its breakdown. Measured on synthetic
//! empty-history exporter documents (62–92 candidates, 7–10 units):
//! exhaustive search is 0.11M–6.57M nodes, so the default 200,000
//! node budget binds on three of four session types (release build
//! ~0.3–0.5 s to the budget) — but the dwell-ordered best-so-far
//! matched the exhaustive winner in all four. The role bound pruned
//! nothing there: with no history every main candidate shares the
//! neutral classes, so nothing differentiates subtrees until deep
//! nodes. With real history (specificity/exposure/suitability
//! spread) it bites earlier. The right budget is a P3 corpus
//! measurement, not a P1 guess.
//!
//! The node budget is a safety valve, not a search strategy: when it
//! binds, the search stops, reports `budget_bound`, and returns the
//! best-so-far (or typed `search_budget_exhausted` infeasibility when
//! no complete assignment was reached). Beam search remains only a
//! bounded fallback if exhaustive proves intractable (issue #80).

use std::collections::BTreeMap;

use std::cmp::Ordering;

use rayon::iter::{IntoParallelRefIterator, ParallelIterator};

use crate::dwell;
use crate::evaluator::{self, BandGate, KeyCore, Prepared, RoleClasses, TopSetGate, EPSILON};
use crate::input::{ResolverInput, Role, TopSetIntent};
use crate::output::SearchStats;
use crate::role_quality::{self, Chosen};

/// Leaf children of one penultimate node below this count are keyed
/// serially; larger batches use the Rayon pool. The leaf key is pure,
/// so this changes only time, never search results or statistics.
const PARALLEL_LEAF_THRESHOLD: usize = 4;

/// One assignable option: a candidate in a slot, with its dwell rank.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Choice {
    /// Index into `input.slots`.
    pub slot_index: usize,
    /// Index into that slot's candidate pool.
    pub candidate_index: usize,
    /// Dwell rank within the slot (0-based).
    pub rank: u32,
}

/// One search unit: a single slot, or a choose-one group whose options
/// span its alternative slots (exactly one option is chosen, so
/// exactly one alternative is emitted).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unit {
    /// Slot id, or choose-one group id.
    pub id: String,
    /// Slot indices this unit can emit (one for a plain slot).
    pub slot_indices: Vec<usize>,
    /// Options in dwell-rank order (choose-one ties by seeded draw).
    pub options: Vec<Choice>,
    /// Template position of the unit's first slot.
    pub template_position: usize,
}

/// Build search units from dwell-ordered pools. Units with no options
/// are included (empty `options`) so the caller can apply the
/// essential/non-essential empty-pool rules; the search itself only
/// receives units with options.
#[must_use]
pub fn build_units(input: &ResolverInput, ordered: &[Vec<usize>], seed: u64) -> Vec<Unit> {
    let group_of: BTreeMap<usize, usize> = input
        .choose_one_groups
        .iter()
        .enumerate()
        .flat_map(|(group_index, group)| {
            group.slot_ids.iter().filter_map(move |slot_id| {
                input
                    .slots
                    .iter()
                    .position(|slot| &slot.id == slot_id)
                    .map(|slot_index| (slot_index, group_index))
            })
        })
        .collect();

    let options_for = |slot_index: usize| -> Vec<Choice> {
        ordered[slot_index]
            .iter()
            .enumerate()
            .map(|(rank, &candidate_index)| Choice {
                slot_index,
                candidate_index,
                #[allow(clippy::cast_possible_truncation)]
                rank: rank as u32,
            })
            .collect()
    };

    let mut units = Vec::new();
    let mut emitted_groups: Vec<usize> = Vec::new();
    for (slot_index, slot) in input.slots.iter().enumerate() {
        match group_of.get(&slot_index) {
            None => units.push(Unit {
                id: slot.id.clone(),
                slot_indices: vec![slot_index],
                options: options_for(slot_index),
                template_position: slot_index,
            }),
            Some(&group_index) => {
                if emitted_groups.contains(&group_index) {
                    continue;
                }
                emitted_groups.push(group_index);
                let group = &input.choose_one_groups[group_index];
                let slot_indices: Vec<usize> = group
                    .slot_ids
                    .iter()
                    .filter_map(|slot_id| input.slots.iter().position(|slot| &slot.id == slot_id))
                    .collect();
                let mut options: Vec<Choice> = slot_indices
                    .iter()
                    .flat_map(|&index| options_for(index))
                    .collect();
                // Rank first, known history next, then the seeded
                // candidate draw keyed by group and exercise, then
                // canonical ids: alternative order in the document
                // never decides.
                options.sort_by(|a, b| {
                    let slot_a = &input.slots[a.slot_index];
                    let slot_b = &input.slots[b.slot_index];
                    let cand_a = &slot_a.candidates[a.candidate_index];
                    let cand_b = &slot_b.candidates[b.candidate_index];
                    a.rank
                        .cmp(&b.rank)
                        .then_with(|| {
                            cand_b
                                .last_choice_date
                                .is_some()
                                .cmp(&cand_a.last_choice_date.is_some())
                        })
                        .then_with(|| {
                            dwell::candidate_unit(seed, &group.id, &cand_b.exercise_id)
                                .partial_cmp(&dwell::candidate_unit(
                                    seed,
                                    &group.id,
                                    &cand_a.exercise_id,
                                ))
                                .unwrap_or(Ordering::Equal)
                        })
                        .then_with(|| slot_a.id.cmp(&slot_b.id))
                        .then_with(|| cand_a.exercise_id.cmp(&cand_b.exercise_id))
                });
                units.push(Unit {
                    id: group.id.clone(),
                    slot_indices,
                    options,
                    template_position: slot_index,
                });
            }
        }
    }
    units
}

/// Search outcome: best feasible assignment found, if any, plus stats.
#[derive(Debug)]
pub struct SearchResult {
    /// Winning choices (template order) and their quality core. The
    /// caller re-evaluates in full for the breakdown.
    pub best: Option<(Vec<Choice>, KeyCore)>,
    /// Effort, budget and pruning statistics for diagnostics.
    pub stats: SearchStats,
    /// Unit ids in assignment order (most-constrained-first).
    pub order: Vec<String>,
}

/// Best-so-far assignment: choices, quality core, stable pairs.
type BestSoFar = (Vec<Choice>, KeyCore, Vec<(String, String)>);

/// Result of the option-level spinal check shared by the recursive
/// loop and the leaf frontier.
#[derive(Debug, Clone, Copy)]
struct SpinalCheck {
    /// Scaled marginal contribution beyond the charged ancestors.
    marginal: f64,
    /// Candidate cost charged for this exercise.
    base: f64,
    /// Exposure intensity after merging with the charged ancestors.
    merged_intensity: Option<f64>,
    /// Previous intensity of the charged entry, restored after recursion.
    prev_intensity: Option<f64>,
    /// Whether the ancestor must push and pop this exercise.
    newly_charged: bool,
}

struct Searcher<'a> {
    input: &'a ResolverInput,
    units: &'a [Unit],
    /// Unit indices in assignment order.
    order: Vec<usize>,
    /// Suffix min/max managed session sets from each depth.
    suffix_min_sets: Vec<f64>,
    suffix_max_sets: Vec<f64>,
    /// Done volume over constrained groups (band-gate base).
    done_total: f64,
    /// Template-first main slot index, for the top-set bound.
    first_main_slot: Option<usize>,
    /// Evaluator facts computed once for every leaf.
    prepared: Prepared,
    /// Unit indices in template order, for the role-class bound.
    template_units: Vec<usize>,
    /// Role every option of a unit emits, when fixed; `None` when a
    /// choose-one unit could emit more than one role.
    unit_roles: Vec<Option<Role>>,
    /// Per unit, per main criterion: best exact class over its
    /// options (empty unless the unit is a fixed main unit).
    main_class_maxima: Vec<Vec<i32>>,
    /// Best-so-far: choices, quality core, stable-order pairs.
    best: Option<BestSoFar>,
    stats: SearchStats,
    required_any_cover: Vec<Vec<bool>>,
    required_adjacency: Vec<Vec<usize>>,
    required_matched: Vec<Option<usize>>,
    required_seen: Vec<bool>,
    /// Leaf-batch size at which keys are evaluated through Rayon.
    leaf_parallel_threshold: usize,
}

impl<'a> Searcher<'a> {
    fn managed_sets(&self, choice: Choice) -> f64 {
        let slot = &self.input.slots[choice.slot_index];
        let candidate = &slot.candidates[choice.candidate_index];
        match &candidate.volume_target_key {
            Some(key)
                if self
                    .input
                    .constraints
                    .volume
                    .groups
                    .iter()
                    .any(|group| &group.group == key) =>
            {
                f64::from(slot.scheme.sets)
            }
            _ => 0.0,
        }
    }

    /// Check one option's spinal feasibility against the charged
    /// ancestors. `None` means unknown cost or over cap; both callers
    /// increment `pruned_spinal`.
    fn spinal_check(
        &self,
        option: Choice,
        spinal_session_total: f64,
        charged: &[(String, f64, u32, Option<f64>)],
    ) -> Option<SpinalCheck> {
        let slot = &self.input.slots[option.slot_index];
        let candidate = &slot.candidates[option.candidate_index];
        let base = candidate.spinal_cost?;
        // Spinal pruning (scaled, issue #105): marginal is the
        // increase in the exercise's scaled contribution when this
        // slot's sets/intensity aggregate into its exposure.
        let prior = charged
            .iter()
            .find(|(id, ..)| id == &candidate.exercise_id)
            .map(|(_, b, sets, intensity)| (*b, *sets, *intensity));
        let (prev_sets, prev_intensity, prev_contrib) = match prior {
            Some((b, sets, intensity)) => (
                sets,
                intensity,
                evaluator::spinal_contribution(self.input, b, sets, intensity),
            ),
            None => (0, None, 0.0),
        };
        let intensity = candidate
            .exposure
            .as_ref()
            .and_then(|e| e.intensity)
            .or_else(|| {
                slot.scheme.rir_low.map(|rir| {
                    crate::loads::epley_fraction(
                        crate::programme::final_reps(slot, candidate).0,
                        rir,
                    )
                })
            });
        let merged_intensity = match (prev_intensity, intensity) {
            (Some(a), Some(b)) => Some(a.max(b)),
            (a, b) => a.or(b),
        };
        let marginal = evaluator::spinal_contribution(
            self.input,
            base,
            prev_sets + slot.scheme.sets,
            merged_intensity,
        ) - prev_contrib;
        if self.input.constraints.spinal.spent + spinal_session_total + marginal
            > self.input.constraints.spinal.cap + EPSILON
        {
            return None;
        }
        Some(SpinalCheck {
            marginal,
            base,
            merged_intensity,
            prev_intensity,
            newly_charged: prior.is_none(),
        })
    }

    /// Required patterns still matchable to distinct units?
    fn required_feasible(&mut self, assigned: &[Option<Choice>]) -> bool {
        let required = &self.input.constraints.required_patterns;
        if required.is_empty() {
            return true;
        }
        for (pattern_index, pattern) in required.iter().enumerate() {
            let adjacency = &mut self.required_adjacency[pattern_index];
            adjacency.clear();
            for unit_index in 0..self.units.len() {
                let covered = match assigned[unit_index] {
                    Some(choice) => evaluator::covers(
                        &self.input.slots[choice.slot_index].candidates[choice.candidate_index],
                        pattern,
                    ),
                    None => self.required_any_cover[pattern_index][unit_index],
                };
                if covered {
                    adjacency.push(unit_index);
                }
            }
        }
        evaluator::max_matching_feasible(
            &self.required_adjacency,
            self.units.len(),
            &mut self.required_matched,
            &mut self.required_seen,
        )
    }

    /// Optimistic band/top-set prefix from this partial assignment.
    fn optimistic_prefix(
        &self,
        depth: usize,
        assigned: &[Option<Choice>],
        managed_sets_so_far: f64,
    ) -> (BandGate, TopSetGate) {
        let volume = &self.input.constraints.volume;
        let band = if volume.groups.is_empty()
            || volume.groups.iter().map(|g| g.target_sets).sum::<f64>() <= 0.0
        {
            BandGate::Inside
        } else {
            let low_possible = self.done_total + managed_sets_so_far + self.suffix_min_sets[depth];
            // Under-MEV additions can raise the managed total beyond
            // template sets (issue #96); the bound must stay optimistic.
            let high_possible = self.done_total
                + managed_sets_so_far
                + self.suffix_max_sets[depth]
                + crate::programme::max_managed_added_sets(self.input);
            if high_possible >= volume.band_low_total_sets - EPSILON
                && low_possible <= volume.band_high_total_sets + EPSILON
            {
                BandGate::Inside
            } else {
                BandGate::Outside
            }
        };
        let top_set = if self.input.constraints.top_set.intent == TopSetIntent::Required
            && self.certainly_top_set_blocked(assigned)
        {
            TopSetGate::RequiredUnsatisfied
        } else {
            TopSetGate::NeutralOrSatisfied
        };
        (band, top_set)
    }

    /// Whether the template-first main slot is certainly filled by a
    /// candidate whose supplied top-set fact is false.
    fn certainly_top_set_blocked(&self, assigned: &[Option<Choice>]) -> bool {
        let Some(main_slot) = self.first_main_slot else {
            return false;
        };
        let assigned_main = assigned
            .iter()
            .flatten()
            .find(|choice| choice.slot_index == main_slot);
        match assigned_main {
            Some(choice) => {
                self.input.slots[choice.slot_index].candidates[choice.candidate_index]
                    .top_set_would_apply
                    == Some(false)
            }
            None => {
                // The unit holding the first main slot can only emit
                // that slot, and every option is a supplied false.
                self.units.iter().enumerate().any(|(unit_index, unit)| {
                    assigned[unit_index].is_none()
                        && unit.slot_indices == [main_slot]
                        && !unit.options.is_empty()
                        && unit.options.iter().all(|choice| {
                            self.input.slots[choice.slot_index].candidates[choice.candidate_index]
                                .top_set_would_apply
                                == Some(false)
                        })
                })
            }
        }
    }

    fn chosen_for(input: &'a ResolverInput, choice: Choice) -> Chosen<'a> {
        Chosen {
            slot: &input.slots[choice.slot_index],
            candidate: &input.slots[choice.slot_index].candidates[choice.candidate_index],
            rank: choice.rank,
        }
    }

    /// Optimistic role-class vector for a partial assignment, or
    /// `None` when a unit's role shape is not fixed. Exact where
    /// determined, scale maxima where interactions with unassigned
    /// units could still lower the actual class — see module docs.
    fn optimistic_role_classes(&self, assigned: &[Option<Choice>]) -> Option<RoleClasses> {
        // Assigned choices in template order, for exact
        // complementarity once the template-first main unit is in.
        let mut assigned_chosen: Vec<(usize, Chosen<'_>)> = self
            .template_units
            .iter()
            .filter_map(|&unit_index| {
                assigned[unit_index]
                    .map(|choice| (unit_index, Self::chosen_for(self.input, choice)))
            })
            .collect();
        assigned_chosen.sort_by_key(|(_, chosen)| {
            self.input
                .slots
                .iter()
                .position(|slot| slot.id == chosen.slot.id)
                .unwrap_or(usize::MAX)
        });
        let first_main_unit = self.template_units.iter().copied().find(|&unit_index| {
            assigned[unit_index].map_or(self.unit_roles[unit_index], |choice| {
                Some(self.input.slots[choice.slot_index].role)
            }) == Some(Role::Main)
        });
        let main_known = first_main_unit.is_some_and(|unit_index| assigned[unit_index].is_some());
        let assigned_only: Vec<Chosen<'_>> =
            assigned_chosen.iter().map(|(_, chosen)| *chosen).collect();

        let mut classes = RoleClasses::empty_for_order(self.prepared.role_order());
        for &unit_index in &self.template_units {
            let role = match assigned[unit_index] {
                Some(choice) => self.input.slots[choice.slot_index].role,
                None => self.unit_roles[unit_index]?,
            };
            if role == Role::Power {
                continue;
            }
            let role_index = self.prepared.role_index(role);
            let criteria = self.prepared.criteria(role);
            for (criterion_index, criterion) in criteria.iter().enumerate() {
                let value = match assigned[unit_index] {
                    Some(choice) if role == Role::Main => role_quality::main_criterion_class(
                        &self.input.settings.role_quality,
                        Self::chosen_for(self.input, choice),
                        criterion,
                    ),
                    Some(_)
                        if role == Role::Secondary
                            && criterion == "complementarity"
                            && main_known =>
                    {
                        let position = assigned_chosen
                            .iter()
                            .position(|(assigned_unit, _)| *assigned_unit == unit_index)
                            .expect("assigned unit is in assigned_chosen");
                        role_quality::complementarity_class(
                            &self.input.settings.role_quality,
                            &assigned_only,
                            position,
                        )
                    }
                    None if role == Role::Main => {
                        self.main_class_maxima[unit_index][criterion_index]
                    }
                    _ => role_quality::criterion_max(&self.input.settings.role_quality, criterion),
                };
                classes.push_at(role_index, value);
            }
        }
        Some(classes)
    }

    /// Evaluate a complete assignment and keep it if it beats
    /// the best-so-far (core — including the seeded tie key — first,
    /// canonical order only on an exact core tie).
    fn record_leaf(&mut self, assigned: &[Option<Choice>]) {
        self.stats.assignments_evaluated += 1;
        let (choices, chosen) = self.leaf_choices(assigned);
        // Required coverage is already proved by the pruning
        // check at this node, so the leaf key may assume it.
        let core = evaluator::key_core_unchecked(&self.prepared, self.input, &chosen);
        self.consider_leaf(choices, &chosen, core);
    }

    /// Canonical assignment and borrowed chosen pairs for one leaf.
    fn leaf_choices(&self, assigned: &[Option<Choice>]) -> (Vec<Choice>, Vec<Chosen<'a>>) {
        let mut choices: Vec<Choice> = assigned.iter().flatten().copied().collect();
        choices.sort_by_key(|choice| choice.slot_index);
        let chosen = choices
            .iter()
            .map(|&choice| Self::chosen_for(self.input, choice))
            .collect();
        (choices, chosen)
    }

    /// Fold one leaf key into best-so-far. The key was computed either
    /// by `record_leaf` or by a parallel leaf batch; the fold stays in
    /// assignment order so ties and the returned assignment are
    /// identical to the sequential search.
    fn consider_leaf(
        &mut self,
        choices: Vec<Choice>,
        chosen: &[Chosen<'a>],
        core: Option<KeyCore>,
    ) {
        let Some(core) = core else {
            return;
        };
        let better = match &self.best {
            None => true,
            Some((_, best_core, best_stable)) => match core.cmp(best_core) {
                Ordering::Greater => true,
                Ordering::Less => false,
                // Exact core tie (seeded hash included): smaller
                // canonical assignment wins.
                Ordering::Equal => {
                    let mut pairs: Vec<(&str, &str)> = chosen
                        .iter()
                        .map(|chosen| {
                            (
                                chosen.slot.id.as_str(),
                                chosen.candidate.exercise_id.as_str(),
                            )
                        })
                        .collect();
                    pairs.sort_unstable();
                    pairs.iter().copied().cmp(
                        best_stable
                            .iter()
                            .map(|(slot, exercise)| (slot.as_str(), exercise.as_str())),
                    ) == Ordering::Less
                }
            },
        };
        if better {
            let mut stable: Vec<(String, String)> = chosen
                .iter()
                .map(|chosen| (chosen.slot.id.clone(), chosen.candidate.exercise_id.clone()))
                .collect();
            stable.sort();
            self.best = Some((choices, core, stable));
        }
    }

    /// Evaluate the leaf children of a penultimate node. Node and leaf
    /// accounting, spinal/required pruning and option order match the
    /// recursive path exactly; only the pure key computation for the
    /// collected leaves runs in parallel. The frontier is folded into
    /// best-so-far in option order afterwards.
    fn dfs_leaves(
        &mut self,
        depth: usize,
        assigned: &mut [Option<Choice>],
        spinal_session_total: f64,
        charged: &[(String, f64, u32, Option<f64>)],
    ) {
        let unit_index = self.order[depth];
        let option_count = self.units[unit_index].options.len();
        let mut leaves: Vec<(Vec<Choice>, Vec<Chosen<'a>>)> = Vec::new();
        for option_index in 0..option_count {
            let option = self.units[unit_index].options[option_index];
            if self.stats.budget_bound {
                break;
            }
            // Same spinal check as the recursive loop. The child is a
            // leaf, so the charged exposure never needs updating.
            if self
                .spinal_check(option, spinal_session_total, charged)
                .is_none()
            {
                self.stats.pruned_spinal += 1;
                continue;
            }
            if self.stats.nodes_visited >= self.stats.node_budget {
                self.stats.budget_bound = true;
                break;
            }
            self.stats.nodes_visited += 1;
            assigned[unit_index] = Some(option);
            if !self.required_feasible(assigned) {
                self.stats.pruned_required_pattern += 1;
                assigned[unit_index] = None;
                continue;
            }
            self.stats.assignments_evaluated += 1;
            let (choices, chosen) = self.leaf_choices(assigned);
            leaves.push((choices, chosen));
            assigned[unit_index] = None;
        }
        self.evaluate_leaf_batch(leaves);
    }

    /// Evaluate collected leaf keys (in parallel when the batch is worth
    /// it), then fold them into best-so-far in option order.
    fn evaluate_leaf_batch(&mut self, leaves: Vec<(Vec<Choice>, Vec<Chosen<'a>>)>) {
        if leaves.is_empty() {
            return;
        }
        let cores: Vec<Option<KeyCore>> = if leaves.len() >= self.leaf_parallel_threshold {
            let prepared = &self.prepared;
            let input = self.input;
            leaves
                .par_iter()
                .map(|(_, chosen)| evaluator::key_core_unchecked(prepared, input, chosen))
                .collect()
        } else {
            leaves
                .iter()
                .map(|(_, chosen)| {
                    evaluator::key_core_unchecked(&self.prepared, self.input, chosen)
                })
                .collect()
        };
        for ((choices, chosen), core) in leaves.into_iter().zip(cores) {
            self.consider_leaf(choices, &chosen, core);
        }
    }

    /// Lexicographic bound: prune when even the optimistic prefix
    /// (or, on a prefix tie, optimistic role classes) cannot beat
    /// the best-so-far.
    fn bound_prunes(
        &mut self,
        depth: usize,
        assigned: &[Option<Choice>],
        managed_sets_so_far: f64,
    ) -> bool {
        if let Some((_, best_core, _)) = &self.best {
            let optimistic = self.optimistic_prefix(depth, assigned, managed_sets_so_far);
            let best_prefix = (best_core.band, best_core.top_set);
            if optimistic < best_prefix {
                self.stats.pruned_bound += 1;
                return true;
            }
            if optimistic == best_prefix {
                if let Some(optimistic_roles) = self.optimistic_role_classes(assigned) {
                    let best_roles = &best_core.role_classes;
                    if optimistic_roles
                        .ordered
                        .iter()
                        .map(Vec::len)
                        .eq(best_roles.ordered.iter().map(Vec::len))
                        && optimistic_roles < *best_roles
                    {
                        self.stats.pruned_bound += 1;
                        return true;
                    }
                }
            }
        }
        false
    }

    #[allow(clippy::too_many_lines)] // spinal marginal aggregation inline
    fn dfs(
        &mut self,
        depth: usize,
        assigned: &mut Vec<Option<Choice>>,
        spinal_session_total: f64,
        charged: &mut Vec<(String, f64, u32, Option<f64>)>,
        managed_sets_so_far: f64,
    ) {
        if self.stats.nodes_visited >= self.stats.node_budget {
            self.stats.budget_bound = true;
            return;
        }
        self.stats.nodes_visited += 1;

        if !self.required_feasible(assigned) {
            self.stats.pruned_required_pattern += 1;
            return;
        }
        if depth == self.order.len() {
            self.record_leaf(assigned);
            return;
        }

        if self.bound_prunes(depth, assigned, managed_sets_so_far) {
            return;
        }

        if depth + 1 == self.order.len() {
            self.dfs_leaves(depth, assigned, spinal_session_total, charged);
            return;
        }

        let unit_index = self.order[depth];
        let option_count = self.units[unit_index].options.len();
        for option_index in 0..option_count {
            let option = self.units[unit_index].options[option_index];
            if self.stats.budget_bound {
                return;
            }
            let Some(spinal) = self.spinal_check(option, spinal_session_total, charged) else {
                self.stats.pruned_spinal += 1;
                continue;
            };
            let candidate = &self.input.slots[option.slot_index].candidates[option.candidate_index];
            let slot = &self.input.slots[option.slot_index];
            let newly_charged = spinal.newly_charged;
            if newly_charged {
                charged.push((
                    candidate.exercise_id.clone(),
                    spinal.base,
                    slot.scheme.sets,
                    spinal.merged_intensity,
                ));
            } else if let Some(entry) = charged
                .iter_mut()
                .find(|(id, ..)| id == &candidate.exercise_id)
            {
                entry.2 += slot.scheme.sets;
                entry.3 = spinal.merged_intensity;
            }
            assigned[unit_index] = Some(option);
            self.dfs(
                depth + 1,
                assigned,
                spinal_session_total + spinal.marginal,
                charged,
                managed_sets_so_far + self.managed_sets(option),
            );
            assigned[unit_index] = None;
            if newly_charged {
                charged.pop();
            } else if let Some(entry) = charged
                .iter_mut()
                .find(|(id, ..)| id == &candidate.exercise_id)
            {
                entry.2 -= slot.scheme.sets;
                entry.3 = spinal.prev_intensity;
            }
        }
    }
}

/// Bound precomputation: fixed unit roles, per-main-unit criterion
/// maxima, and unit indices in template order.
fn bound_precomputation(
    input: &ResolverInput,
    units: &[Unit],
    prepared: &Prepared,
) -> (Vec<Option<Role>>, Vec<Vec<i32>>, Vec<usize>) {
    let unit_roles: Vec<Option<Role>> = units
        .iter()
        .map(|unit| {
            let mut roles = unit
                .options
                .iter()
                .map(|choice| input.slots[choice.slot_index].role);
            match roles.next() {
                Some(role) if roles.all(|other| other == role) => Some(role),
                _ => None,
            }
        })
        .collect();
    let main_class_maxima: Vec<Vec<i32>> = units
        .iter()
        .zip(&unit_roles)
        .map(|(unit, role)| {
            if *role != Some(Role::Main) {
                return Vec::new();
            }
            prepared
                .criteria(Role::Main)
                .iter()
                .map(|criterion| {
                    unit.options
                        .iter()
                        .map(|choice| {
                            role_quality::main_criterion_class(
                                &input.settings.role_quality,
                                Chosen {
                                    slot: &input.slots[choice.slot_index],
                                    candidate: &input.slots[choice.slot_index].candidates
                                        [choice.candidate_index],
                                    rank: choice.rank,
                                },
                                criterion,
                            )
                        })
                        .max()
                        .unwrap_or(role_quality::NEUTRAL)
                })
                .collect()
        })
        .collect();
    let mut template_units: Vec<usize> = (0..units.len()).collect();
    template_units.sort_by_key(|&unit_index| units[unit_index].template_position);
    (unit_roles, main_class_maxima, template_units)
}

/// Run the exhaustive search over `units` (all with at least one
/// option; empty-unit rules are the caller's).
#[must_use]
#[allow(clippy::too_many_lines)] // search setup and the DFS hot loop share one explicit state
pub fn search(input: &ResolverInput, units: &[Unit], seed: u64) -> SearchResult {
    search_with_leaf_threshold(input, units, seed, PARALLEL_LEAF_THRESHOLD)
}

/// `search` with an explicit parallel-leaf threshold. Production uses
/// [`PARALLEL_LEAF_THRESHOLD`]; tests compare a fully parallel and a
/// fully serial fold to prove they return the same result.
#[must_use]
#[allow(clippy::too_many_lines)] // search setup and the DFS hot loop share one explicit state
fn search_with_leaf_threshold(
    input: &ResolverInput,
    units: &[Unit],
    seed: u64,
    leaf_parallel_threshold: usize,
) -> SearchResult {
    let mut order: Vec<usize> = (0..units.len()).collect();
    order.sort_by_key(|&unit_index| {
        (
            units[unit_index].options.len(),
            units[unit_index].template_position,
        )
    });

    // Suffix managed-set ranges in assignment order, for the bound.
    let mut suffix_min_sets = vec![0.0; order.len() + 1];
    let mut suffix_max_sets = vec![0.0; order.len() + 1];
    for depth in (0..order.len()).rev() {
        let unit = &units[order[depth]];
        let managed: Vec<f64> = unit
            .options
            .iter()
            .map(|choice| {
                let slot = &input.slots[choice.slot_index];
                let candidate = &slot.candidates[choice.candidate_index];
                match &candidate.volume_target_key {
                    Some(key)
                        if input
                            .constraints
                            .volume
                            .groups
                            .iter()
                            .any(|group| &group.group == key) =>
                    {
                        f64::from(slot.scheme.sets)
                    }
                    _ => 0.0,
                }
            })
            .collect();
        suffix_min_sets[depth] =
            suffix_min_sets[depth + 1] + managed.iter().copied().fold(f64::INFINITY, f64::min);
        suffix_max_sets[depth] =
            suffix_max_sets[depth + 1] + managed.iter().copied().fold(0.0, f64::max);
    }

    let prepared = Prepared::new(input, seed);
    let (unit_roles, main_class_maxima, template_units) =
        bound_precomputation(input, units, &prepared);
    let required_any_cover: Vec<Vec<bool>> = input
        .constraints
        .required_patterns
        .iter()
        .map(|pattern| {
            units
                .iter()
                .map(|unit| {
                    unit.options.iter().any(|choice| {
                        evaluator::covers(
                            &input.slots[choice.slot_index].candidates[choice.candidate_index],
                            pattern,
                        )
                    })
                })
                .collect()
        })
        .collect();
    let required_adjacency: Vec<Vec<usize>> = (0..input.constraints.required_patterns.len())
        .map(|_| Vec::with_capacity(units.len()))
        .collect();
    let required_matched: Vec<Option<usize>> = vec![None; units.len()];
    let required_seen: Vec<bool> = vec![false; units.len()];

    let mut searcher = Searcher {
        input,
        units,
        order: order.clone(),
        prepared,
        template_units,
        unit_roles,
        main_class_maxima,
        suffix_min_sets,
        suffix_max_sets,
        done_total: input
            .constraints
            .volume
            .groups
            .iter()
            .map(|group| group.done_sets)
            .sum(),
        first_main_slot: input.slots.iter().position(|slot| slot.role == Role::Main),
        best: None,
        required_any_cover,
        required_adjacency,
        required_matched,
        required_seen,
        leaf_parallel_threshold,
        stats: SearchStats {
            nodes_visited: 0,
            assignments_evaluated: 0,
            node_budget: input.settings.node_budget,
            budget_bound: false,
            exhaustive: false,
            pruned_spinal: 0,
            pruned_required_pattern: 0,
            pruned_bound: 0,
        },
    };
    let mut assigned: Vec<Option<Choice>> = vec![None; units.len()];
    searcher.dfs(0, &mut assigned, 0.0, &mut Vec::new(), 0.0);
    searcher.stats.exhaustive = !searcher.stats.budget_bound;
    SearchResult {
        best: searcher
            .best
            .map(|(choices, core, _stable)| (choices, core)),
        stats: searcher.stats,
        order: order.iter().map(|&index| units[index].id.clone()).collect(),
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{ChooseOneGroup, Role};
    use crate::test_support::{candidate, input, slot};

    #[test]
    fn most_constrained_first_and_choose_one_is_one_unit() {
        let mut doc = input();
        doc.slots = vec![
            slot(
                "main",
                Role::Main,
                true,
                vec![
                    candidate("a", "squat"),
                    candidate("b", "squat"),
                    candidate("c", "squat"),
                ],
            ),
            slot(
                "core_a",
                Role::Accessory,
                false,
                vec![candidate("x", "core")],
            ),
            slot(
                "core_b",
                Role::Accessory,
                false,
                vec![candidate("y", "core"), candidate("z", "core")],
            ),
        ];
        doc.choose_one_groups = vec![ChooseOneGroup {
            id: "core".into(),
            slot_ids: vec!["core_a".into(), "core_b".into()],
        }];
        doc.constraints.required_patterns = vec![];
        let ordered = vec![vec![0, 1, 2], vec![0], vec![0, 1]];
        let units = build_units(&doc, &ordered, 42);
        assert_eq!(units.len(), 2);
        assert_eq!(units[1].id, "core");
        assert_eq!(units[1].options.len(), 3);
        let result = search(&doc, &units, 42);
        // Core unit (3 options, template 1) ties main (3, template 0):
        // template order breaks the tie.
        assert_eq!(result.order, vec!["main", "core"]);
        let (choices, _) = result.best.unwrap();
        assert_eq!(choices.len(), 2, "exactly one core alternative");
        assert!(result.stats.exhaustive);
        assert!(!result.stats.budget_bound);
    }

    #[test]
    fn node_budget_binds_and_returns_best_so_far() {
        let mut doc = input();
        doc.settings.node_budget = 2;
        let ordered = vec![vec![0, 1]];
        let units = build_units(&doc, &ordered, 42);
        let result = search(&doc, &units, 42);
        assert!(result.stats.budget_bound);
        assert!(!result.stats.exhaustive);
        assert!(result.stats.nodes_visited <= 2);
    }

    #[test]
    fn spinal_pruning_skips_over_cap_and_unknown() {
        let mut doc = input();
        doc.constraints.spinal.spent = 5.5;
        let mut heavy = candidate("heavy", "squat");
        heavy.spinal_cost = Some(1.0);
        let mut unknown = candidate("unknown", "squat");
        unknown.spinal_cost = None;
        let light = candidate("light", "squat");
        doc.slots[0].candidates = vec![heavy, unknown, light];
        let ordered = vec![vec![0, 1, 2]];
        let units = build_units(&doc, &ordered, 42);
        let result = search(&doc, &units, 42);
        let (choices, _) = result.best.unwrap();
        assert_eq!(
            doc.slots[0].candidates[choices[0].candidate_index].exercise_id,
            "light"
        );
        assert_eq!(result.stats.pruned_spinal, 2);
    }

    #[test]
    fn role_class_bound_prunes_worse_main_subtree() {
        // Main assigned before the accessory unit (fewer options):
        // once the same-lift main (specificity 3) sets the best, the
        // other-pattern main (specificity 0) subtree is pruned by the
        // optimistic role bound instead of evaluating its leaves.
        let mut doc = input();
        let mut main_slot = slot(
            "main",
            Role::Main,
            true,
            vec![candidate("a", "squat"), candidate("b", "hinge")],
        );
        main_slot.permitted_patterns = vec!["squat".into(), "hinge".into()];
        main_slot.previous_choice = Some(crate::input::PreviousChoice {
            exercise_id: "a".into(),
            pattern: Some("squat".into()),
            volume_target_key: Some("squat".into()),
            primary_muscles: vec![],
        });
        doc.slots = vec![
            main_slot,
            slot(
                "acc",
                Role::Accessory,
                false,
                vec![
                    candidate("x", "core"),
                    candidate("y", "core"),
                    candidate("z", "core"),
                ],
            ),
        ];
        doc.constraints.required_patterns = vec![];
        let ordered = vec![vec![0, 1], vec![0, 1, 2]];
        let units = build_units(&doc, &ordered, 42);
        let result = search(&doc, &units, 42);
        let (choices, core) = result.best.unwrap();
        assert_eq!(
            doc.slots[0].candidates[choices[0].candidate_index].exercise_id,
            "a"
        );
        assert_eq!(core.role_classes.ordered[0][0], 3);
        assert!(result.stats.pruned_bound >= 1, "{:?}", result.stats);
        assert!(result.stats.exhaustive);
    }

    #[test]
    fn required_pattern_pruning_keeps_covering_option() {
        let mut doc = input();
        doc.slots = vec![
            slot(
                "acc",
                Role::Accessory,
                false,
                vec![
                    candidate("row", "horizontal_pull"),
                    candidate("curl", "arms"),
                ],
            ),
            slot("main", Role::Main, true, vec![candidate("a", "squat")]),
        ];
        doc.constraints.required_patterns = vec!["squat".into(), "horizontal_pull".into()];
        let ordered = vec![vec![1, 0], vec![0]]; // curl ranked first
        let units = build_units(&doc, &ordered, 42);
        let result = search(&doc, &units, 42);
        let (choices, _) = result.best.unwrap();
        let ids: Vec<_> = choices
            .iter()
            .map(|c| {
                doc.slots[c.slot_index].candidates[c.candidate_index]
                    .exercise_id
                    .as_str()
            })
            .collect();
        assert_eq!(ids, vec!["row", "a"]);
        assert!(result.stats.pruned_required_pattern >= 1);
    }

    #[test]
    fn parallel_leaf_batch_matches_serial_fold() {
        let mut doc = input();
        doc.slots = vec![
            slot(
                "main",
                Role::Main,
                true,
                vec![
                    candidate("a", "squat"),
                    candidate("b", "squat"),
                    candidate("c", "squat"),
                ],
            ),
            slot(
                "core_a",
                Role::Accessory,
                false,
                vec![candidate("x", "core")],
            ),
            slot(
                "core_b",
                Role::Accessory,
                false,
                vec![candidate("y", "core"), candidate("z", "core")],
            ),
        ];
        doc.choose_one_groups = vec![ChooseOneGroup {
            id: "core".into(),
            slot_ids: vec!["core_a".into(), "core_b".into()],
        }];
        doc.constraints.required_patterns = vec![];
        let ordered = vec![vec![0, 1, 2], vec![0], vec![0, 1]];
        let units = build_units(&doc, &ordered, 42);
        let serial = search_with_leaf_threshold(&doc, &units, 42, usize::MAX);
        let parallel = search_with_leaf_threshold(&doc, &units, 42, 1);
        assert_eq!(serial.best, parallel.best);
        assert_eq!(serial.stats, parallel.stats);
        assert_eq!(serial.order, parallel.order);
        assert!(
            parallel.stats.assignments_evaluated > 0,
            "{:?}",
            parallel.stats
        );
    }
}
