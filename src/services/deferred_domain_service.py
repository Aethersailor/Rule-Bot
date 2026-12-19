"""Durable DNS deferrals shared by old and new Rule-Bot clients."""

import asyncio
import sqlite3
import time
from pathlib import Path

from loguru import logger

from ..utils.privacy import log_reference


class DeferredDomainService:
    MAX_PENDING = 10000
    MAX_DNS_RETRIES = 12
    INITIAL_DELAY = 300
    MAX_DELAY = 21600

    def __init__(self, path: Path, submissions):
        self.path = Path(path)
        self.submissions = submissions
        self._task = None
        self._wake = asyncio.Event()
        self._db_lock = asyncio.Lock()
        self._operations: set[asyncio.Task] = set()
        self._enqueuing: dict[tuple[str, str], asyncio.Task] = {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = self._connect()
        try:
            with self._connection as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS deferred_domains (
                        domain TEXT NOT NULL,
                        source TEXT NOT NULL,
                        next_attempt REAL NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (domain, source)
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS deferred_due ON deferred_domains(next_attempt)"
                )
                # Older versions stored uncapped retry counts. Prune before
                # loading the index, including rows not due until hours later.
                removed = connection.execute(
                    "DELETE FROM deferred_domains WHERE attempts >= ?",
                    (self.MAX_DNS_RETRIES,),
                ).rowcount
                self._pending_keys = {
                    tuple(row)
                    for row in connection.execute(
                        "SELECT domain, source FROM deferred_domains"
                    )
                }
            self.path.chmod(0o600)
            if removed:
                logger.info("启动时清理已达到重试上限的延后记录，数量={}", removed)
        except BaseException:
            self._connection.close()
            raise

    def _connect(self):
        # The default executor may pick a different thread on each operation.
        # _db_lock serializes all access, including commit and close.
        connection = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA synchronous=FULL")
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def _schedule(self, operation, *args, on_success=None) -> asyncio.Task:
        async def run():
            async with self._db_lock:
                if self._connection is None:
                    self._connection = await asyncio.to_thread(self._connect)
                result = await asyncio.to_thread(operation, *args)
                if on_success:
                    on_success(result)
                return result

        # Losing a client must not leave a committed row unregistered or a
        # SQLite worker using the connection after its lock has been released.
        task = asyncio.create_task(run())
        self._operations.add(task)
        task.add_done_callback(self._operation_finished)
        return task

    def _operation_finished(self, task):
        self._operations.discard(task)
        if not task.cancelled():
            task.exception()

    async def enqueue(self, domain: str, source: str) -> bool:
        key = (domain, source)
        if key in self._enqueuing:
            return await asyncio.shield(self._enqueuing[key])

        def registered(accepted):
            if accepted:
                self._pending_keys.add(key)
                self._wake.set()

        task = self._schedule(self._enqueue, domain, source, on_success=registered)
        self._enqueuing[key] = task
        task.add_done_callback(lambda _: self._enqueuing.pop(key))
        return await asyncio.shield(task)

    def _lookup(self, domain: str, source: str) -> bool:
        return (
            self._connection.execute(
                "SELECT 1 FROM deferred_domains WHERE domain=? AND source=?",
                (domain, source),
            ).fetchone()
            is not None
        )

    async def contains(self, domain: str, source: str) -> bool:
        # Ordinary submissions stay off the executor and disk. Positive hits
        # still verify the durable row before acknowledging a client retry.
        key = (domain, source)
        if key in self._enqueuing:
            return await asyncio.shield(self._enqueuing[key])
        if key not in self._pending_keys:
            return False

        def verified(found):
            if not found:
                self._pending_keys.discard(key)

        return await asyncio.shield(
            self._schedule(self._lookup, domain, source, on_success=verified)
        )

    def _enqueue(self, domain, source):
        with self._connection as connection:
            inserted = connection.execute(
                """INSERT OR IGNORE INTO deferred_domains(domain, source, next_attempt)
                   SELECT ?, ?, ? WHERE (SELECT COUNT(*) FROM deferred_domains) < ?""",
                (domain, source, time.time() + self.INITIAL_DELAY, self.MAX_PENDING),
            )
            # Existing rows are accepted even at capacity, without resetting
            # attempts or bringing a scheduled retry forward.
            return inserted.rowcount == 1 or self._lookup(domain, source)

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="deferred-domains")

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                # stop() cancelled the worker; consuming its cancellation completes shutdown.
                pass
            self._task = None
        if self._operations:
            await asyncio.wait(tuple(self._operations))
        async with self._db_lock:
            if self._connection is not None:
                await asyncio.to_thread(self._connection.close)
                self._connection = None

    def _next(self):
        row = self._connection.execute(
            "SELECT * FROM deferred_domains ORDER BY next_attempt LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def _finish(self, row, terminal: bool, attempts: int):
        with self._connection as connection:
            if terminal:
                connection.execute(
                    "DELETE FROM deferred_domains WHERE domain=? AND source=?",
                    (row["domain"], row["source"]),
                )
            else:
                # Infrastructure failures stay at the current backoff step.
                delay = min(self.INITIAL_DELAY * 2**attempts, self.MAX_DELAY)
                connection.execute(
                    "UPDATE deferred_domains SET attempts=?, next_attempt=? WHERE domain=? AND source=?",
                    (attempts, time.time() + delay, row["domain"], row["source"]),
                )
            # Drain a backlog in one executor trip per item.
            return self._next()

    async def process(self, row):
        config = self.submissions.config
        limit_name = (
            "RULE_BOT_CLIENT_PRIVATE_API_RATE_LIMIT_PER_HOUR"
            if row["source"] == "rule_bot_client_private"
            else "RULE_BOT_CLIENT_COMMUNITY_API_RATE_LIMIT_PER_HOUR"
        )
        try:
            result = await asyncio.wait_for(
                self.submissions.check_and_add_domain_auto(
                    row["domain"],
                    "Rule-Bot Client",
                    user_id=("deferred", row["source"]),
                    source=row["source"],
                    max_adds=getattr(config, limit_name),
                ),
                timeout=90,
            )
        except (OSError, RuntimeError, sqlite3.Error) as error:
            logger.warning("后台域名重试失败，error_type={}", type(error).__name__)
            result = {}

        # The initial submission enqueues with zero attempts. Only a completed
        # background check reporting inconclusive DNS spends a retry.
        code = result.get("error_code")
        attempts = row["attempts"]
        if code == "temporary_dns":
            attempts += 1
        exhausted = attempts >= self.MAX_DNS_RETRIES
        terminal = (
            exhausted
            or result.get("action") in ("added", "exists", "rejected")
            or code in ("nxdomain", "empty_dns", "invalid_domain")
        )

        def completed(_):
            if terminal:
                self._pending_keys.discard((row["domain"], row["source"]))

        while True:
            try:
                save = self._schedule(
                    self._finish, row, terminal, attempts, on_success=completed
                )
                next_row = await asyncio.shield(save)
                break
            except sqlite3.OperationalError as error:
                # Retry the database operation, not a completed DNS check or
                # a GitHub write. Cancellation leaves the original row durable.
                logger.warning(
                    "后台重试结果保存失败，error_type={}", type(error).__name__
                )
                await asyncio.sleep(60)
        logger.info(
            "后台域名重试完成，domain_ref={}，terminal={}，action={}，dns_retries={}，exhausted={}",
            log_reference(row["domain"]),
            terminal,
            result.get("action", "error"),
            attempts,
            exhausted,
        )
        return next_row

    async def _run(self):
        while True:
            self._wake.clear()
            try:
                row = await asyncio.shield(self._schedule(self._next))
                while row and row["next_attempt"] <= time.time():
                    row = await self.process(row)
                wait = (
                    max(0.01, row["next_attempt"] - time.time())
                    if row
                    else self.MAX_DELAY
                )
            except (sqlite3.Error, OSError, RuntimeError) as error:
                logger.warning(
                    "后台重试队列处理失败，error_type={}", type(error).__name__
                )
                wait = 60
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=wait)
            except TimeoutError:
                # The scheduled delay elapsed; check the queue again on the next iteration.
                pass
