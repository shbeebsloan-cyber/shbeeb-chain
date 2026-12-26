// Copyright (c) 2010 Satoshi Nakamoto
// Copyright (c) 2009-present The Bitcoin Core developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#include <kernel/chainparams.h>

#include <chainparamsseeds.h>
#include <consensus/amount.h>
#include <consensus/merkle.h>
#include <consensus/params.h>
#include <crypto/hex_base.h>
#include <hash.h>
#include <kernel/messagestartchars.h>
#include <primitives/block.h>
#include <primitives/transaction.h>
#include <script/interpreter.h>
#include <script/script.h>
#include <script/verify_flags.h>
#include <uint256.h>
#include <util/chaintype.h>
#include <util/log.h>
#include <util/strencodings.h>

#include <algorithm>
#include <array>
#include <cassert>
#include <cstdint>
#include <cstring>
#include <iterator>
#include <map>
#include <span>
#include <utility>

using namespace util::hex_literals;

static CBlock CreateGenesisBlock(const char* pszTimestamp, const CScript& genesisOutputScript, uint32_t nTime, uint32_t nNonce, uint32_t nBits, int32_t nVersion, const CAmount& genesisReward)
{
    CMutableTransaction txNew;
    txNew.version = 1;
    txNew.vin.resize(1);
    txNew.vout.resize(1);
    txNew.vin[0].scriptSig = CScript() << 486604799 << CScriptNum(4) << std::vector<unsigned char>((const unsigned char*)pszTimestamp, (const unsigned char*)pszTimestamp + strlen(pszTimestamp));
    txNew.vout[0].nValue = genesisReward;
    txNew.vout[0].scriptPubKey = genesisOutputScript;

    CBlock genesis;
    genesis.nTime    = nTime;
    genesis.nBits    = nBits;
    genesis.nNonce   = nNonce;
    genesis.nVersion = nVersion;
    genesis.vtx.push_back(MakeTransactionRef(std::move(txNew)));
    genesis.hashPrevBlock.SetNull();
    genesis.hashMerkleRoot = BlockMerkleRoot(genesis);
    return genesis;
}

/**
 * Build the genesis block. Note that the output of its generation
 * transaction cannot be spent since it did not originally exist in the
 * database.
 *
 * CBlock(hash=000000000019d6, ver=1, hashPrevBlock=00000000000000, hashMerkleRoot=4a5e1e, nTime=1231006505, nBits=1d00ffff, nNonce=2083236893, vtx=1)
 *   CTransaction(hash=4a5e1e, ver=1, vin.size=1, vout.size=1, nLockTime=0)
 *     CTxIn(COutPoint(000000, -1), coinbase 04ffff001d0104455468652054696d65732030332f4a616e2f32303039204368616e63656c6c6f72206f6e206272696e6b206f66207365636f6e64206261696c6f757420666f722062616e6b73)
 *     CTxOut(nValue=50.00000000, scriptPubKey=0x5F1DF16B2B704C8A578D0B)
 *   vMerkleTree: 4a5e1e
 */
static CBlock CreateGenesisBlock(uint32_t nTime, uint32_t nNonce, uint32_t nBits, int32_t nVersion, const CAmount& genesisReward)
{
    const char* pszTimestamp = "The Times 03/Jan/2009 Chancellor on brink of second bailout for banks";
    const CScript genesisOutputScript = CScript() << "04678afdb0fe5548271967f1a67130b7105cd6a828e03909a67962e0ea1f61deb649f6bc3f4cef38c4f35504e51ec112de5c384df7ba0b8d578a4c702b6bf11d5f"_hex << OP_CHECKSIG;
    return CreateGenesisBlock(pszTimestamp, genesisOutputScript, nTime, nNonce, nBits, nVersion, genesisReward);
}

// Shbeeb Chain genesis: same construction as Bitcoin's, new message, unspendable OP_RETURN output.
static CBlock CreateShbeebGenesisBlock(uint32_t nTime, uint32_t nNonce, uint32_t nBits)
{
    const char* pszTimestamp = "Shbeeb Chain 06/Dec/2026 Bitcoin-style mining that trains AI";
    const CScript genesisOutputScript = CScript() << OP_RETURN;
    return CreateGenesisBlock(pszTimestamp, genesisOutputScript, nTime, nNonce, nBits, 1, 10 * COIN);
}

