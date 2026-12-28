"""Keep optional, including wallet-related, tools out of research imports."""

from importlib import import_module

_MODULES = {
    "get_ticker_overview": "polygon_api",
    "get_balance_sheets": "polygon_api",
    "get_daily_ticker_summary": "polygon_api",
    "search_tokens": "jupiter_search",
    "get_token_price": "jupiter_price",
    "execute_trade": "ultra_tools",
    "get_order": "ultra_tools",
    "get_holdings": "ultra_tools",
}
__all__ = list(_MODULES)


def __getattr__(name: str):
    if name not in _MODULES:
        raise AttributeError(name)
    return getattr(
        import_module(f".{_MODULES[name]}", __name__), name
    )
