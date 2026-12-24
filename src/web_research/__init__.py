"""Local static web research library."""

from .cascade import CascadeReader
from .models import Goal, Limits, Options, Profile, ReadRequest, ResearchError
from .readers.deepseek import DeepSeekFetch
from .service import Service
from .storage import Archive

__all__ = [
    "Archive",
    "CascadeReader",
    "DeepSeekFetch",
    "Goal",
    "Limits",
    "Options",
    "Profile",
    "ReadRequest",
    "ResearchError",
    "Service",
]
