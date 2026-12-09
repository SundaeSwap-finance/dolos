#!/usr/bin/env python3
"""Unit tests for .github/scripts/surface_diff.py (stdlib unittest only)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import surface_diff as sd  # noqa: E402


class TestRustLexingAndParser(unittest.TestCase):
    def test_raw_strings_and_char_literals_do_not_desync_delimiters(self) -> None:
        src = r'''
pub fn tricky() -> &'static str {
    let q = '"';
    let b = '{';
    let esc = '\'';
    let raw = r#"unmatched { and " inside raw string"#;
    let braw = br##"another } and "# inside"##;
    raw
}
pub struct AfterTricky {
    pub x: u64,
}
'''
        items = sd.iter_top_level_items(sd.strip_cfg_test_blocks(src))
        names = [(it["kind"], it["name"]) for it in items if it["is_pub"]]
        self.assertIn(("fn", "tricky"), names)
        self.assertIn(("struct", "AfterTricky"), names)

    def test_const_bitshift_does_not_break_semicolon_scan(self) -> None:
        src = """
pub const MAX_BODY_BYTES: usize = 16 << 20;
pub const AFTER: u32 = 42;
"""
        items = sd.iter_top_level_items(sd.strip_cfg_test_blocks(src))
        by_name = {it["name"]: it["header"] for it in items if it["is_pub"]}
        self.assertEqual(by_name["MAX_BODY_BYTES"], "pub const MAX_BODY_BYTES: usize = 16 << 20")
        self.assertEqual(by_name["AFTER"], "pub const AFTER: u32 = 42")

    def test_cfg_test_field_inside_struct_preserves_siblings(self) -> None:
        src = """
pub struct Config {
    pub kept_before: u64,
    #[cfg(test)]
    pub test_only: bool,
    #[cfg(all(test, unix))]
    pub test_unix_only: bool,
    pub kept_after: String,
}

#[cfg(all(test, feature = "strict"))]
mod strict_tests {
    pub struct HiddenTestType;
}
"""
        cleaned = sd.strip_cfg_test_blocks(src)
        items = sd.iter_top_level_items(cleaned)
        names = [it["name"] for it in items]
        self.assertIn("Config", names)
        self.assertNotIn("strict_tests", names)
        self.assertNotIn("HiddenTestType", names)
        cfg_item = next(it for it in items if it["name"] == "Config")
        fields = [sd.parse_item_attrs_and_rest(e)[1] for e in sd.split_top_level_commas(cfg_item["body"])]
        self.assertIn("pub kept_before: u64", fields)
        self.assertIn("pub kept_after: String", fields)
        self.assertFalse(any("test_only" in f or "test_unix_only" in f for f in fields))

    def test_cfg_not_feature_is_not_treated_as_feature_gated(self) -> None:
        self.assertEqual(sd.extract_feature_cfg(['#[cfg(not(feature = "mithril"))]']), [])
        self.assertEqual(sd.extract_feature_cfg(['#[cfg(feature = "leios")]']), ["leios"])
        self.assertEqual(
            sd.extract_feature_cfg(['#[cfg(all(feature = "leios", not(feature = "strict")))]']),
            ["leios"],
        )

    def test_private_inline_mod_and_private_struct_impl_are_skipped(self) -> None:
        src = """
mod internal {
    pub struct HiddenInPrivateMod;
}

struct PrivateHelper;
impl PrivateHelper {
    pub fn should_be_ignored(&self) {}
}

pub struct PublicApi;
impl PublicApi {
    #[cfg(feature = "leios")]
    pub fn visible_leios(&self) -> u64 { 0 }
    pub(crate) fn crate_only(&self) {}
}
"""
        parsed = sd.iter_top_level_items(sd.strip_cfg_test_blocks(src))
        # Private inline mod is skipped by iter_top_level_items
        self.assertFalse(any(it["name"] == "HiddenInPrivateMod" for it in parsed))
        # PrivateHelper is non-pub, so its impl is filtered out
        private_types = {
            (it["mod_prefix"], it["name"])
            for it in parsed
            if not it["is_pub"] and it["kind"] in ("struct", "enum", "type")
        }
        self.assertIn(("", "PrivateHelper"), private_types)
        self.assertNotIn(("", "PublicApi"), private_types)
        pub_impl = next(it for it in parsed if it["kind"] == "impl" and it["name"] == "PublicApi")
        members = sd.extract_impl_pub_members(pub_impl["body"])
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0][0], "visible_leios")
        self.assertEqual(members[0][2], ["leios"])

    def test_canonicalize_use_tree_ignores_reordering(self) -> None:
        a = sd.canonicalize_use_tree("crate::foo::{Zebra, Alpha, Middle}")
        b = sd.canonicalize_use_tree("crate::foo::{Alpha, Middle, Zebra}")
        self.assertEqual(a, b)


class TestExtractors(unittest.TestCase):
    def test_redb_tables_handles_nested_generics(self) -> None:
        src = """
pub const CURSOR_TABLE: TableDefinition<'static, u16, Vec<u8>> = TableDefinition::new("cursor");
pub const BY_ADDRESS: MultimapTableDefinition<'static, &'static [u8], UtxosKey> =
    MultimapTableDefinition::new("byaddress");
