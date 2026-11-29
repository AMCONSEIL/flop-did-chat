// Live read-only probe for Testnet direct miners: verifies signed info-proof,
// DNS-pinned public HTTPS origin, finalized chain status, calibration and free balance.
import { randomBytes } from "node:crypto";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";
import { ApiPromise, WsProvider } from "@polkadot/api";
import { cryptoWaitReady, decodeAddress, encodeAddress } from "@polkadot/util-crypto";
import { hexToU8a, u8aEq } from "@polkadot/util";
import { fetchSessionInfoProof, verifySessionInfoProof, modelIdentityHash } from "./node_modules/@flop-labs/sdk/dist/miner-admission.js";
import { chainText } from "./node_modules/@flop-labs/sdk/dist/chain-text.js";
import { TESTNET_GENESIS, checkDirectNetwork, directDiagnostic } from "./direct_runtime.mjs";
import { minerFetch, minerOrigin } from "./miner_transport.mjs";

export const DEFAULT_MIN_BALANCE_RAW = 1_000_000_000_000_000_000n; // 1.0 FLOP
const BARE_HASH = /^[0-9a-f]{64}$/;
const SLUG = /^[a-z0-9][a-z0-9._-]*\/[a-z0-9][a-z0-9._-]*$/;
const PRECISIONS = ["FP32", "FP16", "BF16", "INT8", "INT4", "Mixed"];
const WORKER_VERSION = /^v?\d+\.\d+\.\d+(?:[-+][\w.-]+)?$/;
const amount = value => BigInt(value.toString());
const bytes = hex => hexToU8a("0x" + hex);

function fallbackName(origin) {
  try { return new URL(origin).hostname.slice(0, 80); }
  catch { return "miner"; }
}

async function verifyRegistry(identity, registry) {
  const precision = PRECISIONS[identity.precision];
  if (!precision) return false;
  try {
    const [registered, policies, root] = await Promise.all([
      registry.models(identity.modelHash),
      registry.allowedDecodePolicies(identity.modelHash),
      registry.measuredRoots(identity.modelHash, precision),
    ]);
    if (!registered?.isSome || !policies?.isSome || !root?.isSome) return false;
    const row = registered.unwrap();
    return row.status.toString() === "Verified"
      && chainText(row.get?.("modelName") ?? row.modelName) === identity.registryModel
      && chainText(row.get?.("version") ?? row.version) === identity.registryVersion
      && row.supportedPrecisions.some(value => value.toString() === precision)
      && policies.unwrap().some(policy => u8aEq(policy.toU8a(true), identity.decodePolicyHash))
      && u8aEq(root.unwrap().toU8a(true), identity.measuredRoot);
  } catch {
    return false;
  }
}

