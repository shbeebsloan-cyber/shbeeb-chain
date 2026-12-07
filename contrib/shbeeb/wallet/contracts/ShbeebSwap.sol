// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title Shbeeb atomic swaps (native coin): the EVM side of a SHBC <-> ETH/BNB/TRX swap (wallet/SWAPS.md).
/// The same bytecode runs on Ethereum, BNB Smart Chain and TRON. A lock pays `recipient` when anyone presents the
/// 32-byte secret whose SHA256 is `hash` (the same hash locks the Shbeeb side), or goes back to `sender` once
/// `timelock` (unix seconds) has passed. No owner, no fees, no upgrades.
contract ShbeebSwap {
    enum State { None, Locked, Claimed, Refunded }

    struct Lock {
        address payable sender;
        address payable recipient;
        uint256 amount;
        bytes32 hash;
        uint64 timelock;
        State state;
    }

    mapping(bytes32 => Lock) public locks;
    mapping(bytes32 => bytes32) public secrets;

    event Locked(bytes32 indexed id, bytes32 indexed hash, address indexed sender, address recipient, uint256 amount, uint64 timelock);
    event Claimed(bytes32 indexed id, bytes32 secret);
    event Refunded(bytes32 indexed id);

    function lockId(bytes32 hash, address sender, address recipient, uint256 amount, uint64 timelock) public pure returns (bytes32) {
        return sha256(abi.encodePacked(hash, sender, recipient, amount, timelock));
    }

    function lock(bytes32 hash, address payable recipient, uint64 timelock) external payable returns (bytes32 id) {
        require(msg.value > 0, "no value");
        require(recipient != address(0), "no recipient");
        require(timelock > block.timestamp, "timelock in the past");
        id = lockId(hash, msg.sender, recipient, msg.value, timelock);
        require(locks[id].state == State.None, "lock exists");
        locks[id] = Lock(payable(msg.sender), recipient, msg.value, hash, timelock, State.Locked);
        emit Locked(id, hash, msg.sender, recipient, msg.value, timelock);
    }

    /// Anyone may claim (e.g. a relayer); the coins always go to the recipient.
    function claim(bytes32 id, bytes32 secret) external {
        Lock storage l = locks[id];
        require(l.state == State.Locked, "not locked");
        require(sha256(abi.encodePacked(secret)) == l.hash, "wrong secret");
        l.state = State.Claimed;
        secrets[id] = secret;
        emit Claimed(id, secret);
        (bool ok, ) = l.recipient.call{value: l.amount}("");
        require(ok, "transfer failed");
    }

    function refund(bytes32 id) external {
        Lock storage l = locks[id];
        require(l.state == State.Locked, "not locked");
        require(block.timestamp >= l.timelock, "too early");
        l.state = State.Refunded;
        emit Refunded(id);
        (bool ok, ) = l.sender.call{value: l.amount}("");
        require(ok, "transfer failed");
    }
}
