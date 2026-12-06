# MirrorQuant MCP

MirrorQuant includes a local MCP server for operator tools. It lets an MCP
client inspect accounts and perform narrow position operations without ad-hoc
scripts or direct exchange calls. Reduce/close/TP-SL operations remain
reduce-only; opening a new position is a separate guarded capability.

## Safety model

- The server is bound to one MirrorQuant user with `MQ_MCP_USER_ID`.
- Trading writes are disabled by default. Set `MQ_MCP_ENABLE_WRITES=true`
  only for a trusted local operator process.
- Every trading write requires `confirm=true` and a unique
  `idempotency_key`.
- Opening a new position is disabled by default even when writes are enabled.
  Set `MQ_MCP_ENABLE_OPEN_POSITION=true` only for the operator process that
  should be allowed to open positions.
- `open_position` is limited to user-owned accounts #5/#7. It requires an
  explicit `authorization_ref`, notional amount, reference/stop/target prices,
  worst-loss amount, and round-trip cost ratio. It re-reads live positions,
  open orders, equity, instrument rules, reference price, and the daily
  profit stop line before ordering. After a fill it must place and read back
  full-position TP/SL; if protection cannot be verified it attempts a
  reduce-only emergency close and reports failure instead of silent success.
- Reductions and full closes always submit market orders with
  `reduce_only=true`.
- TP/SL placement uses the venue adapter's protective-order path for an
  existing live position.
- Writes re-read the live position, optionally compare
  `expected_quantity`, run under the same execution lock as the trading
  engine, and write requested/result audit records.
- Reusing an idempotency key returns the completed result instead of
  submitting a second order. A key with a requested record but no completed
  result blocks retry until the exchange state is reconciled.

## Tools

Read-only tools:

- `mirrorquant_health`
- `get_system_status`
- `list_accounts`
- `get_account_positions`
- `get_live_positions`
- `get_open_orders`
- `list_bindings`
- `preview_position_reduction`
- `list_audit_logs`

Write tools:

- `reduce_position`
- `close_position`
- `set_position_tp_sl`
- `cancel_position_tp_sl`
- `open_position` (separate default-off channel)
- `sync_account`

`preview_position_reduction` accepts exactly one size selector:
`quantity`, `notional_usd`, `fraction`, or `close_all`. Decimal inputs are
strings. Partial reductions are quantized down to the venue lot size and are
rejected when the order or the remainder would be below the venue minimum.
Use `close_all=true` for dust.

Before reducing, call `get_live_positions`, `get_open_orders`, and
`preview_position_reduction`. Pass the preview's `liveQuantity` as
`expected_quantity` to the write so a changed position blocks the order.
After a partial reduction, inspect open orders again: an existing TP/SL order
may still carry the pre-reduction quantity and may need to be cancelled and
replaced for the remaining quantity.

## Run with stdio

From the backend directory:

```bash
export MQ_MCP_USER_ID=1
export MQ_MCP_ENABLE_WRITES=false
python -m app.mcp_server
```

Enable writes only in the operator environment that should be allowed to
trade:

```bash
export MQ_MCP_ENABLE_WRITES=true
python -m app.mcp_server --enable-writes
```

An MCP host launches the command as a subprocess and speaks JSON-RPC over
stdin/stdout. Logs go to stderr.

## Run in the production container

After deploying an image that contains the MCP server, an MCP host can launch
it through Docker exec:

```bash
docker exec -i mirrorquant-app python -m app.mcp_server
```

From another machine, launch the same stdio server over SSH:

```bash
ssh -T trade 'sudo docker exec -i mirrorquant-app python -m app.mcp_server'
```

Set `MQ_MCP_USER_ID` and, when intended, `MQ_MCP_ENABLE_WRITES=true` in the
container environment. The MCP process shares the production database and
execution lock with the main MirrorQuant process.

## Streamable HTTP

Streamable HTTP is available for local or tunneled clients:

```bash
python -m app.mcp_server --transport streamable-http --host 127.0.0.1 --port 8765
```

The MCP endpoint is `http://127.0.0.1:8765/mcp`. Non-loopback HTTP requires
`--allow-remote-http`; do not expose it directly to the internet. Put
authenticated TLS and network controls in front of any remote deployment, or
prefer stdio over SSH/Docker exec.

## Example write flow

1. Call `get_live_positions` and `get_open_orders`.
2. Call `preview_position_reduction` with `notional_usd="500"`.
3. Review `liveQuantity`, `reduceQuantity`, `remainingQuantity`, allocations,
   protection orders, and warnings.
4. Call `reduce_position` with `confirm=true`, a fresh `idempotency_key`,
   the same size selector, and `expected_quantity` from the preview.
5. Call `get_live_positions` and `get_open_orders` again to verify the result.
6. If protection quantity no longer matches the remainder, call
   `cancel_position_tp_sl` and `set_position_tp_sl` with fresh idempotency
   keys.
