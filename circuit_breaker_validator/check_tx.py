"""
Class to run tests on a transaction.
"""

# pylint: disable=logging-fstring-interpolation

from hexbytes import HexBytes

from circuit_breaker_validator.exceptions import InvalidSettlement
from circuit_breaker_validator.logger import logger
from circuit_breaker_validator.models import (
    OffchainSettlementData,
    OnchainSettlementData,
    OffchainTrade,
    Hook,
    Hooks,
)


def inspect(
    onchain_data: OnchainSettlementData,
    offchain_data: OffchainSettlementData,
) -> None:
    """Method that runs multiple tests given on-chain and off-chain data
    If the test fails it raises an InvalidSettlement exception.
    """
    logger.info(f"Checking auction with id {onchain_data.auction_id}")

    checks = [check_solver, check_execution, check_orders, check_hooks]
    results = [check(onchain_data, offchain_data) for check in checks]

    result = all(results)
    if result:
        logger.info(
            f"Tx hash {onchain_data.tx_hash.to_0x_hex()} of auction "
            f"{onchain_data.auction_id} passed all checks."
        )
    else:
        raise InvalidSettlement(
            "Invalid settlement: "
            f"id {onchain_data.auction_id}, solver {onchain_data.solver.to_0x_hex()}, "
            f"test results {results}",
            solver=onchain_data.solver,
        )


def check_solver(
    onchain_data: OnchainSettlementData,
    offchain_data: OffchainSettlementData,
) -> bool:
    """Check that the settlement was submitted by the winning solver"""
    if onchain_data.solver != offchain_data.solver:
        logger.error(
            f"Transaction hash {onchain_data.tx_hash.to_0x_hex()}: "
            "Settlement not executed by winning solver. "
            f"Solver on-chain: {onchain_data.solver.to_0x_hex()}\t"
            f"Solver off-chain: {offchain_data.solver.to_0x_hex()}"
        )
        return False
    return True


def check_execution(
    onchain_data: OnchainSettlementData,
    offchain_data: OffchainSettlementData,
) -> bool:
    """Check that the settlement is the transaction recorded for the winning solution.

    Matching solver, orders and amounts alone would accept the same solution settled
    again, as partially fillable orders accept further fills.
    """
    if offchain_data.tx_hash == onchain_data.tx_hash:
        return True
    logger.error(
        f"Transaction hash {onchain_data.tx_hash.to_0x_hex()}: "
        f"Winning solution of auction {onchain_data.auction_id} was settled in "
        f"{offchain_data.tx_hash.to_0x_hex()}"
    )
    return False


def check_orders(
    onchain_data: OnchainSettlementData,
    offchain_data: OffchainSettlementData,
) -> bool:
    """Check orders of the settlement

    Performs two validation checks in order:
    1. 1-to-1 mapping between executed and proposed trades
       - All executed trades must have been proposed in the bid
       - All JIT orders must be revealed in the bidding phase
       - Exception: the bid of a fast-path auction lists only the fast-path order, so
         JIT orders executed along with it do not have to be proposed
    2. Executed amounts match proposed amounts
       - Sell and buy amounts must match exactly between on-chain and off-chain
    """
    onchain_trades_dict = {trade.order_uid: trade for trade in onchain_data.trades}
    offchain_trades_dict = {trade.order_uid: trade for trade in offchain_data.trades}

    # Check 1: 1-to-1 mapping between executed and proposed trades (2 sub-checks)
    # a. we first check if the set of orders executed onchain is identical with the set of orders
    #    proposed for execution in the offchain bid. The bid of a fast-path auction does not list
    #    JIT orders, so there JIT orders may be executed on top of the proposed orders
    unexecuted = offchain_trades_dict.keys() - onchain_trades_dict.keys()
    unproposed = onchain_trades_dict.keys() - offchain_trades_dict.keys()
    allowed_unproposed = offchain_data.jit_orders if offchain_data.fast_path else set()
    if unexecuted or not unproposed <= allowed_unproposed:
        logger.error(
            f"Transaction hash {onchain_data.tx_hash.to_0x_hex()}: "
            "Trades mismatch. "
            f"On-chain trades: {[uid.to_0x_hex() for uid in onchain_trades_dict]}, "
            f"Off-chain: {[uid.to_0x_hex() for uid in offchain_trades_dict]}"
        )
        return False
    # b. we then check if the onchain execution includes double execution of a
    #    partially fillable order. Note this is prohibited in the offchain bidding
    if len(onchain_trades_dict) != len(onchain_data.trades):
        logger.error(
            f"Transaction hash {onchain_data.tx_hash.to_0x_hex()}: "
            f"Trades count mismatch. On-chain: {len(onchain_data.trades)}, "
            f"Off-chain: {len(onchain_trades_dict)}"
        )
        return False

    # Check 2: executed amounts match proposed amounts
    for order_uid, offchain_trade in offchain_trades_dict.items():
        onchain_trade = onchain_trades_dict[order_uid]
        if (
            onchain_trade.sell_amount != offchain_trade.sell_amount
            or onchain_trade.buy_amount != offchain_trade.buy_amount
        ):
            logger.error(
                f"Transaction hash {onchain_data.tx_hash.to_0x_hex()}: "
                "Executed trades do not match revealed trades."
            )
            logger.error(
                f"Order {order_uid.to_0x_hex()}: "
                f"on-chain sell {onchain_trade.sell_amount}, "
                f"buy {onchain_trade.buy_amount}; "
                f"off-chain sell {offchain_trade.sell_amount}, "
                f"buy {offchain_trade.buy_amount}"
            )
            return False

    return True