void CChainParams::ApplyDeploymentOptions(const DeploymentOptions& opts)
{
    for (const auto& [dep, height] : opts.activation_heights) {
        switch (dep) {
        case Consensus::BuriedDeployment::DEPLOYMENT_SEGWIT:
            consensus.SegwitHeight = int{height};
            break;
        case Consensus::BuriedDeployment::DEPLOYMENT_HEIGHTINCB:
            consensus.BIP34Height = int{height};
            break;
        case Consensus::BuriedDeployment::DEPLOYMENT_DERSIG:
            consensus.BIP66Height = int{height};
            break;
        case Consensus::BuriedDeployment::DEPLOYMENT_CLTV:
            consensus.BIP65Height = int{height};
            break;
        case Consensus::BuriedDeployment::DEPLOYMENT_CSV:
            consensus.CSVHeight = int{height};
            break;
        }
    }
    if (opts.training_v3_height) consensus.training_v3_height = *opts.training_v3_height;
    if (opts.training_model2_height) consensus.training_model2_height = *opts.training_model2_height;
    if (opts.training_ladder_height) consensus.training_ladder_height = *opts.training_ladder_height;
    if (opts.training_merge_height) consensus.training_merge_height = *opts.training_merge_height;
    if (opts.training_fallback_height) consensus.training_fallback_height = *opts.training_fallback_height;
    if (opts.training_experts_height) consensus.training_experts_height = *opts.training_experts_height;
    if (opts.training_deposit_protection_height) consensus.training_deposit_protection_height = *opts.training_deposit_protection_height;
    if (opts.training_scripts_height) consensus.training_scripts_height = *opts.training_scripts_height;
    if (opts.training_fair_height) consensus.training_fair_height = *opts.training_fair_height;
    if (opts.block_time_limit_height) consensus.block_time_limit_height = *opts.block_time_limit_height;
    if (opts.training_restitution_height) consensus.training_restitution_height = *opts.training_restitution_height;
    if (opts.training_restitution_round) consensus.training_restitution_round = *opts.training_restitution_round;
    if (opts.training_compress_height) consensus.training_compress_height = *opts.training_compress_height;
    if (opts.training_transformer_height) consensus.training_transformer_height = *opts.training_transformer_height;
    if (opts.training_tokt2_height) consensus.training_tokt2_height = *opts.training_tokt2_height;
    if (opts.training_tokt3_height) consensus.training_tokt3_height = *opts.training_tokt3_height;
    if (opts.training_slm_height) consensus.training_slm_height = *opts.training_slm_height;
    if (opts.training_forever_height) consensus.training_forever_height = *opts.training_forever_height;

    for (const auto& [deployment_pos, version_bits_params] : opts.version_bits_parameters) {
        consensus.vDeployments[deployment_pos].nStartTime = version_bits_params.start_time;
        consensus.vDeployments[deployment_pos].nTimeout = version_bits_params.timeout;
        consensus.vDeployments[deployment_pos].min_activation_height = version_bits_params.min_activation_height;
    }
}

/**
 * Main network on which people trade goods and services.
 */
