import logging

__version__ = "0.6.0"

# Dedicated level for user-facing message/setting events (PASSED/REJECTED
# traffic, config-apply confirmations), distinct from routine INFO noise
# so a "messages only" log view can isolate exactly these.
MESSAGE = 25
logging.addLevelName(MESSAGE, "MESSAGE")
