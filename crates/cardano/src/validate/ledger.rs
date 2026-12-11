//! The Dijkstra ledger state a Dolos store holds.

use std::collections::BTreeMap;

use dolos_core::{ChainError, Domain, EntityKey, StateStore as _};
use pallas::{
    codec::minicbor,
    crypto::hash::Hash,
    ledger::primitives::{
        conway::{DRep, GovActionId},
        Coin, Epoch, StakeCredential,
    },
};
use pallas_validate::utils::{
    dijkstra_state::{
        BlsVerKeyHash, DijkstraAccount, DijkstraCommitteeAuth, DijkstraDRep, DijkstraGovRoots,
        DijkstraLedgerState, DijkstraPool, DijkstraPoolParams, DijkstraProposal,
        DijkstraProposalAction,
    },
    PoolParam, ValidationError,
};

use crate::model::{
    drep_to_entity_key, AccountState, CommitteeAuthorization, DRepState, FixedNamespace as _,
    GovState, PParamKind, PoolParams, PoolState, ProposalAction, ProposalState,
};

/// The parameters whose change the stake pools vote on.
const SECURITY_GROUP: [PParamKind; 31] = [
    PParamKind::MinFeeA,
    PParamKind::MinFeeB,
    PParamKind::MaxBlockBodySize,
    PParamKind::MaxTransactionSize,
    PParamKind::MaxBlockHeaderSize,
    PParamKind::AdaPerUtxoByte,
    PParamKind::MaxBlockExUnits,
    PParamKind::MaxValueSize,
    PParamKind::GovernanceActionDeposit,
    PParamKind::MinFeeRefScriptCostPerByte,
    PParamKind::MaxRefScriptSizePerBlock,
    PParamKind::MaxRefScriptSizePerTx,
    PParamKind::RefScriptCostStride,
    PParamKind::RefScriptCostMultiplier,
    PParamKind::LeiosAnnouncementPeriodLength,
    PParamKind::LeiosVotePeriodLength,
    PParamKind::LeiosDiffusionPeriodLength,
    PParamKind::LeiosCommitteeSize,
    PParamKind::LeiosQuorumStakeThreshold,
    PParamKind::MaxEndorserBlockReferencesSize,
    PParamKind::MaxEndorserBlockTxsSize,
    PParamKind::MaxEndorserBlockExUnits,
    PParamKind::MaxRefScriptSizePerEndorserBlock,
    PParamKind::PerasMinCandidateBlockAge,
    PParamKind::PerasHealingFactor,
    PParamKind::PerasCertBoost,
    PParamKind::PerasTargetCommitteeSize,
    PParamKind::PerasBootstrapRound,
    PParamKind::PerasQuorumThresholdSafetyMargin,
    PParamKind::RefInputsCostPerMultiAssetPolicy,
    PParamKind::RefInputsCostPerDatumByte,
];

fn unavailable(reason: impl std::fmt::Display) -> ValidationError {
    ValidationError::DijkstraLedgerStateUnavailable(reason.to_string())
}

/// The Dijkstra ledger state of a Dolos store in its current epoch.
pub(crate) struct StoredLedger<'a, D: Domain> {
    state: &'a D::State,
    epoch: Epoch,
    treasury: Coin,
    gov: GovState,
}

impl<'a, D: Domain> StoredLedger<'a, D> {
    pub(crate) fn new(state: &'a D::State) -> Result<Self, ChainError> {
        let epoch = crate::load_epoch::<D>(state)?;
        Ok(StoredLedger {
            state,
            epoch: epoch.number,
            treasury: epoch.initial_pots.treasury,
            gov: crate::read_singleton::<D, GovState>(state)?.unwrap_or_default(),
        })
    }

    fn pools(&self) -> Result<Vec<PoolState>, ValidationError> {
        self.state
            .iter_entities_typed::<PoolState>(PoolState::NS, None)
            .map_err(unavailable)?
            .map(|record| record.map(|(_, pool)| pool).map_err(unavailable))
            .collect()
    }

    fn stored_pool(&self, operator: &Hash<28>) -> Result<Option<PoolState>, ValidationError> {
        self.state
            .read_entity_typed::<PoolState>(PoolState::NS, &EntityKey::from(operator.as_slice()))
            .map_err(unavailable)
    }
}