class CMainParams : public CChainParams {
public:
    CMainParams(const MainNetOptions& opts) {
        m_chain_type = ChainType::MAIN;
        consensus.signet_blocks = false;
        consensus.signet_challenge.clear();
        // 10 SHBC per block, halving every 1,050,000 blocks (~4 years at 2 minutes) -> 21M SHBC total.
        consensus.nSubsidyHalvingInterval = 1'050'000;
        // Every Bitcoin soft fork is active from the first block.
        consensus.BIP34Height = 1;
        consensus.BIP34Hash = uint256{};
        consensus.BIP65Height = 1;
        consensus.BIP66Height = 1;
        consensus.CSVHeight = 1;
        consensus.SegwitHeight = 1;
        consensus.MinBIP9WarningHeight = 0;
        // Low minimum difficulty so a brand-new network can start with a few miners.
        consensus.powLimit = uint256{"000fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"};
        consensus.nPowTargetTimespan = 24 * 60 * 60; // retarget daily (720 blocks)
        consensus.nPowTargetSpacing = 2 * 60;        // 2-minute blocks
        consensus.fPowAllowMinDifficultyBlocks = false;
        consensus.enforce_BIP94 = true;              // timewarp protection from day one
        consensus.fPowNoRetargeting = false;
        consensus.asert_activation_height = 1;         // ASERT every block, anchored on genesis
        consensus.asert_half_life = 2 * 60 * 60;       // 2-hour half-life (60 blocks)
        consensus.training_epoch = 60;                 // proof of training: 2-hour rounds
        consensus.training_slices = 10;
        consensus.training_genesis_model = uint256{"607520611571fa9944c935389b20c2fc2148b9e5c5d8f3d2b4ec5903e1efa22b"};
        consensus.training_v2_height = 0;               // v2 from the start (no trainer could afford a ticket before block 101)
        consensus.training_v3_height = 1800;            // v3 (deposits, disputes) from round 30
        consensus.training_model2_height = 2400;        // byte-v2 phases may train from round 40
        consensus.training_ladder_height = 2700;        // the model ladder (byte-v3..v5, then continual) from round 45
        consensus.training_merge_height = 3600;        // merging: the next model averages every accepted commit, from round 60
        consensus.training_fallback_height = 12000; // v4 (v0.2.2): fallback line and rollback from round 200
        consensus.training_experts_height = 15000; // part C (v0.2.3): experts once Shbeeb AI 3 ends
        consensus.training_experts_phase = 13;  // experts fork from Shbeeb AI 3 when it ends
        consensus.training_deposit_protection_height = 10080; // round 168
        consensus.training_restitution_height = 18600; // v0.2.8: round 310's first block re-issues round 204's deposits
        consensus.training_restitution_round = 204;     // its 348 checks never reached a block (no verdicts at all)
        // contrib/shbeeb/training/FAIR-CHECKS.md. Only standard payout addresses from round
        // 310; the fair-checks rules and the 10-minute block time limit from round 360.
        consensus.training_scripts_height = 18600;
        consensus.training_fair_height = 21600;
        consensus.block_time_limit_height = 21600;
        consensus.training_compress_height = 18000; // part B (v0.2.4): 4-bit compressed finals
        consensus.training_compress_phase = 8;  // from tok-t2 on
        consensus.training_transformer_height = 4800;  // tok-t1 (phase 7) from round 80
        consensus.training_tokt2_height = 6000;        // tok-t2 (phase 8) from round 100
        consensus.training_tokt3_height = 7200;        // tok-t3 (phase 9) from round 120
        consensus.training_slm_height = 8400;          // Shbeeb SLM and after (phase 10 up) from round 140
        consensus.training_slm_floor = 102'720;        // 100 tokens/weight x 126,222,336 / 122,880 tokens a commit
        consensus.training_forever_height = 20'000'000; // from here the model trains forever, no more phases
        consensus.training_deposit = 10 * COIN;
        consensus.training_bond = 1 * COIN;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].bit = 28;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nStartTime = Consensus::BIP9Deployment::NEVER_ACTIVE;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nTimeout = Consensus::BIP9Deployment::NO_TIMEOUT;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].min_activation_height = 0;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].threshold = 648; // 90% of 720
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].period = 720;

        ApplyDeploymentOptions(opts.dep_opts);

        // Refreshed for every release: contrib/shbeeb/release/chain-checkpoint.py --write (and --check in make-packages.sh).
        consensus.nMinimumChainWork = uint256{"00000000000000000000000000000000000000000000000000023b2a974089d5"};
        consensus.defaultAssumeValid = uint256{"755f340c6dda6f2573764c1e57a119e221e2bd3d8393fa1c609374f84e4300ef"}; // 13959

        // "SHB1" with the high bit set: never matches Bitcoin's networks.
        pchMessageStart[0] = 0xd3;
        pchMessageStart[1] = 0xc8;
        pchMessageStart[2] = 0xc2;
        pchMessageStart[3] = 0xb1;
        nDefaultPort = 9733;
        nPruneAfterHeight = 100000;
        m_assumed_blockchain_size = 1;
        m_assumed_chain_state_size = 1;

        // Mainnet launch, 7 Dec 2026. Starts at ~8M guesses per block (not powLimit) so the first GPUs
        // don't instamine; ASERT (anchored here) moves it from there.
        genesis = CreateShbeebGenesisBlock(1796603400, 15450220, 0x1e020000);
        consensus.hashGenesisBlock = genesis.GetHash();
        assert(consensus.hashGenesisBlock == uint256{"994dc3afc0041c0994c6c221995c4c9db245b2053a683b2de7261d45d248a104"});
        // ShbeebHash of genesis, from contrib/shbeeb/shbeebhash.py: checks the node and the reference agree.
        assert(genesis.GetPoWHash() == uint256{"000001f1c49f1aa5801e65f28478ad79e734e2b4cb81f96fa41f4c64394ffd24"});
        assert(genesis.hashMerkleRoot == uint256{"c3b3548869a9206a0f555b7bab95b637e7c14071264d102f0ac2898f39a8a376"});

        // Seed node 16.58.177.144 (static IP): port 9733 directly, and port 80 (its front routes the main magic to
        // 9733). seed.sloanshbeeb.com is a DNS name for it, so the address can change later without a new release.
        vFixedSeeds = std::vector<uint8_t>(std::begin(chainparams_seed_main), std::end(chainparams_seed_main));
        vSeeds.clear();
        vSeeds.emplace_back("seed.sloanshbeeb.com");

        base58Prefixes[PUBKEY_ADDRESS] = std::vector<unsigned char>(1,63);   // addresses start with S
        base58Prefixes[SCRIPT_ADDRESS] = std::vector<unsigned char>(1,125);  // s
        base58Prefixes[SECRET_KEY] =     std::vector<unsigned char>(1,191);
        base58Prefixes[EXT_PUBLIC_KEY] = {0x04, 0x88, 0xB2, 0x1E};
        base58Prefixes[EXT_SECRET_KEY] = {0x04, 0x88, 0xAD, 0xE4};

        bech32_hrp = "shb";

        fDefaultConsistencyChecks = false;
        m_is_mockable_chain = false;

        m_assumeutxo_data = {};
        chainTxData = ChainTxData{
            // Data from RPC: getchaintxstats 4096 1ab2b36ca9606fe3e042a993bff5430adf2b2cea1e2764d1c04fdaad751eb550
            .nTime    = 1798071284,
            .tx_count = 27563,
            .dTxRate  = 0.02858051748997121,
        };

        m_headers_sync_params = HeadersSyncParams{
            .commitment_period = 275,
            .redownload_buffer_size = 7017,
        };
    }
};