export async function probeMiner(entry, { at, block, fetchFactory = minerFetch, minBalanceRaw = DEFAULT_MIN_BALANCE_RAW, timeoutMs = 6000 }) {
  let origin;
  try {
    origin = minerOrigin(entry.endpoint);
  } catch {
    return { name: String(entry.name || "miner").slice(0, 80), address: entry.address || null, endpoint: String(entry.endpoint || ""), status: "offline", ready: false, model: null, registry_model: null, worker_version: null, free_balance_raw: null, min_balance_ok: false };
  }
  const name = typeof entry.name === "string" && entry.name.trim() ? entry.name.trim().slice(0, 80) : fallbackName(origin);
  const base = { name, address: entry.address || null, endpoint: origin, status: "offline", ready: false, model: null, registry_model: null, worker_version: null, free_balance_raw: null, min_balance_ok: false };
  try {
    await cryptoWaitReady();
    const pinnedFetch = await fetchFactory(origin);
    const timedFetch = (target, init = {}) => pinnedFetch(target, { ...init, signal: AbortSignal.timeout(timeoutMs) });
    const challenge = randomBytes(32);
    const proof = await fetchSessionInfoProof(origin, challenge, timedFetch);
    if (!proof || !BARE_HASH.test(proof.account_id || "") || !BARE_HASH.test(proof.enclave_key || "")) {
      return { ...base, status: "proof_invalid" };
    }
    const accountBytes = bytes(proof.account_id);
    const derivedAddress = encodeAddress(accountBytes, 42);
    if (entry.address && !u8aEq(decodeAddress(entry.address), accountBytes)) {
      return { ...base, address: entry.address, status: "proof_invalid" };
    }
    if (entry.enclaveKey && entry.enclaveKey !== proof.enclave_key) {
      return { ...base, address: derivedAddress, status: "proof_invalid" };
    }
    const wire = proof.model_identity;
    if (!wire || !SLUG.test(wire.requested_slug || "")
        || ![wire.model_hash, wire.measured_root, wire.decode_policy_hash].every(h => BARE_HASH.test(h || ""))
        || !PRECISIONS[wire.precision]) {
      return { ...base, address: derivedAddress, status: "proof_invalid" };
    }
    const identity = {
      requestedSlug: wire.requested_slug,
      registryModel: wire.registry_model,
      registryVersion: wire.registry_version,
      backendModelName: wire.backend_model_name,
      precision: wire.precision,
      modelHash: bytes(wire.model_hash),
      measuredRoot: bytes(wire.measured_root),
      decodePolicyHash: bytes(wire.decode_policy_hash),
    };
    const sessionKey = bytes(proof.enclave_key);
    const verified = verifySessionInfoProof(proof, {
      challenge,
      genesisHash: hexToU8a(TESTNET_GENESIS),
      account: accountBytes,
      enclaveKey: sessionKey,
      modelIdentityHash: modelIdentityHash(identity),
    });
    const workerVersion = typeof proof.image?.version === "string" && WORKER_VERSION.test(proof.image.version) ? proof.image.version : null;
    if (!verified && proof.ready === true) {
      return { ...base, address: derivedAddress, model: identity.requestedSlug, registry_model: identity.registryModel, worker_version: workerVersion, status: "proof_invalid" };
    }
    if (proof.ready !== true) {
      // Check free balance anyway so UI can inform the user accurately.
      let freeRaw = null;
      try {
        const acct = await at.query.system.account(derivedAddress);
        freeRaw = amount(acct.data.free);
      } catch {}
      return {
        ...base, address: derivedAddress, model: identity.requestedSlug, registry_model: identity.registryModel,
        worker_version: workerVersion, free_balance_raw: freeRaw === null ? null : String(freeRaw),
        min_balance_ok: freeRaw !== null && freeRaw >= minBalanceRaw,
        status: freeRaw !== null && freeRaw < minBalanceRaw ? "low_balance" : "not_ready",
      };
    }
    if (!workerVersion) {
      return { ...base, address: derivedAddress, model: identity.requestedSlug, registry_model: identity.registryModel, status: "proof_invalid" };
    }
    const [minerRow, calibration, acct, regOk] = await Promise.all([
      at.query.minerStaking.miners(derivedAddress),
      at.query.hwCalibration.benchmarkBurstCaps(derivedAddress),
      at.query.system.account(derivedAddress),
      verifyRegistry(identity, at.query.modelRegistry),
    ]);
    const freeBalance = amount(acct.data.free);
    const minOk = freeBalance >= minBalanceRaw;
    let status = "ready";
    if (!minerRow?.isSome || !minerRow.unwrap().isActive.isTrue) status = "inactive";
    else if (!calibration?.isSome || BigInt(block) >= amount(calibration.unwrap().acceptedAt) + amount(at.consts.hwCalibration.calibrationLeaseBlocks)) status = "uncalibrated";
    else if (!regOk) status = "proof_invalid";
    else if (!minOk) status = "low_balance";
    return {
      name, address: derivedAddress, endpoint: origin, status, ready: status === "ready",
      model: identity.requestedSlug, registry_model: identity.registryModel,
      worker_version: workerVersion, free_balance_raw: String(freeBalance), min_balance_ok: minOk,
    };
  } catch {
    return base;
  }
}

async function main() {
  const deadline = setTimeout(() => process.exit(1), 35_000);
  const provider = new WsProvider("wss://testnet.flop.network", false);
  const send = payload => process.stdout.write(JSON.stringify(payload) + "\n");
  try {
    const input = createInterface({ input: process.stdin, crlfDelay: Infinity })[Symbol.asyncIterator]();
    const line = await input.next();
    if (line.done) throw Error("Input closed");
    const req = JSON.parse(line.value);
    const entries = Array.isArray(req.miners) ? req.miners.slice(0, 30) : [];
    const minBalanceRaw = typeof req.min_balance_raw === "string" && /^\d+$/.test(req.min_balance_raw)
      ? BigInt(req.min_balance_raw) : DEFAULT_MIN_BALANCE_RAW;
    await provider.connect();
    const api = await ApiPromise.create({ provider, throwOnConnect: true, throwOnUnknown: true, noInitWarn: true });
    checkDirectNetwork(api);
    const hash = await api.rpc.chain.getFinalizedHead();
    const [at, header] = await Promise.all([api.at(hash), api.rpc.chain.getHeader(hash)]);
    const block = Number(header.number.toString());
    const results = await Promise.all(entries.map(entry => probeMiner(entry, { at, block, minBalanceRaw })));
    send({ ok: true, block, miners: results });
  } catch (error) {
    send({ ok: false, ...directDiagnostic(error) });
  } finally {
    await provider.disconnect().catch(() => {});
    clearTimeout(deadline);
    process.stdin.destroy();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  void main();
}
