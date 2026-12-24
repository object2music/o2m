"""The HTTP API and the pages, one module per domain.

Each module has a `register(api, ctx)` that declares its routes on the Flask app.
`ctx` carries what main.py built (the handler, the configuration, the Mopidy client)
and the few helpers one module lends to the next (`require_edit_auth`,
`api_box_action`...), which is why the order below matters.

A route goes in the module of its domain; a rule goes in o2m_core, never here.
"""

from importlib import import_module

MODULES = (
    'compress',
    'auth',
    'boxes',
    'onboarding',
    'catalogue',
    'warmups',
    'tracks',
    'player',
    'pages',
    'stats',
    'offline',
    'spotify',
)


def register_all(api, ctx):
    for name in MODULES:
        import_module(f'{__name__}.{name}').register(api, ctx)
