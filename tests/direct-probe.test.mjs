import test from "node:test";
import assert from "node:assert/strict";
import { encodeAddress } from "@polkadot/util-crypto";
import { hexToU8a } from "@polkadot/util";
import { ready, SessionKey } from "../node_modules/@flop-labs/sdk/dist/compute-channel/crypto.js";
import { signSessionInfo } from "../node_modules/@flop-labs/sdk/dist/miner-admission.js";
import { TESTNET_GENESIS } from "../direct_runtime.mjs";
import { probeMiner, DEFAULT_MIN_BALANCE_RAW } from "../miner_probe.mjs";

await ready();
const fill = n => new Uint8Array(32).fill(n);

function makeChainMock({ active = true, calibrated = true, freeRaw = 5n * 10n ** 18n, verified = true, model } = {}) {
  const mkSome = val => ({ isSome: true, unwrap: () => val });
  const none = { isSome: false };
  return {
    block: 380_000,
    at: {
      consts: { hwCalibration: { calibrationLeaseBlocks: 50_000n } },
      query: {
        minerStaking: {
          miners: async () => active ? mkSome({ isActive: { isTrue: true } }) : mkSome({ isActive: { isTrue: false } }),
        },
        hwCalibration: {
          benchmarkBurstCaps: async () => calibrated ? mkSome({ acceptedAt: 370_000n }) : none,
        },
        system: {
          account: async () => ({ data: { free: freeRaw } }),
        },
        modelRegistry: {
          models: async () => verified ? mkSome({
            status: { toString: () => "Verified" },
            modelName: model.registryModel,
            version: model.registryVersion,
            supportedPrecisions: [{ toString: () => "BF16" }],
          }) : none,
          allowedDecodePolicies: async () => mkSome([{ toU8a: () => model.decodePolicyHash }]),
          measuredRoots: async () => mkSome({ toU8a: () => model.measuredRoot }),
        },
      },
    },
  };
}

function makeSignedFetch(enclave, accountBytes, model, { readyFlag = true, modify = () => {} } = {}) {
  return async () => async (_url, opts) => {
    const { challenge } = JSON.parse(opts.body);
    const proof = signSessionInfo(enclave, hexToU8a("0x" + challenge), {
      genesisHash: hexToU8a(TESTNET_GENESIS),
      account: accountBytes,
      modelIdentity: model,
      ready: readyFlag,
      image: { version: "0.1.520", revision: "test" },
    });
    modify(proof);
    return Response.json(proof);
  };
}

test("probeMiner verifies signed ready miner and flags low-balance, unready and invalid proofs", async () => {
  const enclave = SessionKey.fromSeed(fill(1));
  const accountBytes = fill(7);
  const address = encodeAddress(accountBytes, 42);
  const model = {
    requestedSlug: "qwen/qwen3-4b",
    registryModel: "Qwen/Qwen3-4B",
    registryVersion: "1",
    backendModelName: "Qwen/Qwen3-4B",
    precision: 2,
    modelHash: fill(2),
    measuredRoot: fill(3),
    decodePolicyHash: fill(4),
  };

  const ok = await probeMiner({ name: "TestMiner", endpoint: "https://miner.example.org" }, {
    ...makeChainMock({ model, freeRaw: 5n * 10n ** 18n }),
    fetchFactory: makeSignedFetch(enclave, accountBytes, model, { readyFlag: true }),
    minBalanceRaw: DEFAULT_MIN_BALANCE_RAW,
  });
  assert.equal(ok.status, "ready");
  assert.equal(ok.ready, true);
  assert.equal(ok.address, address);
  assert.equal(ok.model, "qwen/qwen3-4b");

  const low = await probeMiner({ name: "LowBal", endpoint: "https://miner.example.org" }, {
    ...makeChainMock({ model, freeRaw: 50_000_000_000_000_000n }),
    fetchFactory: makeSignedFetch(enclave, accountBytes, model, { readyFlag: true }),
  });
  assert.equal(low.status, "low_balance");
  assert.equal(low.ready, false);

  const badSig = await probeMiner({ name: "BadSig", endpoint: "https://miner.example.org" }, {
    ...makeChainMock({ model }),
    fetchFactory: makeSignedFetch(enclave, accountBytes, model, { readyFlag: true, modify: p => { p.image.version = "9.9.9"; } }),
  });
  assert.equal(badSig.status, "proof_invalid");
  assert.equal(badSig.ready, false);

  const notReady = await probeMiner({ name: "NotReady", endpoint: "https://miner.example.org" }, {
    ...makeChainMock({ model }),
    fetchFactory: makeSignedFetch(enclave, accountBytes, model, { readyFlag: false }),
  });
  assert.equal(notReady.status, "not_ready");
  assert.equal(notReady.ready, false);

  const localRejected = await probeMiner({ name: "Local", endpoint: "https://127.0.0.1" }, {
    ...makeChainMock({ model }),
  });
  assert.equal(localRejected.status, "offline");
  assert.equal(localRejected.ready, false);
});
