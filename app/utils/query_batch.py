"""Run many single-number queries as ONE SQL statement.

The dashboard used to issue dozens of ``.count()`` / ``.scalar()`` calls
per page.  Against a local SQLite file that is invisible; against remote
PostgreSQL every statement is a network round trip, so the round trips --
not the SQL itself -- were the whole cost of the page.

``batch_scalars`` folds any number of one-column, one-row queries into a
single ``UNION ALL`` statement::

    SELECT 'late' AS batch_key, (SELECT count(*) FROM shipments WHERE ...)
    UNION ALL
    SELECT 'failed',            (SELECT count(*) FROM shipments WHERE ...)

Each branch keeps its own FROM / JOIN / WHERE exactly as the caller built
it (branch scoping, ``OR`` filters, ``IN`` lists, ``db.false()``, IN
subqueries), so the numbers are the same numbers the individual queries
would have returned -- only the number of round trips changes.  No caching:
every call reads the database afresh.

Portable across SQLite (tests) and PostgreSQL (production): plain
``UNION ALL``, scalar subqueries and ``COALESCE`` only.
"""
from sqlalchemy import func, inspect, literal, select, union_all

from app.extensions import db


def count_of(query):
    """Reduce ``query`` to a single COUNT scalar column.

    Keeps the query's filters and joins untouched and drops any ORDER BY
    (meaningless for an aggregate, and rejected inside a scalar subquery
    by some dialects).  Equivalent to ``query.count()`` for ordinary
    non-distinct entity queries, including joined ones: joined rows are
    counted as they come out of the join, exactly as ``.count()`` does.
    For a distinct count, build it explicitly instead, e.g.
    ``query.with_entities(func.count(distinct(Shipment.origin_branch_id)))``.
    """
    query = query.order_by(None)
    descriptions = query.column_descriptions
    entity = descriptions[0].get("entity") if descriptions else None
    if entity is not None:
        # A bare func.count() drops FROM when nothing else references the
        # entity (count_of(Shipment.query) would compile to
        # "SELECT count(*)" and return 1). Counting the primary key keeps
        # the FROM; the PK is never NULL, so joined rows count exactly as
        # query.count() counts them.
        pk = inspect(entity).primary_key[0]
        return query.with_entities(func.count(pk))
    return query.with_entities(func.count())


def sum_of(query, column):
    """Reduce ``query`` to ``COALESCE(SUM(column), 0)`` as one scalar.

    Keeps the query's filters and joins; the COALESCE makes an empty set
    sum to 0 rather than NULL, matching ``query.scalar() or 0`` call sites.
    """
    return query.order_by(None).with_entities(func.coalesce(func.sum(column), 0))


def batch_scalars(items):
    """Execute ``{key: one-column one-row query}`` in ONE statement.

    Returns ``{key: int}`` with NULL / missing values as 0.  An empty dict
    returns ``{}`` without touching the database.  Every query must return
    exactly one column and one row (``count_of`` / ``sum_of`` output, or an
    equivalent aggregate ``with_entities``); a query returning no row reads
    as 0, and one returning several rows is a caller bug the database will
    reject as a scalar subquery.
    """
    if not items:
        return {}

    values = {key: 0 for key in items}
    for key, value in db.session.execute(_batch_statement(items)):
        values[key] = int(value) if value is not None else 0
    return values


def _batch_statement(items):
    """The single UNION ALL statement behind ``batch_scalars``."""
    branches = [
        select(
            literal(key).label("batch_key"),
            getattr(query, "statement", query).scalar_subquery().label("batch_value"),
        )
        for key, query in items.items()
    ]
    return branches[0] if len(branches) == 1 else union_all(*branches)