/// The balance a registered account holds in `epoch`.
pub(crate) fn account_balance(
    account: &AccountState,
    credential: &StakeCredential,
    epoch: Epoch,
) -> Result<Coin, ValidationError> {
    if account.credential != *credential {
        return Err(unavailable("stored credential does not match account key"));
    }
    if !account.stake.is_at_epoch(epoch) {
        return Err(unavailable("account snapshot does not match current epoch"));
    }
    let stake = account
        .stake
        .live()
        .ok_or_else(|| unavailable("registered account has no live balance"))?;
    stake
        .rewards_sum
        .checked_sub(stake.withdrawals_sum)
        .ok_or_else(|| unavailable("recorded withdrawals exceed rewards"))
}

/// The hash of the BLS key a stored parameter set holds.
fn bls_key(params: &PoolParams) -> Option<BlsVerKeyHash> {
    BlsVerKeyHash::from_key(&params.bls_key.as_ref()?.bls_pubkey)
}

/// The registered pool a stored pool is, by the VRF key hashes and BLS key
/// hashes of its live and scheduled parameters.
pub(crate) fn registered_pool(pool: &PoolState) -> Option<DijkstraPool> {
    let live = pool.snapshot.live().filter(|x| !x.is_retired)?;
    let next = pool.snapshot.next();
    Some(DijkstraPool {
        vrf: live.params.vrf_keyhash,
        future_vrf: next.map(|x| x.params.vrf_keyhash),
        bls: bls_key(&live.params),
        future_bls: next.and_then(|x| bls_key(&x.params)),
    })
}

/// The parameters of a registered stored pool, its scheduled ones if it has
/// them, else its live ones, without the BLS key.
pub(crate) fn latest_params(pool: &PoolState) -> Option<DijkstraPoolParams> {
    let live = pool.snapshot.live().filter(|x| !x.is_retired)?;
    let params = &pool.snapshot.next().unwrap_or(live).params;
    Some(DijkstraPoolParams(PoolParam {
        vrf_keyhash: params.vrf_keyhash,
        pledge: params.pledge,
        cost: params.cost,
        margin: params.margin.clone(),
        reward_account: params.reward_account.clone().into(),
        pool_owners: params.pool_owners.clone(),
        relays: params.relays.clone(),
        pool_metadata: params.pool_metadata.clone(),
    }))
}

/// What later proposals and votes read of a stored governance action.
pub(crate) fn proposal_action(
    action: &ProposalAction,
) -> Result<DijkstraProposalAction, ValidationError> {
    Ok(match action {
        ProposalAction::ParamChange(set) => DijkstraProposalAction::ParameterChange {
            security_relevant: set.iter().any(|x| SECURITY_GROUP.contains(&x.kind())),
        },
        ProposalAction::HardFork(version) => {
            DijkstraProposalAction::HardForkInitiation { version: *version }
        }
        ProposalAction::TreasuryWithdrawal(_) => DijkstraProposalAction::TreasuryWithdrawals,
        ProposalAction::Other => return Err(unavailable("proposal stored without its action")),
        ProposalAction::NoConfidence => DijkstraProposalAction::NoConfidence,
        ProposalAction::UpdateCommittee { to_add, .. } => DijkstraProposalAction::UpdateCommittee {
            added: to_add.iter().map(|(member, _)| member.clone()).collect(),
        },
        ProposalAction::NewConstitution { .. } => DijkstraProposalAction::NewConstitution,
        ProposalAction::Info => DijkstraProposalAction::Information,
    })
}

