"""One logger per driver component, quiet unless somebody asks for the noise.

WHY THE DEFAULT IS WARNING. This mixin used to pin every logger it made to DEBUG with a handler
writing to stdout, and the driver logs at DEBUG on the hot path: every navigation, every selector
wait, every mouse move, every websocket connect. That output does not go to a terminal in this
product — a pass runs as a child process whose stdout the viewer reads (`viewer._Job._pump`), and
anything that is not a `@@TR`/`@@DL` progress line is shown to the reader as the pass's log. So a
translation of a few thousand cells filled the panel's log with

    [2026-07-30 04:12:44,101] Small Zombie - DEBUG - mouse moved to (413, 208)

and pushed out the handful of lines that were worth reading: which Chrome was used, which language
model was downloaded, and what went wrong when something did. The messages are still useful when
you are debugging the driver itself, which is what `ROWSETTA_DRIVER_LOG` is for.

Set `ROWSETTA_DRIVER_LOG=debug` (or info/error) to get them back.
"""

import logging
import os
import sys

#: Read once, at import, so the level cannot change halfway through a run and leave a log that
#: reads as two different runs spliced together.
LEVEL = getattr(logging, os.environ.get("ROWSETTA_DRIVER_LOG", "warning").strip().upper(),
                logging.WARNING)


class LoggerMixin:
    def get_logger(self, name):
        logger = logging.getLogger(str(name))
        logger.setLevel(LEVEL)
        if not logger.hasHandlers():
            handler = logging.StreamHandler(sys.stdout)
            handler.setLevel(LEVEL)
            formatter = logging.Formatter('[%(asctime)s] %(name)s - %(levelname)s - %(message)s')
            handler.setFormatter(formatter)
            logger.addHandler(handler)
        return logger
