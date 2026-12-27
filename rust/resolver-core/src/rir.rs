//! Typed RIR (schema v11, issue #96): a working effort target and a
//! warm-up are different states, so they are different types.
//!
//! Stored training data marks a warm-up set with the RIR 6 sentinel
//! (DEC-RIR-01, DEC-RIR-05): every warm-up is stored at RIR 6, an
//! RIR-6 row is never working volume, and no working set may be
//! mapped onto it. That sentinel is a storage convention, not an
//! effort level. Inside the resolver documents it therefore does
//! not exist as a number:
//!
//! * [`WorkingRir`] is a working effort target, validated to
//!   `0..=5` at construction and at deserialization. The wire form
//!   is the plain integer, unchanged; a supplied 6 (or anything
//!   above 5, or below 0) is malformed input, rejected by serde
//!   before any validation pass runs — no caller has to remember
//!   a ceiling check, and no arithmetic can produce one either:
//!   [`WorkingRir::saturating_add`] caps at 5, so raising effort
//!   headroom can never turn a working set into a warm-up.
//! * [`Rir`] is the sum type for a set whose kind is not already
//!   fixed by its position: `Working(WorkingRir)` on the wire as
//!   the integer, or `WarmUp` on the wire as the string
//!   `"warm_up"`. Warm-up ramp rungs carry `Rir::WarmUp`; the
//!   adapter stamps the stored RIR 6 sentinel downstream, at the
//!   storage boundary only, where DEC-RIR-01/05 define it.
//!
//! Deltas (`rir_add`, `rir_bump`, `continuity_rir_bump`) are not
//! effort targets and stay plain `u32`: a bump of 2 is a distance,
//! not a set anyone performs. Only absolute targets, floors, caps
//! and windows are [`WorkingRir`]. The policy values themselves
//! (which floor, which cap) still arrive in the document from
//! YAML; the type owns only the range that makes a value a working
//! target at all, which is mechanism, not policy — YAML cannot
//! widen it, because a wider value would not be a working RIR.

use serde::{Deserialize, Deserializer, Serialize, Serializer};

/// A working-set RIR target: reps in reserve, `0..=5`.
///
/// 0 is legal but discouraged and never targeted by policy
/// (DEC-RIR-06); the type admits it because a scheme may state
/// it, and discouragement is policy supplied in the document,
/// not a range the type should silently narrow. 5 is the top of
/// the effort scale: above it sits only the stored warm-up
/// sentinel (DEC-RIR-01/05), which is [`Rir::WarmUp`], never a
/// working target.
///
/// Wire form is the transparent integer (`2`, not `{"value": 2}`),
/// so schema v11 documents differ from v10 only where the type
/// forces a value to be honest: warm-up rungs and the version.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct WorkingRir(u8);

impl WorkingRir {
    /// Highest working RIR. The definition of the effort scale's
    /// top, not a policy cap: policy caps (technique, deload,
    /// per-lift) arrive in the document and may sit below this.
    pub const MAX: Self = Self(5);

    /// RIR 0: no reps in reserve. Named so the one place that
    /// defaults an absent target to the hardest effort says so
    /// in type terms instead of restating a bare literal.
    pub const ZERO: Self = Self(0);

    /// Construct from a raw value; `None` when it is not a
    /// working RIR (above 5). Negative values cannot be stated
    /// in `u32` and are rejected at deserialization instead.
    #[must_use]
    pub const fn new(value: u32) -> Option<Self> {
        if value <= 5 {
            // The cast is exact: the guard bounds value to 0..=5.
            #[allow(clippy::cast_possible_truncation)]
            Some(Self(value as u8))
        } else {
            None
        }
    }

    /// The reps-in-reserve count, for arithmetic that genuinely
    /// needs a number (the Epley denominator, reason strings).
    /// Prefer the typed operations where they exist: every
    /// `get()` at a comparison site is a place the range
    /// invariant stops being checked by the compiler.
    #[must_use]
    pub const fn get(self) -> u32 {
        self.0 as u32
    }

