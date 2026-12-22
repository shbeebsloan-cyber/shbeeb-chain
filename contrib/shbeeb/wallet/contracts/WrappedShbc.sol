// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title Wrapped Shbeeb Coin (wSHBC): an ERC-20 on Base, backed 1:1 by real SHBC held by the bridge (WRAPPED.md).
/// 8 decimals, like SHBC itself: 1 wSHBC = 1 SHBC = 100,000,000 units.
///
/// Who can do what:
///  - owner (a 2-of-3 Safe): everything below, mints of any size (within the cap), and choosing the minter.
///  - minter (the bridge service's key): mints for SHBC deposits, at most `dailyLimit` per 24 hours. It can also
///    pause, but never unpause. A stolen minter key can therefore mint at most one day's limit before it is replaced.
///  - anyone: transfer, and `unwrap` (burn) to get SHBC back at the SHBC address they name.
/// Each SHBC deposit (its id is the hash of its outpoint) can be minted once, ever, whoever calls mint.
/// Pausing stops mint and unwrap; transfers and trading go on. No upgrade proxy: the code here is the code forever.
contract WrappedShbc {
    string public constant name = "Wrapped Shbeeb Coin";
    string public constant symbol = "wSHBC";
    uint8 public constant decimals = 8;

    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    address public owner;
    address public pendingOwner;
    address public minter;
    uint256 public cap;            // most wSHBC that may ever exist at once
    uint256 public dailyLimit;     // most the minter may mint in one 24-hour window
    uint256 public minUnwrap;      // smallest unwrap (the bridge's fee must fit in it)
    uint256 public windowStart;
    uint256 public mintedInWindow;
    bool public paused;
    mapping(bytes32 => bool) public minted;   // SHBC deposit (or refund) ids already minted
    uint256 public unwraps;                   // count, also each unwrap's id

    event Transfer(address indexed from, address indexed to, uint256 value);
    event Approval(address indexed owner, address indexed spender, uint256 value);
    event Wrapped(bytes32 indexed deposit, address indexed to, uint256 amount);
    event Unwrap(uint256 indexed id, address indexed from, uint256 amount, string shbcAddress);
    event OwnershipOffered(address indexed to);
    event OwnershipTaken(address indexed by);
    event MinterChanged(address indexed minter);
    event LimitsChanged(uint256 cap, uint256 dailyLimit, uint256 minUnwrap);
    event Paused(bool paused, address by);

    modifier onlyOwner() { require(msg.sender == owner, "only the owner"); _; }

    constructor(address owner_, address minter_, uint256 cap_, uint256 dailyLimit_, uint256 minUnwrap_) {
        require(owner_ != address(0), "no owner");
        owner = owner_;
        minter = minter_;
        cap = cap_;
        dailyLimit = dailyLimit_;
        minUnwrap = minUnwrap_;
        emit OwnershipTaken(owner_);
        emit MinterChanged(minter_);
        emit LimitsChanged(cap_, dailyLimit_, minUnwrap_);
    }

    // ------------------------------------------------------------------ ERC-20
    function transfer(address to, uint256 value) external returns (bool) { _move(msg.sender, to, value); return true; }

    function approve(address spender, uint256 value) external returns (bool) {
        allowance[msg.sender][spender] = value;
        emit Approval(msg.sender, spender, value);
        return true;
    }

    function transferFrom(address from, address to, uint256 value) external returns (bool) {
        uint256 a = allowance[from][msg.sender];
        if (a != type(uint256).max) {
            require(a >= value, "allowance too low");
            allowance[from][msg.sender] = a - value;
        }
        _move(from, to, value);
        return true;
    }

    function _move(address from, address to, uint256 value) private {
        require(to != address(0) && to != address(this), "bad recipient");
        uint256 b = balanceOf[from];
        require(b >= value, "balance too low");
        unchecked { balanceOf[from] = b - value; }
        balanceOf[to] += value;
        emit Transfer(from, to, value);
    }

    // ------------------------------------------------------------------ wrap and unwrap
    /// Mints `amount` for the SHBC deposit `deposit` (or a refund id). The minter is held to the daily limit.
    function mint(address to, uint256 amount, bytes32 deposit) external {
        require(msg.sender == minter || msg.sender == owner, "only the minter or the owner");
        require(!paused, "paused");
        require(!minted[deposit], "already minted for this deposit");
        require(to != address(0) && to != address(this), "bad recipient");
        require(amount > 0, "nothing to mint");
        require(totalSupply + amount <= cap, "over the cap");
        if (msg.sender != owner) {
            if (block.timestamp >= windowStart + 1 days) { windowStart = block.timestamp; mintedInWindow = 0; }
            require(mintedInWindow + amount <= dailyLimit, "over today's limit");
            mintedInWindow += amount;
        }
        minted[deposit] = true;
        totalSupply += amount;
        balanceOf[to] += amount;
        emit Transfer(address(0), to, amount);
        emit Wrapped(deposit, to, amount);
    }

    /// Burns `amount` of your wSHBC. The bridge then sends the SHBC (minus its fee) to `shbcAddress`.
    function unwrap(uint256 amount, string calldata shbcAddress) external returns (uint256 id) {
        require(!paused, "paused");
        require(amount >= minUnwrap, "below the smallest unwrap");
        uint256 n = bytes(shbcAddress).length;
        require(n >= 14 && n <= 90, "that is not a Shbeeb Coin address");
        uint256 b = balanceOf[msg.sender];
        require(b >= amount, "balance too low");
        unchecked { balanceOf[msg.sender] = b - amount; totalSupply -= amount; }
        id = ++unwraps;
        emit Transfer(msg.sender, address(0), amount);
        emit Unwrap(id, msg.sender, amount, shbcAddress);
    }

    /// What the minter could still mint right now.
    function mintableToday() external view returns (uint256) {
        uint256 used = block.timestamp >= windowStart + 1 days ? 0 : mintedInWindow;
        uint256 room = cap > totalSupply ? cap - totalSupply : 0;
        uint256 left = dailyLimit > used ? dailyLimit - used : 0;
        return left < room ? left : room;
    }

    // ------------------------------------------------------------------ the owner's switches
    function setMinter(address m) external onlyOwner { minter = m; emit MinterChanged(m); }

    function setLimits(uint256 cap_, uint256 dailyLimit_, uint256 minUnwrap_) external onlyOwner {
        cap = cap_; dailyLimit = dailyLimit_; minUnwrap = minUnwrap_;
        emit LimitsChanged(cap_, dailyLimit_, minUnwrap_);
    }

    /// The minter may only pause (say, when the reserve looks short); unpausing takes the owner.
    function setPaused(bool p) external {
        require(msg.sender == owner || (msg.sender == minter && p), "only the owner (the minter may only pause)");
        paused = p;
        emit Paused(p, msg.sender);
    }

    /// Two steps, so a typo can't hand the token to an address nobody controls.
    function offerOwnership(address to) external onlyOwner { pendingOwner = to; emit OwnershipOffered(to); }

    function takeOwnership() external {
        require(msg.sender == pendingOwner, "not offered to you");
        owner = msg.sender;
        pendingOwner = address(0);
        emit OwnershipTaken(msg.sender);
    }
}