/**
 * Testnet (v3): public test network which is reset from time to time.
 */
class CTestNetParams : public CChainParams {
public:
    CTestNetParams(const TestNetOptions& opts) {
        m_chain_type = ChainType::TESTNET;
        consensus.signet_blocks = false;
        consensus.signet_challenge.clear();
        consensus.nSubsidyHalvingInterval = 210000;
        consensus.script_flag_exceptions.emplace( // BIP16 exception
            uint256{"00000000dd30457c001f4095d208cc1296b0eed002427aa599874af7a432b105"}, SCRIPT_VERIFY_NONE);
        consensus.BIP34Height = 21111;
        consensus.BIP34Hash = uint256{"0000000023b3a96d3484e5abb3755c413e7d41500f8e2a5c3f0dd01299cd8ef8"};
        consensus.BIP65Height = 581885; // 00000000007f6655f22f98e72ed80d8b06dc761d5da09df0fa1dc4be4f861eb6
        consensus.BIP66Height = 330776; // 000000002104c8c45e99a8853285a3b592602a3ccde2b832481da85e9e4ba182
        consensus.CSVHeight = 770112; // 00000000025e930139bac5c6c31a403776da130831ab85be56578f3fa75369bb
        consensus.SegwitHeight = 834624; // 00000000002b980fcd729daaa248fd9316a5200e9b367f4ff2c42453e84201ca
        consensus.MinBIP9WarningHeight = 2013984; // taproot activation height + miner confirmation window
        consensus.powLimit = uint256{"00000000ffffffffffffffffffffffffffffffffffffffffffffffffffffffff"};
        consensus.nPowTargetTimespan = 14 * 24 * 60 * 60; // two weeks
        consensus.nPowTargetSpacing = 10 * 60;
        consensus.fPowAllowMinDifficultyBlocks = true;
        consensus.enforce_BIP94 = false;
        consensus.fPowNoRetargeting = false;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].bit = 28;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nStartTime = Consensus::BIP9Deployment::NEVER_ACTIVE;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nTimeout = Consensus::BIP9Deployment::NO_TIMEOUT;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].min_activation_height = 0; // No activation delay
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].threshold = 1512; // 75%
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].period = 2016;

        ApplyDeploymentOptions(opts.dep_opts);

        // Shbeeb: nobody runs this network. Bitcoin's own chain work and known good block can never be reached here.
        consensus.nMinimumChainWork = uint256{};
        consensus.defaultAssumeValid = uint256{};

        pchMessageStart[0] = 0xd3;
        pchMessageStart[1] = 0xc8;
        pchMessageStart[2] = 0xc2;
        pchMessageStart[3] = 0x03;
        nDefaultPort = 18333;
        nPruneAfterHeight = 1000;
        m_assumed_blockchain_size = 1;
        m_assumed_chain_state_size = 1;

        genesis = CreateGenesisBlock(1296688602, 414098458, 0x1d00ffff, 1, 50 * COIN);
        consensus.hashGenesisBlock = genesis.GetHash();
        assert(consensus.hashGenesisBlock == uint256{"000000000933ea01ad0ee984209779baaec3ced90fa3f408719526f8d77f4943"});
        assert(genesis.hashMerkleRoot == uint256{"4a5e1e4baab89f3a32518a88c31bc87f618f76673e2cc77ab2127b7afdeda33b"});

        vFixedSeeds.clear();
        vSeeds.clear();
        // nodes with support for servicebits filtering should be at the top

        base58Prefixes[PUBKEY_ADDRESS] = std::vector<unsigned char>(1,111);
        base58Prefixes[SCRIPT_ADDRESS] = std::vector<unsigned char>(1,196);
        base58Prefixes[SECRET_KEY] =     std::vector<unsigned char>(1,239);
        base58Prefixes[EXT_PUBLIC_KEY] = {0x04, 0x35, 0x87, 0xCF};
        base58Prefixes[EXT_SECRET_KEY] = {0x04, 0x35, 0x83, 0x94};

        bech32_hrp = "tb";

        vFixedSeeds.clear(); // Shbeeb: legacy Bitcoin testnet3 is not used

        fDefaultConsistencyChecks = false;
        m_is_mockable_chain = false;

        m_assumeutxo_data = {}; // Shbeeb: Bitcoin snapshots do not apply to this chain

        chainTxData = ChainTxData{
            .nTime    = 1296688602,
            .tx_count = 1,
            .dTxRate  = 0.001,
        };

        // Generated by headerssync-params.py on 2026-09-08.
        m_headers_sync_params = HeadersSyncParams{
            .commitment_period = 682,
            .redownload_buffer_size = 14613, // 14613/682 = ~21.4 commitments
        };
    }
};