    /// Raise the target by a delta (a bump/add from the
    /// document), saturating at [`WorkingRir::MAX`]. Saturation
    /// is the safety property: no stack of modifiers, bumps and
    /// deload adds can push a working target onto the warm-up
    /// sentinel, because the result type has no such value.
    /// The load solved at the saturated target is the easiest
    /// working load the scale can state.
    #[must_use]
    pub const fn saturating_add(self, delta: u32) -> Self {
        match Self::new(self.get().saturating_add(delta)) {
            Some(raised) => raised,
            None => Self::MAX,
        }
    }
    // `min`, `max` and `clamp` come from `Ord`: caps and floors
    // are `WorkingRir` values supplied in the document, so
    // `target.min(cap)`, `target.max(floor)` and
    // `target.clamp(floor, cap)` are total and cannot leave the
    // working range.
}

impl std::fmt::Display for WorkingRir {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.0)
    }
}

impl TryFrom<u32> for WorkingRir {
    type Error = NotWorkingRir;

    fn try_from(value: u32) -> Result<Self, Self::Error> {
        Self::new(value).ok_or(NotWorkingRir(value))
    }
}

impl From<WorkingRir> for u32 {
    fn from(rir: WorkingRir) -> Self {
        rir.get()
    }
}

/// A raw value that is not a working RIR (above 5). Carries the
/// offending value so the rejection can name it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct NotWorkingRir(pub u32);

impl std::fmt::Display for NotWorkingRir {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "{} is not a working RIR (0..=5); a warm-up is \"warm_up\", \
             never a number (DEC-RIR-01)",
            self.0
        )
    }
}

impl std::error::Error for NotWorkingRir {}

impl Serialize for WorkingRir {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_u32(self.get())
    }
}

impl<'de> Deserialize<'de> for WorkingRir {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        // Decode as u32 first so a negative, fractional or string
        // value fails as the type error it is, then apply the
        // range: a supplied 6 is the warm-up sentinel leaking
        // into a working field, and is malformed input here
        // whatever policy document produced it.
        let value = u32::deserialize(deserializer)?;
        Self::new(value).ok_or_else(|| serde::de::Error::custom(NotWorkingRir(value)))
    }
}

/// The RIR of a set whose kind is stated, not implied by position:
/// a working effort target, or a warm-up.
///
/// Wire form is untagged: the integer for working
/// (`WorkingRir`), the string `"warm_up"` for a warm-up. There is
/// no numeric warm-up value to confuse with effort, and no
/// arithmetic defined on the sum type — a warm-up has no reps in
/// reserve to raise, floor or cap. Read the working target back
/// with [`Rir::working`], which is `None` exactly for a warm-up.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Rir {
    Working(WorkingRir),
    WarmUp,
}

impl Rir {
    /// The working target, or `None` for a warm-up: warm-ups are
    /// not effort evidence and carry no target to read.
    #[must_use]
    pub const fn working(self) -> Option<WorkingRir> {
        match self {
            Self::Working(rir) => Some(rir),
            Self::WarmUp => None,
        }
    }

    /// Whether this set is a warm-up (never working volume,
    /// DEC-RIR-05).
    #[must_use]
    pub const fn is_warm_up(self) -> bool {
        matches!(self, Self::WarmUp)
    }
}

impl From<WorkingRir> for Rir {
    fn from(rir: WorkingRir) -> Self {
        Self::Working(rir)
    }
}

impl Serialize for Rir {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Working(rir) => rir.serialize(serializer),
            Self::WarmUp => serializer.serialize_str("warm_up"),
        }
    }
}

impl<'de> Deserialize<'de> for Rir {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        // Untagged wire: an integer is a working target (range
        // checked by WorkingRir, so 6 is rejected, not read as a
        // warm-up), the string "warm_up" is a warm-up. Anything
        // else — another string, a float, null — matches neither
        // variant and is malformed.
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum Wire {
            Working(WorkingRir),
            WarmUp(WarmUpMarker),
        }

        #[derive(Deserialize)]
        enum WarmUpMarker {
            #[serde(rename = "warm_up")]
            WarmUp,
        }

