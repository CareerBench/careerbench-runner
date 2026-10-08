#!/usr/bin/env python
"""Django's command-line utility for administrative tasks.

CareerBench Runner lives in ``src/careerbench_runner``; this puts ``src/`` on the path so
a plain checkout works without installing anything. A deployment that extends
CareerBench Runner with its own apps points ``DJANGO_SETTINGS_MODULE`` at its own settings.
"""
import os
import sys
from pathlib import Path


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "careerbench_runner.settings.development")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
