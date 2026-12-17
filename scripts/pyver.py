"""Код выхода 0, если Python подходит (3.11+). Вызывается из setup.cmd до создания venv."""
import sys

sys.exit(0 if sys.version_info >= (3, 11) else 1)