        match Wire::deserialize(deserializer)? {
            Wire::Working(rir) => Ok(Self::Working(rir)),
            Wire::WarmUp(WarmUpMarker::WarmUp) => Ok(Self::WarmUp),
        }
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;

    fn rir(value: u32) -> WorkingRir {
        WorkingRir::new(value).unwrap()
    }

    #[test]
    fn working_rir_admits_the_effort_scale_only() {
        for value in 0..=5 {
            assert_eq!(rir(value).get(), value);
        }
        assert_eq!(WorkingRir::new(6), None);
        assert_eq!(WorkingRir::new(u32::MAX), None);
        assert_eq!(WorkingRir::try_from(6), Err(NotWorkingRir(6)));
        assert_eq!(u32::from(rir(3)), 3);
    }

    #[test]
    fn working_rir_wire_is_the_plain_integer() {
        assert_eq!(serde_json::to_string(&rir(2)).unwrap(), "2");
        assert_eq!(
            serde_json::from_str::<WorkingRir>("5").unwrap(),
            WorkingRir::MAX
        );
        assert_eq!(
            serde_json::from_str::<Option<WorkingRir>>("null").unwrap(),
            None
        );
    }

    #[test]
    fn working_rir_deserialize_rejects_the_warm_up_sentinel() {
        // 6 is the stored warm-up marker (DEC-RIR-01): in a
        // working field it is malformed, never an easy target.
        for bad in ["6", "7", "-1", "2.5", "\"warm_up\"", "\"2\""] {
            assert!(
                serde_json::from_str::<WorkingRir>(bad).is_err(),
                "{bad} must not decode as a working RIR"
            );
        }
        let err = serde_json::from_str::<WorkingRir>("6").unwrap_err();
        assert!(err.to_string().contains("not a working RIR"), "{err}");
    }

    #[test]
    fn saturating_add_caps_at_the_top_of_the_scale() {
        assert_eq!(rir(2).saturating_add(1), rir(3));
        assert_eq!(rir(5).saturating_add(1), WorkingRir::MAX);
        assert_eq!(rir(4).saturating_add(9), WorkingRir::MAX);
        assert_eq!(rir(0).saturating_add(u32::MAX), WorkingRir::MAX);
        // Saturation never crosses into warm-up: the result is
        // still a working target.
        assert_eq!(
            Rir::from(rir(5).saturating_add(1)).working(),
            Some(WorkingRir::MAX)
        );
    }

    #[test]
    fn min_max_clamp_stay_inside_the_scale() {
        assert_eq!(rir(4).min(rir(3)), rir(3));
        assert_eq!(rir(1).max(rir(3)), rir(3));
        assert_eq!(rir(1).clamp(rir(3), rir(4)), rir(3));
        assert_eq!(rir(5).clamp(rir(3), rir(4)), rir(4));
    }

    #[test]
    fn rir_wire_round_trips_both_kinds() {
        assert_eq!(serde_json::to_string(&Rir::WarmUp).unwrap(), "\"warm_up\"");
        assert_eq!(
            serde_json::from_str::<Rir>("\"warm_up\"").unwrap(),
            Rir::WarmUp
        );
        assert_eq!(serde_json::to_string(&Rir::Working(rir(2))).unwrap(), "2");
        assert_eq!(
            serde_json::from_str::<Rir>("2").unwrap(),
            Rir::Working(rir(2))
        );
        assert!(Rir::WarmUp.is_warm_up());
        assert_eq!(Rir::WarmUp.working(), None);
        assert_eq!(Rir::Working(rir(2)).working(), Some(rir(2)));
    }

    #[test]
    fn rir_deserialize_rejects_the_numeric_sentinel() {
        // The sentinel does not decode as either kind: a warm-up
        // states itself as "warm_up", a working set as 0..=5.
        for bad in ["6", "-1", "\"warmup\"", "\"easy\"", "null", "2.5"] {
            assert!(
                serde_json::from_str::<Rir>(bad).is_err(),
                "{bad} must not decode as an RIR"
            );
        }
    }
}
