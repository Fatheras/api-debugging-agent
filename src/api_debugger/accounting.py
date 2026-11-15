"""Narrow Phase 0 PostgreSQL reservation authority; no production worker claims."""
from decimal import Decimal
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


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
            await conn.execute(Path(__file__).with_name("accounting.sql").read_text())

    async def create_run(self, settings):
        # INSERT only: a restart must open the saved run, never reset its budget.
        cost = (settings.probe_input_token_allowance * settings.probe_input_usd_per_million
                + settings.max_model_output_tokens * settings.probe_output_usd_per_million) / Decimal(1_000_000)
        async with await psycopg.AsyncConnection.connect(self.database_url) as conn:
            await conn.execute("""
                INSERT INTO app.probe_model_runs
                (run_id, attempt_ceiling, token_ceiling, cost_ceiling, deadline,
                 input_allowance, output_allowance, attempt_cost, pricing_revision,
                 call_timeout, transport_attempt_ceiling)
                VALUES (%s,%s,%s,%s,clock_timestamp() + %s * interval '1 second',%s,%s,%s,%s,%s,%s)
            """, (self.run_id, settings.max_model_turns, settings.max_run_tokens,
                  settings.max_estimated_run_cost, settings.max_active_seconds,
                  settings.probe_input_token_allowance, settings.max_model_output_tokens,
                  cost, settings.probe_pricing_revision, settings.probe_request_timeout_seconds,
                  settings.max_attempts_per_request))

    def _check(self, run, delay=0):
        if (run["used_attempts"] + 1 > run["attempt_ceiling"]
                or run["used_tokens"] + run["input_allowance"] + run["output_allowance"] > run["token_ceiling"]
                or run["used_cost"] + run["attempt_cost"] > run["cost_ceiling"]):
            raise BudgetExceeded("budget_exhausted")
        if (run["deadline"] - run["db_now"]).total_seconds() < delay + run["call_timeout"]:
            raise DeadlineExceeded("deadline_exhausted")

    async def get_run(self):
        async with await psycopg.AsyncConnection.connect(self.database_url, row_factory=dict_row) as conn:
            row = await (await conn.execute(
                "SELECT *, clock_timestamp() AS db_now FROM app.probe_model_runs WHERE run_id=%s",
                (self.run_id,))).fetchone()
            if row is None:
                raise AccountingRefusal("unknown_run")
            return row

    async def check_retry(self, delay):
        self._check(await self.get_run(), delay)

    async def reserve(self, attempt_id, input_size, output_tokens):
        async with await psycopg.AsyncConnection.connect(self.database_url, row_factory=dict_row) as conn:
            run = await (await conn.execute(
                "SELECT *, clock_timestamp() AS db_now FROM app.probe_model_runs WHERE run_id=%s FOR UPDATE",
                (self.run_id,))).fetchone()
            if run is None:
                raise AccountingRefusal("unknown_run")
            existing = await (await conn.execute(
                "SELECT attempt_id FROM app.probe_model_attempts WHERE attempt_id=%s", (attempt_id,))).fetchone()
            if existing:
                raise AttemptAlreadyReserved("attempt_id_already_reserved")
            run["db_now"] = (await (await conn.execute("SELECT clock_timestamp() AS now")).fetchone())["now"]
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
        async with await psycopg.AsyncConnection.connect(self.database_url) as conn:
            await conn.execute("""
                UPDATE app.probe_model_attempts SET outcome=%s, usage=%s, completed_at=clock_timestamp()
                WHERE attempt_id=%s AND run_id=%s AND outcome='unknown'
            """, (outcome, Jsonb(usage) if usage else None, attempt_id, self.run_id))
        # Conservative reservation remains charged, even for known outcomes.


    async def reserve_action(self, kind):
        if kind not in ("tool", "lab"):
            raise ValueError("unsupported action")
        column = "used_tool_calls" if kind == "tool" else "used_lab_requests"
        async with await psycopg.AsyncConnection.connect(self.database_url, row_factory=dict_row) as conn:
            row = await (await conn.execute(
                "SELECT * FROM app.probe_model_runs WHERE run_id=%s FOR UPDATE", (self.run_id,))).fetchone()
            if row is None:
                raise AccountingRefusal("unknown_run")
            now = (await (await conn.execute("SELECT clock_timestamp() AS now")).fetchone())["now"]
            if row[column] >= 1:
                raise BudgetExceeded("action_budget_exhausted")
            if (row["deadline"] - now).total_seconds() < row["call_timeout"]:
                raise DeadlineExceeded("deadline_exhausted")
            from psycopg import sql
            await conn.execute(sql.SQL("UPDATE app.probe_model_runs SET {}={}+1 WHERE run_id=%s").format(
                sql.Identifier(column), sql.Identifier(column)), (self.run_id,))