/**
 * Testnet (v4): public test network which is reset from time to time.
 */
class CTestNet4Params : public CChainParams {
public:
    CTestNet4Params(const TestNetOptions& opts) {
        m_chain_type = ChainType::TESTNET4;
        consensus.signet_blocks = false;
        consensus.signet_challenge.clear();
        consensus.nSubsidyHalvingInterval = 1'050'000;
        consensus.BIP34Height = 1;
        consensus.BIP34Hash = uint256{};
        consensus.BIP65Height = 1;
        consensus.BIP66Height = 1;
        consensus.CSVHeight = 1;
        consensus.SegwitHeight = 1;
        consensus.MinBIP9WarningHeight = 0;
        consensus.powLimit = uint256{"000fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"};
        consensus.nPowTargetTimespan = 24 * 60 * 60; // retarget daily
        consensus.nPowTargetSpacing = 2 * 60;
        consensus.fPowAllowMinDifficultyBlocks = true;
        consensus.enforce_BIP94 = true;
        consensus.fPowNoRetargeting = false;
        consensus.asert_activation_height = 1;         // ASERT every block, anchored on genesis
        consensus.asert_half_life = 2 * 60 * 60;       // 2-hour half-life (60 blocks)
        consensus.training_epoch = 60;                 // proof of training: 2-hour rounds
        consensus.training_slices = 10;
        consensus.training_genesis_model = uint256{"607520611571fa9944c935389b20c2fc2148b9e5c5d8f3d2b4ec5903e1efa22b"};
        consensus.training_v2_height = 360;             // round 6; rounds 0-5 used v1
        consensus.training_v3_height = 1800;            // v3 (deposits, disputes) from round 30
        consensus.training_model2_height = 2400;        // byte-v2 phases may train from round 40
        consensus.training_ladder_height = 2700;        // the model ladder (byte-v3..v5, then continual) from round 45
        consensus.training_merge_height = 3600;        // merging: the next model averages every accepted commit, from round 60
        consensus.training_fallback_height = 12000; // v4 (v0.2.2): fallback line and rollback from round 200
        consensus.training_experts_height = 15000; // part C (v0.2.3): experts once Shbeeb AI 3 ends
        consensus.training_experts_phase = 13;  // experts fork from Shbeeb AI 3 when it ends
        consensus.training_deposit_protection_height = 10080; // round 168
        // contrib/shbeeb/training/FAIR-CHECKS.md. Only standard payout addresses from round
        // 310; the fair-checks rules and the 10-minute block time limit from round 360.
        consensus.training_scripts_height = 18600;
        consensus.training_fair_height = 21600;
        consensus.block_time_limit_height = 21600;
        consensus.training_compress_height = 18000; // part B (v0.2.4): 4-bit compressed finals
        consensus.training_compress_phase = 8;  // from tok-t2 on
        consensus.training_transformer_height = 4800;  // tok-t1 (phase 7) from round 80
        consensus.training_tokt2_height = 6000;        // tok-t2 (phase 8) from round 100
        consensus.training_tokt3_height = 7200;        // tok-t3 (phase 9) from round 120
        consensus.training_slm_height = 8400;          // Shbeeb SLM and after (phase 10 up) from round 140
        consensus.training_slm_floor = 102'720;        // 100 tokens/weight x 126,222,336 / 122,880 tokens a commit
        consensus.training_forever_height = 20'000'000; // from here the model trains forever, no more phases
        consensus.training_deposit = 10 * COIN;
        consensus.training_bond = 1 * COIN;

        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].bit = 28;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nStartTime = Consensus::BIP9Deployment::NEVER_ACTIVE;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nTimeout = Consensus::BIP9Deployment::NO_TIMEOUT;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].min_activation_height = 0; // No activation delay
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].threshold = 540; // 75% of 720
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].period = 720;

        ApplyDeploymentOptions(opts.dep_opts);

        consensus.nMinimumChainWork = uint256{};
        consensus.defaultAssumeValid = uint256{};

        pchMessageStart[0] = 0xd3;
        pchMessageStart[1] = 0xc8;
        pchMessageStart[2] = 0xc2;
        pchMessageStart[3] = 0xf4;
        nDefaultPort = 19733;
        nPruneAfterHeight = 1000;
        m_assumed_blockchain_size = 1;
        m_assumed_chain_state_size = 1;

        genesis = CreateShbeebGenesisBlock(1796515201, 5730, 0x1f0fffff);
        consensus.hashGenesisBlock = genesis.GetHash();
        assert(consensus.hashGenesisBlock == uint256{"d5f87895d14c05c71dc5367a1d1bc2d846305cda255d8737878bb64bf9d77dc9"});
        // ShbeebHash of genesis, from contrib/shbeeb/shbeebhash.py: checks the node and the reference agree.
        assert(genesis.GetPoWHash() == uint256{"00071a7dcf32b4cd48fc96ec33630167b2023285f4553983ca6820bc51154179"});
        assert(genesis.hashMerkleRoot == uint256{"c3b3548869a9206a0f555b7bab95b637e7c14071264d102f0ac2898f39a8a376"});

        // Seed nodes are ordinary miner nodes that accept connections (contrib/seeds/nodes_testnet4.txt). A new node
        // asks them for other peers' addresses, then finds the rest of the network itself.
        vFixedSeeds = std::vector<uint8_t>(std::begin(chainparams_seed_testnet4), std::end(chainparams_seed_testnet4));
        vSeeds.clear();

        base58Prefixes[PUBKEY_ADDRESS] = std::vector<unsigned char>(1,111);
        base58Prefixes[SCRIPT_ADDRESS] = std::vector<unsigned char>(1,196);
        base58Prefixes[SECRET_KEY] =     std::vector<unsigned char>(1,239);
        base58Prefixes[EXT_PUBLIC_KEY] = {0x04, 0x35, 0x87, 0xCF};
        base58Prefixes[EXT_SECRET_KEY] = {0x04, 0x35, 0x83, 0x94};

        bech32_hrp = "tshb";

        fDefaultConsistencyChecks = false;
        m_is_mockable_chain = false;

        m_assumeutxo_data = {};
        chainTxData = ChainTxData{
            .nTime    = 1796515201,
            .tx_count = 1,
            .dTxRate  = 0.01,
        };

        // Generated by headerssync-params.py on 2026-09-08.
        m_headers_sync_params = HeadersSyncParams{
            .commitment_period = 616,
            .redownload_buffer_size = 16199, // 16199/616 = ~26.3 commitments
        };
    }
};

