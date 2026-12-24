"""Local static web research library."""

from .cascade import CascadeReader
from .models import FetchResult, Goal, Limits, Options, Profile, ReadRequest, ResearchError
from .readers.deepseek import DeepSeekFetch
from .service import Service
from .storage import Archive

__all__ = [
    "Archive",
    "CascadeReader",
    "DeepSeekFetch",
    "FetchResult",
    "Goal",
    "Limits",
    "Options",
    "Profile",
    "ReadRequest",
    "ResearchError",
    "Service",
]
