"""Agent half of the experimental Token Optimizer bar: intentionally empty.

Hermes loads every enabled plugin folder that has a plugin.yaml as an agent
plugin and needs this file to do so. The bar itself is the desktop half
(desktop/plugin.js) and a read-only backend (dashboard/plugin_api.py); it
adds no tools, hooks or commands to the agent.
"""


def register(ctx):
    return None
