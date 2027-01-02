//! Number and list formatting for messages the settings page shows.

/// Up to six significant digits without trailing zeros: `1`, `0.5`, `5e+06`.
pub(crate) fn general(value: f64) -> String {
    if value == 0.0 {
        return "0".to_string();
    }
    let scientific = format!("{value:.5e}");
    let (mantissa, exponent) = scientific.split_once('e').unwrap_or((&scientific, "0"));
    let exponent: i32 = exponent.parse().unwrap_or(0);
    let trim = |text: &str| {
        if text.contains('.') {
            text.trim_end_matches('0').trim_end_matches('.').to_string()
        } else {
            text.to_string()
        }
    };
    if (-4..6).contains(&exponent) {
        let decimals = usize::try_from(5 - exponent).unwrap_or(0);
        return trim(&format!("{value:.decimals$}"));
    }
    let sign = if exponent < 0 { '-' } else { '+' };
    format!("{}e{sign}{:02}", trim(mantissa), exponent.abs())
}

/// `('off', 'required')`, the way the settings page has always listed choices.
pub(crate) fn choices(items: &[String]) -> String {
    let quoted: Vec<String> = items.iter().map(|item| format!("'{item}'")).collect();
    let comma = if quoted.len() == 1 { "," } else { "" };
    format!("({}{comma})", quoted.join(", "))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numbers_read_naturally() {
        for (value, expected) in [
            (1.0, "1"),
            (0.05, "0.05"),
            (1000.0, "1000"),
            (5_000_000.0, "5e+06"),
            (0.000_01, "1e-05"),
            (-1.0, "-1"),
            (0.0, "0"),
            (123_456.0, "123456"),
        ] {
            assert_eq!(general(value), expected);
        }
    }

    #[test]
    fn choices_are_a_quoted_list() {
        assert_eq!(choices(&["a".into(), "b".into()]), "('a', 'b')");
        assert_eq!(choices(&["a".into()]), "('a',)");
    }
}
