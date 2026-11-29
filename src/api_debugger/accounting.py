"""Narrow Phase 0 PostgreSQL reservation authority; no production worker claims."""
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import LiteralString, NamedTuple, cast

import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb


class UsageCharge(NamedTuple):
    tokens: int
    cost: Decimal


def estimated_token_cost(input_tokens: int, output_tokens: int, input_rate: Decimal, output_rate: Decimal) -> Decimal:
    return (input_tokens * input_rate + output_tokens * output_rate) / Decimal(1_000_000)


def reported_usage_charge(
    usage: Mapping[str, object] | None, *, input_allowance: int, reserved_tokens: int, reserved_cost: Decimal,
    input_rate: Decimal, output_rate: Decimal,
) -> UsageCharge | None:
    """Release headroom only for a complete, internally consistent usage report."""
    if usage is None:
        return None
    prompt, total = usage.get("prompt_token_count"), usage.get("total_token_count")
    if type(prompt) is not int or type(total) is not int or not 0 < prompt <= total:
        return None
    if prompt > input_allowance or total > reserved_tokens:
        return None
    attributed = {}
    for field in ("candidates_token_count", "thoughts_token_count", "tool_use_prompt_token_count"):
        count = usage.get(field)
        if count is None:
            count = 0
        if type(count) is not int or count < 0:
            return None
        attributed[field] = count
    unattributed = total - prompt - sum(attributed.values())
    if unattributed < 0:
        return None
    # Gemini may omit optional breakdowns. Price unattributed tokens at the
    # higher rate so omissions cannot understate the charge.
    cost = estimated_token_cost(
        prompt + attributed["tool_use_prompt_token_count"],
        attributed["candidates_token_count"] + attributed["thoughts_token_count"], input_rate, output_rate,
    ) + Decimal(unattributed) * max(input_rate, output_rate) / Decimal(1_000_000)
    return UsageCharge(total, cost) if cost <= reserved_cost else None


class AccountingRefusal(Exception):
    """Fixed classifications; no connection strings or rejected values."""


class AttemptAlreadyReserved(AccountingRefusal):
    pass


class BudgetExceeded(AccountingRefusal):
    pass


class DeadlineExceeded(AccountingRefusal):
    pass


