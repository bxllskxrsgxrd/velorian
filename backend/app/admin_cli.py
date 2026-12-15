"""Compatibility entry point for ``python -m app.admin_cli``."""

from app.admin.admin_cli import BootstrapOwnerError, bootstrap_owner, main

__all__ = ["BootstrapOwnerError", "bootstrap_owner", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