/**
 * Signet: test network with an additional consensus parameter (see BIP325).
 */
class SigNetParams : public CChainParams {
public:
    explicit SigNetParams(const SigNetOptions& options)
    {
        std::vector<uint8_t> bin;
        vFixedSeeds.clear();
        vSeeds.clear();

        if (!options.challenge) {
            bin = "512103ad5e0edad18cb1f0fc0d28a3d4f1f3e445640337489abb10404f2d1e086be430210359ef5021964fe22d6f8e05b2463c9540ce96883fe3b278760f048f5189f2e6c452ae"_hex_v_u8;
            // Shbeeb: no Bitcoin signet seeds

            consensus.nMinimumChainWork = uint256{}; // Shbeeb: Bitcoin's signet chain does not exist here
            consensus.defaultAssumeValid = uint256{};
            m_assumed_blockchain_size = 0;
            m_assumed_chain_state_size = 0;
            chainTxData = ChainTxData{
                0,
                0,
                0,
            };
        } else {
            bin = *options.challenge;
            consensus.nMinimumChainWork = uint256{};
            consensus.defaultAssumeValid = uint256{};
            m_assumed_blockchain_size = 0;
            m_assumed_chain_state_size = 0;
            chainTxData = ChainTxData{
                0,
                0,
                0,
            };
            LogInfo("Signet with challenge %s", HexStr(bin));
        }

        if (options.seeds) {
            vSeeds = *options.seeds;
        }

        m_chain_type = ChainType::SIGNET;
        consensus.signet_blocks = true;
        consensus.signet_challenge.assign(bin.begin(), bin.end());
        consensus.nSubsidyHalvingInterval = 210000;
        consensus.BIP34Height = 1;
        consensus.BIP34Hash = uint256{};
        consensus.BIP65Height = 1;
        consensus.BIP66Height = 1;
        consensus.CSVHeight = 1;
        consensus.SegwitHeight = 1;
        consensus.nPowTargetTimespan = 14 * 24 * 60 * 60; // two weeks
        consensus.nPowTargetSpacing = 10 * 60;
        consensus.fPowAllowMinDifficultyBlocks = false;
        consensus.enforce_BIP94 = false;
        consensus.fPowNoRetargeting = false;
        consensus.MinBIP9WarningHeight = 0;
        consensus.powLimit = uint256{"00000377ae000000000000000000000000000000000000000000000000000000"};
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].bit = 28;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nStartTime = Consensus::BIP9Deployment::NEVER_ACTIVE;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nTimeout = Consensus::BIP9Deployment::NO_TIMEOUT;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].min_activation_height = 0; // No activation delay
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].threshold = 1815; // 90%
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].period = 2016;

        ApplyDeploymentOptions(options.dep_opts);

        // message start is defined as the first 4 bytes of the sha256d of the block script
        HashWriter h{};
        h << consensus.signet_challenge;
        uint256 hash = h.GetHash();
        std::copy_n(hash.begin(), 4, pchMessageStart.begin());

        nDefaultPort = 38333;
        nPruneAfterHeight = 1000;

        genesis = CreateGenesisBlock(1598918400, 52613770, 0x1e0377ae, 1, 50 * COIN);
        consensus.hashGenesisBlock = genesis.GetHash();
        assert(consensus.hashGenesisBlock == uint256{"00000008819873e925422c1ff0f99f7cc9bbb232af63a077a480a3633bee1ef6"});
        assert(genesis.hashMerkleRoot == uint256{"4a5e1e4baab89f3a32518a88c31bc87f618f76673e2cc77ab2127b7afdeda33b"});

        m_assumeutxo_data = {}; // Shbeeb: Bitcoin snapshots do not apply to this chain

        base58Prefixes[PUBKEY_ADDRESS] = std::vector<unsigned char>(1,111);
        base58Prefixes[SCRIPT_ADDRESS] = std::vector<unsigned char>(1,196);
        base58Prefixes[SECRET_KEY] =     std::vector<unsigned char>(1,239);
        base58Prefixes[EXT_PUBLIC_KEY] = {0x04, 0x35, 0x87, 0xCF};
        base58Prefixes[EXT_SECRET_KEY] = {0x04, 0x35, 0x83, 0x94};

        bech32_hrp = "tb";

        fDefaultConsistencyChecks = false;
        m_is_mockable_chain = false;

        // Generated by headerssync-params.py on 2026-09-08.
        m_headers_sync_params = HeadersSyncParams{
            .commitment_period = 629,
            .redownload_buffer_size = 15885, // 15885/629 = ~25.3 commitments
        };
    }
};

