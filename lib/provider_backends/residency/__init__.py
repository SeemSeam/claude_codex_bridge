"""Dedicated residency workers for non-OMP Providers.

``policy`` decides which Agents run as workers, ``launcher`` starts one from the
common runtime launch, ``supervisor`` owns the Provider child and each
``<provider>.py`` is one verified driver. The package intentionally imports
nothing: the supervisor runs it under ``python -I`` and loads only what it needs.
"""
