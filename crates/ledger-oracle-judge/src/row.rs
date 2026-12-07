use std::{fmt, str::FromStr};

macro_rules! rows {
    ($($row:ident),* $(,)?) => {
        /// A catalog row, one variant per catalog id.
        #[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
        pub enum Row {
            $($row),*
        }

        impl Row {
            /// Every row in catalog order.
            pub const ALL: &'static [Row] = &[$(Row::$row),*];

            /// The catalog id of the row.
            pub fn id(self) -> &'static str {
                match self {
                    $(Row::$row => stringify!($row)),*
                }
            }
        }
    };
}

rows! {
    V1, V2, V3, V4, V5, V6, V7, V8, V9, V10, V11, V12, V13, V14, V15, V16, V17, V18, V19, V20,
    V21, V22, V23, V24, V25, V26, V27, V28, S1, S2, S3, S4, S5, S6, S7, S8, S9, S10, S11, S12,
    S13, S14, S15, S16, S17, S18, S19, S20, S21, S22, S23, S24, S25,
}

impl fmt::Display for Row {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.id())
    }
}

impl FromStr for Row {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Row::ALL
            .iter()
            .copied()
            .find(|row| row.id() == s)
            .ok_or(format!("unknown row {s}"))
    }
}
