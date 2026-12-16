import logging
import math

import numpy as np
from pgvector import Vector
from pgvector.psycopg2 import register_vector

from odoo import fields, tools
from odoo.tools.misc import SENTINEL, Sentinel

_logger = logging.getLogger(__name__)


def validate_and_normalize_vector(value, expected_dimension=None, allow_none=False):
    """Validate a vector value and return a list of finite Python floats.

    Raises ValueError on malformed, empty, non-numeric, non-finite, or
    wrong-dimension values without ever including raw vector contents in
    error messages or logs.
    """
    if value is None or value is False:
        if allow_none:
            return None
        raise ValueError("Vector embedding must not be NULL or empty.")

    if isinstance(value, (bool, np.bool_)):
        raise ValueError("Vector embedding must be a 1D numeric sequence, got bool.")

    if isinstance(value, Vector):
        raw_values = value.to_list()
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("Vector embedding string must not be empty.")
        try:
            raw_values = Vector.from_text(stripped).to_list()
        except (ValueError, TypeError) as exc:
            raise ValueError("Invalid pgvector text representation.") from exc
    elif isinstance(value, np.ndarray):
        if value.ndim != 1:
            raise ValueError(
                f"Vector embedding must be 1-dimensional, got {value.ndim}D array."
            )
        if value.dtype == np.bool_:
            raise ValueError(
                "Vector embedding must contain finite numeric values, got boolean array."
            )
        raw_values = value.tolist()
    elif isinstance(value, (list, tuple)):
        raw_values = value
    else:
        raise ValueError(
            f"Unsupported vector embedding type: {type(value).__name__}."
        )

    if len(raw_values) == 0:
        raise ValueError("Vector embedding must not be empty.")

    if expected_dimension is not None and len(raw_values) != expected_dimension:
        raise ValueError(
            f"Vector embedding dimension mismatch: expected {expected_dimension}, "
            f"got {len(raw_values)}."
        )

    floats = []
    for idx, item in enumerate(raw_values):
        if isinstance(item, (bool, np.bool_)) or not isinstance(
            item, (int, float, np.number)
        ):
            raise ValueError(
                f"Vector embedding element at index {idx} must be numeric, "
                f"got {type(item).__name__}."
            )
        fval = float(item)
        if not math.isfinite(fval):
            raise ValueError(
                f"Vector embedding element at index {idx} must be finite."
            )
        floats.append(fval)

    vec = Vector(floats)
    if not np.all(np.isfinite(vec.to_numpy())):
        raise ValueError(
            "Vector embedding contains values outside the finite float32 range."
        )
    return floats


def format_vector_for_db(value, expected_dimension=None, allow_none=False):
    """Validate and serialize a vector into PostgreSQL pgvector text format."""
    floats = validate_and_normalize_vector(
        value, expected_dimension=expected_dimension, allow_none=allow_none
    )
    if floats is None:
        return None
    return Vector(floats).to_text()


class PgVector(fields.Field):
    """PgVector field for Odoo, using pgvector extension for PostgreSQL.

    This field stores vector embeddings in PostgreSQL using the pgvector extension.

    :param int dimension: Optional dimension of the vector. If provided, the column
                          will be created with the specified dimension constraint.
    """

    type = "pgvector"
    column_type = ("vector", "vector")

    _slots = {
        "dimension": None,  # Vector dimensions
    }

    def __init__(
        self, string: str | Sentinel = SENTINEL, dimension: int | None = None, **kwargs
    ):
        super().__init__(string=string, dimension=dimension, **kwargs)

    def _get_dimension(self):
        dim = getattr(self, "dimension", None)
        if dim is None:
            args = (
                getattr(self, "_args__", None)
                or getattr(self, "args", None)
                or {}
            )
            dim = args.get("dimension")
        return dim

    def convert_to_column(self, value, record, values=None, validate=True):
        """Convert Python value to database format using pgvector.Vector.

        Preserves intentional NULL (None/False) for legacy field consumers,
        while raising ValueError on any invalid non-null vector instead of
        silently storing NULL.
        """
        if value is None or value is False:
            return None

        return format_vector_for_db(
            value, expected_dimension=self._get_dimension(), allow_none=False
        )

    def convert_to_cache(self, value, record, validate=True):
        """Convert database or Python value to cache format (list[float] or None)."""
        if value is None or value is False:
            return None

        return validate_and_normalize_vector(
            value,
            expected_dimension=self._get_dimension() if validate else None,
            allow_none=False,
        )

    def convert_to_record(self, value, record):
        """Convert cached DB value (including psycopg2 pgvector.Vector) to list[float] or False."""
        if value is None or value is False:
            return False
        if isinstance(value, Vector):
            return value.to_list()
        if isinstance(value, np.ndarray):
            return [float(v) for v in value.tolist()]
        if isinstance(value, str):
            return Vector.from_text(value).to_list()
        return list(value)

    def create_column(self, cr, table, column, **kwargs):
        """Create a vector column in the database."""
        # Register vector with the underlying DB connection
        register_vector(getattr(cr, "_cnx", cr))

        # Specify dimensions if provided
        dim_spec = f"({self.dimension})" if self.dimension else ""

        # Create the column with appropriate vector dimensions
        cr.execute(f"""
            ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} vector{dim_spec}
        """)

        # Update the column format to match the dimensions
        tools.set_column_type(cr, table, column, f"vector{dim_spec}")
