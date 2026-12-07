use dolos_core::{mempool::MultiEraEvalReport, MempoolAwareUtxoStore};
use pallas::ledger::traverse::{MultiEraRedeemerTag, MultiEraTx};

use crate::prelude::*;

/// A transaction's script evaluation and minimum fee, with each of the
/// transaction's redeemers under its tag and index.
pub(super) struct TxEvaluation<R> {
    pub report: MultiEraEvalReport,
    pub min_fee: Option<u64>,
    pub redeemers: Vec<(MultiEraRedeemerTag, u32, R)>,
}

impl<R> TxEvaluation<R> {
    /// The redeemer the transaction holds under a tag and index.
    pub fn redeemer(&self, tag: MultiEraRedeemerTag, index: u32) -> Option<&R> {
        self.redeemers
            .iter()
            .find(|(t, i, _)| (*t, *i) == (tag, index))
            .map(|(_, _, r)| r)
    }
}

/// Estimates a submitted transaction's script costs and minimum fee using
/// ledger and mempool inputs, and gives them with the transaction's redeemers,
/// as `map` gives them in the transaction's order, to `answer`.
pub(super) fn evaluate_tx<D: Domain, R, T>(
    domain: &D,
    chain: &D::Chain,
    cbor: &[u8],
    map: impl FnOnce(&MultiEraTx<'_>) -> Vec<R>,
    answer: impl FnOnce(Result<TxEvaluation<R>, DomainError>) -> T,
) -> T {
    let (report, min_fee, tx) = match estimate(domain, chain, cbor) {
        Ok(estimated) => estimated,
        Err(e) => return answer(Err(e)),
    };
    let redeemers = tx
        .redeemers()
        .iter()
        .zip(map(&tx))
        .map(|(r, mapped)| (r.multi_era_tag(), r.index(), mapped))
        .collect();
    answer(Ok(TxEvaluation {
        report,
        min_fee,
        redeemers,
    }))
}

/// A submitted transaction's script costs, its minimum fee and the transaction
/// decoded in the era of the active parameters.
fn estimate<'a, D: Domain>(
    domain: &D,
    chain: &D::Chain,
    cbor: &'a [u8],
) -> Result<(MultiEraEvalReport, Option<u64>, MultiEraTx<'a>), DomainError> {
    let report = domain.estimate_tx(chain, cbor)?;
    let utxos = MempoolAwareUtxoStore::<D>::new(domain.state(), domain.mempool());
    let min_fee = dolos_cardano::validate::min_fee::<D>(cbor, &utxos)?;
    let active = dolos_cardano::load_effective_pparams::<D>(domain.state())?;
    let era = dolos_cardano::validate::submission_era(active.ensure_protocol_version()?)?;
    let tx = dolos_cardano::validate::decode_submission(era, cbor)?;
    Ok((report, min_fee, tx))
}
