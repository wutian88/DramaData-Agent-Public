"""Dimension names accepted by the live SQL plan protocol."""

LIVE_DIMENSIONS = frozenset({"dt", "install_channel", "install_campaign"})
DIMENSION_ALIASES = {"channel": "install_channel", "campaign": "install_campaign"}


def legal_live_dimensions(metric_spec):
    catalog_dimensions = {
        DIMENSION_ALIASES.get(name, name) for name in metric_spec["dimensions_allowed"]
    }
    return LIVE_DIMENSIONS & catalog_dimensions
