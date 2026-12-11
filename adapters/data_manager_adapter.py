"""
Data Manager adapter for petrosa-binance-data-extractor.

This adapter replaces direct database connections with calls to the
petrosa-data-manager API for data persistence.
"""

import asyncio
from datetime import datetime
from inspect import isawaitable
from typing import Any

import constants
from clients.data_manager_client import DataManagerClient
from models.base import BaseModel
from utils.logger import get_logger

logger = get_logger(__name__)


class DataManagerAdapter:
    """
    Adapter for persisting data through the Data Manager API.

    Replaces direct database connections with API calls to petrosa-data-manager.
    """

    HEALTHY_STATUSES = {"healthy", "ok"}

    @staticmethod
    def is_healthy_status(status: Any) -> bool:
        """Return True when Data Manager reports an accepted healthy status."""
        if not isinstance(status, str):
            return False
        return status.lower() in DataManagerAdapter.HEALTHY_STATUSES

    def __init__(
        self,
        base_url: str | None = None,
        timeout: int = 30,
        max_retries: int = 3,
        database: str | None = None,
    ):
        """
        Initialize the Data Manager adapter.

        Args:
            base_url: Data Manager API base URL
            timeout: Request timeout in seconds
            max_retries: Maximum number of retry attempts
        """
        self.base_url = base_url or constants.DATA_MANAGER_URL
        self.timeout = timeout or constants.DATA_MANAGER_TIMEOUT
        self.max_retries = max_retries or constants.DATA_MANAGER_MAX_RETRIES

        self._client: DataManagerClient | None = None
        self._connected = False

        # Liveness pre-flight retry budget (k8s-extractor#298): bounded
        # exponential backoff around the health-check gate so a transient
        # "Connection refused" (Data Manager readiness flap) doesn't abort
        # the whole symbol batch on the first probe.
        self.health_max_retries = constants.DATA_MANAGER_HEALTH_MAX_RETRIES
        self.health_retry_backoff_seconds = (
            constants.DATA_MANAGER_HEALTH_RETRY_BACKOFF_SECONDS
        )
        self.health_retry_backoff_multiplier = (
            constants.DATA_MANAGER_HEALTH_RETRY_BACKOFF_MULTIPLIER
        )

        logger.info(f"Initialized Data Manager adapter: {self.base_url}")

    async def connect(self):
        """Connect to the Data Manager service.

        Retries the liveness pre-flight with bounded exponential backoff
        (k8s-extractor#298) before raising, so a transient Data Manager
        readiness flap does not immediately fail the caller.
        """
        if self._connected:
            return

        self._client = DataManagerClient(
            base_url=self.base_url,
            timeout=self.timeout,
            max_retries=self.max_retries,
        )

        max_attempts = self.health_max_retries + 1
        last_error: str | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                health = await self._client.health_check()
                if self.is_healthy_status(health.get("status")):
                    self._connected = True
                    logger.info("Connected to Data Manager service")
                    return
                last_error = f"Data Manager health check failed: {health}"
            except Exception as e:
                last_error = str(e)

            if attempt >= max_attempts:
                break

            delay = self.health_retry_backoff_seconds * (
                self.health_retry_backoff_multiplier ** (attempt - 1)
            )
            logger.warning(
                f"⚠️ Data Manager liveness pre-flight attempt "
                f"{attempt}/{max_attempts} failed ({last_error}); "
                f"retrying in {delay:.1f}s"
            )
            await asyncio.sleep(delay)

        logger.error(
            f"Failed to connect to Data Manager after {max_attempts} "
            f"attempt(s): {last_error}"
        )
        raise ConnectionError(
            f"Data Manager health check failed after {max_attempts} "
            f"attempt(s): {last_error}"
        )

    async def disconnect(self):
        """Disconnect from the Data Manager service."""
        if self._client:
            try:
                await self._client.close()
                logger.info("Disconnected from Data Manager service")
            except Exception as e:
                logger.warning(f"Error disconnecting from Data Manager: {e}")
            finally:
                self._client = None
                self._connected = False

    async def write(
        self,
        data: list[BaseModel],
        collection_name: str,
        batch_size: int | None = None,
    ) -> int:
        """
        Write data to the Data Manager.

        Args:
            data: List of BaseModel instances to write
            collection_name: Name of the collection/table
            batch_size: Batch size for writing (optional)

        Returns:
            Number of records written
        """
        if not self._connected:
            await self.connect()

        if not data:
            logger.warning("No data to write")
            return 0

        # Observability labels — updated inside branches before the HTTP call
        _obs_symbol = "UNKNOWN"
        _obs_interval = "n/a"

        try:
            # Convert BaseModel instances to dictionaries
            data_dicts = []
            for item in data:
                if hasattr(item, "to_dict"):
                    data_dicts.append(item.to_dict())
                elif hasattr(item, "__dict__"):
                    data_dicts.append(item.__dict__)
                else:
                    logger.warning(f"Unable to convert item to dict: {type(item)}")
                    continue

            if not data_dicts:
                logger.warning("No valid data to write after conversion")
                return 0

            # Determine the appropriate insert method based on collection name
            if collection_name.startswith("klines_"):
                # Extract symbol and interval from data
                _obs_symbol = data_dicts[0].get("symbol", "UNKNOWN")
                _obs_interval = collection_name.replace("klines_", "")

                result = await self._client.insert_klines(
                    symbol=_obs_symbol,
                    interval=_obs_interval,
                    klines_data=data_dicts,
                )

            elif collection_name.startswith("funding_"):
                # The job writes to the unified "funding_rates" collection, so
                # the symbol must come from each record, never the collection.
                by_symbol: dict[str, list[dict[str, Any]]] = {}
                for rec in data_dicts:
                    sym = str(rec.get("symbol") or "").upper()
                    if not sym:
                        raise ValueError("funding record without a symbol")
                    by_symbol.setdefault(sym, []).append(rec)

                total = 0
                lost: list[str] = []
                for sym, recs in by_symbol.items():
                    _obs_symbol = sym
                    res = await self._client.insert_funding_rates(
                        symbol=sym,
                        funding_data=recs,
                    )
                    n = self._inserted_count(res)
                    total += n
                    if n == 0:
                        logger.error(
                            f"Funding write for {sym} sent {len(recs)} records "
                            f"to {collection_name} but none were inserted"
                        )
                        lost.append(sym)
                if lost:
                    raise RuntimeError(
                        f"funding write inserted 0 records for: {', '.join(lost)}"
                    )
                logger.info(f"Wrote {total} records to {collection_name}")
                return total

            else:
                # Generic insert for other collection types
                result = self._client._client.insert(
                    database="mongodb",
                    collection=collection_name,
                    records=data_dicts,
                )
                if isawaitable(result):
                    result = await result

            written_count = self._inserted_count(result)
            logger.info(f"Wrote {written_count} records to {collection_name}")
            return written_count

        except Exception as e:
            logger.error(f"Error writing data to {collection_name}: {e}")
            # Emit metric + NATS alert before re-raising so the drop is visible immediately
            try:
                from utils.messaging import publish_persist_failed_alert_async
                from utils.metrics import get_metrics

                get_metrics().record_batch_abandoned(
                    symbol=_obs_symbol,
                    interval=_obs_interval,
                    reason=type(e).__name__,
                )
                await publish_persist_failed_alert_async(
                    symbol=_obs_symbol,
                    interval=_obs_interval,
                    collection=collection_name,
                    error=str(e),
                )
            except Exception as obs_err:
                logger.warning(
                    f"Failed to emit abandoned-batch observability: {obs_err}"
                )
            raise

    @staticmethod
    def _inserted_count(result: Any) -> int:
        """Data-manager returns 'inserted'; older shapes used 'inserted_count'."""
        count: int = result.get("inserted", result.get("inserted_count", 0)) or 0
        return count

    async def query_latest(
        self,
        collection_name: str,
        symbol: str | None = None,
        limit: int = 1,
    ) -> list[dict[str, Any]]:
        """
        Query the latest records from a collection.

        Args:
            collection_name: Name of the collection
            symbol: Symbol to filter by (optional)
            limit: Maximum number of records to return

        Returns:
            List of latest records
        """
        if not self._connected:
            await self.connect()

        try:
            # Build filter
            filter_dict = {}
            if symbol:
                filter_dict["symbol"] = symbol

            # Query for latest records
            result = self._client._client.query(
                database="mongodb",
                collection=collection_name,
                params={
                    "filter": filter_dict,
                    "sort": {"close_time": -1}
                    if "klines" in collection_name
                    else {"timestamp": -1},
                    "limit": limit,
                },
            )
            if isawaitable(result):
                result = await result

            return result.get("data", [])

        except Exception as e:
            logger.error(f"Error querying latest records from {collection_name}: {e}")
            return []

    async def find_gaps(
        self,
        collection_name: str,
        start_time: datetime,
        end_time: datetime,
        interval_minutes: int,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Find gaps in the data.

        Args:
            collection_name: Name of the collection
            start_time: Start time for gap detection
            end_time: End time for gap detection
            interval_minutes: Interval in minutes
            symbol: Symbol to check gaps for (optional)

        Returns:
            List of gap records
        """
        if not self._connected:
            await self.connect()

        try:
            # Extract interval from collection name if it's a klines collection
            if collection_name.startswith("klines_"):
                interval = collection_name.replace("klines_", "")
                gaps = await self._client.find_gaps(
                    symbol=symbol or "UNKNOWN",
                    interval=interval,
                    start_time=start_time,
                    end_time=end_time,
                )
                return gaps
            else:
                # For non-klines collections, return empty list
                logger.info(
                    f"Gap detection not implemented for collection: {collection_name}"
                )
                return []

        except Exception as e:
            logger.error(f"Error finding gaps in {collection_name}: {e}")
            return []

    def _run_sync(self, coro):
        """
        Bridge an async coroutine to a synchronous call site.

        Per #294: jobs.extract_klines_gap_filler (and other legacy CLI jobs) are
        synchronous classes that call adapter methods directly without an event
        loop. This mirrors the exact bridging pattern already used by
        write_batch()/__enter__()/__exit__() below.
        """
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                import concurrent.futures

                with concurrent.futures.ThreadPoolExecutor() as pool:
                    future = pool.submit(asyncio.run, coro)
                    return future.result()
            return asyncio.run(coro)
        except RuntimeError:
            return asyncio.run(coro)

    def connect_sync(self) -> None:
        """
        Synchronous bridge for connect().

        Per #294: added so jobs.extract_klines_gap_filler can drive this adapter
        without restructuring its synchronous retry/connect/disconnect flow.
        Async consumers (fetchers/klines_data_manager.py) continue to use
        `await adapter.connect()` directly and are unaffected.
        """
        self._run_sync(self.connect())

    def disconnect_sync(self) -> None:
        """Synchronous bridge for disconnect(). See connect_sync() (#294)."""
        self._run_sync(self.disconnect())

    def find_gaps_sync(
        self,
        collection_name: str,
        start_time: datetime,
        end_time: datetime,
        interval_minutes: int,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        """Synchronous bridge for find_gaps(). See connect_sync() (#294)."""
        return self._run_sync(
            self.find_gaps(
                collection_name, start_time, end_time, interval_minutes, symbol
            )
        )

    async def health_check(self) -> dict[str, Any]:
        """
        Check the health of the Data Manager service.

        Returns:
            Health status information
        """
        if not self._connected:
            await self.connect()

        return await self._client.health_check()

    def ensure_indexes(self, collection: str) -> None:
        """No-op: data-manager handles its own indexing server-side."""

    def write_batch(
        self,
        model_instances: list,
        collection: str,
        batch_size: int = 1000,
    ) -> int:
        """Synchronous write_batch: delegates to async write in batches."""
        total_written = 0
        for i in range(0, len(model_instances), batch_size):
            batch = model_instances[i : i + batch_size]
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    import concurrent.futures

                    with concurrent.futures.ThreadPoolExecutor() as pool:
                        future = pool.submit(asyncio.run, self.write(batch, collection))
                        total_written += future.result()
                else:
                    total_written += asyncio.run(self.write(batch, collection))
            except RuntimeError:
                total_written += asyncio.run(self.write(batch, collection))
        return total_written

    def __enter__(self):
        """Synchronous context manager entry."""
        # Start event loop if not already running
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                # If loop is already running, we can't use asyncio.run()
                # This is a limitation of the sync context manager
                logger.warning(
                    "Event loop is already running, async operations may not work properly"
                )
            else:
                asyncio.run(self.connect())
        except RuntimeError:
            # No event loop running, create one
            asyncio.run(self.connect())

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Synchronous context manager exit."""
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                # Schedule the disconnect
                asyncio.create_task(self.disconnect())
            else:
                asyncio.run(self.disconnect())
        except RuntimeError:
            # No event loop running, create one
            asyncio.run(self.disconnect())

    async def __aenter__(self):
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.disconnect()