def _check_hook_execution(hook: Hook, hook_candidates: list[Hook]) -> bool:
    """Helper function to check if a hook was executed properly

    Args:
        hook: Hook to check
        hook_candidates: List of hook candidates from onchain execution

    Returns:
        True if hook was found in candidates, False otherwise
    """
    for hook_candidate in hook_candidates:
        if (
            hook_candidate.target == hook.target
            and hook_candidate.calldata == hook.calldata
            and hook_candidate.gas_limit == hook.gas_limit
        ):
            return True
    return False


def _check_order_hooks(
    tx_hash: HexBytes,
    trade: OffchainTrade,
    hooks: Hooks,
    hook_candidates: Hooks,
) -> bool:
    """Check hooks for a specific trade.

    Args:
        tx_hash: Transaction hash for logging
        trade: The trade to check hooks for
        hooks: Expected hooks for the trade
        hook_candidates: Hook candidates extracted from onchain execution

    Returns:
        True if all required hooks were executed properly, False otherwise
    """
    # If there are no hooks defined for this trade, validation passes
    if not hooks.pre_hooks and not hooks.post_hooks:
        return True

    # For pre-hooks, we need to check if this is the first fill
    # Pre-hooks should only be executed on the first fill
    is_first_fill = trade.already_executed_amount == 0

    # Check pre-hooks (only for the first fill)
    if is_first_fill:
        for pre_hook in hooks.pre_hooks:
            if not _check_hook_execution(pre_hook, hook_candidates.pre_hooks):
                logger.error(
                    f"Transaction hash {tx_hash.to_0x_hex()}: "
                    f"Pre-hook not executed for order {trade.order_uid.to_0x_hex()}. "
                    f"Hook: target={pre_hook.target.to_0x_hex()}, "
                    f"calldata={pre_hook.calldata.to_0x_hex()}"
                )
                return False

    # Check post-hooks (always required, even for partially filled orders)
    for post_hook in hooks.post_hooks:
        if not _check_hook_execution(post_hook, hook_candidates.post_hooks):
            logger.error(
                f"Transaction hash {tx_hash.to_0x_hex()}: "
                f"Post-hook not executed for order {trade.order_uid.to_0x_hex()}. "
                f"Hook: target={post_hook.target.to_0x_hex()}, "
                f"calldata={post_hook.calldata.to_0x_hex()}"
            )
            return False

    return True


def check_hooks(
    onchain_data: OnchainSettlementData,
    offchain_data: OffchainSettlementData,
) -> bool:
    """Check if hooks were executed correctly according to the rules.

    Hook Validation Rules:
    1. Pre-hooks need to be executed before pulling in user funds
       - Guaranteed by: OnchainSettlementData.hook_candidates being populated with pre-hooks
         appearing before trade executions in the transaction trace
       - Not explicitly checked in this function

    2. Post-hooks need to be executed after pushing out user order proceeds
       - Guaranteed by: OnchainSettlementData.hook_candidates being populated with post-hooks
         appearing after trade executions in the transaction trace
       - Not explicitly checked in this function

    3. Partially fillable orders:
       a. Should execute the pre-hooks on the first fill only
          - Explicitly checked: Validated by checking offchain_trade.already_executed_amount == 0
       b. Should execute the post-hooks on every fill
          - Explicitly checked: Post-hooks are always validated regardless of fill status

    4. Execution of a hook means:
       a. There exists an internal CALL in the settlement transaction with a matching triplet:
          target, gasLimit, calldata

    Args:
        onchain_data: On-chain settlement data containing hook_candidates from transaction trace
        offchain_data: Off-chain settlement data containing expected hooks from order appData

    Returns:
        True if all required hooks were found and validated successfully, False otherwise
    """
    # If there are no trades, the rule for hooks is automatically satisfied
    if not offchain_data.trades:
        return True

    hook_candidates = onchain_data.hook_candidates

    # Check hooks for each executed trade
    for trade in offchain_data.trades:
        # Get hooks for this trade, default to empty Hooks if not present
        hooks = offchain_data.order_hooks.get(trade.order_uid, Hooks())

        if not _check_order_hooks(onchain_data.tx_hash, trade, hooks, hook_candidates):
            return False

    return True
