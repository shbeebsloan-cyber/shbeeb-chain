# Shbeeb Coin pool: stratum

The pool (`shbc_pool.py --stratum HOST:PORT`) speaks stratum v1 framing: newline-delimited JSON-RPC over TCP. It
serves the same work as the HTTP API (`/api/work`, `/api/submit`).

**Endpoint:** `stratum+tcp://<pool host>:3340`
**Algorithm:** ShbeebHash. The spec is `contrib/shbeeb/shbeebhash.py` and the GPU kernel is `contrib/shbeeb/shbeebhash.cl`.

## How work differs from Bitcoin stratum

- **No coinbase assembly.** The miner never builds a coinbase or merkle root. Each job is a ready **76-byte header
  prefix** (version, previous block, merkle root, time, bits).
- **Only the nonce varies.** The miner varies the 4-byte nonce: header = prefix + nonce (little-endian uint32).
- **Each worker gets its own prefix** (the pool gives every job its own coinbase extranonce), so two workers never
  search the same space.
- **Stale or exhausted work.** When a job gets stale, or its nonce range runs out, the miner waits for the next
  `mining.notify`. The pool sends one every 60 s, and immediately after every new block.

A share is valid when `ShbeebHash(header) <= share target`. If it is also `<= block target`, it is a block, and the
pool submits it.

## Messages

```
-> {"id":1,"method":"mining.subscribe","params":["yourminer/1.0"]}
<- {"id":1,"result":[[["mining.notify","<session id>"]],"",0],"error":null}

-> {"id":2,"method":"mining.authorize","params":["<SHBC address>.<worker name>","<password>"]}
<- {"id":2,"result":true,"error":null}
```

- **Password:** `x` (or anything else) means **solo**: you keep the whole block, minus the 2% pool fee. A password
  containing `public` means **public/PPLNS**: every block is shared by recent shares.
- **Work follows immediately:**

```
<- {"id":null,"method":"mining.set_target","params":["<share target: 64 hex chars, big-endian>"]}
<- {"id":null,"method":"mining.notify","params":["<job id>","<prefix: 152 hex chars>","<block target: 64 hex>",<height>,<clean jobs>]}

-> {"id":3,"method":"mining.submit","params":["<address.worker>","<job id>","<nonce: 8 hex chars>"]}
<- {"id":3,"result":true,"error":null}
```

- **Nonce format:** the nonce is the uint32 value in big-endian hex. For example, `"0000002a"` is 42, which goes into
  the header as bytes `2a 00 00 00`.
- **Errors** come back as `"error":[code,"message",null]`:

| Code | Meaning |
|---|---|
| 21 | Stale or unknown job. New work is sent right away. |
| 22 | Duplicate share. |
| 23 | The share doesn't meet the target. |
| 24 | Not authorized yet. |
| 20 | Anything else, such as a bad address or bad nonce. |

## Difficulty and limits

- **Difficulty:** variable, aiming for about one share per worker every 10 seconds. The share target in
  `mining.set_target` can change with every job.
- **Limits:**
  - 64 connections per IP;
  - lines of at most 4 KB;
  - connections idle for 10 minutes are closed.

## Test vector

Header bytes `00 01 02 … 4f` (80 bytes) give ShbeebHash
`199e7168f69ba1d0c40ae84f0050e064256493eff9425fce4f8931ab786947dd`, written as a big-endian number (the way it is
compared to targets).
