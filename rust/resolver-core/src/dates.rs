//! Minimal civil-date arithmetic for the pure core (issue #98 PR 1).
//!
//! The adapter supplies raw `YYYY-MM-DD` strings; the core derives block
//! weeks, ISO weeks and day gaps without a clock or an external crate.
//! Rust's standard library has no civil-date calendar (`std::time` is
//! instants and durations only), so this module deliberately implements
//! the small set of operations the core needs instead of adding a date
//! dependency; it covers parsing, day arithmetic and ISO weeks only.

fn is_leap(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: i64, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap(year) => 29,
        2 => 28,
        _ => 0,
    }
}

fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = if year >= 0 { year } else { year - 399 } / 400;
    let year_of_era = year - era * 400;
    let month_prime = i64::from((month + 9) % 12);
    let day_of_year = (153 * month_prime + 2) / 5 + i64::from(day) - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let day_of_era = z - era * 146_097;
    let year_of_era =
        (day_of_era - day_of_era / 1460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let year = year_of_era + era * 400;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let month_prime = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * month_prime + 2) / 5 + 1;
    let month = if month_prime < 10 {
        month_prime + 3
    } else {
        month_prime - 9
    };
    let year = if month <= 2 { year + 1 } else { year };
    #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
    (year, month as u32, day as u32)
}

/// A civil date in the core's day-count form (days since 1970-01-01).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub struct Date {
    days: i64,
}

impl Date {
    /// Parse the leading `YYYY-MM-DD` of a supplied value (invalid -> None).
    #[must_use]
    pub fn parse_prefix(value: &str) -> Option<Self> {
        let head = value.get(..10)?;
        let bytes = head.as_bytes();
        if bytes.len() != 10
            || bytes[4] != b'-'
            || bytes[7] != b'-'
            || bytes
                .iter()
                .enumerate()
                .any(|(index, byte)| index != 4 && index != 7 && !byte.is_ascii_digit())
        {
            return None;
        }
        let year = head[0..4].parse::<i64>().ok()?;
        let month = head[5..7].parse::<u32>().ok()?;
        let day = head[8..10].parse::<u32>().ok()?;
        if !(1..=9999).contains(&year)
            || !(1..=12).contains(&month)
            || day == 0
            || day > days_in_month(year, month)
        {
            return None;
        }
        Some(Self {
            days: days_from_civil(year, month, day),
        })
    }

    /// Days since 1970-01-01 (used by ordering/gap arithmetic).
    #[must_use]
    pub const fn days_since_epoch(self) -> i64 {
        self.days
    }

    /// Whole days from `earlier` to `self` (positive when `self` is later).
    #[must_use]
    pub const fn days_between(self, earlier: Self) -> i64 {
        self.days - earlier.days
    }

    /// Add days to this date.
    #[must_use]
    pub const fn add_days(self, delta: i64) -> Self {
        Self {
            days: self.days + delta,
        }
    }

    /// ISO weekday, Monday = 1 .. Sunday = 7.
    #[must_use]
    pub const fn iso_weekday(self) -> i64 {
        // 1970-01-01 was Thursday (ISO weekday 4).
        (self.days + 3).rem_euclid(7) + 1
    }

    /// Monday of this date's ISO week.
    #[must_use]
    pub const fn monday(self) -> Self {
        Self {
            days: self.days - (self.iso_weekday() - 1),
        }
    }

    /// ISO date label, `YYYY-MM-DD`.
    #[must_use]
    pub fn iso(self) -> String {
        let (year, month, day) = civil_from_days(self.days);
        format!("{year:04}-{month:02}-{day:02}")
    }

    /// ISO week label, e.g. `2027-W01`.
    #[must_use]
    pub fn iso_week_label(self) -> String {
        let (year, week) = self.iso_week();
        format!("{year}-W{week:02}")
    }

    /// ISO 8601 `(year, week)` for this date (matching Python `isocalendar`).
    #[must_use]
    pub fn iso_week(self) -> (i32, u32) {
        // 1970-01-01 was Thursday (ISO weekday 4).
        let weekday = (self.days + 3).rem_euclid(7) + 1;
        let thursday = self.days + (4 - weekday);
        let (year, _month, _day) = civil_from_days(thursday);
        let jan_1 = days_from_civil(year, 1, 1);
        let day_of_year = thursday - jan_1;
        let week = u32::try_from(day_of_year / 7 + 1).unwrap_or(u32::MAX);
        #[allow(clippy::cast_possible_truncation)]
        (year as i32, week)
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;

    fn date(value: &str) -> Date {
        Date::parse_prefix(value).unwrap()
    }

    #[test]
    fn parses_and_orders_iso_dates() {
        let a = date("2024-02-29");
        let b = date("2024-03-01");
        assert_eq!(b.days_between(a), 1);
        assert!(Date::parse_prefix("2023-02-29").is_none());
        assert!(Date::parse_prefix("not-a-date").is_none());
        assert_eq!(date("1970-01-01").days_since_epoch(), 0);
    }

    #[test]
    fn weekday_monday_and_label() {
        // 2027-01-04 is a Monday in ISO week 2027-W01.
        assert_eq!(date("2027-01-04").iso_weekday(), 1);
        assert_eq!(date("2027-01-10").iso_weekday(), 7);
        assert_eq!(date("2027-01-10").monday(), date("2027-01-04"));
        assert_eq!(date("2027-01-04").monday(), date("2027-01-04"));
        assert_eq!(date("2027-01-04").iso_week_label(), "2027-W01");
        assert_eq!(date("2023-01-01").iso_week_label(), "2022-W52");
    }

    #[test]
    fn iso_week_matches_python_examples() {
        assert_eq!(date("2024-01-01").iso_week(), (2024, 1));
        assert_eq!(date("2023-01-01").iso_week(), (2022, 52));
        assert_eq!(date("2021-01-01").iso_week(), (2020, 53));
        assert_eq!(date("2023-01-02").iso_week(), (2023, 1));
    }
}