class PostgresAccounting:
    def __init__(self, database_url, run_id):
        self.database_url = database_url
        self.run_id = run_id

    async def setup(self):
        async with await psycopg.AsyncConnection.connect(self.database_url, autocommit=True) as conn:
            await conn.execute(cast(LiteralString, Path(__file__).with_name("accounting.sql").read_text()))

    async def create_run(self, settings):
        # INSERT only: a restart must open the saved run, never reset its budget.
        cost = estimated_token_cost(
            settings.probe_input_token_allowance, settings.max_model_output_tokens,
            settings.probe_input_usd_per_million, settings.probe_output_usd_per_million,
        )
        async with await psycopg.AsyncConnection.connect(self.database_url) as conn:
            await conn.execute("""
                INSERT INTO app.probe_model_runs
                (run_id, attempt_ceiling, token_ceiling, cost_ceiling, deadline,
                 input_allowance, output_allowance, attempt_cost, pricing_revision,
                 call_timeout, transport_attempt_ceiling, input_rate, output_rate)
                VALUES (%s,%s,%s,%s,clock_timestamp() + %s * interval '1 second',%s,%s,%s,%s,%s,%s,%s,%s)
            """, (self.run_id, settings.max_model_turns, settings.max_run_tokens,
                  settings.max_estimated_run_cost, settings.max_active_seconds,
                  settings.probe_input_token_allowance, settings.max_model_output_tokens,
                  cost, settings.probe_pricing_revision, settings.probe_request_timeout_seconds,
                  settings.max_attempts_per_request,
                  settings.probe_input_usd_per_million, settings.probe_output_usd_per_million))

    def _check(self, run, delay=0):
        if (run["used_attempts"] + 1 > run["attempt_ceiling"]
                or run["used_tokens"] + run["input_allowance"] + run["output_allowance"] > run["token_ceiling"]
                or run["used_cost"] + run["attempt_cost"] > run["cost_ceiling"]):
            raise BudgetExceeded("budget_exhausted")
        if (run["deadline"] - run["db_now"]).total_seconds() < delay + run["call_timeout"]:
            raise DeadlineExceeded("deadline_exhausted")

    async def get_run(self):
        async with await psycopg.AsyncConnection[DictRow].connect(self.database_url, row_factory=dict_row) as conn:
            row = await (await conn.execute(
                "SELECT *, clock_timestamp() AS db_now FROM app.probe_model_runs WHERE run_id=%s",
                (self.run_id,))).fetchone()
            if row is None:
                raise AccountingRefusal("unknown_run")
            return row

    async def check_retry(self, delay):
        self._check(await self.get_run(), delay)

    async def reserve(self, attempt_id, input_size, output_tokens):
        async with await psycopg.AsyncConnection[DictRow].connect(self.database_url, row_factory=dict_row) as conn:
            run = await (await conn.execute(
                "SELECT *, clock_timestamp() AS db_now FROM app.probe_model_runs WHERE run_id=%s FOR UPDATE",
                (self.run_id,))).fetchone()
            if run is None:
                raise AccountingRefusal("unknown_run")
            existing = await (await conn.execute(
                "SELECT attempt_id FROM app.probe_model_attempts WHERE attempt_id=%s", (attempt_id,))).fetchone()
            if existing:
                raise AttemptAlreadyReserved("attempt_id_already_reserved")
            now = await (await conn.execute("SELECT clock_timestamp() AS now")).fetchone()
            assert now is not None
            run["db_now"] = now["now"]
            self._check(run)
            if input_size > run["input_allowance"] or output_tokens != run["output_allowance"]:
                raise AccountingRefusal("request_allowance_mismatch")
            tokens = run["input_allowance"] + run["output_allowance"]
            await conn.execute("""
                INSERT INTO app.probe_model_attempts (attempt_id, run_id, reserved_tokens, reserved_cost)
                VALUES (%s,%s,%s,%s)
            """, (attempt_id, self.run_id, tokens, run["attempt_cost"]))
            await conn.execute("""
                UPDATE app.probe_model_runs SET used_attempts=used_attempts+1,
                    used_tokens=used_tokens+%s, used_cost=used_cost+%s WHERE run_id=%s
            """, (tokens, run["attempt_cost"], self.run_id))
        # Connection context has committed before this return / any HTTP send.
        return run

    async def complete(self, attempt_id, outcome, usage=None):
        if outcome not in ("failed", "succeeded"):
            raise ValueError("unsupported outcome")
        async with await psycopg.AsyncConnection[DictRow].connect(self.database_url, row_factory=dict_row) as conn:
            # Use the same run-then-attempt lock order as reserve. Outcome and
            # balance update commit together, and repeat completion finds no row.
            run = await (await conn.execute("""
                SELECT input_allowance, input_rate, output_rate
                FROM app.probe_model_runs WHERE run_id=%s FOR UPDATE
            """, (self.run_id,))).fetchone()
            attempt = await (await conn.execute("""
                UPDATE app.probe_model_attempts SET outcome=%s, usage=%s, completed_at=clock_timestamp()
                WHERE attempt_id=%s AND run_id=%s AND outcome='unknown'
                RETURNING reserved_tokens, reserved_cost
            """, (outcome, Jsonb(usage) if usage else None, attempt_id, self.run_id))).fetchone()
            if (outcome != "succeeded" or attempt is None or run is None
                    or run["input_rate"] is None or run["output_rate"] is None):
                return
            charge = reported_usage_charge(
                usage, input_allowance=run["input_allowance"],
                reserved_tokens=attempt["reserved_tokens"], reserved_cost=attempt["reserved_cost"],
                input_rate=run["input_rate"], output_rate=run["output_rate"],
            )
            if charge is not None:
                await conn.execute("""
                    UPDATE app.probe_model_runs SET used_tokens=used_tokens-%s, used_cost=used_cost-%s
                    WHERE run_id=%s
                """, (attempt["reserved_tokens"] - charge.tokens, attempt["reserved_cost"] - charge.cost, self.run_id))

    async def reserve_action(self, kind):
        if kind not in ("tool", "lab"):
            raise ValueError("unsupported action")
        column = "used_tool_calls" if kind == "tool" else "used_lab_requests"
        async with await psycopg.AsyncConnection[DictRow].connect(self.database_url, row_factory=dict_row) as conn:
            row = await (await conn.execute(
                "SELECT * FROM app.probe_model_runs WHERE run_id=%s FOR UPDATE", (self.run_id,))).fetchone()
            if row is None:
                raise AccountingRefusal("unknown_run")
            clock = await (await conn.execute("SELECT clock_timestamp() AS now")).fetchone()
            assert clock is not None
            if row[column] >= 1:
                raise BudgetExceeded("action_budget_exhausted")
            if (row["deadline"] - clock["now"]).total_seconds() < row["call_timeout"]:
                raise DeadlineExceeded("deadline_exhausted")
            from psycopg import sql
            await conn.execute(sql.SQL("UPDATE app.probe_model_runs SET {}={}+1 WHERE run_id=%s").format(
                sql.Identifier(column), sql.Identifier(column)), (self.run_id,))
