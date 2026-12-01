"""Render services: job model, command building, subprocess runner, worker,
aggregation, quality ladder.

``runner``/``command_builder``/``jobs``/``aggregation``/``quality`` are Qt-free; only
``worker`` imports the GUI toolkit.
"""

# Native frame tracing depends on private writer hooks in this exact release.
FRAME_TRACING_MANIM_VERSION = "0.22.1"
