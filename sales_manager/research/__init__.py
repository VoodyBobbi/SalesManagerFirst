"""Research public API, with deferred GUI-dependent imports.

Lightweight parsing and ranking modules can be tested independently of Qt.
The existing public imports remain available to the desktop application.
"""

__all__ = ['COUNTRIES', 'normalize_product', 'ResearchService']


def __getattr__(name):
    if name in ('COUNTRIES', 'normalize_product'):
        from . import normalization
        return getattr(normalization, name)
    if name == 'ResearchService':
        from .service import ResearchService
        return ResearchService
    raise AttributeError(name)
