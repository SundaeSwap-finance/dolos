#!/bin/sh
# Compiles one module of this directory against a prebuilt cardano-ledger
# package store, mounted read only.
# Usage: build.sh <module> <store dir> <work dir>
set -eu
M=$1
STORE=$2
WORK=$3
IMAGE=${IMAGE:-$(sh "$(dirname "$0")/../image.sh")}
INPLACE=$STORE/cardano-ledger/dist-newstyle/packagedb/ghc-9.6.7
# Prints the id of the in place testlib of the ledger package $1 in the store.
testlib() {
  basename "$(ls "$INPLACE/$1"-[0-9]*-inplace-testlib.conf)" .conf
}
mkdir -p "$WORK/bin" "$WORK/obj" "$WORK/out"
cp "$(dirname "$0")"/*.hs "$WORK/"
docker run --rm -v "$STORE":/work:ro -v "$WORK":/probe -w /probe "$IMAGE" \
  ghc -O0 -hide-all-packages -package-env - \
    -package-db /work/cabal-dir/store/ghc-9.6.7/package.db \
    -package-db /work/cardano-ledger/dist-newstyle/packagedb/ghc-9.6.7 \
    -package base -package containers -package data-default -package microlens \
    -package cardano-strict-containers -package cardano-data -package cardano-slotting \
    -package cardano-ledger-core -package cardano-ledger-shelley -package cardano-ledger-mary \
    -package cardano-ledger-dijkstra -package cardano-ledger-conway -package cardano-ledger-binary \
    -package-id "$(testlib cardano-ledger-core)" \
    -package small-steps -package transformers -package bytestring -package base16-bytestring \
    -package hspec -package ImpSpec -package aeson -package cardano-ledger-alonzo \
    -package plutus-ledger-api -package plutus-core -package serialise -package mtl -package text \
    -package cardano-ledger-byron -package cardano-crypto-wrapper -package cardano-crypto-class \
    -package primitive -package cborg -package time -package microlens-mtl \
    -package-id "$(testlib cardano-ledger-dijkstra)" \
    -package-id "$(testlib cardano-ledger-shelley)" \
    -package-id "$(testlib cardano-ledger-conway)" \
    -package-id "$(testlib cardano-ledger-alonzo)" \
    -package-id "$(testlib cardano-ledger-babbage)" \
    -package-id "$(testlib cardano-ledger-mary)" \
    -package-id "$(testlib cardano-ledger-allegra)" \
    -outputdir "/probe/obj/$M" -o "/probe/bin/$M" "$M.hs"
