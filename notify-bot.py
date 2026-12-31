#!/usr/bin/env python3
"""Starts the notify-bot binary next to this file. Bots, OpenBot and other machines call notify-bot by this path."""

import os
import sys

binary = os.path.join(os.path.dirname(os.path.abspath(__file__)), "notify-bot")
os.execv(binary, [binary, *sys.argv[1:]])
