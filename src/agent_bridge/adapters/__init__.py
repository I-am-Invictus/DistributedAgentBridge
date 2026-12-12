"""Worker execution adapters."""

from .base import WorkerAdapter, WorkerUnavailableError
from .opencode import OpenCodeAdapter

__all__ = ["WorkerAdapter", "WorkerUnavailableError", "OpenCodeAdapter"]