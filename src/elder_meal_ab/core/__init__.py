"""Core SQLite WAL persistence, optimistic locking, canonical config hashing, and atomic export utilities."""

from elder_meal_ab.core.meal_wal_store import (
    MealWalStore,
    PersistenceFallbackNotice,
    StageCacheRegistry,
    StaleVersionConflictError,
    StorePersistenceError,
    atomic_write_json,
    compute_config_hash,
)

__all__ = [
    "MealWalStore",
    "PersistenceFallbackNotice",
    "StageCacheRegistry",
    "StaleVersionConflictError",
    "StorePersistenceError",
    "atomic_write_json",
    "compute_config_hash",
]
