"""Brokers: the part of the bot that places and tracks orders.

`paper.py` simulates them at live Bitunix prices. `bitunix.py` sends real
signed orders to Bitunix (Milestone 6); the bot uses it for new trades only
after both live switches are on. Both follow the interface in `base.py`.
"""
