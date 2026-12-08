"""Tier extractors: how much of a filing's HTML is extracted depends on its size."""
from .limited_extractor import LimitedExtractor
from .minimal_extractor import MinimalExtractor
from .standard_extractor import StandardExtractor

EXTRACTORS = {
    "standard": StandardExtractor(),
    "limited": LimitedExtractor(),
    "minimal": MinimalExtractor(),
}

__all__ = ["EXTRACTORS", "StandardExtractor", "LimitedExtractor", "MinimalExtractor"]
