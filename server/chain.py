"""Blocks, headers, hashing, merkle roots, difficulty and validation.

The header is 80 bytes, like Bitcoin, so the ideas carry over:

  version u32 | prev_hash 32B | merkle_root 32B | timestamp u32 | bits u32 | nonce u32

All numbers are big-endian (the "normal" way to write them).
Bitcoin writes many fields backwards (little-endian) and shows hashes
reversed. We skip those quirks on purpose. A hash is shown in the same
byte order sha256 gives it.

Block hash = sha256(sha256(header)). A block is valid if
int(hash) <= target. A smaller target means a harder puzzle.
"""
from __future__ import annotations

import hashlib
import secrets
import struct
import time
from dataclasses import dataclass
from typing import Any

import tx as txmod
from params import ParamSet
from state import Ledger, PendingChange
from tx import Transaction, TxError

# ---------- Rules fixed for the life of a chain (change only with a reset) ----------

BLOCK_VERSION = 1
HEADER_SIZE = 80
PREFIX_SIZE = 76            # header without the nonce. Miners get this part.
HEADER_FORMAT = ">I32s32sIII"  # > = big-endian, I = u32, 32s = 32 raw bytes
ZERO_HASH = bytes(32)

MAX_BITS = 0x207FFFFF       # easiest difficulty allowed (same as Bitcoin's test network)
RETARGET_WINDOW = 20        # look at the last 20 block times
MAX_ADJUST = 4              # difficulty can change at most 4x per block
MEDIAN_WINDOW = 11          # timestamp must beat the median of the last 11 blocks
MAX_FUTURE_SECONDS = 120    # timestamp can be at most 2 minutes in the future
MAX_BLOCK_TXS = 2000        # most transactions in one block
GENESIS_MEMO_PREFIX = "genesis "
SYSTEM_MEMO_PREFIX = "system "
# Server-held addresses. The genesis block names them, in this order.
SYSTEM_NAMES = ("MINE_ESCROW", "CENTRAL_BANK", "BOUNTY_ESCROW")


class BlockError(ValueError):
    """A block breaks a rule."""


# ---------- Hashing ----------

def sha256d(data: bytes) -> bytes:
    """Double SHA-256: hash the data, then hash the hash. Bitcoin does this too."""
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


# ---------- Compact target ("bits") ----------
# A target is a huge 256-bit number. "bits" squeezes it into 4 bytes:
#   first byte  = size: how many bytes long the target is
#   last 3 bytes = mantissa: the first 3 bytes of the target
# target = mantissa * 256 ** (size - 3)
# Bitcoin uses the 0x00800000 bit as a minus sign. Targets are never
# negative, so we reject bits with that sign bit set.

def bits_to_target(bits: int) -> int:
    """Turn compact bits into the full target number."""
    if bits < 0 or bits > 0xFFFFFFFF:
        raise BlockError("bits must fit in 4 bytes")
    size = bits >> 24
    mantissa = bits & 0x007FFFFF
    if bits & 0x00800000 and mantissa != 0:
        raise BlockError("bits has the negative sign set")
    if size <= 3:
        target = mantissa >> (8 * (3 - size))
    else:
        target = mantissa << (8 * (size - 3))
    if target >= 2**256:
        raise BlockError("bits target is bigger than 256 bits")
    return target


def target_to_bits(target: int) -> int:
    """Turn a full target into compact bits. Small digits at the end are lost."""
    if target < 0 or target >= 2**256:
        raise BlockError("target must be between 0 and 2**256 - 1")
    if target == 0:
        return 0
    size = (target.bit_length() + 7) // 8
    if size <= 3:
        mantissa = target << (8 * (3 - size))
    else:
        mantissa = target >> (8 * (size - 3))
    # If the top bit of the mantissa is set, it would look like a minus sign.
    # Shift one more byte and make the size one bigger.
    if mantissa & 0x00800000:
        mantissa >>= 8
        size += 1
    return (size << 24) | mantissa