/**
 * Regression test: intended for private networks only. Has minimal difficulty to ensure that
 * blocks can be found instantly.
 */
class CRegTestParams : public CChainParams
{
public:
    explicit CRegTestParams(const RegTestOptions& opts)
    {
        m_chain_type = ChainType::REGTEST;
        consensus.signet_blocks = false;
        consensus.signet_challenge.clear();
        consensus.nSubsidyHalvingInterval = 150;
        consensus.BIP34Height = 1; // Always active unless overridden
        consensus.BIP34Hash = uint256();
        consensus.BIP65Height = 1;  // Always active unless overridden
        consensus.BIP66Height = 1;  // Always active unless overridden
        consensus.CSVHeight = 1;    // Always active unless overridden
        consensus.SegwitHeight = 0; // Always active unless overridden
        consensus.MinBIP9WarningHeight = 0;
        consensus.powLimit = uint256{"7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"};
        consensus.nPowTargetTimespan = 24 * 60 * 60; // one day
        consensus.nPowTargetSpacing = 10 * 60;
        consensus.fPowAllowMinDifficultyBlocks = true;
        consensus.enforce_BIP94 = opts.enforce_bip94;
        consensus.fPowNoRetargeting = true;
        consensus.training_epoch = 12;                 // short proof-of-training rounds for tests
        consensus.training_slices = 6;
        consensus.training_genesis_model = uint256{"607520611571fa9944c935389b20c2fc2148b9e5c5d8f3d2b4ec5903e1efa22b"};
        consensus.training_v2_height = 0;
        consensus.training_v3_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingv3@N
        consensus.training_model2_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingmodel2@N
        consensus.training_ladder_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingladder@N
        consensus.training_merge_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingmerge@N
        consensus.training_fallback_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingfallback@N
        consensus.training_experts_height = std::numeric_limits<int>::max();  // tests: -testactivationheight=trainingexperts@N
        consensus.training_experts_phase = 0;   // regtest: experts from the first phase, so tests can use byte-v1
        consensus.training_compress_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingcompress@N
        consensus.training_compress_phase = 0;  // regtest: compressed finals from the first phase (byte-v1)
        consensus.training_transformer_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingtransformer@N
        consensus.training_tokt2_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingtokt2@N
        consensus.training_tokt3_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingtokt3@N
        consensus.training_slm_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingslm@N
        consensus.training_slm_floor = 3;
        consensus.training_forever_height = std::numeric_limits<int>::max(); // tests: -testactivationheight=trainingforever@N
        consensus.training_deposit = 1 * COIN;
        consensus.training_bond = COIN / 10;
        consensus.training_heldout = 2;
        consensus.training_plateau_min = 2;             // tests run through every phase in a few rounds
        consensus.training_plateau_patience = 1;
        consensus.training_plateau_gain = 1;
        if (opts.asert) {
            consensus.fPowNoRetargeting = false;
            consensus.nPowTargetSpacing = 2 * 60;
            consensus.asert_activation_height = 1;
            consensus.asert_half_life = 2 * 60 * 60;
        }

        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].bit = 28;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nStartTime = 0;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].nTimeout = Consensus::BIP9Deployment::NO_TIMEOUT;
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].min_activation_height = 0; // No activation delay
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].threshold = 108; // 75%
        consensus.vDeployments[Consensus::DEPLOYMENT_TESTDUMMY].period = 144; // Faster than normal for regtest (144 instead of 2016)

        consensus.nMinimumChainWork = uint256{};
        consensus.defaultAssumeValid = uint256{};

        pchMessageStart[0] = 0xd3;
        pchMessageStart[1] = 0xc8;
        pchMessageStart[2] = 0xc2;
        pchMessageStart[3] = 0xe2;
        nDefaultPort = 19744;
        nPruneAfterHeight = opts.fastprune ? 100 : 1000;
        m_assumed_blockchain_size = 0;
        m_assumed_chain_state_size = 0;

        ApplyDeploymentOptions(opts.dep_opts);

        genesis = CreateShbeebGenesisBlock(1796515202, 1, 0x207fffff);
        consensus.hashGenesisBlock = genesis.GetHash();
        assert(consensus.hashGenesisBlock == uint256{"15b937aa670672eb3fba3ef0377908627ffe99124b57f14baed8bbe13ff7138d"});
        // ShbeebHash of genesis, from contrib/shbeeb/shbeebhash.py: checks the node and the reference agree.
        assert(genesis.GetPoWHash() == uint256{"6b79f15a6a5cc6c8c7059f3cde5e9e9fff3e3ba7e16e936bf8be790fea15ea3b"});
        assert(genesis.hashMerkleRoot == uint256{"c3b3548869a9206a0f555b7bab95b637e7c14071264d102f0ac2898f39a8a376"});

        vFixedSeeds.clear(); //!< Regtest mode doesn't have any fixed seeds.
        vSeeds.clear();
        vSeeds.emplace_back("dummySeed.invalid.");

        fDefaultConsistencyChecks = true;
        m_is_mockable_chain = true;

        m_assumeutxo_data = {}; // Shbeeb: Bitcoin snapshots do not apply to this chain

        chainTxData = ChainTxData{
            .nTime = 0,
            .tx_count = 0,
            .dTxRate = 0.001, // Set a non-zero rate to make it testable
        };

        base58Prefixes[PUBKEY_ADDRESS] = std::vector<unsigned char>(1,111);
        base58Prefixes[SCRIPT_ADDRESS] = std::vector<unsigned char>(1,196);
        base58Prefixes[SECRET_KEY] =     std::vector<unsigned char>(1,239);
        base58Prefixes[EXT_PUBLIC_KEY] = {0x04, 0x35, 0x87, 0xCF};
        base58Prefixes[EXT_SECRET_KEY] = {0x04, 0x35, 0x83, 0x94};

        bech32_hrp = "shbrt";

        // Copied from Testnet4.
        m_headers_sync_params = HeadersSyncParams{
            .commitment_period = 275,
            .redownload_buffer_size = 7017, // 7017/275 = ~25.5 commitments
        };
    }
};

