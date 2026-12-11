// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title Shbeeb atomic swaps (ERC-20 tokens such as USDC): the token side of a SHBC <-> USDC swap (wallet/SWAPS.md).
/// Same rules as ShbeebSwap: a lock pays `recipient` when anyone presents the 32-byte secret whose SHA256 is `hash`,
/// or goes back to `sender` once `timelock` (unix seconds) has passed. The locker first approves this contract for
/// the amount. Tokens that take a fee on transfer are refused (the lock must hold exactly `amount`).
/// No owner, no fees, no upgrades.
contract ShbeebTokenSwap {
    enum State { None, Locked, Claimed, Refunded }

    struct Lock {
        address sender;
        address recipient;
        address token;
        uint256 amount;
        bytes32 hash;
        uint64 timelock;
        State state;
    }

    mapping(bytes32 => Lock) public locks;
    mapping(bytes32 => bytes32) public secrets;

    event Locked(bytes32 indexed id, bytes32 indexed hash, address indexed sender, address recipient, address token, uint256 amount, uint64 timelock);
    event Claimed(bytes32 indexed id, bytes32 secret);
    event Refunded(bytes32 indexed id);

    function lockId(address token, bytes32 hash, address sender, address recipient, uint256 amount, uint64 timelock) public pure returns (bytes32) {
        return sha256(abi.encodePacked(token, hash, sender, recipient, amount, timelock));
    }

    function lock(address token, bytes32 hash, address recipient, uint256 amount, uint64 timelock) external returns (bytes32 id) {
        require(amount > 0, "no amount");
        require(recipient != address(0), "no recipient");
        require(token.code.length > 0, "not a token");
        require(timelock > block.timestamp, "timelock in the past");
        id = lockId(token, hash, msg.sender, recipient, amount, timelock);
        require(locks[id].state == State.None, "lock exists");
        locks[id] = Lock(msg.sender, recipient, token, amount, hash, timelock, State.Locked);
        uint256 before = _balance(token);
        _call(token, abi.encodeWithSelector(0x23b872dd, msg.sender, address(this), amount));   // transferFrom
        require(_balance(token) - before == amount, "fee-on-transfer token");
        emit Locked(id, hash, msg.sender, recipient, token, amount, timelock);
    }

    /// Anyone may claim (e.g. a relayer); the tokens always go to the recipient.
    function claim(bytes32 id, bytes32 secret) external {
        Lock storage l = locks[id];
        require(l.state == State.Locked, "not locked");
        require(sha256(abi.encodePacked(secret)) == l.hash, "wrong secret");
        l.state = State.Claimed;
        secrets[id] = secret;
        emit Claimed(id, secret);
        _call(l.token, abi.encodeWithSelector(0xa9059cbb, l.recipient, l.amount));               // transfer
    }

    function refund(bytes32 id) external {
        Lock storage l = locks[id];
        require(l.state == State.Locked, "not locked");
        require(block.timestamp >= l.timelock, "too early");
        l.state = State.Refunded;
        emit Refunded(id);
        _call(l.token, abi.encodeWithSelector(0xa9059cbb, l.sender, l.amount));                  // transfer
    }

    function _balance(address token) private view returns (uint256) {
        (bool ok, bytes memory data) = token.staticcall(abi.encodeWithSelector(0x70a08231, address(this)));  // balanceOf
        require(ok && data.length >= 32, "balanceOf failed");
        return abi.decode(data, (uint256));
    }

    /// A token call that must succeed; tokens that return nothing (older ERC-20s) count as success.
    function _call(address token, bytes memory data) private {
        (bool ok, bytes memory ret) = token.call(data);
        require(ok && (ret.length == 0 || abi.decode(ret, (bool))), "token transfer failed");
    }
}