MAX_TARGET = bits_to_target(MAX_BITS)
DEFAULT_GENESIS_BITS = target_to_bits(MAX_TARGET // 2**24)  # about 33 million hashes


def difficulty(bits: int) -> float:
    """Friendly difficulty for people: how many times harder than the easiest.

    This is for display only. Rules never use floats.
    """
    return MAX_TARGET / bits_to_target(bits)


def block_work(bits: int) -> int:
    """About how many hashes it takes to find a block at this target."""
    return 2**256 // (bits_to_target(bits) + 1)


# ---------- Merkle root ----------

def merkle_root(txids: list[bytes]) -> bytes:
    """Combine all txids into one 32-byte hash, Bitcoin style.

    Pair them up and double-hash each pair. Repeat until one is left.
    If a row has an odd count, the last one is paired with itself.
    """
    if not txids:
        raise BlockError("a block needs at least one transaction")
    row = list(txids)
    while len(row) > 1:
        if len(row) % 2 == 1:
            row.append(row[-1])
        next_row = []
        for i in range(0, len(row), 2):
            next_row.append(sha256d(row[i] + row[i + 1]))
        row = next_row
    return row[0]


# ---------- Header ----------

def _check_u32(name: str, value: int) -> None:
    """Header numbers must fit in 4 bytes."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise BlockError(f"{name} must be a whole number")
    if value < 0 or value > 0xFFFFFFFF:
        raise BlockError(f"{name} must fit in 4 bytes")


@dataclass(frozen=True)
class Header:
    """The 80-byte block header. This is what miners hash."""

    version: int
    prev_hash: bytes
    merkle_root: bytes
    timestamp: int
    bits: int
    nonce: int

    def __post_init__(self) -> None:
        for name in ("version", "timestamp", "bits", "nonce"):
            _check_u32(name, getattr(self, name))
        if len(self.prev_hash) != 32 or len(self.merkle_root) != 32:
            raise BlockError("prev_hash and merkle_root must be 32 bytes")

    def pack(self) -> bytes:
        """The 80 header bytes."""
        return struct.pack(HEADER_FORMAT, self.version, self.prev_hash,
                           self.merkle_root, self.timestamp, self.bits, self.nonce)

    def prefix(self) -> bytes:
        """The first 76 bytes (everything except the nonce)."""
        return self.pack()[:PREFIX_SIZE]

    def hash(self) -> bytes:
        """Block hash = sha256(sha256(header))."""
        return sha256d(self.pack())

    def with_nonce(self, nonce: int) -> Header:
        """Same header, different nonce. Miners try many of these."""
        return Header(self.version, self.prev_hash, self.merkle_root,
                      self.timestamp, self.bits, nonce)


def unpack_header(data: bytes) -> Header:
    """Read 80 bytes back into a Header."""
    if len(data) != HEADER_SIZE:
        raise BlockError("header must be 80 bytes")
    fields = struct.unpack(HEADER_FORMAT, data)
    return Header(*fields)


def hash_meets_target(block_hash: bytes, bits: int) -> bool:
    """Proof of work: the hash, read as a number, must be <= the target."""
    return int.from_bytes(block_hash, "big") <= bits_to_target(bits)


# ---------- Block ----------

@dataclass(frozen=True)
class Block:
    """A header plus its transactions. txs[0] is always the coinbase."""

    header: Header
    txs: tuple[Transaction, ...]

    def hash_hex(self) -> str:
        """The block hash as hex. This is the block's id."""
        return self.header.hash().hex()

    def to_dict(self) -> dict[str, Any]:
        """The block as plain data (for JSON)."""
        h = self.header
        header = {
            "version": h.version,
            "prev_hash": h.prev_hash.hex(),
            "merkle_root": h.merkle_root.hex(),
            "timestamp": h.timestamp,
            "bits": h.bits,
            "nonce": h.nonce,
        }
        txs = [t.to_dict() for t in self.txs]
        return {"header": header, "txs": txs}


def block_from_dict(data: Any) -> Block:
    """Build a Block from JSON data."""
    try:
        h = data["header"]
        header = Header(
            h["version"],
            _hex32(h["prev_hash"]),
            _hex32(h["merkle_root"]),
            h["timestamp"],
            h["bits"],
            h["nonce"],
        )
        txs = tuple(txmod.tx_from_dict(item) for item in data["txs"])
    except (KeyError, TypeError) as err:
        raise BlockError(f"block data is missing something: {err}") from None
    except TxError as err:
        raise BlockError(f"bad transaction: {err}") from None
    return Block(header, txs)


def _hex32(text: Any) -> bytes:
    """Read a 32-byte hash written as 64 hex characters."""
    if not isinstance(text, str) or not txmod.is_hex(text, 64):
        raise BlockError("hash must be 64 lowercase hex characters")
    return bytes.fromhex(text)


def compute_merkle(txs: tuple[Transaction, ...] | list[Transaction]) -> bytes:
    """Merkle root for a list of transactions."""
    txids = [bytes.fromhex(t.txid()) for t in txs]
    return merkle_root(txids)


# ---------- Rules that need other blocks ----------

def median_time_past(history: list[Header]) -> int:
    """Median timestamp of the last 11 blocks (or fewer near genesis)."""
    times = sorted(h.timestamp for h in history[-MEDIAN_WINDOW:])
    return times[len(times) // 2]


def next_bits(history: list[Header], params: ParamSet) -> int:
    """Difficulty for the next block. history = recent headers, oldest first.

    We retarget EVERY block. Small networks change fast (class starts,
    class ends, the weekend), so waiting would take too long.

    new target = average target of the window * (actual time / wanted time)
    Then we limit the change to 4x per block.
    """
    override = params.get("difficulty_override")
    if override > 0:
        # The admin picked a difficulty. Use it now, no 4x limit.
        return target_to_bits(max(1, MAX_TARGET // override))
    parent = history[-1]
    window = history[-(RETARGET_WINDOW + 1):]
    if len(window) < 2:
        return parent.bits
    intervals = len(window) - 1
    actual = max(1, window[-1].timestamp - window[0].timestamp)
    wanted = intervals * params.get("target_block_seconds")
    total = 0
    for header in window[1:]:
        total += bits_to_target(header.bits)
    average = total // intervals
    new_target = average * actual // wanted
    return target_to_bits(_clamp_target(new_target, bits_to_target(parent.bits)))


def _clamp_target(new_target: int, old_target: int) -> int:
    """Keep the change within 4x, and never easier than MAX_TARGET."""
    lowest = old_target // MAX_ADJUST
    highest = old_target * MAX_ADJUST
    new_target = max(lowest, min(highest, new_target))
    new_target = min(new_target, MAX_TARGET)
    return max(1, new_target)


def block_subsidy(height: int, params: ParamSet) -> int:
    """New coins for a block at this height (fees not included)."""
    reward = params.get("block_reward")
    interval = params.get("halving_interval")
    if interval == 0:
        return reward
    halvings = height // interval
    if halvings >= 64:
        return 0
    return reward >> halvings  # >> 1 means "divide by 2"


# ---------- Checks on one block alone ----------

def check_block_alone(block: Block) -> None:
    """Rules we can check without any other block."""
    if len(block.txs) == 0:
        raise BlockError("a block needs a coinbase")
    if len(block.txs) > MAX_BLOCK_TXS:
        raise BlockError("too many transactions")
    if block.header.version != BLOCK_VERSION:
        raise BlockError("unknown block version")
    txids = set()
    for t in block.txs:
        txid = t.txid()
        # Two copies of one tx could fake the same merkle root (Bitcoin bug CVE-2012-2459).
        if txid in txids:
            raise BlockError("the same transaction is in the block twice")
        txids.add(txid)
    if compute_merkle(block.txs) != block.header.merkle_root:
        raise BlockError("merkle root does not match the transactions")
    if bits_to_target(block.header.bits) > MAX_TARGET:
        raise BlockError("target is easier than the easiest allowed")
    if not hash_meets_target(block.header.hash(), block.header.bits):
        raise BlockError("not enough proof of work")


# ---------- Genesis ----------

def new_chain_id() -> str:
    """A random id for a new chain. A reset makes a new one."""
    return secrets.token_hex(8)


def make_genesis(chain_id: str, admin_address: str, system_addresses: dict[str, str],
                 timestamp: int, bits: int = DEFAULT_GENESIS_BITS) -> Block:
    """Make the first block. It names the chain id, the admin and the system addresses.

    Each name gets a coinbase that pays 0 coins, so anyone reading the
    genesis block can see who is who. Genesis needs no proof of work.
    The server makes it during a reset.
    """
    txs = [txmod.make_coinbase(admin_address, 0, 0, GENESIS_MEMO_PREFIX + chain_id)]
    for name in SYSTEM_NAMES:
        txs.append(txmod.make_coinbase(system_addresses[name], 0, 0, SYSTEM_MEMO_PREFIX + name))
    root = compute_merkle(txs)
    header = Header(BLOCK_VERSION, ZERO_HASH, root, timestamp, bits, 0)
    return Block(header, tuple(txs))


@dataclass(frozen=True)
class GenesisInfo:
    """What the genesis block tells us."""

    chain_id: str
    admin_address: str
    system_addresses: dict[str, str]


def _check_genesis_tx(t: Transaction) -> None:
    """Every genesis tx is a coinbase that pays 0 coins at height 0."""
    try:
        txmod.check_tx_shape(t)
    except TxError as err:
        raise BlockError(f"bad genesis coinbase: {err}") from None
    if t.type != txmod.COINBASE or t.amount != 0 or t.nonce != 0:
        raise BlockError("genesis coinbases must pay 0 coins at height 0")


def read_genesis(block: Block) -> GenesisInfo:
    """Check a genesis block and read the names in it."""
    if block.header.prev_hash != ZERO_HASH:
        raise BlockError("genesis must have no parent")
    if len(block.txs) != 1 + len(SYSTEM_NAMES):
        raise BlockError("genesis needs the admin plus one tx per system address")
    for t in block.txs:
        _check_genesis_tx(t)
    first = block.txs[0]
    if not first.memo.startswith(GENESIS_MEMO_PREFIX):
        raise BlockError("genesis memo must hold the chain id")
    chain_id = first.memo[len(GENESIS_MEMO_PREFIX):]
    if not txmod.is_hex(chain_id, 16):
        raise BlockError("chain id must be 16 hex characters")
    system: dict[str, str] = {}
    for name, t in zip(SYSTEM_NAMES, block.txs[1:]):
        if t.memo != SYSTEM_MEMO_PREFIX + name:
            raise BlockError(f"genesis must name {name} in order")
        system[name] = t.to
    if compute_merkle(block.txs) != block.header.merkle_root:
        raise BlockError("genesis merkle root does not match")
    bits_to_target(block.header.bits)  # raises if bits are broken
    return GenesisInfo(chain_id, first.to, system)


# ---------- The chain ----------

@dataclass
class BlockEntry:
    """A block we know about, plus facts about where it sits."""

    block: Block
    hash: str
    height: int
    parent: str          # parent hash ("" for genesis)
    total_work: int      # work of this block plus all blocks before it
    status: str          # "valid", "unchecked" (side branch) or "invalid"


TIP = "tip"        # block extended the best chain
SIDE = "side"      # block saved on a side branch with less work
REORG = "reorg"    # a side branch now has the most work and became best


class Chain:
    """All blocks we know, the best chain, and the ledger at its tip.

    Fork choice: the branch with the MOST TOTAL WORK wins, not the longest.
    One node for now, but this already handles competing branches,
    so P2P (Phase 8) can be added later.
    """

    def __init__(self, genesis: Block) -> None:
        info = read_genesis(genesis)
        self.chain_id = info.chain_id
        self.admin_address = info.admin_address
        self.system_addresses = info.system_addresses
        self.genesis_hash = genesis.hash_hex()
        entry = BlockEntry(genesis, self.genesis_hash, 0, "",
                           block_work(genesis.header.bits), "valid")
        self.entries: dict[str, BlockEntry] = {self.genesis_hash: entry}
        self.best: list[str] = [self.genesis_hash]  # best[height] = block hash
        self.ledger = self._genesis_ledger()

    # ---------- Reading ----------

    @property
    def tip(self) -> BlockEntry:
        """The newest block on the best chain."""
        return self.entries[self.best[-1]]

    @property
    def height(self) -> int:
        """Height of the tip. Genesis is height 0."""
        return len(self.best) - 1

    @property
    def params(self) -> ParamSet:
        """Live parameters for the NEXT block."""
        return self.ledger.params

    def get(self, block_hash: str) -> BlockEntry | None:
        """Find a block by hash (any branch)."""
        return self.entries.get(block_hash)

    def block_at(self, height: int) -> Block:
        """The block at a height on the best chain."""
        return self.entries[self.best[height]].block

    def history(self, block_hash: str, count: int) -> list[Header]:
        """Up to `count` headers ending at block_hash, oldest first."""
        headers: list[Header] = []
        entry = self.entries.get(block_hash)
        while entry is not None and len(headers) < count:
            headers.append(entry.block.header)
            entry = self.entries.get(entry.parent)
        headers.reverse()
        return headers

    def next_bits(self) -> int:
        """Bits the next block on the tip must use."""
        return next_bits(self.history(self.tip.hash, RETARGET_WINDOW + 1), self.params)

    # ---------- Making a block for miners ----------

    def make_template(self, coinbase_to: str, txs: list[Transaction],
                      timestamp: int | None = None, coinbase_memo: str = "") -> Block:
        """Build an unsolved block on the tip. A miner must find the nonce.

        txs should already be valid (the mempool checks them).
        """
        height = self.height + 1
        fees = 0
        for t in txs:
            fees += t.fee
        subsidy = block_subsidy(height, self.params)
        coinbase = txmod.make_coinbase(coinbase_to, subsidy + fees, height, coinbase_memo)
        all_txs = (coinbase,) + tuple(txs)
        if timestamp is None:
            timestamp = int(time.time())
        earliest = median_time_past(self.history(self.tip.hash, MEDIAN_WINDOW)) + 1
        timestamp = max(timestamp, earliest)
        header = Header(BLOCK_VERSION, bytes.fromhex(self.tip.hash),
                        compute_merkle(all_txs), timestamp, self.next_bits(), 0)
        return Block(header, all_txs)

    # ---------- Adding blocks ----------

    def add_block(self, block: Block, now: int | None = None) -> str:
        """Check a new block and add it. Return TIP, SIDE or REORG.

        Raises BlockError if the block is bad.
        """
        if now is None:
            now = int(time.time())
        block_hash = block.hash_hex()
        if block_hash in self.entries:
            raise BlockError("we already have this block")
        check_block_alone(block)
        parent = self.entries.get(block.header.prev_hash.hex())
        if parent is None:
            raise BlockError("unknown parent block")
        if parent.status == "invalid":
            raise BlockError("parent block is invalid")
        if block.header.timestamp > now + MAX_FUTURE_SECONDS:
            raise BlockError("timestamp is too far in the future")
        entry = BlockEntry(block, block_hash, parent.height + 1, parent.hash,
                           parent.total_work + block_work(block.header.bits), "unchecked")
        if parent.hash == self.tip.hash:
            return self._extend_tip(entry)
        self.entries[block_hash] = entry
        if entry.total_work > self.tip.total_work:
            return self._reorg_to(entry)
        return SIDE

    def _extend_tip(self, entry: BlockEntry) -> str:
        """The normal case: the block builds on our best block."""
        new_ledger = self._connect(self.ledger, entry)
        entry.status = "valid"
        self.entries[entry.hash] = entry
        self.best.append(entry.hash)
        self.ledger = new_ledger
        return TIP

    def _reorg_to(self, new_tip: BlockEntry) -> str:
        """A side branch has more work. Rebuild the ledger along it.

        We replay every block from genesis. Slow but simple, and it proves
        the ledger really comes from the blocks.
        """
        path = self._path_to(new_tip)
        ledger = self._genesis_ledger()
        for entry in path[1:]:
            try:
                ledger = self._connect(ledger, entry)
            except BlockError:
                entry.status = "invalid"
                new_tip.status = "invalid"
                raise
        for entry in path:
            entry.status = "valid"
        self.best = [entry.hash for entry in path]
        self.ledger = ledger
        return REORG

    def _path_to(self, entry: BlockEntry) -> list[BlockEntry]:
        """Every block from genesis to `entry`, in order."""
        path: list[BlockEntry] = []
        current: BlockEntry | None = entry
        while current is not None:
            path.append(current)
            current = self.entries.get(current.parent)
        path.reverse()
        return path

    def _genesis_ledger(self) -> Ledger:
        """A fresh ledger with only the genesis block applied."""
        ledger = Ledger(self.chain_id, self.admin_address, dict(self.system_addresses))
        genesis = self.entries[self.genesis_hash].block
        for t in genesis.txs:
            ledger.apply_coinbase(t, 0, 0, 0)
        ledger.finish_block(0, [])
        return ledger

    def _connect(self, ledger: Ledger, entry: BlockEntry) -> Ledger:
        """Check a block against the ledger before it. Return the new ledger.

        The old ledger is never changed. If anything is wrong we raise
        BlockError and the copy is thrown away.
        """
        block = entry.block
        params = ledger.params  # rules from BEFORE this block
        history = self.history(entry.parent, RETARGET_WINDOW + 1)
        if block.header.bits != next_bits(history, params):
            raise BlockError("wrong difficulty (bits)")
        if block.header.timestamp <= median_time_past(history):
            raise BlockError("timestamp is not later than the median of the last 11 blocks")
        new_ledger = ledger.copy()
        try:
            self._apply_txs(new_ledger, block, entry.height)
        except TxError as err:
            raise BlockError(f"bad transaction: {err}") from None
        return new_ledger

    def _apply_txs(self, ledger: Ledger, block: Block, height: int) -> None:
        """Apply every transaction, then the coinbase, then param changes."""
        subsidy = block_subsidy(height, ledger.params)
        pending: list[PendingChange] = []
        fees = 0
        for t in block.txs[1:]:
            fees += ledger.apply_tx(t, pending)
        # The coinbase goes last, so a miner can't spend it in the same block.
        ledger.apply_coinbase(block.txs[0], height, subsidy, fees)
        # Parameter changes start with the next block.
        ledger.finish_block(height, pending)
