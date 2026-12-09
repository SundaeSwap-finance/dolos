## Summary

<!-- Briefly describe what this PR does and why. -->

## Public Surface Impact

<!-- Check one. If this PR adds or modifies any public surface (CLI flags, `dolos.toml` config,
     HTTP/RPC/gRPC/Ouroboros APIs, `dolos-core` pub contracts, Cargo features/deps,
     or persisted storage/wire schemas), explain why the surface change is minimal and necessary. -->

- [ ] None (internal / implementation-only change)
- [ ] Adds or modifies public surface (details below)

**What changed:**
<!-- List the exact CLI/config/API/trait/schema additions or changes. -->

**Why it is necessary and minimal:**
<!-- Explain why this couldn't be kept internal and why this is the smallest surface needed.
     For pre-mainnet Dijkstra/Leios work, note whether Conway mainnet behavior/storage is untouched
     or feature-gated. -->

## Verification

- [ ] `cargo +nightly fmt --all -- --check`
- [ ] `cargo clippy --workspace --all-targets --all-features -- -D warnings`
- [ ] `cargo test --workspace --all-targets`
- [ ] `cargo test --workspace --all-targets --all-features --exclude dolos-minibf --exclude dolos-minikupo --exclude dolos-trp`
