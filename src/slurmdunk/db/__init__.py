"""Root and global results databases: building them, and reading them from Python.

See docs/database.md. The Julia reader is in julia/SlurmDunkDB.
"""
from .build import BuildError, Built, build, build_global, build_root
from .definitions import DefinitionError
from .query import Database, QueryNote, QueryWarning, Result, open

__all__ = [
    "BuildError", "Built", "Database", "DefinitionError", "QueryNote", "QueryWarning", "Result",
    "build", "build_global", "build_root", "open",
]