std::unique_ptr<const CChainParams> CChainParams::SigNet(const SigNetOptions& options)
{
    return std::make_unique<const SigNetParams>(options);
}

std::unique_ptr<const CChainParams> CChainParams::RegTest(const RegTestOptions& options)
{
    return std::make_unique<const CRegTestParams>(options);
}

std::unique_ptr<const CChainParams> CChainParams::Main(const MainNetOptions& options)
{
    return std::make_unique<const CMainParams>(options);
}

std::unique_ptr<const CChainParams> CChainParams::TestNet(const TestNetOptions& options)
{
    return std::make_unique<const CTestNetParams>(options);
}

std::unique_ptr<const CChainParams> CChainParams::TestNet4(const TestNetOptions& options)
{
    return std::make_unique<const CTestNet4Params>(options);
}

std::vector<int> CChainParams::GetAvailableSnapshotHeights() const
{
    std::vector<int> heights;
    heights.reserve(m_assumeutxo_data.size());

    for (const auto& data : m_assumeutxo_data) {
        heights.emplace_back(data.height);
    }
    return heights;
}

std::optional<ChainType> GetNetworkForMagic(const MessageStartChars& message)
{
    const auto mainnet_msg = CChainParams::Main()->MessageStart();
    const auto testnet_msg = CChainParams::TestNet()->MessageStart();
    const auto testnet4_msg = CChainParams::TestNet4()->MessageStart();
    const auto regtest_msg = CChainParams::RegTest()->MessageStart();
    const auto signet_msg = CChainParams::SigNet()->MessageStart();

    if (std::ranges::equal(message, mainnet_msg)) {
        return ChainType::MAIN;
    } else if (std::ranges::equal(message, testnet_msg)) {
        return ChainType::TESTNET;
    } else if (std::ranges::equal(message, testnet4_msg)) {
        return ChainType::TESTNET4;
    } else if (std::ranges::equal(message, regtest_msg)) {
        return ChainType::REGTEST;
    } else if (std::ranges::equal(message, signet_msg)) {
        return ChainType::SIGNET;
    }
    return std::nullopt;
}
