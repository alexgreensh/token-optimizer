"""The longest a call may take that must not wait for a locked database.

A Windows disk alone can take longer than 60 ms. The product asks for no wait at all in the
same line of code everywhere, so macOS and Linux keep the strict limit for all.
"""
import os

NO_WAIT_S = 0.250 if os.name == "nt" else 0.060