impl<D: Domain> DijkstraLedgerState for StoredLedger<'_, D> {
    fn epoch(&self) -> Epoch {
        self.epoch
    }

    fn treasury(&self) -> Result<Coin, ValidationError> {
        Ok(self.treasury)
    }

    fn account(
        &self,
        credential: &StakeCredential,
    ) -> Result<Option<DijkstraAccount>, ValidationError> {
        let key = EntityKey::from(minicbor::to_vec(credential).map_err(unavailable)?);
        let account = self
            .state
            .read_entity_typed::<AccountState>(AccountState::NS, &key)
            .map_err(unavailable)?;
        match account.filter(AccountState::is_registered) {
            Some(account) => Ok(Some(DijkstraAccount {
                balance: account_balance(&account, credential, self.epoch)?,
                deposit: account
                    .deposit
                    .ok_or_else(|| unavailable("account stored without its deposit"))?,
            })),
            None => Ok(None),
        }
    }

    fn pool(&self, operator: &Hash<28>) -> Result<Option<DijkstraPool>, ValidationError> {
        Ok(self
            .stored_pool(operator)?
            .as_ref()
            .and_then(registered_pool))
    }

    fn vrf_count(&self, vrf: &Hash<32>) -> Result<u64, ValidationError> {
        Ok(self
            .pools()?
            .iter()
            .filter_map(registered_pool)
            .filter(|pool| pool.vrf == *vrf || pool.future_vrf == Some(*vrf))
            .count() as u64)
    }

    fn bls_key_registered(&self, key: &BlsVerKeyHash) -> Result<bool, ValidationError> {
        Ok(self
            .pools()?
            .iter()
            .filter_map(registered_pool)
            .any(|pool| pool.bls == Some(*key) || pool.future_bls == Some(*key)))
    }

    fn latest_pool_params(
        &self,
        operator: &Hash<28>,
    ) -> Result<Option<DijkstraPoolParams>, ValidationError> {
        Ok(self.stored_pool(operator)?.as_ref().and_then(latest_params))
    }

    fn drep(&self, credential: &StakeCredential) -> Result<Option<DijkstraDRep>, ValidationError> {
        let identifier = match credential {
            StakeCredential::AddrKeyhash(hash) => DRep::Key(*hash),
            StakeCredential::ScriptHash(hash) => DRep::Script(*hash),
        };
        let drep = self
            .state
            .read_entity_typed::<DRepState>(DRepState::NS, &drep_to_entity_key(&identifier))
            .map_err(unavailable)?;
        Ok(drep
            .filter(|x| x.registered_at.is_some() && !x.is_unregistered())
            .map(|x| DijkstraDRep { deposit: x.deposit }))
    }

    fn committee(&self) -> Result<Option<BTreeMap<StakeCredential, Epoch>>, ValidationError> {
        Ok(self.gov.committee.as_ref().map(|x| x.members.clone()))
    }

    fn committee_auths(
        &self,
    ) -> Result<BTreeMap<StakeCredential, DijkstraCommitteeAuth>, ValidationError> {
        Ok(self
            .gov
            .committee_auths
            .iter()
            .filter_map(|(cold, history)| {
                let auth = match &history.last()?.1 {
                    CommitteeAuthorization::HotCredential(hot) => {
                        DijkstraCommitteeAuth::Hot(hot.clone())
                    }
                    CommitteeAuthorization::Resigned(_) => DijkstraCommitteeAuth::Resigned,
                };
                Some((cold.clone(), auth))
            })
            .collect())
    }

    fn proposals(&self) -> Result<Vec<(GovActionId, DijkstraProposal)>, ValidationError> {
        let mut proposals = Vec::new();
        let stored = self
            .state
            .iter_entities_typed::<ProposalState>(ProposalState::NS, None)
            .map_err(unavailable)?;
        for record in stored {
            let (_, proposal) = record.map_err(unavailable)?;
            if !proposal.is_unresolved_at_close(self.epoch) {
                continue;
            }
            let expires_after = proposal
                .max_epoch
                .ok_or_else(|| unavailable("proposal stored without its expiry"))?;
            let action = proposal_action(&proposal.action)?;
            proposals.push((
                proposal.gov_action_id(),
                DijkstraProposal {
                    action,
                    expires_after,
                },
            ));
        }
        Ok(proposals)
    }

    fn roots(&self) -> Result<DijkstraGovRoots, ValidationError> {
        let roots = &self.gov.prev_gov_action_ids;
        Ok(DijkstraGovRoots {
            parameter_change: roots.pparam_update.clone(),
            hard_fork: roots.hard_fork.clone(),
            committee: roots.committee.clone(),
            constitution: roots.constitution.clone(),
        })
    }

    fn guardrail_script(&self) -> Result<Option<Hash<28>>, ValidationError> {
        Ok(self
            .gov
            .constitution
            .as_ref()
            .and_then(|x| x.guardrail_script))
    }
}

#[cfg(test)]
mod tests {
    use pallas::ledger::primitives::{conway::RationalNumber, dijkstra::BlsKey};

    use super::*;
    use crate::model::{EpochValue, PoolSnapshot};

    /// The active BLS key of pool cd090e in ledger record 1047 and the hash the
    /// ledger holds for it.
    const ACTIVE_KEY: &str = "121649f47f402f9ee82952e7f84f297e3930228e5bb8dc11082beeb4240472be227dfe778bc761df5277d9b17ed9f93303756ef4f79424f06a289850ac31350b6b6ce15d8fbd6ce3698460f7f6089fc1c5fcdc8de7a3cf68a42f805e5aa80e8b07fefb2186e1a8b5c8aa897110a214d0e45005664b9d74b509d7ed56df8e102bbde891672b9eabb14c20e16fb85019780e91075ad2b336cedb8961b93323e947435fdc7f46da01e9e7df9e8c997c30e9b7e3679ae31b3678219dfdd98147844b";
    const ACTIVE_HASH: &str = "4404abc6655e51a89fcc3eabe612318317aa06959132dfcc3cf7ff9520f1a086";