"""
        tables = sd.extract_redb_tables(src)
        self.assertIn("schema:redb3:cursor", tables)
        self.assertIn("Vec<u8>", tables["schema:redb3:cursor"])
        self.assertIn("schema:redb3:byaddress", tables)

    def test_http_routes_handles_chained_methods_and_ignores_handler_rename(self) -> None:
        src_v1 = """
Router::new()
    .route("/tx/submit", post(routes::tx::submit_v1::<D>).get(routes::tx::status::<D>))
    .route("/health", get(routes::health::v1::<D>))
"""
        src_v2 = """
Router::new()
    .route("/tx/submit", post(routes::tx::submit_renamed::<D>).get(routes::tx::status_renamed::<D>))
    .route("/health", get(routes::health::v2::<D>))
"""
        r1 = sd.extract_http_routes_from_src(src_v1, "minibf")
        r2 = sd.extract_http_routes_from_src(src_v2, "minibf")
        self.assertEqual(r1, r2)
        self.assertIn("http:minibf:POST /tx/submit", r1)
        self.assertIn("http:minibf:GET /tx/submit", r1)
        self.assertIn("http:minibf:GET /health", r1)


class TestFormattingAndPrValidation(unittest.TestCase):
    def test_markdown_truncates_within_github_limit(self) -> None:
        huge_added = {f"api:dolos_core::item_{i}": f"pub fn item_{i}(x: u64) -> Result<(), Error>" for i in range(2500)}
        report = {
            "base": "a",
            "effective_base": "a",
            "head": "b",
            "changed_files_count": 10,
            "has_surface_change": True,
            "has_default_feature_change": True,
            "labels": ["surface:core"],
            "buckets": {
                "user_surface": {"added": {}, "removed": {}, "modified": {}, "counts": {"added": 0, "modified": 0, "removed": 0}},
                "core_contracts": {"added": huge_added, "removed": {}, "modified": {}, "counts": {"added": len(huge_added), "modified": 0, "removed": 0}},
                "storage_schema": {"added": {}, "removed": {}, "modified": {}, "counts": {"added": 0, "modified": 0, "removed": 0}},
            },
        }
        md = sd.format_markdown(report, max_chars=20_000)
        self.assertLessEqual(len(md), 20_000)
        self.assertIn("truncated", md.lower())

    def test_pr_body_justification_validation(self) -> None:
        changed = {"has_surface_change": True}
        unchanged = {"has_surface_change": False}

        ok, _ = sd.check_pr_body_justification("", unchanged)
        self.assertTrue(ok)

        ok, _ = sd.check_pr_body_justification("## Summary\nNo section.", changed)
        self.assertFalse(ok)

        ok, _ = sd.check_pr_body_justification("## Public Surface Impact\n- [x] None\n", changed)
        self.assertFalse(ok)

        ok, _ = sd.check_pr_body_justification("## Public Surface Impact\nTBD\n", changed)
        self.assertFalse(ok)

        ok, _ = sd.check_pr_body_justification(
            "## Public Surface Impact\n- [x] Adds or modifies public surface\n\n"
            "**What changed:** Added `dijkstra_path` to `GenesisConfig`.\n"
            "**Why it is necessary and minimal:** Needed to load Dijkstra genesis without changing existing Conway configs.\n",
            changed,
        )
        self.assertTrue(ok)


class TestRepoSmoke(unittest.TestCase):
    def test_current_repo_extractors_catch_known_surfaces(self) -> None:
        # redb3 CURSOR_TABLE with nested Vec<u8> generic
        storage = sd.extract_storage_schemas("HEAD")
        self.assertIn("schema:redb3:cursor", storage)
        self.assertIn("schema:flatfiles:dictionary:cardano.dict", storage)
        self.assertTrue(any(k.startswith("schema:cardano:indexes::dimensions::") for k in storage))
        if Path("crates/cardano/src/indexes/entities.rs").exists():
            self.assertTrue(any(k.startswith("schema:cardano:indexes::entities::") for k in storage))
        self.assertTrue(any(k.startswith("schema:snapshot:lib::PROFILE_VERSION") for k in storage))

        # gRPC RPCs including _request / tonic::Request<...> and excluding ledger_oracle_tests
        net = sd.extract_network_apis("HEAD")
        self.assertIn("grpc:v1alpha::sync::read_tip", net)
        self.assertIn("grpc:v1alpha::submit::read_mempool", net)
        self.assertIn("grpc:v1alpha::submit::watch_mempool", net)
        self.assertIn("grpc:v1alpha::submit::eval_tx", net)
        self.assertFalse(any("ledger_oracle_tests" in k for k in net))

        # Cargo contracts exclude test-only crates and track [patch.*] + workspace members
        cargo = sd.extract_cargo_contracts("HEAD")
        self.assertFalse(any(":dolos-testing:" in k for k in cargo))
        self.assertFalse(any(":ledger-oracle-judge:" in k for k in cargo))
        self.assertTrue(any(k.startswith("workspace:member:") for k in cargo))
        if "[patch." in Path("Cargo.toml").read_text(encoding="utf-8"):
            self.assertTrue(any(k.startswith("patch:") for k in cargo))


if __name__ == "__main__":
    unittest.main()
