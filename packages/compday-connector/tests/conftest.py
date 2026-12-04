"""Marks this directory as its own pytest rootdir package.

Several connectors have identically named test modules (``test_parser.py``,
``test_server.py``); without a conftest per directory pytest cannot tell them
apart during collection.
"""