    /// The future BLS key of pool cd090e in ledger record 1047 and the hash the
    /// ledger holds for it.
    const FUTURE_KEY: &str = "11fc2c4acca9536e2b05d089161456cf33b7a6053eea9dd601d96f07ff324e4ed0638a20ae9701639d23892bcfc31d2a175f8a3fb30106dea222ed733e28984f91ee314bb0ea51d49bc2a502d247d31de372f0242983caef6e4ae65e4d3250e9015e7163ec7f0bc066d22a9698b5d4cb5eabc1a8c07d6254150b57ef4839aa74845142a219ccb3b406118b7b15ad21540ddb24294f5ef35567bb3c5e5ea73f786c0aa4a887b9506b09ce6d08fb6ae0c25fb91abf79c0ad698a24afad342f048f";
    const FUTURE_HASH: &str = "486997f535ee27bf550abffc250a2c02937e036e43267afb7fd1658bdb5b25b4";

    fn hex_of(hash: Option<BlsVerKeyHash>) -> Option<String> {
        hash.map(hex::encode)
    }

    fn params(vrf: u8, bls: Option<&str>) -> PoolParams {
        PoolParams {
            vrf_keyhash: Hash::from([vrf; 32]),
            pledge: 10,
            cost: 20,
            margin: RationalNumber {
                numerator: 1,
                denominator: 2,
            },
            reward_account: [[0xe0].as_slice(), &[3; 28]].concat(),
            pool_owners: vec![Hash::from([4; 28])],
            relays: vec![],
            pool_metadata: None,
            bls_key: bls.map(|key| BlsKey {
                bls_pubkey: hex::decode(key).unwrap().into(),
                bls_possession_proof: vec![0; 96].into(),
            }),
        }
    }

    fn pool(live: PoolParams, retired: bool, next: Option<PoolParams>) -> PoolState {
        let snapshot = |params| PoolSnapshot {
            is_retired: retired,
            blocks_minted: 0,
            params,
            is_new: false,
        };
        let mut value = EpochValue::with_live(5, snapshot(live));
        value.schedule(5, next.map(snapshot));
        PoolState {
            operator: Hash::from([1; 28]),
            snapshot: value,
            blocks_minted_total: 0,
            register_slot: 0,
            retiring_epoch: None,
            deposit: 0,
        }
    }

    #[test]
    fn a_pool_without_bls_keys_holds_none() {
        let registered = registered_pool(&pool(params(1, None), false, None)).unwrap();
        assert_eq!((registered.bls, registered.future_bls), (None, None));
    }

    #[test]
    fn a_pool_holds_the_ledger_hashes_of_its_live_and_scheduled_bls_keys() {
        let stored = pool(
            params(1, Some(ACTIVE_KEY)),
            false,
            Some(params(2, Some(FUTURE_KEY))),
        );
        let registered = registered_pool(&stored).unwrap();
        assert_eq!(
            (hex_of(registered.bls), hex_of(registered.future_bls)),
            (Some(ACTIVE_HASH.into()), Some(FUTURE_HASH.into()))
        );
    }

    fn expected(vrf: u8) -> Option<DijkstraPoolParams> {
        Some(DijkstraPoolParams(PoolParam {
            vrf_keyhash: Hash::from([vrf; 32]),
            pledge: 10,
            cost: 20,
            margin: RationalNumber {
                numerator: 1,
                denominator: 2,
            },
            reward_account: [[0xe0].as_slice(), &[3; 28]].concat().into(),
            pool_owners: vec![Hash::from([4; 28])],
            relays: vec![],
            pool_metadata: None,
        }))
    }

    #[test]
    fn a_retired_pool_has_no_latest_parameters() {
        let stored = pool(params(1, None), true, Some(params(2, None)));
        assert_eq!(latest_params(&stored), None);
    }

    #[test]
    fn a_pool_without_scheduled_parameters_has_its_live_ones_as_its_latest() {
        let stored = pool(params(1, Some(ACTIVE_KEY)), false, None);
        assert_eq!(latest_params(&stored), expected(1));
    }

    #[test]
    fn a_pool_with_scheduled_parameters_has_them_as_its_latest() {
        let stored = pool(params(1, None), false, Some(params(2, Some(FUTURE_KEY))));
        assert_eq!(latest_params(&stored), expected(2));
    }
}
